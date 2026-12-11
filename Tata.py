import os
import logging
from pathlib import Path
from contextlib import contextmanager
import requests
import urllib3

from .constants import LOCAL

log = logging.getLogger(__name__)

def setup_mlflow(experiment_name="Assistant-Interne", tracking_uri=None):
    """
    Configure MLflow de manière ultra-isolée.
    Retourne l'objet mlflow s'il est configuré, sinon None.
    """
    try:
        os.environ['MLFLOW_DISABLE_TELEMETRY'] = 'true'
        # On force la désactivation du logging asynchrone natif s'il est instable
        os.environ['MLFLOW_ENABLE_ASYNC_TRACE_LOGGING'] = 'false'
        os.environ['MLFLOW_TRACKING_INSECURE_TLS'] = 'true'
        import mlflow
        
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        
        # Patch pour le chemin API spécifique
        original_session_request = requests.Session.request
        def patched_session_request(self, method, url, **kwargs):
            if 'mlflow' in url and '/api/2.0/mlflow' in url:
                url = url.replace('/api/2.0/mlflow', '/ajax-api/2.0/mlflow', 1)
            return original_session_request(self, method, url, **kwargs)
        requests.Session.request = patched_session_request
        
        uri = tracking_uri or os.getenv("MLFLOW_TRACKING_URI")
        if uri:
            log.info(f"MLflow: Using remote tracking URI: {uri}")
            mlflow.set_tracking_uri(uri)
        else:
            log.info("MLflow: No remote URI found, using local SQLite storage")
            state = LOCAL / ".state"
            state.mkdir(parents=True, exist_ok=True)
            mlflow_db = (state / 'mlflow.sqlite3').resolve().as_posix()
            mlflow.set_tracking_uri(f'sqlite:///{mlflow_db}')
        
        # Smoke test rapide et isolé
        try:
            mlflow.set_experiment("connection test")
            with mlflow.start_run(run_name="Connection-Test-Agent"):
                mlflow.log_param("status", "connected")
        except Exception as e:
            log.warning(f"MLflow: Connection smoke test failed: {e}")
        
        # Setup Expérience
        try:
            experiment = mlflow.get_experiment_by_name(experiment_name)
            if experiment is None or getattr(experiment, 'lifecycle_stage', None) == 'deleted':
                mlflow.create_experiment(experiment_name)
                mlflow.set_experiment(experiment_name)
                log.info(f"MLflow: Active experiment set to {experiment_name}")
        except Exception as e:
            log.error(f"MLflow: Failed to set experiment {experiment_name}: {e}")
            mlflow.set_experiment("Default")
            
        return mlflow
    except Exception as e:
        log.error(f"MLflow initialization failed: {e}")
        return None

@contextmanager
def mlflow_span(mlflow, name, inputs=None, tags=None):
    """
    Wrapper de span TOTALEMENT NON-BLOQUANT.
    L'échec de MLflow ne doit JAMAIS ralentir ou stopper l'application.
    """
    # 1. Protection immédiate si mlflow n'est pas initialisé
    if mlflow is None:
        yield None
        return
    
    span = None
    try:
        # On tente de créer le span, mais on wrap tout dans un try/except
        # pour éviter que le SDK ne bloque le thread principal
        span = mlflow.start_span(name)
        if tags and span and hasattr(span, 'set_attribute'):
            for k, v in tags.items():
                span.set_attribute(k, v)
    except Exception as e:
        log.debug(f"MLflow: Could not start span {name}: {e}")
        yield None
        return
    
    try:
        yield span
    except Exception as e:
        # On ne laisse pas l'erreur du code applicatif être masquée, 
        # mais on log l'erreur dans le span si possible
        if span and hasattr(span, 'set_attribute'):
            try: 
                span.set_attribute("error", str(e))
            except: 
                pass
        raise e
    finally:
        try:
            if span:
                if inputs and hasattr(span, 'set_attribute'):
                    span.set_attribute("inputs", str(inputs))
                span.end()
        except Exception as e:
            # C'est ici que les 500 arrivent. On les ignore royalement.
            log.debug(f"MLflow: Failed to end span {name}: {e}")



"""Relais OAuth des API modèle"""
import argparse
import json
import logging
import sqlite3
from pathlib import Path
from logging.handlers import RotatingFileHandler
import threading
import time
import uuid

from flask import Flask, Response, g, request
import requests
from werkzeug.exceptions import HTTPException

from .conversation_store import ConversationStore, SseAssistantCapture
from .oauth import (CallError, EXPLICIT_AUTH, TokenProvider, emit, transport_error,
                    read_body, response_diagnostic)
from .settings import KitError, load_config
from .constants import LOCAL
from .tracking import setup_mlflow, mlflow_span

VERSION = "token-relay-1-sqlite-ui"


# Compatibilité du nom ; un seul observateur SSE, partagé avec la capture.
StreamEnd = SseAssistantCapture


def configure_logging():
    LOCAL.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("continue_kit")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    handlers = [logging.StreamHandler(), RotatingFileHandler(
        LOCAL / "proxy.log", maxBytes=5_000_000, backupCount=1, encoding="utf-8")]
    for handler in handlers:
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        logger.addHandler(handler)


def create_app(config, transport=None):
    app = Flask(__name__)
    app.config["TRUSTED_HOSTS"] = ["127.0.0.1", "localhost", "[::1]"]
    tokens = TokenProvider(config, transport or requests)
    conversations = ConversationStore()
    local = threading.local()

    def save(method, *args, **kwargs):
        # Une panne de stockage doit être visible, pas casser le relais réseau.
        try:
            return method(*args, **kwargs)
        except (sqlite3.Error, OSError) as exc:
            emit("persistence_failed", args[0] if args and isinstance(args[0], str) else "-",
                 operation=getattr(method, "__name__", "store_write"), error=type(exc).__name__)
            return None

    def session():
        if transport is not None:
            return transport
        if not hasattr(local, "session"):
            local.session = requests.Session()
        return local.session

    @app.before_request
    def received():
        g.request_id = uuid.uuid4().hex
        if request.headers.get("Origin"):
            raise CallError("local", "browser_origin_refused", origin="local_proxy", status=403)

    @app.after_request
    def identified(response):
        response.headers["X-Request-ID"] = getattr(g, "request_id", "-")
        return response

    @app.errorhandler(CallError)
    def failed(error):
        emit("request_failed", g.request_id, http_status=error.status, **error.public())
        if getattr(g, "api_started", None) is not None:
            save(conversations.record_error, g.request_id, error, getattr(g, "attempt", 1),
                 client_status=error.status)
            save(conversations.finish_call, g.request_id, "failed", time.monotonic() - g.api_started,
                 client_status=error.status)
        return {"error": {"type": "proxy_error", "message": str(error),
                          "request_id": g.request_id, **error.public()}}, error.status

    @app.errorhandler(HTTPException)
    def local_error(error):
        return failed(CallError("local", "invalid_http_request", origin="local_proxy", status=error.code))

    @app.errorhandler(Exception)
    def internal_error(error):
        return failed(CallError("local", type(error).__name__, origin="proxy_internal", status=500))

    @app.get("/health")
    def health():
        return {"status": "alive", "version": VERSION, "upstream_checked": False}

    @app.get("/v1/models")
    def models():
        return {"object": "list", "data": [{"id": m, "object": "model", "owned_by": "local"}
                                          for m in config.models]}

    def forward(service):
        project_id = request.headers.get("X-Continue-Project", "")
        mlflow = setup_mlflow(experiment_name=project_id or "Assistant-Interne", tracking_uri=config.mlflow_uri)
        
        data = request.get_json()
        if not isinstance(data, dict):
            raise CallError("local", "json_object_required", origin="local_proxy", status=400)
        data = dict(data)
        if service == "generation" and not isinstance(data.get("messages"), list):
            raise CallError("local", "messages_array_required", origin="local_proxy", status=400)
        if service == "generation":
            logical = data.get("model")
            if not isinstance(logical, str) or logical not in config.models:
                raise CallError("local", "unknown_model", origin="local_proxy", status=400)
            endpoint, target = config.endpoint, config.models[logical]["target"]
        else:
            endpoint, target, logical = (
                (config.embedding_endpoint, config.embedding_model, "embedding-model")
                if service == "embeddings" else (config.rerank_endpoint, config.rerank_model, "rerank-model"))
            if not endpoint:
                raise CallError("local", "service_not_configured", origin="local_proxy", status=503)
            if data.get("model", logical) != logical:
                raise CallError("local", "unknown_model", origin="local_proxy", status=400)
        conversation_id = None
        if service == "generation":
            conversation_id = save(conversations.ingest_request,
                project_id, data["messages"], logical)
        data["model"] = target
        streaming = data.get("stream", False)
        if not isinstance(streaming, bool) or (service != "generation" and streaming):
            raise CallError("local", "invalid_stream", origin="local_proxy", status=400)
        rid, started = g.request_id, time.monotonic()
        g.api_started = started
        save(conversations.begin_call, rid, project_id, conversation_id, service, logical, target, data,
             request.headers.get("X-Continue-Mode", ""))
        emit("request_started", rid, service=service, logical_model=logical, stream=streaming,
             messages_count=len(data.get("messages") or []), tools_count=len(data.get("tools") or []),
             request_bytes=request.content_length)
        
        with mlflow_span(mlflow, name=f"LLM_{service}", 
                         inputs={"messages": data.get("messages"), "model": logical},
                         tags={"project_id": project_id, "request_id": rid}) as span:
            response, token = None, None
            secrets = lambda: (token, config.client_secret)

            def upstream_diagnostic(response, **kwargs):
                return response_diagnostic(
                    response, 
                    secrets=secrets(),
                    requested_url=endpoint,
                    **kwargs,
                )
            try:
                for attempt in range(2):
                    g.attempt = attempt + 1
                    token = tokens.get(rid)
                    response = session().post(
                        endpoint, json=data, headers={"Authorization": f"Bearer {token}",
                                                      "Accept": "text/event-stream" if streaming else "application/json"},
                        auth=EXPLICIT_AUTH, verify=config.verify, timeout=(10, config.timeout),
                        allow_redirects=False, stream=True,
                    )
                    mime = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                    emit("api_response", rid, service=service, logical_model=logical,
                         response_format="sse" if mime == "text/event-stream" else "json" if mime.endswith("json") else "other",
                         attempt=attempt + 1, http_status=response.status_code,
                         seconds=round(time.monotonic() - started, 3))
                    if response.status_code != 401 or attempt == 1:
                        break
                    error = CallError(service, "upstream_http_error", origin="upstream_service",
                                      upstream_status=401,
                                      diagnostic=upstream_diagnostic(response))
                    save(conversations.record_error, rid, error, attempt + 1)
                    response.close()
                    response = None
                    tokens.invalidate(token)
                if response.status_code != 200:
                    retry = response.headers.get("Retry-After", "")
                    error = CallError(service, "upstream_http_error", origin="upstream_service",
                                      status=response.status_code if response.status_code >= 400 else 502,
                                      upstream_status=response.status_code,
                                      diagnostic=upstream_diagnostic(response))
                    body, status = failed(error)
                    response.close()
                    return body, status, {"Retry-After": retry} if retry.isdigit() else {}
                content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                expected = "text/event-stream" if streaming else "application/json"
                if content_type != expected and not (not streaming and content_type.endswith("+json")):
                    raise CallError(service, "response_format_mismatch", upstream_status=200,
                                    diagnostic=upstream_diagnostic(response))
                iterator = response.iter_content(chunk_size=None)
                first = next((part for part in iterator if part), b"")
                if not first:
                    raise CallError(service, "empty_response", upstream_status=200,
                                    diagnostic=upstream_diagnostic(response, raw=b""))
                emit("first_body_bytes", rid, service=service, seconds=round(time.monotonic() - started, 3))
            except requests.RequestException as exc:
                diagnostic = upstream_diagnostic(response, raw=b"", read_error=exc) if response is not None else None
                if response is not None:
                    response.close()
                raise transport_error(service, exc, response.status_code if response is not None else None,
                                      diagnostic) from None
            except Exception:
                if response is not None:
                    response.close()
                raise
            if not streaming:
                raw = b""
                try:
                    raw, read_error = read_body(response, first, iterator)
                    if read_error:
                        raise transport_error(service, read_error, 200,
                            upstream_diagnostic(response, raw=raw, read_error=read_error))
                    body_json = json.loads(raw)
                    is_error = isinstance(body_json, dict) and body_json.get("error") is not None
                    if is_error:
                        error = CallError(service, "upstream_json_error", upstream_status=200,
                                      diagnostic=upstream_diagnostic(response, raw=raw))
                        save(conversations.record_error, rid, error, attempt + 1, client_status=200)
                    
                    # Extraction sécurisée des métriques
                    usage = body_json.get("usage") if isinstance(body_json, dict) else {}
                    total_tokens = usage.get("total_tokens", 0) if isinstance(usage, dict) else 0
                    
                    # Log MLflow sécurisé
                    if span:
                        try:
                            span.set_attribute("total_tokens", total_tokens)
                        except Exception:
                            pass
                    
                    outcome = "failed" if is_error else "completed"
                    save(conversations.finish_call, rid, outcome, time.monotonic() - started,
                         body=body_json, client_status=200, received_bytes=len(raw))
                    
                    choices = body_json.get("choices", []) if isinstance(body_json, dict) else []
                    finish_reason = choices[0].get("finish_reason") if choices and isinstance(choices[0], dict) else None
                    
                    emit("request_finished", rid, service=service, logical_model=logical, outcome=outcome,
                         bytes_received=len(raw), seconds=round(time.monotonic() - started, 3),
                         total_tokens=total_tokens, finish_reason=finish_reason)
                    return Response(raw, content_type=response.headers.get("Content-Type"))
                except (ValueError, UnicodeError):
                    raise CallError(service, "invalid_json_response", upstream_status=200,
                                    diagnostic=upstream_diagnostic(response, raw=raw)) from None
                finally:
                    response.close()

            def relay():
                outcome, count = "completed", 0
                capture = SseAssistantCapture()

                def record_frames():
                    for raw, complete, code in capture.errors:
                        error = CallError(service, code, upstream_status=200,
                            diagnostic=upstream_diagnostic(response, raw=raw, complete=complete,
                                                            source="sse_event"))
                        save(conversations.record_error, rid, error, attempt + 1, client_status=200)
                    capture.errors.clear()

                try:
                    part = first
                    while True:
                        capture.feed(part)
                        record_frames()
                        count += len(part)
                        yield part
                        if capture.done:
                            break
                        part = next(iterator, None)
                        if part is None:
                            break
                    capture.finish()
                    record_frames()
                    if capture.error_seen:
                        outcome = "failed"
                    if not capture.complete:
                        raise CallError(service, "incomplete_sse_stream", upstream_status=200)
                except GeneratorExit:
                    outcome = "client_disconnected"
                    raise
                except (requests.RequestException, CallError) as exc:
                    outcome = "failed"
                    error = exc if isinstance(exc, CallError) else transport_error(service, exc, 200)
                    if not capture.error_seen:
                        error.diagnostic = upstream_diagnostic(response, raw=b"", complete=False,
                            read_error=exc if isinstance(exc, requests.RequestException) else None,
                            source="stream_interruption")
                        save(conversations.record_error, rid, error, attempt + 1, client_status=200)
                    emit("stream_failed", rid, **error.public())
                    raise RuntimeError(str(error)) from None
                finally:
                    body = capture.response()
                    usage = body.get("usage") if isinstance(body, dict) else {}
                    total_tokens = usage.get("total_tokens", 0) if isinstance(usage, dict) else 0
                    
                    if span:
                        try:
                            span.set_attribute("total_tokens", total_tokens)
                        except Exception:
                            pass
                    
                    choices = body.get("choices", []) if isinstance(body, dict) else []
                    finish_reason = choices[0].get("finish_reason") if choices and isinstance(choices[0], dict) else None
                    
                    response.close()
                    save(conversations.finish_call, rid, outcome, time.monotonic() - started,
                         body=body, client_status=200, received_bytes=count)
                    emit("request_finished", rid, service=service, logical_model=logical, outcome=outcome,
                         bytes_received=count, seconds=round(time.monotonic() - started, 3),
                         total_tokens=total_tokens, finish_reason=finish_reason)

            result = Response(relay(), content_type=response.headers.get("Content-Type"),
                              headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
            result.call_on_close(response.close)
            result.call_on_close(lambda: save(conversations.finish_call, rid, "client_disconnected",
                                              time.monotonic() - started, client_status=200))
            return result

    app.add_url_rule("/v1/chat/completions", "chat", lambda: forward("generation"), methods=["POST"])
    app.add_url_rule("/v1/embeddings", "embeddings", lambda: forward("embeddings"), methods=["POST"])
    app.add_url_rule("/v1/rerank", "rerank", lambda: forward("reranking"), methods=["POST"])
    return app


def main():
    from waitress import serve
    parser = argparse.ArgumentParser()
    parser.add_argument("--env-file")
    args = parser.parse_args()
    try:
        config = load_config(args.env_file)
        configure_logging()
        emit("proxy_started", version=VERSION, **config.public_summary())
        serve(create_app(config), host="127.0.0.1", port=config.port, threads=config.threads,
              expose_tracebacks=False)
    except (KitError, OSError) as exc:
        raise SystemExit(str(exc) if isinstance(exc, KitError) else type(exc).__name__) from None


if __name__ == "__main__":
    main()










L'analyse de la codebase montre que le système MLflow est effectivement "fragile" car il est utilisé comme un ajout (side-effect) dans un flux critique (le proxy LLM) sans isolation structurelle suffisante.

Voici l'analyse détaillée et le plan de correction.

1. Analyse des causes de fragilité
A. Initialisation répétitive et coûteuse
Dans continue_kit/proxy.py, la fonction forward appelle setup_mlflow à chaque requête HTTP :


Apply
def forward(service):
    # ...
    mlflow = setup_mlflow(experiment_name="Assistant-Interne", tracking_uri=config.mlflow_uri)
    # ...
setup_mlflow effectue des opérations lourdes :

Modification d'environnements (os.environ).
Patching global de requests.Session.request (ce qui est dangereux et redondant à chaque appel).
Smoke test réseau : Il tente de créer un run MLflow pour vérifier la connexion. Si le serveur MLflow est lent ou instable, chaque requête LLM subit une latence supplémentaire ou peut échouer avant même d'atteindre le modèle.
B. Couplage fort dans le flux de données
Bien que mlflow_span soit conçu pour être non-bloquant, l'objet mlflow est passé et manipulé au cœur de la logique de relayage. Le patching de requests impacte toutes les sessions, y compris celles utilisées pour appeler les LLM, créant un risque de régression imprévisible.

C. Gestion d'état instable
Le patching de requests.Session.request est fait au niveau du module. Si plusieurs threads appellent setup_mlflow, le patch est réappliqué inutilement, et toute erreur durant ce processus peut corrompre la session de requêtes globale.

2. Plan de correction détaillé
L'objectif est de transformer MLflow d'un "composant actif" en un "observateur passif" totalement isolé.

Étape 1 : Singleton et Initialisation Lazy (Performance)
Action : Déplacer setup_mlflow hors de la fonction forward.
Détail : Initialiser MLflow une seule fois au démarrage de l'application ou via un singleton lazy-load.
Résultat : Suppression du smoke test et du patching de requests à chaque requête.
Étape 2 : Nettoyage de setup_mlflow (Stabilité)
Action : Supprimer le "smoke test" automatique à l'intérieur de setup_mlflow.
Détail : La robustesse doit être assurée par le try...except de mlflow_span, pas par un test de connexion synchrone au démarrage.
Action : Isoler le patch requests pour qu'il ne soit appliqué qu'une seule fois au chargement du module tracking.py.
Étape 3 : Abstraction du Tracking (Architecture)
Action : Créer une interface Tracker simple.
Détail :
tracking.py expose une classe ou un ensemble de fonctions qui gèrent l'état interne de MLflow.
Si setup_mlflow échoue, le tracker retourne un "NullObject" (un objet qui implémente les mêmes méthodes que MLflow mais ne fait rien).
Résultat : Le code dans proxy.py n'a plus besoin de vérifier if mlflow is not None.
Étape 4 : Sécurisation des Spans (Robustesse)
Action : Renforcer mlflow_span pour garantir qu'aucune exception (même KeyboardInterrupt ou SystemExit) ne puisse remonter depuis MLflow vers le proxy.
Détail : Utiliser un bloc try...except Exception ultra-large et logger uniquement en DEBUG.
3. Résumé des modifications techniques prévues
| Fichier | Modification | Objectif | | :--- | :--- | :--- | | continue_kit/tracking.py | Déplacer le patch requests au niveau global. | Éviter le patching cyclique. | | continue_kit/tracking.py | Supprimer le bloc "Smoke test" de setup_mlflow. | Supprimer la latence/fragilité réseau initiale. | | continue_kit/tracking.py | Implémenter un cache/singleton pour l'instance mlflow. | Performance $\rightarrow$ 1 seule init. | | continue_kit/proxy.py | Appeler setup_mlflow une seule fois au démarrage. | Libérer la boucle de requête forward. | | continue_kit/proxy.py | Simplifier l'usage de mlflow_span via le singleton. | Lisibilité et robustesse. |

Conclusion du diagnostic : Le système est fragile car il traite un outil de monitoring (MLflow) comme une dépendance critique et synchrone. Le passage à un modèle Singleton $\rightarrow$ NullObject $\rightarrow$ Async-like supprimera toute possibilité pour MLflow de faire tomber le proxy.

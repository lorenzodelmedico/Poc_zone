Corriger le filtrage des champs du tool MCP `user_jobs` dans
`app/mcp_server.py` et `DataAPI.get_user_jobs` dans `app/data_api.py`.

Cause confirmée
`user_jobs()` appelle directement `data_api.get()`, puis passe
`fields if fields else None` à `clean_api_response()`. Quand tous les
booléens sont faux, `fields` vaut `[]`. Le nettoyeur reçoit donc `None`
et renvoie toutes les colonnes. Le `default_keep` de `get_user_jobs()`
est contourné.

Modifications à appliquer

1. Conserver la signature publique de `user_jobs` avec `user_id`,
   `emp_number` et les six options existantes. Annoter chaque option
   en `bool = False`. Remplacer `locals()` par un dictionnaire explicite
   associant chaque nom de champ à son booléen, puis construire la liste
   avec `fields = [name for name, enabled in field_flags.items() if enabled is True]`.

2. Simplifier la résolution du matricule avec `if not emp_number:`.
   Un matricule fourni évite l’appel au profil. Conserver le traitement
   existant du matricule introuvable.

3. Dans le `try` de `user_jobs()`, remplacer l’appel GET direct par :
   
   return data_api.get_user_jobs(emp_number, fields=fields or None)

   Supprimer ensuite le bloc `if rows is None` et le second nettoyage
   dans `user_jobs()`. La méthode métier assure déjà la récupération,
   la sélection des clés et le nettoyage. Vérifier que la délégation
   conserve la pagination attendue.

4. Dans `get_user_jobs()`, appliquer la règle décrite par la docstring
   du tool. Avec `fields=None`, les cinq champs par défaut sont
   `job_profil_name`, `default_job_title`, `job_title`, `start_date`
   et `end_date`. Le champ verbeux `resp_and_achive` reste disponible
   sur demande explicite. Avec une sélection explicite, conserver
   uniquement les clés demandées. Réutiliser les helpers existants.

5. Aligner l’annotation de retour `-> dict` avec le contrat réellement
   consommé par le client MCP : une liste de postes en succès et l’objet
   d’erreur existant en cas d’échec. Vérifier la compatibilité avec le
   SDK MCP installé.

Vérification avant clôture

Exercer le point d’entrée MCP `user_jobs` avec le vrai `get_user_jobs`
et une réponse HTTP simulée. Utiliser un poste fictif contenant
`job_title`, `start_date`, `resp_and_achive` et une clé `extra_api`,
tous renseignés. Vérifier les résultats suivants :

- Options omises ou toutes à faux → seulement `job_title` et `start_date`.
- `job_title=true` → seulement `job_title`.
- `job_title=true` et `resp_and_achive=true` → exactement ces deux clés.
- Réponse API vide `[]` → liste vide.
- Matricule fourni → zéro appel au profil et un seul GET des postes.

Contrôler les clés du résultat MCP final. Le corps HTTP brut peut
contenir `extra_api`. Terminer par le diff ciblé et les résultats des
tests effectivement exécutés.

Mode PLAN, puis APPLY après validation du plan.

Objectif
Instrumenter le backend Python existant pour envoyer au serveur MLflow interne
une trace par tour de conversation. Le stockage physique est entièrement géré
par le serveur MLflow. Le périmètre est le client Python.

PLAN
1. Relever la version du Python qui exécute réellement l’application, la version
   du SDK MLflow importé et, si accessible, la version du serveur via GET /version.
   Identifier l’URI de tracking, l’expérience utilisée, l’instrumentation existante
   et le point d’entrée réellement appelé par le chat, y compris en streaming.
2. Présenter un plan court indiquant les fichiers existants à modifier et les API
   disponibles dans ces versions. Ne présumer ni MLflow 3.18 ni une mise à niveau.

APPLY
3. Réutiliser la configuration HTTP(S), l’authentification et l’expérience MLflow
   de l’application. Si l’URI distante manque, rendre l’erreur visible sans écrire
   par défaut dans un mlruns/ ou un fichier SQLite local.
4. Créer ou réutiliser une seule trace racine par tour. Associer tous les tours
   d’une discussion à son identifiant opaque existant. En MLflow 3.9, utiliser
   update_current_trace(metadata={"mlflow.trace.session": conversation_id}).
   Sur une autre version, employer l’API supportée. Si seul un tag de trace
   permet la corrélation, préciser la limite de la vue Sessions.
5. Enregistrer au niveau du tour la question courante et la réponse finale
   effectivement affichée, selon les règles de capture et de masquage autorisées.
   Pour les étapes présentes (routage, recherche, outil MCP, appel LLM), conserver
   durée et statut. Pour le LLM, ajouter modèle, nom/version du prompt et tokens
   réellement renvoyés par l’API. Éviter la recopie de l’historique complet,
   des documents récupérés, des payloads bruts et des secrets.
6. En streaming, terminer la trace à la fin réelle du flux ou sur erreur.
   Une panne de télémétrie doit être identifiable sans faire échouer le chat.
   Réutiliser les mesures existantes et éviter les doubles traces.

Validation
Faire passer deux tours synthétiques d’une même discussion par l’entrée normale
de l’application. Relire les données depuis le serveur MLflow et vérifier deux
traces distinctes, le même identifiant de conversation, les étapes attendues
et le contenu autorisé de chaque tour. Vérifier la réponse finale en streaming.
Rapporter les versions constatées, les modifications et le résultat observé.

Aucune création de base, migration, modification du serveur ou nouvelle interface.
Si la version serveur est antérieure à 2.14, signaler la limite du tracing natif
et préciser ce que les Runs existants permettent de couvrir.

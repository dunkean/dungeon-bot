# DungeonBot

Transcription en direct de parties de jeu de rôle, en français. Implémentation en cours depuis les deux documents de spécification à la racine. L'objectif complet reste actif ; voir [le suivi de réalisation](docs/IMPLEMENTATION_STATUS.md).

Le développement et le lancement local ont priorité. Les deux stacks Docker seront proposées comme une option de déploiement indépendante.

## Socle exécutable actuel

Python 3.12, FastAPI, SQLAlchemy async, migrations Alembic. PostgreSQL en production ; SQLite pour les tests rapides. Comptes Argon2id, sessions opaques persistantes, CSRF/Origin, rôles campagne et session, invitations invitées limitées/révocables, déclarations de personnes derrière un appareil, consentements individuels, enrôlement chiffré délégué au GPU, journal idempotent, révisions ASR immuables et corrections prioritaires, historique/export JSON/Markdown/TXT. La VM n'installe aucun moteur ML.

```bash
uv sync
uv run pytest -q
uv run ruff check apps/api packages/contracts tests
uv run mypy apps/api/dungeonbot packages/contracts/dungeonbot_contracts
```

Pour démarrer l'API seule, configurer `.env` depuis le futur guide de lancement complet, lancer les migrations puis Uvicorn :

```bash
PYTHONPATH=apps/api:packages/contracts uv run alembic -c apps/api/alembic.ini upgrade head
PYTHONPATH=apps/api:packages/contracts uv run uvicorn dungeonbot.main:app_factory --factory --host 127.0.0.1 --port 8090 --no-access-log
```

Les appels qui mutent l'API exigent un header `Origin` égal à `PUBLIC_ORIGIN`. Après connexion, copier le cookie `db_csrf` dans `X-CSRF-Token`. Les cookies de production requièrent HTTPS. Les sockets utilisent des tickets de 60 secondes à usage unique ; les invitations utilisent un fragment d'URL pour ne pas divulguer leur secret dans les logs HTTP.

## État des validations

29 tests API/contrats/audio passent sur SQLite. Les tests d'enrôlement utilisent une fixture clairement identifiée `demo` ; ils ne prouvent pas la qualité biométrique. Les GPU RTX 4090/5090 sont visibles, mais aucune inférence GPU du projet n'a encore été validée. Docker n'est pas disponible dans cette distribution WSL. Frontend et worker d'inférence restent à réaliser.

Aucun envoi de voix ou texte vers un fournisseur distant par défaut. SMTP et récupération de mot de passe ne sont pas encore implémentés. Aucune performance ASR/diarisation ou fiabilité en arrière-plan sur Safari n'est revendiquée.

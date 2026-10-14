# Suivi de réalisation

Source de vérité : les deux spécifications à la racine. Objectif complet actif.
Le dépôt initial ne contenait que ces documents. Aucun résultat de test antérieur.
Priorité utilisateur : exécution locale, Docker préparé à la fin, facultatif.

## Exigences et preuves à produire

- [ ] Comptes, sessions persistantes, CSRF/Origin, Argon2id et limitation brute force.
- [ ] Domaine complet PostgreSQL, migrations, ACL et personnes/personnages séparés.
- [ ] Campagnes, membres, lobbies, invitations révocables, invités sans compte.
- [ ] Consentements individuels, enrôlement 20–30 s, chiffrement, retrait/purge/rétention.
- [ ] UI française complète, mobile, accessible, états de panne honnêtes.
- [ ] AudioWorklet PCM16 16kHz avec filtre anti-repliement, WS bornés, synchro/dérive.
- [ ] Relais VM-GPU authentifié privé, gaps, reconnexion, flux ACK/replay.
- [ ] Voxtral realtime réel, Qwen streaming et faster-whisper explicite.
- [ ] Nemotron streaming avec cache par flux, Silero et embeddings réels.
- [ ] Fusion temps/voix/corrélation, sélection qualité, conservation des overlaps.
- [ ] LLM local JSON sûr, distant opt-in, ASR immuable, correction prioritaire.
- [ ] Journal durable, idempotence, versions, outbox, historique/exports.
- [ ] Tests API/codec/fusion/intégration, frontend/e2e, harness et benchmarks.
- [ ] Lancement local documenté, deux stacks optionnelles, CI et runbook VM/WSL.
- [ ] Audit complet final, tests matériel avec preuves distinctes des mocks.

## Environnement observé

Python 3.12.12 ; Node 22/24 disponible ; Docker indisponible dans cette distribution WSL.
NVIDIA RTX 4090 et RTX 5090 visibles via nvidia-smi ; déjà utilisées par d'autres processus.
Aucun modèle du projet ni runtime d'inférence vérifié à ce stade.

## Avancement vérifié de cette exécution

- API complète de base et migration initiale ; 42 tests Python passent (SQLite).
- Types de journal/projections et schémas JSON générés depuis Pydantic, contrôle de fraîcheur réussi.
- Interface React française raccordée, capture AudioWorklet filtrée ; 6 tests Vitest, typage TS et build réussis.
- Playwright : 1 scénario complet réussi en 9,5 s (inscription, invité, consentement partagé, PCM navigateur→VM→worker, partial/final, correction, pause/reprise, relecture, export, fin).
- Worker avec vraies intégrations Voxtral vLLM realtime, Nemotron Transformers streaming, WeSpeaker ONNX/Silero, fallback Whisper, Qwen isolé et LLM JSON conservateur. Ses événements non acquittés sont chiffrés/stockés jusqu'à l'ACK PostgreSQL.
- Nemotron streaming exécuté réellement sur RTX 4090 et WeSpeaker ONNX CPU exécuté : voir GPU_EVIDENCE.md. Précision humaine non mesurée.
- Voxtral vLLM 0.31.0 et poids téléchargés ; première initialisation échouée au cache KV. Second essai avec ordre PCI explicite et contexte borné 4096 réussi ; transcription réelle française TTS progressive/finale exécutée. Service vLLM encore vivant : handle exec 31553, journal /tmp/dungeonbot-voxtral.log, API loopback port 8000.
- Dépôt GitHub privé créé et premier socle poussé : https://github.com/dunkean/dungeon-bot.

## Actions suivantes qui restent nécessaires

1. Vérifier le service Voxtral vivant (exec 31553) puis exécuter un smoke de toute la chaîne réelle avec Nemotron/Silero/embeddings. Le smoke adaptateur Voxtral est passé sur voix TTS française ; ne pas le confondre avec la qualification humaine multi-mic.
2. Tests voix françaises et scénarios multi-mic ; Silero/LLM/fallback/Qwen réellement chargés, calibration et harness/benchmarks. Aucun SLO revendiqué.
3. Validation sur PostgreSQL réel et extension tests WS, panne GPU, mémoire bornée, consentement/rétention ; migrations restore/backup.
4. Renforcer UI (suppression/export personnel, gestion appareils après reconnexion, auto-scroll contrôlé, statut fiable au mute/pause) et modulariser les grands fichiers de vues/routes.
5. CI + lint frontend, smoke reproductibles, captures visuelles/accessibilité mobile, tests autorisations depuis navigateur.
6. Docker VM/GPU optionnels à la fin, Caddy et runbook VM/WSL, secrets/pare-feu, vérification Compose. Docker actuellement non disponible dans WSL.
7. Audit requirement-by-requirement final. L'objectif complet n'est pas atteint : plusieurs preuves/artefacts restent manquants.

## Processus locaux à reprendre sans duplication

- API démo : exec 78675, port 8090 (rechargée après migrations/contrats/rédaction des logs).
- Worker démo : exec 93641, port 8091.
- Web Vite : exec 19896, http://localhost:5173.
- vLLM réel : exec 31553, port 8000 ; GPU 1 en ordre PCI, contexte 4096, eager, utilisation 0,45.

La fixture TTS française de test est /tmp/dungeonbot-fr-synthetic.wav ; eSpeak extrait sous /tmp/dungeonbot-tts sans installation système. Les secrets locaux .env/.env.gpu ne sont pas versionnés.

Dernières preuves : migrations PostgreSQL réelles + 47 tests sur PostgreSQL et SQLite, compteurs bigint ; 6 tests web, lint/typage/build ; Playwright réexécuté après reload de l'API : réussi en 7,4 s. Uvicorn journalisait les query tickets WS malgré --no-access-log : filtres de rédaction ajoutés et vérifiés, paramètres SQL masqués. Pipeline ML réel combiné validé sur TTS français avec sink mémoire (pas encore la persistance VM réelle).

Suite étendue à 47 tests : conservation du locuteur secondaire après overlap et limite d'un ASR par micro ; garde LLM refusant une destination publique en mode local ; protection des noms/hésitations et signes numériques contre le nettoyage automatique. Proxy d'environnement désactivé pour les transports privés. CI ajoutée (PostgreSQL 16 + SQLite + web + E2E démo), résultat distant à vérifier après push.

Priorités de l'audit suivant : recalage effectif des ancres audio après suspension et dérive (les estimations NTP seules ne suffisent pas), snapshot/replay paginé pour les longues chroniques, réparation/réutilisation des appareils après reload, quotas sur microphones actifs et conservation des personnages déclarés dans les projections. Ces points restent ouverts ; le scénario actuel de démonstration court ne les prouve pas.

PostgreSQL de test est lancé sans installation système dans /tmp/dungeonbot-postgres, sur 127.0.0.1:55432, base/utilisateur dungeonbot_test. Uniquement des données de tests isolées par schéma y sont créées ; aucun .env applicatif remplacé par cette base.

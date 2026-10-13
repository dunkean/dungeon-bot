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
- Voxtral vLLM 0.31.0 et poids téléchargés ; première initialisation échouée au cache KV. Nouvel essai avec ordre PCI explicite et contexte borné 4096 en cours ; journal /tmp/dungeonbot-voxtral.log et processus tool session  live à vérifier.
- Dépôt GitHub privé créé et premier socle poussé : https://github.com/dunkean/dungeon-bot.

## Actions suivantes qui restent nécessaires

1. Vérifier l'essai Voxtral vivant, corriger son erreur d'initialisation si nécessaire, exécuter une transcription réelle puis un smoke de toute la chaîne réelle. Ne pas confondre chargement poids et inférence réussie.
2. Tests voix françaises et scénarios multi-mic ; Silero/LLM/fallback/Qwen réellement chargés, calibration et harness/benchmarks. Aucun SLO revendiqué.
3. Validation sur PostgreSQL réel et extension tests WS, panne GPU, mémoire bornée, consentement/rétention ; migrations restore/backup.
4. Renforcer UI (suppression/export personnel, gestion appareils après reconnexion, auto-scroll contrôlé, statut fiable au mute/pause) et modulariser les grands fichiers de vues/routes.
5. CI + lint frontend, smoke reproductibles, captures visuelles/accessibilité mobile, tests autorisations depuis navigateur.
6. Docker VM/GPU optionnels à la fin, Caddy et runbook VM/WSL, secrets/pare-feu, vérification Compose. Docker actuellement non disponible dans WSL.
7. Audit requirement-by-requirement final. L'objectif complet n'est pas atteint : plusieurs preuves/artefacts restent manquants.

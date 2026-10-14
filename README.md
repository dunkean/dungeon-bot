# DungeonBot

Transcription en direct de parties de jeu de rôle, en français. Implémentation en cours depuis les deux documents de spécification à la racine. L'objectif complet reste actif ; voir [le suivi de réalisation](docs/IMPLEMENTATION_STATUS.md).

Le développement et le lancement local ont priorité. Les deux stacks Docker seront proposées comme une option de déploiement indépendante.

## Démarrage local

Python 3.12, uv et Node >=22.21. Docker est facultatif.

```bash
make setup
# Dans trois terminaux :
make api
make worker
make web
```

Ouvrir **http://localhost:5173**. La configuration générée est une démonstration explicite : les vrais octets microphone circulent, les phrases `[DÉMO]` sont synthétiques. Aucune transcription fictive n'est affichée comme une inférence réelle.

[Lancement local et modèles réels](docs/LOCAL_RUN.md) · [preuves matérielles](docs/GPU_EVIDENCE.md) · [suivi des exigences](docs/IMPLEMENTATION_STATUS.md)

## Ce qui fonctionne et a été vérifié

- Comptes Argon2id, sessions persistantes, CSRF/Origin, campagnes/rôles, lobbies et invitations à usage limité/révocables, invités sans compte.
- Personnes et personnages séparés, groupes de plusieurs personnes derrière un micro, consentements individuels, enrôlement contrôlé côté GPU, profils/extraits chiffrés et supprimables, rétention.
- Interface française responsive, permission micro et AudioWorklet PCM16 16kHz avec filtre anti-repliement, synchronisation horloges, relais authentifié, signaux de perte, WS de relecture.
- Journal durable et idempotent, outbox, provenance, révisions ASR conservées, priorité des corrections humaines, historique et exports JSON/Markdown/TXT.
- **47 tests Python**, **6 tests Vitest**, typage Python/TypeScript et build web réussis. **1 scénario Playwright complet réussi** : inscription MJ, campagne/lobby, invité/consentement individuel, téléphone partagé, vrai pipeline PCM vers worker simulé, transcription progressive, correction, pause/reprise, reconnexion et export.
- Extraction réelle WeSpeaker ONNX CPU ; forwards réels Nemotron streaming **RTX 4090** sur signal synthétique. Cela ne constitue pas un benchmark d'identification humaine.

## Travail restant — objectif toujours actif

Voxtral/vLLM a transcrit réellement une voix française synthétique en streaming sur RTX 5090 ; Le pipeline réel Silero/Nemotron/WeSpeaker/Voxtral a aussi émis ses événements partiels/finalisés sur ce même échantillon TTS. La persistance VM et la capture téléphone avec ce pipeline réel restent à qualifier. Qwen isolé, faster-whisper, Silero et LLM doivent encore être vérifiés avec les moteurs réellement chargés. Tests multi-micro réels, précision biométrique française et capacité/latence 8–12 micros ne sont pas revendiqués. Les tests actuels de fusion sont synthétiques.

Migrations et tests validés sur PostgreSQL local et SQLite. Extension des tests de panne/retention/WS, automatisation CI, benchmark reproductible et deux stacks Docker optionnelles/runbook box restent à terminer. Pas de SMTP configuré, donc pas de récupération de mot de passe/e-mail de vérification. Safari/iOS/Android physiques non testés ; une PWA ne garantit pas la capture en arrière-plan.

## Sécurité et architecture

La VM ne dépend ni de PyTorch, ni de NeMo, ni de vLLM. Le worker possède ses environnements isolés ; Qwen ne partage pas sa version Transformers avec Nemotron. L'inférence distante reste désactivée par défaut. Le worker et PostgreSQL ne doivent pas être exposés sur Internet.

Les mutations API exigent `Origin` égal à `PUBLIC_ORIGIN` et, après connexion, le cookie `db_csrf` recopié dans `X-CSRF-Token`. Les tickets WS sont temporaires et à usage unique. Les invitations utilisent un fragment d'URL pour protéger leur secret des logs HTTP. Les secrets et données audio/modeles locaux sont ignorés par Git. Les profils vocaux sont des données sensibles : les garanties techniques ne remplacent pas l'évaluation du cadre légal d'un déploiement public.

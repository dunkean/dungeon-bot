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

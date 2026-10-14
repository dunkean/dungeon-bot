# Suivi de réalisation

Les deux spécifications à la racine définissent le périmètre. L'objectif complet reste actif. Priorité utilisateur : développer et exécuter en local, préparer les deux stacks Docker à la fin ; Docker reste facultatif.

## Implémentation et preuves disponibles au 14 octobre 2026

- API Python 3.12 : domaine SQL, migrations PostgreSQL, comptes Argon2id, sessions persistantes, CSRF/Origin, invitations limitées/révocables, invités, ACL par campagne/session, consentements individuels, profils chiffrés et retrait/purge.
- Audio navigateur : AudioWorklet PCM16 16 kHz filtré, paquets séquencés, relais privé authentifié, queues bornées, gaps explicites. Recalage des ancres après suspension et suivi de dérive borné ; tests de simulation, WebSocket réel et suspension AudioContext dans Chromium.
- Appareils : réutilisation après reload, propriétaire vérifié, quota sur appareils prêts/connectés/muets, réservation de capacité après déconnexion. Un appareil simplement enregistré ou suspendu ne peut pas obtenir un ticket audio. Le mute REST est appliqué au transport existant. La pause de partie maintient la connexion muette ; la reprise après coupure réadmet un appareil seulement avec consentement courant.
- Journal : séquence atomique PostgreSQL, ACK/idempotence, outbox, spool worker chiffré, hypothèses ASR/revisions conservées, corrections humaines prioritaires. Snapshot cohérent avec curseur de replay, pagination par clé, sources préchargées. Conservation du personnage déclaré pour une identité reconnue.
- UI française : campagnes, membres, personnages, lobby, invité, consentements, enrôlement, capture, timeline, révisions/corrections, exports. Timeline virtualisée et mode accessible paginé ; scénario DOM avec historique déclaré de 20 000 répliques (fixture UI, pas inférence). Cache vidé lors du changement d'identité. Les filtres concernent explicitement les répliques chargées.
- ML exécuté : Voxtral realtime sur RTX 5090 ; Nemotron streaming sur RTX 4090 ; Silero et WeSpeaker ONNX réels. Pipeline combiné validé sur voix TTS française. Nouveau scénario Chromium → AudioWorklet → VM → worker réel → PostgreSQL → replay/export passé (12,7 s, hors SLO).
- LLM : endpoint local vLLM, Qwen2.5-1.5B-Instruct sur RTX 4090, sorties JSON réellement acceptées. Sonde de modèle et compteurs de réponses/replis exposés séparément de la disponibilité audio. Timeout à froid observé ; texte brut conservé. Garde lexicale/nombres, opt-in distant par session, explications d'édition déterminées par la transformation réellement autorisée. Ce petit modèle de validation n'est pas une qualification de précision de catégorisation.
- Contrats Pydantic/TypeScript générés et vérifiés. 78 tests Python réussis sur PostgreSQL ; 77 réussis et 1 cas PostgreSQL sauté dans la suite SQLite ; 6 tests web, formatage, typage et build réussis ; scénarios E2E démo/historique/confidentialité et 1 E2E GPU réel réussis (le GPU est sauté dans la CI ordinaire). CI GitHub précédente verte : [run 38489662921](https://github.com/dunkean/dungeon-bot/actions/runs/38489662921).

## Travaux et validations encore ouverts

1. Sauvegarde chiffrée, registre courant écrit avant commit et restauration protégée maintenant livrés et testés sur PostgreSQL/SQLite ; reste la réplication hors machine et l’exercice sur box. Export personnel, suppression de compte/invité, tombstones, outbox privé de purge, redaction des payloads/replay, cache navigateur/spool worker et course retrait de consentement pendant enrôlement implémentés et testés ; voir PRIVACY.md.
2. Qwen ASR isolé et faster-whisper CUDA : intégrations présentes mais exécution matérielle non validée. TitaNet optionnel nécessite son runtime NeMo. Calibration/benchmark biométrique français, corpus multi-mic consenti, charge 8–12 micros, latences p50/p95 et précision restent à mesurer.
3. Qualification sur téléphones physiques (Safari/iPhone/Android, verrouillage et arrière-plan), reconnaissance de profils réellement enrôlés, calibration. Renouvellement des candidats après enrôlement maintenant livré, limité aux sessions actives auxquelles la personne participe.
4. Recherche serveur dans tout l'historique, exports volumineux bornés, parcours de suppression/rétention/lecture audio dans l'UI, modularisation des grands fichiers et inspection visuelle/accessibilité mobile.
5. Deux stacks optionnelles VM/GPU, Caddy, runbook VM/WSL, vérification Compose. Aucun daemon Docker accessible ici ; ce travail vient après le fonctionnement local.
6. Audit final exigence par exigence. Aucun statut « production prête », aucune précision humaine ou capacité multi-mic revendiquée à ce stade.

## Services locaux de développement

Démo : API 127.0.0.1:8090, worker 127.0.0.1:8091, web http://localhost:5173. Test réel isolé : API 8093, worker 8092, web http://localhost:5174 ; PostgreSQL 14.24 local sur 55432, base `dungeonbot_real_smoke`. vLLM Voxtral loopback 8000 ; vLLM LLM loopback 8002. Les processus sont propres à ce projet ; aucun autre processus GPU arrêté.

Logs privés sous /tmp/dungeonbot-*.log ; modèles et secrets .env/.env.gpu ignorés par Git. Ces ports et bases de test ne constituent pas une configuration de production. La fixture TTS est /tmp/dungeonbot-fr-synthetic.wav ; sa version navigateur PCM16 16 kHz avec silence final est /tmp/dungeonbot-fr-browser.wav.

Nouvelle migration `3cb1701ee08f` appliquée à SQLite et PostgreSQL réel. Le transfert de campagne conserve les chroniques avant suppression de compte. L’annulation d’une prise ne déclenche plus d’upload ; la déconnexion/effacement vide aussi les autres onglets. Registre de tombstones constitué de hashes d’identifiants, sans transcript ni embeddings. Scripts de restauration locaux livrés et testés ; voir BACKUP_RESTORE.md. Réplication, surveillance et exercice de reprise box encore ouverts.

Sauvegardes : conteneur AES-GCM authentifié par blocs, mauvaise clé/troncature/corruption/réordonnancement refusés ; passfile PG temporaire privé, sans secrets applicatifs transmis aux clients. Restauration réelle après effacement post-snapshot, données vocales supprimées, accès historiques révoqués et propriétaire rétabli uniquement par opération locale explicite. APIs relancées avec registre chiffré ; E2E démo et GPU réel réexécutés.

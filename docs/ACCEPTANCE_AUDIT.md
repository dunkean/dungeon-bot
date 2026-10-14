# Audit des exigences DungeonBot

Références : les deux documents de spécification à la racine, notamment les parcours §3 et les critères §10 des spécifications techniques, et les sections 0–10 du prompt. Audit au 14 octobre 2026. Le lancement local reste prioritaire et Docker facultatif. « Vérifié » indique la frontière exacte du test ; cela ne signifie pas qualification de production.

| Exigence | Implémentation et preuve | État / limite |
|---|---|---|
| Comptes, connexion, profil, sessions persistantes | `routes.py`, `security.py`, modèles SQL ; `test_api.py` auth/cookies/logout/restart | Vérifié API et Chromium. Pas de SMTP/récupération de mot de passe configuré. |
| Campagnes, rôles, personnages distincts des personnes | SQL, autorisations serveur ; tests ACL, membres/personnages | Vérifié ; admin sans accès implicite aux chroniques. |
| Lobbies, invitations opaques limitées/révocables, invités sans compte | Invitations hachées, rédemption, handoff ; tests limites/consentements et E2E session | Vérifié. Chaque adulte consent avec sa propre identité. |
| Groupes derrière un micro, personnage déclaré, état du lobby | Participants/appareils, quota et transitions ; E2E partage/invité, `test_device_admission.py` | Vérifié avec navigateurs simulés. Téléphones physiques non essayés. |
| Enrôlement multi-prises, 20 s effectives, qualité | API prises chiffrées, Silero/diarisation/WeSpeaker, dispersion ; tests chiffrement/retrait et course retrait pendant RPC | Contrôles API vérifiés ; smoke réel de profil TTS passé. Référence audio facultative et consentement distinct. |
| Supprimer/refaire une empreinte, référence expirante | Routes profils/extraits, tombstones, génération et refresh candidats ; tests rétention/privacy | Vérifié. Test de reconnaissance personnelle livré, échantillon temporaire non stocké, course de retrait testée. |
| Consentement capture/biométrie/audio/distant, voie sans empreinte | Politiques versionnées, refus de capture si groupe non consentant ; tests consentements/remote | Vérifié ; personne inconnue autorisée sans consentement biométrique. |
| Capture microphone réelle, mono PCM16 16 kHz, AudioWorklet | `audio.ts`, worklet, filtre anti-repliement ; tests codec/FFT et E2E Chromium avec microphone WAV | Vérifié navigateur local. HTTPS nécessaire sur téléphones ; pas de promesse de capture en arrière-plan. |
| Paquets DBOT, tickets uniques, débit/backpressure/gaps | Contrats audio, WS API/worker ; tests paquet, perte, admission, timestamps 64 bits | Vérifié, buffers bornés et pertes visibles. |
| Horloge commune, médiane RTT, dérive et suspension | ClockSync, ancres par segment, corrélation FFT ; simulations et suspension AudioContext Chromium | Vérifié en simulation/local ; acoustique de pièces et horloges de téléphones non qualifiées. |
| Start/pause/reprise/mute/stop/reconnect avec droits | Machine à états, transport, états appareils ; E2E session et tests admission | Vérifié ; stop attend les finalisations et gaps signalent les échecs. |
| VM légère, relais privé sécurisé | API sans dépendances ML, secret service, TLS privé, contrôle Origin | Vérifié local ; CI conteneur confirme absence Torch/NeMo/vLLM sur VM. |
| Voxtral streaming véritable | Adaptateur `/v1/realtime`, runtime isolé vLLM ; `gpu_asr_smoke.py`, E2E GPU | Exécuté RTX 5090, voix TTS française, jusqu’à PostgreSQL/replay/export. Précision humaine non mesurée. |
| Qwen streaming officiel | Bridge isolé qwen-asr/vLLM, admission/auth/warmup ; tests bridge et smoke matériel | Exécuté RTX 4090 ; pipeline réel sink mémoire. E2E navigateur/PostgreSQL spécifique non exécuté. |
| Whisper fallback explicite | faster-whisper CUDA sur fenêtres VAD | Exécuté RTX 4090 et pipeline sink mémoire ; pseudo-streaming signalé. |
| Nemotron streaming, huit locuteurs par flux | États indépendants, scores temporels, forwards réels ; tests pipeline | Exécuté sur RTX 4090/5090. Huit par flux, pas huit par session. Précision humaine non mesurée. |
| WeSpeaker embeddings connus et UNKNOWN prudent | ONNX vérifié SHA, normalisation, plusieurs références, seuil/marge configurables | Extraction réelle CPU ; enrôlement API et identité reconnue depuis le micro d’un autre compte vérifiés sur TTS. Calibration française encore ouverte. |
| TitaNet optionnel | Adaptateur NeMo disponible explicitement | Runtime NeMo non installé, pas de validation matérielle. Aucun fallback silencieux. |
| Fusion même voix/mic multiples/provenance | `fusion.py`, corrélation et choix qualité ; huit fixtures non parlées, tests fusion | Replays réels TTS 3/8/12 flux : toutes les sources, pas de finale perdue. Corpus humain/longue charge ouverts. |
| Voix simultanées préservées | Hypothèse primaire et fragments secondaires `overlap-unresolved`, `needs_review` | Composants vérifiés ; aucune séparation de sources acoustiques. Transcription de chaque voix d’un mélange non garantie. |
| Timeline live PARTIAL→FINAL→CLASSIFIED sans doublon | Ledger versionné, snapshot atomique, replay/pagination, hook timeline | Vérifié E2E et tests concurrence/idempotence. |
| Nettoyage/classification LLM local et brut immuable | Schéma JSON, garde faits/nombres, timeout/repli ; `test_classification.py` | Qwen local exécuté ; qualité sémantique du petit modèle non qualifiée, UNKNOWN explicite. |
| Distant désactivé, double opt-in | Configuration serveur et consentement/session ; tests absence d’envoi | Vérifié. Aucun service tiers utilisé pour voix/transcript de ces essais. |
| Corrections MJ prioritaires, auteur/date/valeur précédente | Locks/révisions SQL, conflits de version ; tests late ML et E2E reload | Vérifié. Signalement participant livré : retrait de sa propre attribution, texte intact, audit et gel des réattributions IA jusqu’à revue MJ. |
| Historique global/filtres, exports JSON/MD/TXT | SQL keyset, snapshot cohérent et cursors par lots ; `test_history.py`, E2E history | Vérifié recherche hors page initiale et mémoire bornée, accès revérifiés pendant export. |
| Audio de partie off par défaut, opt-in/lecture/purge | Paramètres session, chiffrement ACL, lecteurs privés, retenue/expiry | Vérifié API/UI ; retrait/purge empêche la recréation par buffers en vol. |
| Effacement compte/invité et dérivés partagés | Registre chiffré avant commit, tombstones, commandes privées, purge spool/caches/onglets | Vérifié tests privacy et E2E. Restauration d’archives applique les effacements actuels. |
| Sauvegardes et restauration | AES-GCM en blocs, clés séparées, outils PG compatibles, cible neuve | Restauration réelle PostgreSQL/SQLite vérifiée ; réplication hors machine et exercice VM non exécutés. |
| Interface française mobile/PWA/accessibilité | React, Radix, états micro, mode paginé accessible, DOM borné | Chromium 360 px et historique 20 000 lignes fixture vérifiés. Revue complète des écrans et appareils physiques ouverte. |
| Health/readiness, diagnostics/mesures, fail réel obligatoire | Health modèles/métriques, production exige mode worker production | Vérifié tests ; aucune disponibilité fictive en production. |
| Logs privés, request ID, secrets/ACL/CSRF/rates | Journaux route modèle sans query/body ; tests audit et sécurité | Vérifié. API mono-processus pour rate limits/WS ; déploiement multi-processus nécessiterait coordination. |
| Deux stacks indépendantes et Caddy | `deploy/vm`, `deploy/gpu`, PKI, secrets fichiers, volumes privés, profils ASR | Test CI des deux stacks CPU/TLS/PCM réussi : [run 38527123239](https://github.com/dunkean/dungeon-bot/actions/runs/38527123239). Images GPU construites, pas d’inférence CUDA conteneur ici. |
| VM/WSL/réseau/pare-feu documentés | `DEPLOY.md`, bind privé, seul proxy VM public | Livré ; aucune modification de box ni publication effective effectuée. |
| Contrats, migrations, CI, lockfiles | Pydantic→TS généré, Alembic, GitHub Actions | 151 tests PostgreSQL, 150 SQLite + 1 skip, 6 Vitest, 5 E2E démo et 1 E2E GPU local passés. |
| Mesures latence/erreurs/ressources et ground truth | Harness WS, WER/CER/DER/JER, annotations, trous/overlaps/dedupe | Livré ; replays TTS peu nombreux. Plusieurs cibles dépassées, pas de SLO qualifié. |
| Licences et protection biométrique | Notices modèles/runbooks, `PRIVACY.md` | Documenté ; revue juridique et contexte réel à évaluer par l’exploitant. |
| Futur RAG/wiki/GM | Schémas extensibles et provenance | Hors périmètre explicitement ; aucune plateforme future prétendue implémentée. |

## Vérifications de livraison

Le test personnel d’empreinte et le signalement d’attribution sont livrés. Le smoke réel `scripts/smoke_voice_identity.py` crée deux comptes, enrôle le premier avec six répétitions du même WAV TTS (36,362 s capturées), teste uniquement son propre profil, puis reconnaît sa voix sur le micro du second compte. Une finale, une source, aucun gap, aucune attribution au propriétaire ; comptes et campagne supprimés après le test. Ce scénario ne qualifie pas la robustesse sur prises indépendantes ou personnes humaines.

Revue des frontières : ACL/consentements et réponses de test sans embedding, limites PCM et qualité, retrait concurrent, projections humaines verrouillées, états de capture et nettoyage des buffers. Revue UI : labels natifs, états accessibles, formulaires et dialogues, annulation microphone au changement d’écran, paging accessible et absence de débordement mobile Chromium. Les modules export/confidentialité/playback/timeline sont séparés ; les autres écrans restent regroupés dans `main.tsx`, sans prétention de certification d’accessibilité.

Les essais humains consentis, téléphones physiques, session longue, calibration, précision/SLO, réseau box et reprise hors machine nécessitent des conditions absentes de cet environnement. Ils doivent rester explicitement non validés dans le rapport final. La diarisation offline optionnelle pyannote n’est pas implémentée ; wiki/RAG/GM et SMTP non configuré restent hors de cette livraison.

Extension post-livraison : [deux services texte indépendants](TEXT_SERVICES.md), correction avec adaptateurs fournisseur et tri OpenJev en trois dimensions. Décisions conservées dans les événements/révisions/export. Un candidat de question prépare le futur RAG, sans l’exécuter ; accès, confidentialité et révision courante restent obligatoires. OpenJev matériel non validé ; le mode existant demeure compatible.

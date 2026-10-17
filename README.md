# DungeonBot

Transcription en direct de parties de jeu de rôle, en français. Application livrée à partir des deux spécifications à la racine ; voir [le suivi de réalisation](docs/IMPLEMENTATION_STATUS.md) et [l’audit des exigences](docs/ACCEPTANCE_AUDIT.md).

Le développement et le lancement local ont priorité. Les deux stacks Docker sont disponibles comme option de déploiement indépendante ; voir [DEPLOY.md](DEPLOY.md).

## Démarrage local

**[Prototype agnostique et démonstrateur D&D 5e](docs/DD5_DEMO.md).**
Les rôles [MJ, fournisseur de calcul et joueur](docs/LOBBY_ROLES.md) sont
indépendants et cumulables : un MJ sur tablette peut utiliser le PC d’un joueur
ou d’un fournisseur extérieur pour l’IA.
Choix de la base dans le lobby, démarrage par son créateur, transcription et
agents règles/lore en parallèle sur le PC du fournisseur. Le **SRD 5.2.1
(règles révisées 2024)** est recommandé pour les nouvelles parties ; le SRD
2014 reste disponible. Recherche locale, passages cités et édition figée pour
chaque partie. La nouvelle base comporte 2 013 entrées structurées anglaises
et trois extraits officiels de règles, dont deux en français.
`make dd5-demo` lance la démonstration explicite ; le guide décrit le mode
avec modèles réels et les validations effectuées.

**Nouveau : [DungeonBot Hôte — PC fournisseur de calcul](docs/LOCAL_HOST.md).**
Le logiciel local du fournisseur démarre et valide sa pile IA, s’appaire à un lobby et ouvre
une connexion sortante vers le site. Les joueurs rejoignent le lobby depuis
leur navigateur ; leur son transite par le site vers ce PC. L’assistant MJ
interroge le LLM local sur les échanges récents. Installation Windows/WSL et
Linux, transport, configuration du site et limites dans le guide.

Python 3.12, uv et Node >=22.21. Docker est facultatif.

```bash
make setup
# Dans trois terminaux :
make api
make worker
make web
```

Ouvrir **http://localhost:5173**. La configuration générée est une démonstration explicite : les vrais octets microphone circulent, les phrases `[DÉMO]` sont synthétiques. Aucune transcription fictive n'est affichée comme une inférence réelle.

[Lancement local et modèles réels](docs/LOCAL_RUN.md) · [preuves matérielles](docs/GPU_EVIDENCE.md) · [replays et mesures multi-mic](docs/BENCHMARK.md) · [suivi des exigences](docs/IMPLEMENTATION_STATUS.md) · [effacement et rétention](docs/PRIVACY.md) · [sauvegarde/restauration](docs/BACKUP_RESTORE.md)

## Ce qui fonctionne et a été vérifié

- Prototype DD5 et rôles séparés : 176 tests Python réussis et 1 sauté sur SQLite, 6 tests web, lint/typage/build et scénarios navigateur de l’hôte, du MJ sur tablette avec joueur fournisseur et du SRD réussis. Le scénario avec vrais modèles locaux a séparé deux voix synthétiques et produit des réponses sourcées ; voir [le détail et les limites](docs/DD5_DEMO.md).

- Comptes Argon2id, sessions persistantes, CSRF/Origin, campagnes/rôles, lobbies et invitations à usage limité/révocables, invités sans compte.
- Personnes et personnages séparés, groupes de plusieurs personnes derrière un micro, consentements individuels, enrôlement contrôlé côté GPU, profils/extraits chiffrés et supprimables, rétention.
- Interface française responsive, permission micro et AudioWorklet PCM16 16kHz avec filtre anti-repliement, synchronisation horloges, relais authentifié, signaux de perte, WS de relecture.
- Journal durable et idempotent, provenance, révisions ASR conservées, corrections humaines prioritaires, snapshots/replay paginés et timeline virtualisée. Recherche dans toute la chronique, sur le texte affiché et le brut ASR, avec filtres de catégorie/personne. Exports JSON/Markdown/TXT progressifs depuis une vue cohérente, mémoire bornée et droits revérifiés pendant l'envoi.
- Export personnel, effacement de compte/invité et des dérivés partagés, tombstones de replay, commandes GPU durables, invalidation du spool/caches, transfert de campagne. Sauvegardes chiffrées et restaurations locales avec registre d’effacement testées sur PostgreSQL et SQLite ; réplication hors machine à organiser.
- **151 tests Python** sur PostgreSQL ; **150 réussis et 1 test PostgreSQL sauté** dans la série SQLite, **6 tests Vitest**, typage Python/TypeScript et build web réussis. Scénarios Playwright : capture partagée/revisions/replay/effacement invité, historique long, recherche, lecture/purge audio, conservation, suppression de partie, export/effacement de compte, annulation d’enrôlement. Le scénario GPU réel est séparé et sauté sans activation explicite.
- Extraction réelle WeSpeaker ONNX CPU ; forwards réels Nemotron streaming **RTX 4090** sur signal synthétique. Cela ne constitue pas un benchmark d'identification humaine.

## Validations terrain encore ouvertes

Voxtral/vLLM et le pipeline Silero/Nemotron/WeSpeaker sont exécutés réellement ; Chromium → VM → worker réel → PostgreSQL → replay/export a été vérifié sur une voix française TTS. Des replays courts à 3, 8 et 12 flux réels conservent une seule réplique par passage et toutes les sources. Leurs latences dépassent plusieurs cibles ; ce test contrôlé ne qualifie pas une session longue ni des téléphones physiques. Qwen ASR isolé et faster-whisper CUDA ont aussi transcrit ce WAV et traversé le pipeline réel avec un sink mémoire ; leur trajet navigateur/PostgreSQL spécifique reste non testé. Le LLM local a produit des réponses JSON sûres et des replis explicites, mais sa précision de catégorisation n'est pas qualifiée. Aucun taux biométrique humain n'est revendiqué.

Le harness multi-mic, huit fixtures de composants et l'évaluateur WER/CER/DER/JER sont livrés ; il reste le corpus humain annoté, la calibration et les essais prolongés. Les deux stacks optionnelles et le runbook box sont livrés : CI avec démarrage séparé, TLS privé et PCM public HTTPS/WSS passée, trois images GPU construites sans inférence CUDA dans les conteneurs. L’[audit des exigences](docs/ACCEPTANCE_AUDIT.md) distingue les fonctions livrées des validations matérielles ouvertes. Le test personnel d’empreinte et le signalement « ce n’est pas moi » sont disponibles ; le smoke réel d’enrôlement/identification depuis un autre propriétaire de micro passe sur voix TTS. Tests applicatifs exécutés en local et contrôlés par la [CI](https://github.com/dunkean/dungeon-bot/actions/workflows/ci.yaml). [CI conteneurs](https://github.com/dunkean/dungeon-bot/actions/runs/38527123239) du commit `b669957` réussie. La CI vérifie PostgreSQL, SQLite, Python, web, E2E démo et replay WS multi-mic de démonstration. Pas de SMTP configuré : pas de récupération de mot de passe/e-mail de vérification. Safari/iOS/Android physiques non testés ; une PWA ne garantit pas la capture en arrière-plan.

## Sécurité et architecture

La VM ne dépend ni de PyTorch, ni de NeMo, ni de vLLM. Le worker possède ses environnements isolés ; Qwen ne partage pas sa version Transformers avec Nemotron. L'inférence distante reste désactivée par défaut. Le worker et PostgreSQL ne doivent pas être exposés sur Internet.

Les mutations API exigent `Origin` égal à `PUBLIC_ORIGIN` et, après connexion, le cookie `db_csrf` recopié dans `X-CSRF-Token`. Les tickets WS sont temporaires et à usage unique. Les invitations utilisent un fragment d'URL pour protéger leur secret des logs HTTP. Les secrets et données audio/modeles locaux sont ignorés par Git. Les profils vocaux sont des données sensibles : les garanties techniques ne remplacent pas l'évaluation du cadre légal d'un déploiement public.

## Deux services texte optionnels

Correction LLM indépendante du fournisseur et tri OpenJev (`cadre`, `intention`, thèmes multiples) sont préparés sous `services/text-processing`. Deux processus privés se lancent avec `make text-correction` et `make text-routing`. Le worker peut les appeler avec `TEXT_PROCESSING_MODE=split` ; le mode actuel reste compatible. Les demandes de RAG de ces services restent des signaux de routage. Le panneau « Règles et lore » dispose de sa propre recherche et de ses agents documentaires ; voir [DD5_DEMO.md](docs/DD5_DEMO.md). Voir aussi [TEXT_SERVICES.md](docs/TEXT_SERVICES.md). OpenJev n’est pas installé ni validé sur GPU à ce stade.

## Suivi des scénarios

Le lobby propose désormais un écran privé du MD : import Markdown/TXT/PDF texte/DOCX,
recherche dans les scénarios et annexes à partir de la transcription, scène en cours,
tests/événements/rencontres à préparer et messages privés MD → joueur. Le suivi fonctionne
sans GPU ni clé API et reste agnostique au système de jeu. Voir [le guide](docs/SCENARIO.md)
et [le scénario de démonstration](examples/scenarios/le-phare-des-brumes.md).

## Plugins, initiative et fiches

Les fonctions du lobby passent par un registre de plugins versionné, activables par le MD.
Scénario, messages privés, agents documentaires, données D&D, initiative, fiches et import
Fight Club 5e sont des extensions. Les extensions Python sont découvertes par points d'entrée ;
les panneaux web par Vite. Voir [le contrat et le guide](docs/PLUGINS.md).

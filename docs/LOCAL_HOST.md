# Hôte local DungeonBot

Le PC du fournisseur de calcul exécute les modèles. Le fournisseur peut être
le MJ, un joueur ou une personne extérieure. Le MJ pilote depuis son PC ou sa
tablette ; voir [les trois rôles](LOBBY_ROLES.md).
Le site gère les comptes, les invitations, les
consentements et la chronique. Les joueurs utilisent uniquement leur navigateur.

```mermaid
flowchart LR
  J[Navigateurs des joueurs] -->|HTTPS / WSS, PCM16| S[Site DungeonBot]
  H[Agent local du fournisseur] -->|Connexion WSS sortante| S
  S -->|Audio multiplexé du lobby| H
  H --> W[Worker local : ASR, diarisation, voix, LLM]
  W -->|Événements et révisions| H
  H -->|Événements acquittés| S
```

L'audio transite par le site avant le PC. Aucun port entrant sur la box n'est
nécessaire. Le site reçoit donc l'audio : ce transport n'est pas chiffré de bout
en bout entre joueurs et MJ. Le PCM n'est pas mis en attente sur disque par le
relais ; la conservation audio existante reste un choix explicite de la partie.

Un appairage autorisé par le MJ lie un seul agent à un seul lobby. Les secrets
du service serveur ne quittent jamais le serveur. La pile IA doit réussir ses
initialisations réelles avant de permettre le démarrage. Les démonstrations
restent indiquées comme telles.

## Installation et lancement

Première cible : Linux avec GPU NVIDIA, notamment Ubuntu 22.04 sous WSL2 sur
Windows. WSL, le pilote NVIDIA compatible CUDA et `uv` doivent être présents.
Cette livraison est une application locale avec tableau de bord navigateur et
lanceur PowerShell ; elle ne comprend pas encore de MSI signé ou d’installeur
Windows natif. Les joueurs n’installent rien.

Depuis le dépôt, dans WSL :

```bash
bash scripts/install_local_host.sh
bash scripts/start_local_host.sh
# Tableau de bord : http://127.0.0.1:8095
```

L’installation prépare les environnements Python, WeSpeaker ONNX et un Ollama
privé dans `data/local-host/runtime`, puis télécharge `qwen3:4b`. Elle suit le
[format d’archive Linux officiel d’Ollama](https://github.com/ollama/ollama/blob/main/docs/linux.mdx).
Elle ne remplace pas un service Ollama déjà démarré. Les modèles ASR et
Nemotron sont téléchargés au premier démarrage s’ils ne sont pas en cache.
L’ensemble exige plusieurs Go de téléchargement et de mémoire GPU ; la
validation du tableau de bord reste obligatoire et aucun modèle fictif ne
remplace une pile absente.

Depuis PowerShell, les chemins par défaut correspondent à cette machine :

```powershell
& '\\wsl.localhost\Ubuntu-22.04\path\to\dungeon-bot\scripts\DungeonBot-Host.ps1' -Install
& '\\wsl.localhost\Ubuntu-22.04\path\to\dungeon-bot\scripts\DungeonBot-Host.ps1'
# Autre machine : -Distribution Ubuntu -ProjectPath /chemin/dungeon-bot
```

Un serveur LLM déjà présent sur le PC peut être utilisé à la place d’Ollama :

```bash
bash scripts/start_local_host.sh --llm-url http://127.0.0.1:8002/v1 \
  --llm-model Qwen/Qwen2.5-1.5B-Instruct
```

La pile locale par défaut utilise faster-whisper large-v3-turbo (décodage par
fenêtres VAD, pseudo-streaming), Nemotron-3, WeSpeaker ONNX sur CPU et Silero.
Le worker démarre automatiquement sur un port loopback libre. L’application
arrête uniquement les processus qu’elle a créés à sa fermeture. Les services
et modèles déjà présents sur le PC ne sont pas arrêtés.

## Parcours du MJ et des joueurs

1. Le fournisseur démarre DungeonBot Hôte et attend les validations de la pile.
2. Le MJ ouvre son site HTTPS sur son PC ou sa tablette, se connecte et crée
   une campagne/partie avec le parcours existant.
3. Le MJ autorise un participant comme fournisseur de calcul, ou crée lui-même
   le lien d’appairage et le transmet au fournisseur extérieur. Le fournisseur
   colle le lien dans son logiciel local. Ce lien dure 10 minutes et ne sert
   qu’une fois ; il ne donne pas les commandes MJ.
4. Attendre « PC connecté · pile IA prête », partager les invitations du lobby.
5. Chaque joueur accepte la capture, autorise et prépare son microphone. Le
   MJ démarre la partie ; l’audio des navigateurs rejoint son worker local.
6. L’assistant MJ permet un résumé, des idées de suite ou une question libre.

« Ma voix » ouvert depuis le lobby sélectionne ce PC pour valider et tester
les empreintes. Aucun échantillon personnel n’est envoyé à un PC d’un autre
lobby. Les consentements et contrôles biométriques préexistants s’appliquent.

L’appairage est valide 12 heures au maximum et dépend de la connexion et des
droits du MJ. Une seule connexion peut posséder le lobby. Le remplacement du
PC exige un lobby brouillon, prêt ou en pause. Révoquer son accès coupe la
liaison ; le lobby reste en mode local et ne bascule pas vers un autre GPU.
Le logiciel garde son credential d’appairage en mémoire uniquement : après
fermeture et relance, générer un nouvel appairage (mettre la partie en pause
si nécessaire).

## Configuration du site

Appliquer la migration avant de redémarrer l’API et reconstruire le web :

```bash
uv run alembic -c apps/api/alembic.ini upgrade head
cd apps/web && npm run build
```

`SERVER_WORKER_ENABLED=false` dans la configuration API permet d’héberger le
site sans GPU central. Le site reste prêt si sa base fonctionne ; chaque
lobby exige alors un hôte appairé et prêt avant le démarrage. La valeur par
défaut `true` conserve les parties existantes avec leur GPU serveur. Cette
option n’expose aucun endpoint `/internal` supplémentaire.

Le reverse proxy existant relaie déjà `/api/*` et `/ws/*`. L’agent contacte
`/api/v1/local-host/claim` puis `/ws/v1/local-host` en TLS/WSS sur le port
HTTPS du site. Il ne nécessite aucun accès réseau au worker, à Ollama ou à
la base. Exécuter une seule instance de l’API : le broker en mémoire suit la
même contrainte que le relais WS et le rate limiter existants. Une répartition
multi-processus exige un broker partagé et n’est pas prise en charge.

## Transport, panne et confidentialité

- Credential propre au lobby, conservé sous forme de hash en base, transmis
  en header ; code d’appairage dans le fragment du lien, absent des logs HTTP.
- RPC sur une liste fermée : diagnostic, ouverture de flux, commandes de
  confidentialité, enrôlement, test vocal et assistant. Aucun proxy URL libre.
- PCM multiplexé avec un UUID de canal de 16 octets. Files bornées par flux
  et délais d’envoi courts. Les paquets/audio/horloges/consentements passent
  toujours par les contrôles existants du site et du worker.
- Retrait des droits ou expiration vérifiés au maximum toutes les cinq
  secondes, et pour chaque événement entrant. Révocation explicite immédiate.
- Les callbacks du worker reviennent par le même tunnel. Le site acquitte
  seulement après commit de son journal idempotent. Les clés internes du
  serveur ne sont jamais fournies au PC du fournisseur.
- Une coupure abandonne les buffers audio, candidats et événements non
  acquittés de ce lobby sur le PC. Ces derniers peuvent donc être perdus :
  aucun rattrapage silencieux ni capture hors ligne. Le relais signale une
  lacune et le navigateur reprend avec un ticket et un hello vérifiés.
- Reconnexion automatique tant que le credential est valide. Un crash du
  processus peut laisser un spool d’événements chiffrés ; au redémarrage,
  ces événements non acquittés sont abandonnés, les credentials n’étant pas
  persistés. Ils ne sont jamais transmis à un autre lobby. Les fichiers sont privés et
  ignorés par Git ; les credentials du site ne sont pas persistés.
- L’agent impose des destinations d’inférence loopback et interdit le LLM
  distant. Le site doit néanmoins être digne de confiance : l’audio transite
  chez lui. Le logiciel local écoute seulement sur 127.0.0.1, vérifie Host,
  Origin et CSRF, et ses callbacks exigent le secret local du worker.

## Assistant MJ et limites

Les requêtes utilisent au plus 80 répliques finalisées récentes (16 000
caractères), avec les corrections humaines du journal. Le LLM local reçoit
la question et ces extraits ; les identifiants de sources cités doivent
appartenir au contexte fourni. Les réponses sont temporaires, réservées au
MJ, et retirées de l’interface lors d’une purge. Les droits et l’absence de
purge concurrente sont revérifiés avant de retourner une réponse.

Le panneau distinct « Règles et lore » effectue désormais une recherche sur la
base choisie dans le lobby, avec agents documentaires et citations. Le premier
corpus recommandé est le SRD 5.2.1 des règles révisées 2024 ; le corpus 2014
reste disponible, sans changement automatique des parties existantes. Voir
[le démonstrateur DD5](DD5_DEMO.md).
L’assistant conversationnel ci-dessus reste limité aux échanges récents et
ne constitue pas une mémoire exhaustive de campagne. Les instructions demandent
au modèle de distinguer faits et propositions ; elles ne garantissent pas la
justesse de toutes ses affirmations. Aucun jet de dés ou action de joueur n’est
exécuté automatiquement.

## Vérification

```bash
.venv/bin/pytest -q tests/test_local_host.py
# Services/base isolés, vrai Chromium et PCM, modèles de démonstration explicites :
python scripts/run_host_e2e.py
# Tableau de bord réel déjà lancé sur 8195 :
DUNGEONBOT_HOST_URL=http://127.0.0.1:8195 node scripts/verify_host_ui.mjs
# Package Python du logiciel (le runtime et les modèles restent dans le dépôt) :
uv build --project services/local-host --wheel --out-dir data/local-host/releases
```

Le 14 octobre 2026, le logiciel hôte a démarré réellement sur cette machine :
warmup faster-whisper CUDA, forward Nemotron, extraction WeSpeaker et VAD
Silero réussis ; CUDA détecte RTX 4090 et RTX 5090. Le serveur Qwen2.5-1.5B
local déjà présent sur 8002 a répondu à une demande de résumé d’un extrait
fictif, avec un identifiant de source valide. Les vues desktop et mobile ont
été inspectées. Ces smokes ne qualifient pas une partie humaine longue ni un
débit à douze joueurs. L’installation complète d’Ollama sur une machine
vierge et le transport sur Internet derrière NAT restent à vérifier.

# DungeonBot

**La transcription en direct de vos parties de jeu de rôle, avec les téléphones des joueurs comme micros.**

[English version](README.en.md)

Chaque joueur pose son téléphone sur la table et ouvre un lien. DungeonBot écoute tous les micros, choisit les meilleurs, transcrit en français et indique qui parle. La chronique de la partie s'écrit en direct dans le navigateur. Un assistant de table, Merlin, répond aux questions de règles et lance les dés.

![Écran du meneur : la chronique, le scénario et les règles](docs/screenshots/02-partie-md-ecran.png)

*Données de démonstration. Capture d'octobre 2026 : l'interface a évolué depuis, avec un écran de table en forme de chat.*

> **Projet en version alpha.** Il est utilisable, mais il n'est pas prêt pour un service public. La précision sur de vraies tables n'a pas été mesurée ; voir [ce qui reste à valider](docs/IMPLEMENTATION_STATUS.md).

## Ce que ça fait

- **Plusieurs téléphones, une seule chronique.** Une même phrase entendue par quatre micros ne doit donner qu'une réplique.
- **Qui parle ?** L'attribution combine le niveau sonore sur chaque téléphone et une empreinte vocale, enregistrée avec l'accord de la personne.
- **Un lien par table.** Les joueurs entrent leur prénom et leur personnage, sans compte. Ça marche dans le navigateur ou avec l'[application Android](apps/android/README.md), qui garde le micro ouvert écran éteint.
- **Merlin.** « Merlin, comment marche la concentration ? » cherche dans les règles et cite ses sources. Il gère aussi les dés et l'initiative.
- **Outils du meneur.** Scénario privé, messages privés, fiches, bilan de séance, corrections à la main.
- **Règles incluses.** SRD 5.1 et 5.2.1 de D&D 5e, consultables hors ligne. Les fonctions de jeu sont des [plugins](docs/PLUGINS.md).
- **Vos données restent sous contrôle.** Export et effacement par personne, extraits chiffrés, audio de partie non conservé par défaut. Voir [la confidentialité](docs/PRIVACY.md).

## Comment ça marche

```text
Téléphones ──HTTPS/WSS──▶ Site (API + web) ◀──connexion sortante── PC avec GPU
   micro PCM 16 kHz        petite VM, sans GPU                      transcription, voix, LLM
```

1. Les téléphones envoient leur son au site.
2. Le site le relaie au PC qui fait les calculs. Ce PC ouvre lui-même la connexion : aucun port entrant n'est nécessaire chez lui.
3. Le PC repère qui parle, transcrit les meilleurs micros avec [faster-whisper](https://github.com/SYSTRAN/faster-whisper), puis un LLM peut relire le texte.
4. Les répliques reviennent sur le site et s'affichent chez tout le monde.

Le LLM peut être local, ou venir d'Anthropic ou d'OpenAI avec votre propre clé. Dans ce cas, du texte de la partie est envoyé à ce fournisseur.

## Essayer la démo, sans GPU

Il faut Python 3.12, [uv](https://docs.astral.sh/uv/), Node 22.21 ou plus récent, et Bash (sous Windows, utilisez WSL).

```bash
git clone https://github.com/dunkean/dungeon-bot.git
cd dungeon-bot
make setup
```

Lancez ensuite chaque commande dans son propre terminal :

```bash
make api
make worker
make web
```

Ouvrez **http://localhost:5173**, avec ce nom exact : `127.0.0.1` ne fonctionnera pas.

La démo utilise votre vrai micro, mais les phrases affichées sont fausses et marquées `[DÉMO]`. Pour une vraie transcription, il faut un GPU NVIDIA.

## Une vraie partie

| Je veux… | Guide |
|---|---|
| Installer la transcription sur mon PC | [Logiciel hôte](docs/LOCAL_HOST.md) |
| Mettre le site en ligne | [Déploiement](DEPLOY.md) |
| Lancer les vrais modèles en local | [Lancement local](docs/LOCAL_RUN.md) |
| Installer l'application sur les téléphones | [Application Android](apps/android/README.md) |
| Comprendre qui fait quoi | [Meneur, joueur, fournisseur de calcul](docs/LOBBY_ROLES.md) |

Un micro de téléphone exige une adresse en HTTPS.

**Avant d'enregistrer, demandez l'accord de toute la table.** Une empreinte vocale est une donnée biométrique : si vous hébergez DungeonBot, vous êtes responsable du respect de la loi.

## Le code

| Dossier | Contenu |
|---|---|
| `apps/api` | API FastAPI, base de données et migrations |
| `apps/web` | Interface React et TypeScript |
| `apps/android` | Application Android en Kotlin |
| `services/gpu-worker` | Transcription, attribution des voix, fusion des micros |
| `services/local-host` | Logiciel à lancer sur le PC de calcul |
| `packages` | Contrats partagés et recherche dans les règles |
| `knowledge` | Règles SRD |

Pour aller plus loin : [pipeline multi-téléphones](docs/TABLE_PIPELINE.md), [mesures](docs/BENCHMARK.md), [essais sur GPU](docs/GPU_EVIDENCE.md) et [spécification](DungeonBot_Specifications_Techniques.md).

## Contribuer

Les retours de vraies tables sont les plus utiles, mais ne publiez jamais d'audio ni de transcription sans l'accord des joueurs. Voir [CONTRIBUTING.md](CONTRIBUTING.md). Pour une faille de sécurité, suivez [SECURITY.md](SECURITY.md).

## Licence

Code sous [AGPL-3.0](LICENSE). Les règles et les modèles ont leurs propres licences : voir [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

Projet indépendant, sans lien avec Wizards of the Coast.

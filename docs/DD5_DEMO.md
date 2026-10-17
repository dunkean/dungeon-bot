# Prototype JDR agnostique · démonstrateur D&D 5e

Le créateur choisit une base dans le lobby, délègue le calcul à un PC, puis
lance la partie. Le MJ peut piloter depuis une tablette et le fournisseur
être un joueur ou une personne extérieure ; voir [les rôles](LOBBY_ROLES.md).
Les joueurs utilisent leur navigateur. Leurs microphones traversent
le site pour rejoindre la pile IA du fournisseur. La chronique reçoit les répliques
et les voix anonymes ; les agents documentaires publient leurs réponses dans
« Règles et lore », sans attendre la fin de la transcription.

## Lancer le démonstrateur

Depuis `/path/to/dungeon-bot`, dans WSL, après `uv sync` et
`cd apps/web && npm ci` (Python 3.12, Node >=22.21) :

```bash
make dd5-demo
# Site : http://localhost:5285
# Logiciel hôte : http://127.0.0.1:8296
```

Ce mode est explicitement une démonstration : vrais octets audio et vraie
recherche SRD, transcription synthétique marquée `[DÉMO]`, passages extraits
sans génération LLM. Il ne nécessite aucun GPU. Créer un compte de test, une
campagne, puis un lobby ; D&D est actuellement l’unique système proposé,
avec deux éditions de références disponibles.
Le choix recommandé est « D&D révisé 2024 — SRD 5.2.1 » ; l’édition 2014
reste sélectionnable. Choisir « Créer un lien d’appairage », transmettre le lien au fournisseur,
le coller dans son tableau de bord local et attendre « PC connecté · pile IA prête ». Accepter la capture,
préparer son microphone, préparer le démarrage et démarrer la partie.

Pour exécuter les vrais modèles locaux, préparer d’abord la pile décrite dans
[LOCAL_HOST.md](LOCAL_HOST.md), puis utiliser :

```bash
uv run python scripts/run_dd5_demo.py --real \
  --llm-url http://127.0.0.1:8002/v1 \
  --llm-model Qwen/Qwen2.5-1.5B-Instruct
```

Cette commande utilise le serveur LLM déjà présent sur cette machine. Avec
le serveur privé Ollama installé par le logiciel hôte, omettre ces deux
options pour utiliser `http://127.0.0.1:11434/v1`, modèle `qwen3:4b`.
La validation réelle ASR, diarisation, empreintes, VAD, GPU et LLM doit passer
avant l’appairage. Aucun remplacement fictif n’est utilisé en mode réel.

Les ports 5285, 8296 et 8297 doivent être libres. Les services et SQLite sont
isolés dans `data/dd5-demo/{demo,real}`. Le script conserve comptes et parties
entre deux lancements et arrête ses processus avec Ctrl+C. Il ne modifie pas
la base du site existant. Le HTTP loopback est autorisé explicitement pour
ce démonstrateur ; un site public exige HTTPS/WSS.

Questions à essayer, à l’oral ou dans « Question à la base » :

- « Comment fonctionne la concentration ? »
- « Combien de dégâts inflige boule de feu ? » : le passage de base indique 8d6.
- « Que fait la condition aveuglé ? »
- « Qui est Elminster ? » : aucune source suffisante dans ce corpus.

## Corpus et ajout d’un autre système

La base recommandée pour les nouvelles parties est désormais
`knowledge/systems/dnd5e-srd-2024` : **SRD 5.2.1 / règles révisées 2024**,
25 fichiers JSON communautaires et 2 013 entrées structurées anglaises de
[5e-bits/5e-srd-api](https://github.com/5e-bits/5e-srd-api), révision
`97fb4736205be88b7ba73128c0822e5d1a80642e`. Trois extraits officiels ajoutent
la concentration en français et en anglais, et l’épuisement en français :
28 fichiers JSON indexés, 2 016 enregistrements au total. Les sources des
extraits pointent sur les pages exactes des PDF officiels 5.2.1.

Le [SRD officiel](https://www.dndbeyond.com/srd) anglais est paru le 1er mai
2025 et sa traduction française le 8 décembre 2025. La page officielle était
mise à jour au 2 mars 2026 lors de la vérification. Le PDF français complet
reste accessible depuis le lobby, mais n’est pas indexé intégralement. La
couverture française de cette base est limitée aux deux règles indiquées ;
les réponses IA peuvent être françaises tandis que leurs citations restent
anglaises. La base communautaire ne garantit pas une couverture complète du
PDF. Des alias permettent les questions françaises sur les entrées anglaises.

Les JSON communautaires restent inchangés : contrôle du SHA Git amont et du
SHA-256, licences MIT et CC BY 4.0 conservées. Les extraits officiels ont leur
provenance, version et SHA-256 propres. `make knowledge-import` retélécharge
la révision figée ; `make knowledge-check` vérifie les fichiers sans réseau,
sans modèle et sans démarrage de service. `.gitattributes` empêche Git de
modifier les fins de ligne des corpus et d’invalider leurs empreintes sous
Windows. Le manifeste déclare la base recommandée sans enum D&D dans le
registre. Aucun défaut ne modifie une base/révision déjà enregistrée sur une
partie ; une ancienne partie brouillon peut changer de base explicitement.

La base historique reste conservée séparément :

Les fichiers de [5e-bits/5e-database](https://github.com/5e-bits/5e-database)
sont embarqués dans `knowledge/systems/dnd5e-srd-2014`, à la révision
`a6212beb4b278917c2cff41c2b04c4ef4f3e0d6f` : 48 fichiers JSON, 3 938
enregistrements, français et anglais. La traduction française est partielle ;
la recherche privilégie le français et peut citer un passage anglais.
Il s’agit des règles 2014 / SRD 5.1, pas des règles 2024 / SRD 5.2.
Ce corpus ne remplace ni tous les livres de règles ni les ouvrages d’univers.

`manifest.json` conserve édition, licences, attribution, URLs originales et
SHA-256 de chaque fichier. `NOTICE.md` et `UPSTREAM_LICENSE.md` conservent les
mentions SRD CC BY 4.0 et la licence MIT de la base. Aucun JSON amont n’est
réécrit. `make knowledge-import-2014` retélécharge exactement cette révision et
régénère le manifeste ; le fonctionnement normal ne contacte pas GitHub.

Le registre découvre les répertoires `knowledge/systems/*/manifest.json`.
Un autre jeu fournit ses tableaux JSON avec `index`, `name`, `desc`, son
manifeste, ses empreintes, son attribution et éventuellement ses alias et
catégories d’agents. Il apparaît alors dans le sélecteur sans nouvel enum
D&D dans l’API. Un test couvre un jeu fictif indépendant de D&D. Une nouvelle
édition doit avoir son propre identifiant/version ; une partie conserve
la révision choisie à son démarrage et refuse un changement ultérieur.

## Recherche, agents et confidentialité

```mermaid
flowchart LR
  M[Microphones des joueurs] --> S[Site et relais audio]
  S --> H[PC du fournisseur : VAD, ASR, diarisation]
  H --> T[Chronique et répliques finalisées]
  T --> Q[Détection des questions]
  Q --> R[Agent règles]
  Q --> L[Agent lore]
  R --> B[Recherche locale dans la base figée]
  L --> B
  B --> G[LLM local avec passages bornés]
  G --> C[Réponse et citations à côté du direct]
```

La détection FR/EN est conservative et déterministe ; elle ne comprend pas
toutes les questions implicites. Une question mixte peut lancer les deux
agents. La recherche utilise titres, alias et classement lexical ; aucun
service d’embeddings distant n’est requis. Le LLM reçoit seulement la question
et les passages sélectionnés. Les citations doivent appartenir au corpus et
à la bonne révision. Les dés inventés et les identifiants de source inconnus
sont rejetés. Ces contrôles ne prouvent pas la justesse de chaque paraphrase.

Deux consommateurs indépendants traitent la file durable. Maximum 32 tâches
actives par partie et 256 au total, délais et essais bornés. La recherche CPU
quitte la boucle audio, et la génération dispose d’un endpoint distinct.
Elle partage néanmoins le matériel avec l’ASR : les performances sous charge
restent à mesurer. Pas d’actions automatiques sur les personnages ou les dés.

Les questions orales proviennent des répliques finalisées. Les doublons sont
dédupliqués ; une correction invalide l’ancienne réponse. Les droits, la
révision, la présence de la réplique et les consentements sont revérifiés
avant publication. Une suppression de source pendant la génération empêche
le retour d’une réponse devenue obsolète. Les tâches dérivées suivent les
suppressions de partie/personne/réplique ; la purge invalide aussi l’interface.
Les réponses sont visibles aux membres de la partie. Le site relaie l’audio :
il reste un tiers de confiance, comme décrit dans LOCAL_HOST.md.

## Voix anonymes et limites de validation

Nemotron fournit les segments et ses identifiants natifs. Une vérification
des empreintes WeSpeaker déjà calculées peut séparer deux voix courtes que
Nemotron a regroupées. Les centres acoustiques restent en RAM, par micro et
période de capture, limités à huit, puis sont effacés à la fermeture/abandon.
Le seuil de rapprochement initial vaut 0,78, celui de séparation 0,65 ; la
zone ambiguë conserve un signal « à vérifier ». Les seuils sont configurables
et demandent une calibration humaine. L’événement conserve le numéro natif,
la méthode et le score. Un numéro « Voix 1 » n’est pas une identité personnelle.
L’enrôlement personnel reste distinct et soumis au consentement existant.

Le 14 octobre 2026, Chromium a transmis un WAV créé avec deux voix SAPI de
test, française et anglaise, vers le vrai worker CUDA. faster-whisper
large-v3-turbo, Nemotron-3, WeSpeaker ONNX, Silero et le serveur local
Qwen2.5-1.5B ont fonctionné : trois répliques, deux étiquettes anonymes, deux
réponses LLM sourcées et refus d’un lore absent. Une phrase anglaise a été
fragmentée et imparfaitement transcrite : ce résultat ne qualifie pas une
diarisation parfaite, les chevauchements humains ou une session longue.

## Vérifications reproductibles

```bash
# Navigateur réel, audio, sélection, appairage, démarrage, recherche SRD :
make dd5-check
# Règles, sources inconnues, ACL, correction/effacement pendant génération :
uv run pytest -q tests/test_knowledge.py tests/test_srd_2024.py tests/test_speakers.py
```

La vérification du nouveau corpus peut aussi tourner seule depuis la copie
Windows, sans dépendances de l’API, serveur, micro ou modèle :

```powershell
$env:PYTHONPATH = "packages\knowledge;scripts"
python scripts/fetch_srd_2024.py --offline
python -m unittest discover -s tests -p test_srd_2024.py -v
```

Ces tests couvrent les empreintes des fichiers, le défaut 2024, la sélection
2014, les règles révisées, les alias français, les citations par édition,
le rejet des fichiers corrompus et l’import hors ligne. La suite API complète
reste prévue dans l’environnement Python 3.12 avec les dépendances du projet.

Pour reproduire le test avec les vrais modèles et les deux voix synthétiques,
générer les WAV avec `scripts/generate_dd5_speech.ps1` sur Windows, puis :

```bash
uv run python scripts/prepare_dd5_speech.py
uv run python scripts/run_dd5_demo.py --real --verify \
  --wav data/dd5-demo/synthetic-two-speakers.wav --synthetic \
  --llm-url http://127.0.0.1:8002/v1 \
  --llm-model Qwen/Qwen2.5-1.5B-Instruct
```

Le scénario vérifie une question orale automatique, boule de feu à 8d6,
un lore absent, au moins deux étiquettes en mode réel, la présence du vrai
LLM et l’affichage desktop/mobile sans débordement. Rapport et captures :
`data/dd5-demo/{demo,real}/report.json`, `dd5-desktop.png`, `dd5-mobile.png`.
La CI exécute le scénario de démonstration sans modèles GPU.

Pour mettre à jour le site existant, appliquer les migrations puis reconstruire
le web comme décrit dans LOCAL_HOST.md. Le démonstrateur ne déploie pas ces
changements automatiquement sur un serveur public.

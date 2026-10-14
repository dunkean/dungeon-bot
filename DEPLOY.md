# Déploiement optionnel VM / GPU

Le lancement local de [LOCAL_RUN.md](docs/LOCAL_RUN.md) reste disponible sans Docker. Les stacks ci-dessous sont indépendantes : lancer `deploy/vm` sur la VM et `deploy/gpu` sur le PC GPU. Elles ne lancent aucun service de l’autre machine.

## Topologie et prérequis

| Machine | Services | Ports hôte |
|---|---|---|
| VM Linux | API Python 3.12, PostgreSQL 16, front statique/Caddy | TCP 443 public, TCP 80 pour redirection/ACME ; 8443 sur une IP privée |
| PC GPU Linux/WSL2 | worker, Voxtral ou Qwen, LLM local facultatif, Caddy privé | 8443 sur une IP privée, limité à la VM |

API, PostgreSQL, worker et serveurs de modèles n’ont aucun port publié directement. La VM n’installe ni Torch, ni NeMo, ni vLLM. Le transport VM↔GPU est HTTPS/WSS avec CA privée vérifiée et secret partagé ; il peut passer sur les IP d’un tunnel WireGuard. Les requêtes publiques `/internal/*`, `/docs` et `/openapi.json` sont bloquées par Caddy.

Installer Docker Engine/Desktop et Compose récent (au moins 2.24.4 pour l’override `!reset` de la démo), avec un daemon opérationnel. Les clients Compose/Caddy seuls suffisent à valider la configuration ; ils ne prouvent pas un démarrage de conteneur. Les images de base sont verrouillées par digest. Les environnements Python/npm utilisent leurs lockfiles.

Sur le PC GPU : vérifier `nvidia-smi`, VRAM libre, pilotes compatibles avec les roues CUDA du runtime. Installer/configurer le [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html), puis vérifier un conteneur GPU avec `nvidia-smi`. Les [réservations Compose](https://docs.docker.com/compose/how-tos/gpu-support/) sélectionnent les cartes physiques ; chaque conteneur ne voit qu’une carte, donc ses adaptateurs utilisent `cuda:0`. Le worker/diar et le LLM peuvent partager la 4090 ; l’ASR peut utiliser la 5090. Les fractions VRAM doivent tenir compte des autres applications. Aucun autre processus GPU n’est arrêté par les scripts.

## Windows et WSL2

Utiliser WSL2 avec une distribution Linux, Docker Desktop intégré à cette distribution ou Docker Engine configuré dedans. Le [pilote Windows fournit l’accès CUDA sous WSL](https://docs.nvidia.com/cuda/archive/13.0.2/wsl-user-guide/index.html) : ne pas installer de pilote graphique NVIDIA Linux dans WSL. Vérifier `docker version`, `docker compose version` et l’accès GPU en conteneur avant les modèles.

La VM doit joindre l’IP **effective** du GPU depuis le LAN. Le [réseau WSL](https://learn.microsoft.com/en-us/windows/wsl/networking) peut être NATé ou utiliser le mode mirrored ; localhost Windows/WSL ne constitue pas une preuve d’accès depuis une autre machine. Choisir une IP privée effectivement assignée au listener, puis vérifier depuis la VM. Si une redirection Windows est nécessaire, la limiter au port privé et à l’IP source de la VM dans le pare-feu Windows/Hyper-V. Vérifier les effets des règles Docker sur le pare-feu hôte : [les ports publiés sont exposés selon l’adresse de bind](https://docs.docker.com/engine/network/port-publishing/).

Les chemins bind/UID des bundles sont prévus pour Linux/WSL. Exécuter les scripts depuis cette distribution, pas depuis un chemin Windows converti automatiquement. La clé et le volume de modèles restent sur le PC GPU ; PostgreSQL et les clés de voix restent sur la VM.

## Préparer les secrets et TLS privé

Les adresses suivantes sont des **exemples à remplacer** par celles de vos machines. Cloner le même commit sur les deux hôtes. Préparer une fois les deux bundles sur une machine de confiance :

```bash
uv sync --locked
uv run python scripts/setup_deploy.py \
  --vm-ip 192.168.1.20 --gpu-ip 192.168.1.30 \
  --domain dungeonbot.votre-domaine.fr
```

Le script écrit `deploy/vm/.env`, `deploy/gpu/.env` et leurs `.runtime/` privés (`0600` pour les fichiers), avec UID/GID de l’opérateur. Il conserve les `.env` locaux à la racine et refuse d’écraser un bundle existant. Les secrets sont aléatoires : mot de passe PG, clé de voix, clé de spool, secret de service partagé. La CA est commune ; chaque endpoint a son propre certificat/clé. Les noms internes `vm.internal`/`gpu.internal` sont résolus vers les IP choisies par `extra_hosts`.

Transférer **seulement** `deploy/vm/.env` et `deploy/vm/.runtime` vers la VM, et le bundle GPU vers le PC GPU, par un canal sécurisé. Garder les propriétaires/permissions adaptés à l’UID/GID de chaque hôte ; corriger `APP_UID`/`APP_GID` si différents. La clé de CA dans `deploy/.runtime-ca/ca.key` reste hors ligne ; elle n’est montée dans aucun conteneur. Ne pas transmettre la clé de voix au PC GPU ni la clé de spool à la VM. Garder les bundles et backups hors Git ; `.dockerignore` les exclut aussi du contexte de build.

Caddy utilise également `APP_UID`/`APP_GID` pour lire les certificats et clés privés en mode 600. Ses répertoires `.runtime/state/caddy-data` et `caddy-config`, créés par le générateur, doivent appartenir à ce même utilisateur. Garder ces droits privés lors du transfert ; `check_deploy.py` contrôle les propriétaires des clés et de ces répertoires avant lancement.

Les fichiers secrets sont montés en lecture seule. Le bootstrap les charge dans le processus ; aucune valeur sensible dans les arguments ou dans `docker compose config`. Ne pas afficher les environnements de processus. Les clés de voix/spool ne se régénèrent pas lors d’une mise à jour : elles déchiffrent les données persistantes.

## DNS, box et pare-feu

Configurer le domaine vers l’adresse publique correcte, puis réserver les IP LAN de la VM et du PC GPU. Dans le mode routeur de la box, rediriger TCP **443 vers la VM uniquement**. TCP 80 vers la VM facilite le challenge HTTP ACME et la redirection ; Caddy gère l’HTTPS automatique. Ne jamais rediriger 8443 GPU/VM privé, 5432 PG, 8090/8091 ou 8000/8001/8002 vers Internet. Vérifier aussi le filtrage IPv6 ; le NAT IPv4 ne protège pas une adresse IPv6 globalement joignable.

Les menus dépendent de la box et de l’opérateur : suivre l’aide du fournisseur d’accès et vérifier les ports disponibles avec l’abonnement. Aucun script ne change la box.

Sur la VM, autoriser le port privé uniquement depuis le GPU. Sur le GPU, autoriser son port privé uniquement depuis la VM. Les matchers Caddy par IP s’ajoutent à TLS et au Bearer ; `GPU_ALLOWED_CIDR`/`VM_ALLOWED_CIDR` doivent correspondre aux sources observées après NAT. Les valeurs normales sont des `/32`. Si un tunnel est utilisé, renseigner ses IP précises. Tester les refus depuis une autre machine du LAN et depuis une connexion mobile extérieure.

## Démarrer les deux stacks

Sur le PC GPU :

```bash
cd deploy/gpu
docker compose config --quiet
docker compose up -d --build
docker compose ps
```

Le `.env` prépare `COMPOSE_PROFILES=voxtral,llm`. Le worker attend la disponibilité du serveur ASR (15 minutes maximum) avant son warmup. Premier démarrage : téléchargement des poids publics dans `.runtime/model-cache`, ONNX dans `.runtime/models`. Une dépendance/modèle indisponible échoue la readiness ; aucun repli silencieux en démonstration. Les poids ne sont pas intégrés aux images. Garder assez d’espace disque pour les roues CUDA, caches et poids.

Sur la VM :

```bash
cd deploy/vm
docker compose config --quiet
docker compose up -d --build
docker compose ps
```

Le bootstrap API applique Alembic avant de servir. Caddy fournit le front et les upgrades WebSocket. La readiness globale nécessite PostgreSQL **et** un worker explicitement de production ; la liveness permet d’afficher le diagnostic lorsque le GPU manque. La classification indisponible conserve le brut/UNKNOWN sans arrêter l’audio. Le petit modèle LLM livré a été validé pour le transport/schema, sa qualité sémantique reste à qualifier sur corpus JDR.

Depuis la racine, les contrôles portables sont :

```bash
# docker-compose désigne le client standalone, ou un wrapper « docker compose ».
uv run python scripts/check_deploy.py --compose docker-compose
uv run python scripts/validate_caddy.py --caddy caddy
```

Le second contrôle charge les certificats locaux et valide aussi le Caddyfile de démo. Les limites de corps sont de 2 Mo, en-têtes 16 KiB ; les streams ont une limite de 12 h et se reconnectent. [Caddy documente les upgrades/timeouts de streaming](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy). Les journaux de requêtes API omettent body, queries et identités ; aucun access-log Caddy contenant des tickets n’est activé.

## Vérification depuis la VM

Vérifier l’HTTPS privé, le secret et les modèles sans imprimer le secret :

```bash
cd deploy/vm
docker compose exec -T api python deploy/runtime_entry.py exec python - <<'PY'
import os, ssl, httpx
with httpx.Client(verify=ssl.create_default_context(cafile=os.environ['GPU_CA_FILE']), trust_env=False) as c:
    r = c.get(os.environ['GPU_URL'] + '/internal/health', headers={'Authorization': 'Bearer ' + os.environ['SERVICE_SECRET']})
    r.raise_for_status()
    h = r.json()
    print({k: h.get(k) for k in ('ready', 'mode', 'models', 'classification')})
PY
```

Depuis un navigateur : créer un compte/campagne/lobby, vérifier les modèles, accepter personnellement la capture, préparer le microphone puis démarrer. Depuis un téléphone réel, ouvrir le domaine HTTPS public et tester Wi-Fi puis réseau mobile. Vérifier les partiels, corrections, relecture, pause/mute et gaps. Safari/iOS peut suspendre le microphone en arrière-plan/verrouillage ; la PWA ne garantit pas l’enregistrement continu.

## Alternatives ASR et LLM

Choisir **un** profil ASR. Pour Qwen : `COMPOSE_PROFILES=qwen,llm`, `ASR_BACKEND=qwen3_asr`, `ASR_MODEL=Qwen/Qwen3-ASR-0.6B` (ou 1.7B). Son image isolée préserve Transformers 4.57.6 et vLLM 0.14.0. Pour Whisper : `COMPOSE_PROFILES=llm`, `ASR_BACKEND=faster_whisper` ; le worker ML effectue le secours pseudo-streaming sur sa carte. Retirer un runtime précédent avec `docker compose up -d --build --remove-orphans` après arrêt des captures. Le LLM peut être omis avec `LLM_PROVIDER=disabled` et sans profil `llm`.

Exemple de smoke **réel**, dans le worker, avec WAV synthétique/consenti copié dans `.runtime/state/fixture.wav` :

```bash
cd deploy/gpu
docker compose exec -T worker python deploy/runtime_entry.py exec python \
  scripts/gpu_asr_smoke.py --wav /app/data/fixture.wav --synthetic
docker compose exec -T worker python deploy/runtime_entry.py exec python \
  scripts/gpu_pipeline_smoke.py --wav /app/data/fixture.wav --synthetic --disable-llm
```

Pour une voix humaine consentie remplacer `--synthetic` par `--consented-recording`. Les preuves [GPU_EVIDENCE.md](docs/GPU_EVIDENCE.md) distinguent les tests natifs sur 4090/5090 des builds de conteneurs. Une réussite de build sur runner sans GPU ne valide pas CUDA en conteneur.

## Sauvegardes, mises à jour et rotation

Voir [BACKUP_RESTORE.md](docs/BACKUP_RESTORE.md) : backup chiffré, clé séparée, registre d’effacement récent répliqué séparément, restauration dans une base neuve avant ouverture des accès. L’image API contient `pg_dump`/`pg_restore` 16. Les commandes opérateur chargent leurs secrets par le bootstrap :

```bash
cd deploy/vm
docker compose exec -T api python deploy/runtime_entry.py exec python scripts/manage.py --help
docker compose exec -T api python deploy/runtime_entry.py exec python scripts/database_backup.py --help
```

Arrêter les captures avant mise à jour. Sauvegarder DB, clé de voix, clé de spool, registre d’effacement et configurations ; `git pull`, contrôler les configs, puis reconstruire les stacks séparément. Ne pas utiliser `down -v` sur une installation réelle : cela supprime PostgreSQL et les volumes Caddy. Les deux dernières commandes de nettoyage de la CI concernent exclusivement ses conteneurs éphémères.

Pour le secret de service, générer une nouvelle valeur dans un fichier privé, la remplacer atomiquement dans **les deux** bundles et relancer API, worker et serveurs de modèles durant la même maintenance. L’ancienne valeur doit être retirée. Renouveler les certificats privés avant leur échéance (365 jours) avec la CA conservée hors ligne ; remplacer certificat et clé ensemble puis relancer les proxies. Les certificats publics sont gérés par Caddy. Une rotation de clé de voix/spool exige une ré-encryption des données : ne pas remplacer ces clés au hasard.

## Démonstration de conteneurs sans GPU

La CI construit VM/front/worker CPU, lance les deux stacks, vérifie les TLS privés et rejoue de vrais paquets PCM via HTTPS/WSS avec backends de démonstration explicites. Pour une démo locale séparée, utiliser des bundles neufs, IPs Docker/hôtes joignables depuis les deux réseaux, `--demo --domain localhost --https-port 14443`, et lancer chaque stack avec `-f compose.yaml -f compose.demo.yaml`. Le certificat de démo est signé par la CA privée ; faire confiance à cette CA dans le navigateur de test. Ne pas exposer cette variante sur Internet.

Une démo sur un même hôte nécessite une IP de gateway Docker réellement accessible et des CIDR sources adaptés aux bridges ; 127.0.0.1 à l’intérieur d’un conteneur désigne ce conteneur. La CI découvre la gateway avec `docker network inspect`, bind le public sur 127.0.0.1 et élargit ses seuls peers éphémères aux subnets Docker privés. Les overrides retirent les réservations GPU et marquent `APP_MODE=demo` des deux côtés.

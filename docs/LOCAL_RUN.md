# Lancement local prioritaire

Prérequis : Python 3.12, `uv`, Node >=22.21 et npm (`nvm use` depuis la racine si vous utilisez nvm). Docker est facultatif et n'intervient pas dans ce lancement.

## Démonstration locale explicite sans inférence

```bash
make setup
# Trois terminaux à la racine :
make api
make worker
make web
```

Ouvrir **http://localhost:5173** (ce nom exact correspond à `PUBLIC_ORIGIN`, et localhost est un contexte sécurisé pour le microphone). Créer un compte (12 caractères de mot de passe minimum), campagne et partie ; accepter personnellement la capture, autoriser/tester le micro, préparer le démarrage puis démarrer. Le bandeau indique **DÉMO**, les textes comportent `[DÉMO]`. Les vrais octets PCM circulent mais les phrases de la démonstration sont une fixture, pas de la reconnaissance de parole.

Les fichiers `.env` et `.env.gpu` sont créés avec des secrets aléatoires, protégés et ignorés par Git. La préparation conserve les fichiers existants. Pour passer au runtime réel, utiliser les exemples et la section suivante ; aucun repli automatique en démonstration.

## Worker réel, sans Docker

```bash
make gpu-install
# Préparer .env.gpu à partir de services/gpu-worker/.env.example.
# Pour API et GPU sur ce même PC de développement : transport loopback et URLs 127.0.0.1.
# Les cookies/API sur téléphones distants exigent une origine HTTPS.
PYTHONPATH=services/gpu-worker:packages/contracts services/gpu-worker/.venv/bin/uvicorn \
  dungeonbot_worker.main:app_factory --factory --host 127.0.0.1 --port 8091 --no-access-log
```

Exemple Voxtral :

```bash
CUDA_DEVICE_ORDER=PCI_BUS_ID CUDA_VISIBLE_DEVICES=1 VLLM_NO_USAGE_STATS=1 \
  services/voxtral/.venv/bin/vllm serve mistralai/Voxtral-Mini-4B-Realtime-2602 \
  --host 127.0.0.1 --port 8000 --gpu-memory-utilization 0.45 \
  --max-model-len 4096 --max-num-seqs 12 --enforce-eager \
  --no-enable-log-requests --no-enable-log-outputs
```

Choisir la carte après inspection de `nvidia-smi` ; les valeurs ci-dessus correspondent à la machine de développement observée et ne prouvent pas une capacité de douze flux. Ne pas arrêter d'autres applications pour libérer la VRAM sans décision explicite. Les sockets ASR sont renouvelées à chaque tour VAD (20 s maximum).

Pour Qwen, son environnement isolé est nécessaire : `uv sync --project services/qwen-asr --python 3.12`. Puis lancer `PYTHONPATH=services/gpu-worker:packages/contracts services/qwen-asr/.venv/bin/uvicorn server:app --app-dir services/qwen-asr --host 127.0.0.1 --port 8001`. Lui fournir `SERVICE_SECRET` dans l'environnement, sélectionner `ASR_BACKEND=qwen3_asr` côté worker. Aucun mélange des versions Transformers de Qwen et Nemotron.

Le seuil de matching et les seuils de fusion de l'exemple sont des **points de départ à calibrer**, pas des taux de certitude. Le SNR est une estimation par percentiles d'amplitude. La fusion pragmatique fonctionne après ASR et conserve les sources ; un waveform match faible laisse des doublons à revoir. Sur un téléphone, le mélange de voix simultanées conserve des fragments incertains supplémentaires ; aucun moteur de séparation acoustique n'est revendiqué.

## Tests reproductibles

```bash
make test
make check
make fixture
# Avec les trois services de démonstration lancés :
cd apps/web
npx playwright install chromium
npm run e2e
```

La fixture audio générée est un **son synthétique** (3 s de sinus + 1 s de silence, répété) ; le test Playwright passe réellement par getUserMedia, AudioWorklet, PCM binaire, API, worker, ACK de base et WS d'événements. Il ne valide pas une ASR humaine. Ne pas modifier les fichiers frontend pendant ce test : le serveur Vite recharge l'application et réinitialise la capture.

## Téléphones et LAN

Le serveur de développement est lié à 127.0.0.1 par défaut. Pour accéder depuis des téléphones, placer un reverse proxy HTTPS devant l'API/frontend, définir une origine exacte commune et des cookies Secure ; configurer le réseau WSL/LAN et le pare-feu explicitement. `http://192.168...` ne permet pas une capture sécurisée. Ne publier aucun port worker, vLLM ou PostgreSQL vers Internet.

Utiliser PostgreSQL pour un déploiement durable ; SQLite est une commodité locale de tests, pas la base de production visée. Aucun SMTP n'est configuré actuellement : pas de récupération de mot de passe/e-mail de vérification. Le suivi [IMPLEMENTATION_STATUS.md](IMPLEMENTATION_STATUS.md) décrit les travaux restants et [GPU_EVIDENCE.md](GPU_EVIDENCE.md) distingue les preuves matérielles des tests simulés.

Test réel ASR sur un WAV synthétique ou un enregistrement dont le consentement est acquis :

```bash
PYTHONPATH=services/gpu-worker:packages/contracts services/gpu-worker/.venv/bin/python \
  scripts/gpu_asr_smoke.py --wav /chemin/voix.wav --consented-recording
```

Pour une voix TTS, remplacer le flag par `--synthetic`. Le rapport par défaut ne journalise pas la transcription. `--report data/asr-smoke.json` écrit un rapport privé incluant le texte si une comparaison gold est souhaitée. Ce smoke vérifie le runtime réel, pas toute la chaîne multi-micro.

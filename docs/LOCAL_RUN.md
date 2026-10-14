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

Pour Qwen, son environnement isolé est nécessaire : `uv sync --project services/qwen-asr --locked --python 3.12`. Puis lancer `PYTHONPATH=services/gpu-worker:packages/contracts services/qwen-asr/.venv/bin/uvicorn server:app --app-dir services/qwen-asr --host 127.0.0.1 --port 8001 --no-access-log`. Lui fournir `SERVICE_SECRET` dans l'environnement, sélectionner `ASR_BACKEND=qwen3_asr` côté worker. Les variables de `services/qwen-asr/.env.example` doivent être exportées dans le processus ; ce bridge ne charge pas automatiquement un fichier `.env`. Aucun mélange des versions Transformers de Qwen et Nemotron.

Ce runtime est verrouillé avec qwen-asr 0.0.6, vLLM 0.14.0, Transformers 4.57.6 et PyTorch 2.9.1. L'isolation préserve ses versions Torch/Transformers différentes de celles du worker. Le conflit FastAPI/Starlette initial a été corrigé ; API et worker utilisent désormais FastAPI 0.143.0/Starlette 1.8.0 après audit des dépendances. `QWEN_GPU_MEMORY_UTILIZATION`, `QWEN_MAX_MODEL_LEN` et `QWEN_MAX_NUM_SEQS` bornent la VRAM/contexte ; `QWEN_MAX_STREAMS` borne les connexions. Choisir `CUDA_VISIBLE_DEVICES` après inspection de la mémoire libre. Les tours sont bornés à 25 s, les frames PCM à une seconde et une connexion inactive expire après 60 s. `/health/ready` exige le Bearer privé ; ne pas exposer ce bridge sur Internet.

Pour le secours `ASR_BACKEND=faster_whisper`, les extras ML du worker comprennent faster-whisper/CTranslate2. Il effectue des décodages par fenêtres VAD bornées : **pseudo-streaming**, pas un ASR natif. Le premier lancement télécharge `large-v3-turbo`. Les bibliothèques CUDA/cuDNN doivent être compatibles avec CTranslate2 ; voir [les instructions officielles](https://github.com/SYSTRAN/faster-whisper#gpu). La version verrouillée/exécutée localement (faster-whisper 1.2.1, CTranslate2 4.8.3) a transcrit une courte voix française TTS sur RTX 4090. Ce smoke ne qualifie pas un débit multi-mic.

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

## LLM local et E2E réel facultatifs

Un serveur OpenAI-compatible local (vLLM ou Ollama) est utilisable via `LLM_PROVIDER=local`, `LLM_BASE_URL` et `LLM_MODEL`. L'endpoint doit résoudre uniquement vers des adresses privées ; aucun transcript n'est envoyé vers un serveur public sous le mode local. Sa sonde `/models`, disponibilité et compteurs de replis sont exposés dans `classification` de `/api/v1/health/gpu`. L'indisponibilité du LLM conserve le brut et UNKNOWN ; elle n'arrête pas l'audio.

```bash
PYTHONPATH=services/gpu-worker:packages/contracts \
  services/gpu-worker/.venv/bin/python scripts/llm_smoke.py
```

Pour un navigateur avec modèles réels, préparer le worker et l'API réellement connectés, avec migrations appliquées à une base de test indépendante, puis un frontend pointant vers cette API :

```bash
# Exemple de ports de test : API 8093, worker 8092, frontend 5174.
# PUBLIC_ORIGIN de l'API doit être http://localhost:5174.
cd apps/web
DUNGEONBOT_API_URL=http://127.0.0.1:8093 npm run dev -- --port 5174
# Dans un autre terminal, toujours apps/web :
DUNGEONBOT_REAL_ML=1 DUNGEONBOT_TEST_URL=http://localhost:5174 \
  DUNGEONBOT_TEST_WAV=/chemin/voix-francaise-pcm16.wav \
  DUNGEONBOT_TEST_AUDIO_SOURCE=synthetic \
  npx playwright test e2e/real-inference.spec.ts
```

Pour une voix humaine consentie, utiliser `DUNGEONBOT_TEST_AUDIO_SOURCE=consented_recording`. Le scénario crée un compte/campagne/session de test et conserve leurs données pour inspection : utiliser une base dédiée. Les assertions ciblent Voxtral/Nemotron/WeSpeaker ; aucun modèle mock accepté. Ce test est sauté sans `DUNGEONBOT_REAL_ML=1`. Il prouve la circulation et la persistance de vraie inférence sur le WAV fourni, pas des téléphones physiques ni la précision biométrique ou les SLO.

## Données personnelles

Depuis « Ma voix », télécharger ses données ou consulter la portée d’un effacement définitif. Un compte propriétaire doit transférer ou supprimer ses campagnes auparavant, depuis leur écran. L’effacement purge aussi les fragments de microphones partagés ; il est propagé aux autres vues et au worker via une commande durable. Voir [PRIVACY.md](PRIVACY.md) pour les limites de sauvegardes/copies et les durées exactes. Quitter l’enrôlement annule la prise en cours sans l’envoyer.

Les scénarios E2E créent des comptes et respectent le rate-limit d’inscription : les exécuter sur des services/base de test dédiés. Une série complète compte cinq scénarios sans GPU ; l’inférence matérielle exige l’activation séparée documentée plus haut.

## Sauvegardes et opérations locales

Les scripts `scripts/database_backup.py` et `scripts/manage.py` fonctionnent sans Docker. Voir [BACKUP_RESTORE.md](BACKUP_RESTORE.md) pour générer la clé séparée, sauvegarder, restaurer dans une cible neuve avec le registre d’effacement courant et réattribuer les droits. `grant-admin` ouvre les diagnostics uniquement ; il ne donne aucun accès implicite aux chroniques. Une base PostgreSQL doit disposer de clients PG compatibles pour ces opérations.

## Chronique et confidentialité de la partie

La recherche et les filtres interrogent toute la chronique, y compris les répliques antérieures au premier écran chargé. La recherche compare le texte affiché et le brut ASR ; `%` et `_` sont des caractères littéraux. Les pages gardent les mêmes critères. Le direct applique ces critères aussi aux nouvelles révisions et classifications. Les snapshots sont limités à 1 000 lignes et 60 appels par personne/minute.

Les liens JSON/Markdown/TXT lancent des exports progressifs depuis une vue cohérente de la base. Les sources et les révisions sont incluses dans JSON, avec auteur/modèle/date. Les modifications live continuent pendant la lecture ; un retrait de droits ou un effacement interrompt l’envoi entre lots. Recommencer un téléchargement interrompu avec les droits courants. Deux exports peuvent s’exécuter simultanément ; un troisième reçoit 429. Le hash et le curseur de snapshot sont enregistrés lorsque l’export est complet. Aucun fichier temporaire de transcript n’est créé. Le test HTTP de plus de 8 Mo mesure un pic d’allocations Python de moins de 8 Mo avec tracemalloc.

« Conservation et confidentialité » permet au MJ de régler titre, audio, durée de chronique et opt-in distant avant le démarrage. Chaque personne garde ses consentements séparés. Les paramètres sont figés pendant et après la capture. Les extraits audio autorisés sont paginés par 50 ; un seul lecteur de partie est chargé à la fois. Ses données sont conservées en mémoire et vidées à la fermeture, à l’expiration déclarée ou à un événement de purge. Les extraits de référence personnels sont aussi relisibles depuis « Ma voix ».

Purger l’audio efface les extraits et désactive sa conservation. La capture ASR peut continuer sans stockage audio ; une modification de confidentialité arrête le microphone local et exige de le préparer à nouveau. Un effacement/retrait est propagé aux autres onglets sans transmettre d’identité ou de secret. Pour supprimer une partie entière, arrêter sa capture puis saisir `SUPPRIMER`. Le serveur vérifie le rôle et refuse une suppression en cours de capture.

Les journaux HTTP sont des lignes JSON contenant `request_id`, méthode, route modèle, statut et délai jusqu’aux en-têtes. Le header `X-Request-ID` sert à corréler une erreur, y compris une réponse 500 générique. Queries, corps, identités et secrets sont omis. Ce délai décrit la préparation des en-têtes ; les latences audio se mesurent avec le harness BENCHMARK.md.

## Test personnel d’empreinte et signalement

Depuis « Ma voix », une empreinte enregistrée peut être testée avec 3–10 secondes de parole. Le worker compare uniquement cette empreinte personnelle ; l’échantillon de test n’est pas stocké. Un résultat compatible n’est pas une garantie d’identification humaine. Si votre pseudo apparaît à tort sur une réplique finale, « Ce n’est pas moi » retire votre attribution et laisse le texte à vérifier par le MJ ; l’audit conserve le signalement.

Smoke réel reproductible, après lancement des services réels :

```bash
uv run python scripts/smoke_voice_identity.py --url http://localhost:5174 \
  --source synthetic --takes /chemin/prise1.wav /chemin/prise2.wav /chemin/prise3.wav \
  --wav /chemin/verification.wav --report data/bench/voice-identity.json
```

WAV mono PCM16 16 kHz, 1–6 prises de 1–20 s et 60 s maximum au total, avec au moins 20 s de parole effective ; vérification de 3–10 s. Utiliser `--source consented_recording` pour des voix humaines expressément consenties. Le script refuse les moteurs de démonstration, crée deux comptes et une campagne temporaires, puis les supprime. Le rapport privé omet identités, texte, credentials et embeddings. Il respecte le rate-limit d’inscription. Pour HTTPS privé, ajouter `--ca-file /chemin/ca.pem`.

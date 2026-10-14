# Preuves matérielles (14 octobre 2026)

Machine WSL2 : RTX 4090 24 Go et RTX 5090 32 Go. D'autres processus utilisent déjà les deux GPU ; aucun n'a été arrêté.

## Exécuté réellement

- PyTorch 2.14.1+cu130 détecte CUDA et les deux GPU.
- ONNX Runtime 1.31.0 charge l'artefact officiel WeSpeaker `voxceleb_ECAPA512_LM.onnx`, modèle/revision `Wespeaker/wespeaker-ecapa-tdnn512-LM@a2f3dcb1c8702caccc7a55ceb57f5e8d1842112b`.
- SHA256 ONNX : `d71b85d9b48058ef68004f04f1b78acebefb9dfcf542e19b976a12a5ad1f10b0`.
- Extraction réelle sur un signal synthétique de 2 s : vecteur de dimension **192**, normalisé. Exécution ONNX CPU et prétraitement officiel fbank/CMN. Ce résultat ne valide pas la reconnaissance de personnes.
- Transformers 5.19.0 charge `nvidia/Nemotron-3-Diarization` sur **cuda:0 / RTX 4090**. Un premier essai a révélé une dépendance `librosa` manquante ; ajoutée au manifeste et au lockfile, puis test réexécuté avec succès.
- Warmup puis streaming d'un signal synthétique de 2 s avec `ultra_low_latency` et cache par flux. Sorties `(start_sample, nombre échantillons, shape probabilités)` :

```text
(0, 3840, (24, 8))
(3840, 3840, (24, 8))
(7680, 3840, (24, 8))
(11520, 3840, (24, 8))
(15360, 3840, (24, 8))
(19200, 3840, (24, 8))
(23040, 3840, (24, 8))
(26880, 5120, (32, 8))
```

La dernière sortie flushe les frames restantes. Les 32 000 échantillons sont couverts ; aucune assertion de précision DER/JER n'est déduite de ce signal.

## Pas encore validé

Silero sur voix humaines, identification biométrique française, fusion de véritables micros, charge prolongée, Safari/iPhone/Android physiques. Les premiers replays contrôlés à 3/8/12 flux réels et leurs latences p50/p95 sont maintenant mesurés : voir [BENCHMARK.md](BENCHMARK.md). Qwen et faster-whisper ont aussi été exécutés : voir les nouveaux essais ci-dessous.

## Références d'intégration

- [Voxtral officiel](https://huggingface.co/mistralai/Voxtral-Mini-4B-Realtime-2602), Apache 2.0 ; le délai de 480 ms est configuré dans le tokenizer, pas par un champ WS inventé.
- [Exemple realtime vLLM](https://github.com/vllm-project/vllm/blob/main/examples/speech_to_text/realtime/openai_realtime_client.py) et [protocole](https://github.com/vllm-project/vllm/blob/main/vllm/entrypoints/speech_to_text/realtime/protocol.py).
- [Streaming Nemotron dans Transformers](https://huggingface.co/docs/transformers/en/model_doc/nemotron3_diarization), modèle OpenMDW 1.1.
- [Streaming Qwen officiel](https://github.com/QwenLM/Qwen3-ASR/blob/main/examples/example_qwen3_asr_vllm_streaming.py). `qwen-asr==0.0.6` impose Transformers 4.57.6 : processus isolé pour préserver la compatibilité Nemotron 5.x.
- [WeSpeaker ONNX officiel](https://github.com/wenet-e2e/wespeaker/blob/master/wespeaker/bin/infer_onnx.py).

## Voxtral realtime sur RTX 5090

Runtime isolé vLLM **0.31.0**, modèle réel `mistralai/Voxtral-Mini-4B-Realtime-2602` (8,25 GiB de poids). Premier essai `max-model-len=8192` : échec lors de l'initialisation du cache KV. Second essai **4096**, `CUDA_DEVICE_ORDER=PCI_BUS_ID`, GPU 1, utilisation maximale 0,45, mode eager : `/v1/realtime` opérationnel. Aucun autre processus GPU arrêté.

Premier warmup avec seulement 0,5 s de silence : timeout ; le warmup a été corrigé à 2 s et un timeout de démarrage distinct de 30 s. Ensuite, test avec une voix française **synthétique eSpeak**, resamplée avec `scipy.signal.resample_poly` et envoyée à cadence réelle par l'adaptateur officiel. Des deltas progressifs ont été reçus, puis `transcription.done` au temps observé 6,1 s. La phrase reconnue contient une erreur (`cocher` pour `crocheter`) : le texte brut est conservé, aucune correction fictive n'est appliquée.

Cette première preuve valide l'adaptateur Voxtral ; les essais combinés puis navigateur/PostgreSQL ci-dessous complètent le trajet. Aucun ne mesure les SLO p50/p95. Script reproductible : `scripts/gpu_asr_smoke.py`. Les deltas vides/sans hypothèse textuelle ne créent pas de révision vide supplémentaire.

## Pipeline réel combiné (sink mémoire)

Sur la même voix synthétique française : adaptateurs réels **Silero VAD ONNX + Nemotron streaming cuda:0 + WeSpeaker ONNX + Voxtral vLLM GPU 1**. Aucune fixture ML. Événements validés par Pydantic : 21 `utterance.partial`, 1 `utterance.final`, 1 `speaker.uncertain`, 1 `utterance.classification` (LLM désactivé explicitement). Une réplique finale avec texte réel, personne inconnue faute de candidats, aucun overlap. Durée observée du loop de test : 8,34 s (inclut l'envoi cadencé du WAV et n'est pas une mesure SLO).

Le sink de ce smoke est en mémoire : il ne prouve pas encore l'ensemble navigateur/VM/PostgreSQL avec les moteurs réels. La classification était désactivée, donc aucun succès LLM n'est revendiqué. Le script reproductible ajouté est `scripts/gpu_pipeline_smoke.py` ; il refuse les backends `mock`.

## LLM local réel et trajet navigateur/PostgreSQL

vLLM 0.31.0 charge `Qwen/Qwen2.5-1.5B-Instruct` sur RTX 4090, loopback 8002, utilisation GPU 0,24, contexte 4096, eager. Trois appels synthétiques après warmup : trois réponses structurées acceptées, 1,592 / 1,666 / 1,625 s. Un premier appel à froid a dépassé 3 s et produit le repli attendu. Le texte brut et les nombres signés restent intacts. Une autre série avec un prompt plus explicite a accepté une réponse et rejeté deux nettoyages risqués : les gardes sont effectives. Le modèle a renvoyé UNKNOWN sur ces petits essais ; **aucune précision de catégorisation n'est validée**. Il s'agit d'un petit modèle pour vérifier le transport/schema/repli, pas d'un choix de production qualifié. Script `scripts/llm_smoke.py` : échoue si aucune vraie réponse n'est acceptée.

Playwright réel : **1 scénario passé en 12,7 s** (durée totale du scénario, pas latence d'inférence). Le WAV eSpeak français synthétique est injecté dans le microphone Chromium natif, puis traverse getUserMedia, AudioWorklet, WS public, API indépendante, WS privé, Silero/Nemotron/WeSpeaker/Voxtral réels et callback ACK PostgreSQL 14.24. La base `dungeonbot_real_smoke` est isolée des données applicatives. Le test vérifie modèles sans mocks, finalisation/classification, sources audio, plusieurs révisions ASR avec modèle Voxtral, personne UNKNOWN faute d'enrôlement, relecture après reload et export. Le LLM de cette exécution est local ; la qualification sémantique reste ouverte.

Le test GPU `apps/web/e2e/real-inference.spec.ts` est désactivé dans la CI sans matériel et exige une activation ainsi qu'un WAV explicitement synthétique ou consenti. L'E2E démo reste distinct ; aucun succès de démonstration ne prouve l'inférence réelle. Un premier essai GPU a échoué sur une assertion de test qui confondait le modèle de la dernière classification avec le modèle ASR ; l'assertion vérifie désormais la provenance des révisions ASR séparément.

Après les corrections de flush/révisions/corrélation du harness, ce scénario a été réexécuté : 1 test passé, 12,9 s de scénario (13,8 s de runner). Les replays WS réels courts à trois, huit et douze flux conservent toutes les sources. Les événements finaux ont une médiane respective de 3,44 / 9,98 / 13,49 s après la fin du segment ; les limites et le petit nombre d'observations sont détaillés dans BENCHMARK.md. Plusieurs cibles de latence restent dépassées.

## Qwen et faster-whisper sur GPU réel

Le même WAV français eSpeak (6,060 s, PCM16 mono 16 kHz) a traversé les adaptateurs ASR alternatifs. Les commandes `scripts/gpu_asr_smoke.py --backend qwen3_asr|faster_whisper --synthetic --wav ...` refusent maintenant une finale vide. Les rapports privés sont `data/bench/qwen-smoke.json` et `whisper-smoke.json` ; aucune transcription imprimée par défaut.

| Adaptateur | Runtime / GPU | Provisoires | Première provisoire | Finale après fin d'envoi |
|---|---|---|---|---|
| Qwen3-ASR-0.6B | qwen-asr 0.0.6, vLLM 0.14.0, Torch 2.9.1, Transformers 4.57.6 / RTX 4090 | 9 | 0,762 s | 0,194 s |
| faster-whisper large-v3-turbo | faster-whisper 1.2.1, CTranslate2 4.8.3, float16 CUDA / RTX 4090 | 3 | 2,581 s | 0,311 s |

Une observation par moteur, mesurée dans l'adaptateur. Pour Whisper, les décodages intermédiaires bloquent aussi l'envoi du smoke : la dernière colonne ne mesure donc pas la fin acoustique à l'UI. Aucun p50/p95 ni comparaison de qualité générale ne peut en être déduit. Qwen a fait des erreurs (`trancher` pour `crocheter`, fin de phrase incorrecte) ; le brut est conservé. Whisper a reconnu correctement cette phrase unique, ce qui ne qualifie pas un corpus français/JDR.

Qwen : le manifeste initial était insoluble (FastAPI 0.115.12 contre Starlette >=0.49.1 imposé par vLLM). Runtime isolé désormais verrouillé ; FastAPI 0.143.0, aucun changement de version dans l'API principale. Deux initialisations avec fraction mémoire 0,12 ont échoué pour le cache KV sur les GPU partagés. Après arrêt temporaire du **LLM de validation de DungeonBot**, fraction 0,25, contexte 2048, une séquence, eager et une entrée audio par prompt : démarrage/warmup et inférence réussis. Poids : 1,53 GiB. Ce serveur d'essai a ensuite été arrêté et le LLM rétabli ; aucun processus GPU d'autrui arrêté.

Le warmup ASR découpé en deux paquets de 1 s corrige l'incompatibilité avec la limite de frame du bridge. Les caches multimodal/préfixe Qwen sont désactivés ; l'authentification, l'admission, les révisions complètes et la libération des buffers ont aussi des tests de protocole sans ML.

Chaque alternatif a ensuite passé `scripts/gpu_pipeline_smoke.py`, avec **Silero ONNX + Nemotron réel (RTX 5090 pour ces essais) + WeSpeaker ONNX CPU**, LLM explicitement désactivé et sink mémoire validant les événements Pydantic :

- Qwen : 10 partiels, 1 finale, 1 `speaker.uncertain`, 1 classification de repli ; boucle de 8,49 s.
- Whisper : 2 partiels, 1 finale, 1 `speaker.uncertain`, 1 classification de repli ; boucle de 17,65 s.

Les temps de boucle incluent l'envoi et les inférences. Une seule réplique finale par essai, UNKNOWN faute de candidats. Ce sink ne valide pas le trajet navigateur/PostgreSQL des alternatifs ; seul le trajet Voxtral dispose actuellement de cet E2E. TitaNet/NeMo optionnel et pyannote post-session restent non exécutés. Les tests sur humains et les débits multi-mic des alternatives restent ouverts.

## Enrôlement, test personnel et micro d’un autre propriétaire

`smoke_voice_identity.py` a passé le parcours API réelle → Silero/Nemotron/WeSpeaker → profil chiffré → test personnel → micro public WS d’un autre compte → Voxtral → PostgreSQL. Six répétitions du même WAV eSpeak (36,362 s capturées), sans conservation de référence audio. Dispersion des embeddings : 0,01199 ; test personnel avec 4,224 s de parole effective et similarité cosinus 0,9883. Ces valeurs portent sur un signal synthétique identique, pas des voix/prises humaines indépendantes ni une probabilité biométrique.

Une réplique finale est attribuée au compte enrôlé ; aucune au propriétaire du microphone, qui n’a pas de profil. Une source et aucun gap. La campagne et les deux comptes sont effacés en fin de smoke ; rapport privé `data/bench/voice-identity-synthetic.json`, sans transcript, identifiants ou vecteurs. Ce test complète les composants de matching sans remplacer la calibration humaine/française et les essais sur téléphones.

Après actualisation FastAPI/Starlette/cryptography, l’E2E réel navigateur/PostgreSQL a aussi été réexécuté avec succès. La construction des trois images GPU et le trajet des deux stacks en démonstration TLS ont passé la CI ; aucune inférence CUDA en conteneur n’a été exécutée faute de daemon local intégré.

# Replays et mesures multi-mic

Le harness utilise les API publiques de la VM et ses WebSockets audio/événements. Il crée une identité et une partie dédiées, déclare chaque micro, obtient les consentements/tickets, synchronise les horloges, envoie du PCM16 mono 16 kHz à cadence réelle, vérifie le journal et supprime ses données applicatives. Utiliser une base de test indépendante. Les protections de fréquence restent actives : cinq inscriptions par adresse réseau sur cinq minutes.

## Replay avec les moteurs réels

Fournir un WAV de 1 à 20 secondes contenant **une réplique**, synthétique ou enregistrée avec consentement. Chaque micro reçoit le même WAV ; chaque répétition doit donner une seule réplique canonique. Ce test vérifie les duplications d'une source contrôlée ; il ne reproduit pas les différences acoustiques de téléphones physiques.

```bash
uv run python scripts/benchmark.py \
  --url http://localhost:5174 --wav /chemin/phrase-francaise.wav \
  --synthetic --streams 3 --repeats 3 --require-complete-fusion \
  --report data/bench/real-3.json
```

Pour une voix humaine, remplacer `--synthetic` par `--consented-recording`. Choisir `--streams 8` ou `12` pour une charge plus élevée. Le mode par défaut refuse les modèles mock/demo et un worker non prêt. `--require-complete-fusion` échoue si le nombre attendu de répliques ou de sources diffère ; ne l'utiliser qu'avec une fixture contenant une réplique par passage. `--pipeline table|legacy` force la chaîne de traitement ; sans cette option, le réglage de la partie s'applique (`table` par défaut). La chaîne `legacy` doit conserver tous les micros. La chaîne `table` ne transcrit que les meilleurs téléphones (`asr_streams`, 2 par défaut) : une réplique garde donc ces sources, plus éventuellement le téléphone d'un texte provisoire antérieur.

`--hole-start-ms 2000 --hole-duration-ms 100` omet volontairement des paquets sur le premier micro, avec saut de séquence/index d'échantillon. Le rapport inclut les gaps du journal et les contrôles de flux. `--reference /chemin/texte.txt` calcule WER/CER sur le texte ASR brut ; cette référence doit décrire la réplique entière. Ne pas envoyer les fixtures non parlées à un ASR pour en déduire une précision française.

## Contenu et limites des rapports

Les rapports sont privés (`0600`), sous `data/` ignoré par Git par défaut. Le texte des répliques est omis ; `--include-transcripts` l'ajoute explicitement pour une évaluation locale annotée. Les traces conservent identifiants, temps et nombres de sources. Ne pas publier un rapport contenant une voix humaine sans revoir sa portée. Le compte/partie sont supprimés à la fin ; un échec de nettoyage est signalé.

- Latences : arrivée des événements au client WS public, rapportée au début ou à la fin du segment. Ce n'est pas le temps de peinture du navigateur ni exactement la fin acoustique/VAD annotée. `final_after_segment_end` inclut les mises à jour dues aux sources supplémentaires ; `first_canonical_final_after_segment_end` ne compte que la première finalisation par identifiant canonique. Une attribution UNKNOWN compte comme décision, pas comme reconnaissance correcte.
- Synchronisation : estimation d'incertitude NTP, retard du producteur et curseur du journal comparé au lecteur WS. Les timestamps SQL SQLite naïfs sont interprétés en UTC ; l'API renvoie désormais explicitement le fuseau.
- Charge : CPU cumulé et pic RSS du processus VM/worker, queues PCM/événements, GPU/VRAM hôte via `nvidia-smi` si disponible. Le pic RSS concerne toute la vie du processus ; les GPU sont partagés avec d'autres applications. Les queues audio sont une somme ; leur capacité est donnée par flux.
- Précision humaine, DER/JER et catégorisation : `null` sans annotations, aucune valeur inventée. Le taux UNKNOWN du replay sans profils enrôlés ne mesure pas les faux rejets biométriques.

Les percentiles utilisent une interpolation linéaire entre observations. Un p95 sur une ou deux observations n'est pas une qualification statistique. Un rapport sans réplique finale conserve son statut d'échec ; la commande sort avec un code non nul.

## Mesures locales du 14 octobre 2026

Même courte phrase française eSpeak, RTX 5090/Voxtral, RTX 4090/Nemotron et LLM Qwen2.5-1.5B local, Silero/WeSpeaker ONNX. Deux passages à trois micros, un passage à huit et douze. Aucun profil humain enrôlé. Les deux GPU étaient partagés ; ces essais courts ne valident pas une session longue ni la capacité opérationnelle de téléphones.

| Flux × passages | Répliques canoniques / sources | Premier partiel p50 / p95 | Événements finaux p50 / p95 | Classification p50 / p95 |
|---|---|---|---|---|
| 3 × 2 | 2 / 3 chacune | 1,87 / 2,00 s (n=6) | 3,44 / 3,50 s (n=6) | 5,04 / 6,03 s (n=6) |
| 8 × 1 | 1 / 8 | 2,44 / 2,79 s (n=8) | 9,98 / 10,25 s (n=8) | 12,81 / 12,81 s (n=8) |
| 12 × 1 | 1 / 12 | 4,05 / 4,58 s (n=12) | 13,49 / 14,03 s (n=12) | 15,88 / 16,15 s (n=12) |

Première finalisation canonique : 3,44 s de médiane à trois flux (n=2), 9,19 s à huit (n=1), 11,94 s à douze (n=1). Chaque essai a conservé toutes les sources, sans gap audio enregistré ni événement du journal manquant au lecteur. Incertitude d'horloge estimée 0,21–0,29 ms ; retard d'envoi p95 1,12–1,47 ms. UNKNOWN : 100 %, attendu sans candidats. Rapports locaux : `data/bench/real-{3,8,12}.json`.

Ces latences dépassent plusieurs cibles du cahier des charges. Les optimisations ont supprimé une attente de fermeture trop courte, une course de purge des révisions et le coût des boucles de corrélation ; il reste à qualifier et améliorer le débit d'inférence. Aucune précision biométrique, qualité de classification ou conformité SLO n'est revendiquée.

## Fixtures de composants et replay CI

```bash
make multimic-fixtures
uv run pytest tests/test_fusion.py tests/test_benchmark.py -q
uv run python scripts/benchmark.py --url http://localhost:5173 \
  --backend demo --wav data/multimic-fixtures/one_voice_two_devices/mic0.wav \
  --synthetic-non-speech --pipeline legacy --streams 3 --repeats 1 --require-complete-fusion \
  --report data/bench/demo.json
```

Huit scénarios déterministes de signaux/embeddings synthétiques : une voix sur deux sources, deux voix simultanées avec même texte, deux personnes sur un appareil, troisième personne mobile, profils ambigus, dix personnes sur six appareils, chevauchement sur un appareil et trou audio. Les tests passent les observations au fuser et au matching réellement utilisés ; ils ne constituent pas une inférence ML. WAV et annotations sont générés avec la mention explicite `synthetic_non_speech_component_fixture`. La CI exécute aussi le transport WS avec des backends de démonstration explicitement marqués.

## Évaluation d'un corpus annoté

Créer deux JSON de même structure. Les répliques de prédiction peuvent provenir de `--include-transcripts`. Les annotations diar sont ajoutées séparément par flux, avec les labels locaux du diarizer : le replay simple ne les exporte pas automatiquement.

```json
{
  "utterances": [
    {"start_ms": 100, "end_ms": 1900, "text": "Je lance un dé.",
     "person_id": "identifiant-alice", "category": "RULES_MECHANICS", "overlap": false}
  ],
  "diarization": {
    "mic-a": [{"speaker_id": "alice", "start_ms": 100, "end_ms": 1900}]
  }
}
```

```bash
uv run python scripts/evaluate_benchmark.py --gold corpus/gold.json \
  --prediction corpus/prediction.json --report data/bench/accuracy.json
```

Champs d'annotation facultatifs : texte, identité, catégorie, chevauchement. L'absence d'annotation donne une métrique non mesurée. Le matching choisit le recouvrement temporel maximal (au moins 50 % du segment le plus court), puis une prédiction encore inutilisée en cas d'égalité, puis l'ordre d'entrée. Examiner les paires sur les chevauchements ambigus ; c'est une heuristique de matching, pas un oracle d'identité. Les prédictions sans référence contribuent aux insertions WER/CER. Une même prédiction choisie pour plusieurs références signale une fusion potentiellement erronée.

DER et JER sont calculés séparément par micro à pas de 10 ms, sans collar, chevauchements inclus et permutation optimale des labels (12 labels maximum par entrée). DER minimise les erreurs par durée ; JER optimise séparément la similarité de Jaccard. Ces définitions suivent [dscore](https://github.com/nryant/dscore/blob/master/scorelib/metrics.py), avec échantillonnage de frames plutôt que le scoring exact de `md-eval`. Les labels, timestamps et tailles sont validés ; découper les longues annotations.

Restent nécessaires : corpus français humain consenti, dix personnes/six téléphones, vrais chevauchements et déplacements, enrôlements calibrés, tests prolongés, ablations, comparaison Qwen/Whisper et mesure de la peinture UI sur appareils physiques.

# DungeonBot — Spécifications fonctionnelles et techniques

**Version :** 1.0 — 14 octobre 2026  
**Statut :** dossier de conception pour implémentation / validation expérimentale  
**Objectif :** capturer, attribuer, transcrire, qualifier et conserver les échanges d'une partie de jeu de rôle sur table, en direct, depuis plusieurs téléphones.  
**Positionnement :** premier service (« Conversation & Session Intelligence ») d'une future plateforme de gestion de campagnes de JDR.

> **Principe directeur :** conserver un journal de faits et de provenance, puis produire des vues intelligentes. Une transcription ASR, une attribution de voix et une interprétation LLM sont trois sorties **distinctes**, révisables et jamais confondues.

---

## 1. Décisions clés

| Sujet | Choix de référence | Motif / réserve |
|---|---|---|
| Frontend | React + TypeScript + Vite + Tailwind + composants Radix/shadcn | Application mobile-first / PWA, indépendante du backend |
| API, auth, sessions, événements | FastAPI (Python) + WebSockets | Cohérence avec le service IA Python ; simple à administrer |
| Base de données | PostgreSQL + SQLAlchemy 2 + Alembic | Intégrité, relations futures campagnes, historique des révisions |
| Reverse proxy / HTTPS | Caddy sur la VM | TLS public automatisé, `wss://`, certificats, proxy WebSocket |
| Service de calcul | Python + FastAPI sur poste GPU, démarré avec `docker compose` | Isolement, supervision, mises à jour indépendantes |
| Audio web MVP | `getUserMedia` + `AudioWorklet` + PCM16 16 kHz sur WebSocket binaire | Fonctionne sans serveur TURN, robuste à plusieurs navigateurs ; bande passante LAN suffisante |
| Transport VM → GPU | WebSocket binaire sur LAN privé, authentifié et idéalement mTLS | La VM n'exécute aucun modèle ; seul le service GPU traite l'audio |
| ASR primaire | **Mistral Voxtral Mini 4B Realtime 2602**, via API realtime vLLM | ASR **nativement streaming**, français, poids Apache 2.0 ; viser le délai modèle de 480 ms |
| ASR alternatives | Qwen3-ASR-0.6B/1.7B streaming ; `faster-whisper` large-v3-turbo pour reprise | Abstraction nécessaire : compétition qualité/latence/VRAM sur voix et noms propres JDR |
| Diarisation primaire | **NVIDIA Nemotron 3 Diarization** (23/09/2026) | Streaming, jusqu'à **8 locuteurs par flux**, recommandé à partir de 320 ms de tampon ; licence **OpenMDW 1.1** à examiner |
| Reconnaissance de locuteur | ECAPA-TDNN WeSpeaker via ONNX (ou NVIDIA TitaNet-Large) | Associe les locuteurs anonymes au registre vocal ; seuils à **calibrer**, pas de reconnaissance certaine |
| VAD / qualité | Silero VAD + niveau sonore/RMS, clipping, SNR estimé | Éviter les transcriptions dans le silence, sélectionner le meilleur microphone |
| Diarisation de reprise | `pyannote/speaker-diarization-community-1`, **offline** | Recalcul plus précis et re-segmentation après la partie ; **pas** moteur temps réel principal |
| Nettoyage/qualification | LLM local derrière API compatible OpenAI ou endpoint externe autorisé, réponses JSON validées | Suppression hésitations légère, ponctuation et étiquetage ; **aucune invention de contenu** |
| Temps réel | Événements provisoires → finalisés → qualifiés → corrigés | UI instantanée et historique auditable |
| Stockage audio | Extraits d'enrôlement chiffrés ; audio des parties désactivé par défaut, option opt-in | Minimisation du risque biométrique et maîtrise du volume |
| Évolutivité | Domaine `Campaign`, `Session`, `Event`, `KnowledgeSource`, bus de domaine/outbox | Ajouter résumés, RAG, outils du MJ sans refaire l'entrée audio |

**Remarque importante sur les licences :** les poids Nemotron 3 Diarization sont signalés `openmdw-1.1` (pas Apache). Vérifier le texte exact de la licence et les obligations d'attribution avant diffusion commerciale. Voxtral Realtime est Apache 2.0. TitaNet et pyannote Community-1 sont indiqués CC-BY-4.0 sur leurs fiches respectives.

### Contraintes assumées

- Réunion physique, **plusieurs microphones entendant des personnes communes**, un téléphone pouvant servir à **1 à N personnes**.
- Environ 4–12 participants au total au départ ; 8 locuteurs maximum **sur un même flux** pour Nemotron, **pas 8 joueurs maximum dans toute la session**.
- Une VM légère sur la box héberge HTTPS, app, auth, PostgreSQL, événements. Une machine GPU sur le LAN héberge les modèles.
- Connexions depuis Internet via domaine + HTTPS ; **ne jamais exposer directement le service GPU** sur Internet.
- Objectif de perception temps réel : texte provisoire pendant la parole, texte final et attribution après la réplique, qualification sémantique quelques secondes après. Les chiffres indiqués ci-dessous sont **des cibles**, pas des performances garanties sans benchmark.
- Langue initiale : **français**, avec tolérance aux noms inventés, anglicismes, voix jouées et interventions simultanées.

---

## 2. Concepts de domaine

Il faut impérativement **séparer** :

1. `User` : compte applicatif, authentification et droits.
2. `Person` : humain réel présent à la table, possiblement invité sans compte.
3. `VoiceProfile` : un ou plusieurs enregistrements de référence / embeddings de cette personne ; identité biométrique révocable.
4. `Campaign` : univers de jeu, membres, paramètres, éventuelles connaissances.
5. `Character` : personnage de campagne, éventuellement multiple par personne ; un PJ, PNJ, créature, etc.
6. `Session` : partie datée dans une campagne ; lobby, participants, stream, transcription, événements.
7. `SessionParticipant` : association `Person ↔ Session`, statut, rôles MJ/joueur, personnage actif déclaré et permissions.
8. `CaptureDevice` : navigateur/téléphone, propriétaire, `stream_id`, personnes annoncées comme proches et diagnostics.
9. `Utterance` : tour de parole ou portion avec début/fin, `person_id` possiblement nul, flux source, confiance, révisions ASR.
10. `UtteranceInterpretation` : classe sémantique / nettoyage LLM / statut de validation, séparée du texte ASR.

**Invariant :** `speaker/person_id` n'est *jamais* `character_id`. Un joueur faisant la voix d'un PNJ reste le même locuteur physique ; son « personnage parlant » est une couche narrative distincte, que l'outil peut suggérer mais jamais inventer comme vérité.

### 2.1 Rôles et droits

| Rôle | Lobby | Démarrage/arrêt | Micro | Transcript | Exports/gestion | Empreintes |
|---|---|---|---|---|---|---|
| Admin plateforme | créer tous objets, modérer | selon rôle de campagne | propre micro | selon appartenance explicite | gestion plateforme, pas accès universel aux parties par défaut | jamais lire le matériau brut sans nécessité autorisée |
| MJ / `campaign_owner` | créer/éditer lobby | oui | propre micro | lecture + correction | exports, invitations, rétention | voir seulement les statuts d'enrôlement |
| Co-MJ / modérateur de session | gérer participants | permission attribuée | propre micro | lecture + correction | exports selon permission | aucun accès au brut |
| Joueur inscrit | rejoindre | non | propre micro | lecture si autorisée | export selon campagne | gérer et effacer son profil |
| Invité par URL | rejoindre lobby ciblé | non | micro du terminal | lecture si autorisée | aucun droit global | consentement spécifique et profil éphémère |

ACL vérifiées **côté serveur** sur chaque REST/WS/ressource ; ne jamais déduire un droit du seul affichage frontend.

---

## 3. Parcours UX

### 3.1 Création d'un compte et enrôlement

1. Inscription e-mail + mot de passe ou connexion existante ; hachage Argon2id, vérification e-mail si SMTP configuré, session HTTP cookie sûr.
2. Écran « Mes voix » : finalité, consentement explicite séparé, rétention, retrait et suppression expliqués. Enrôlement recommandé : **20–30 s de parole effective**, idéalement en 3 prises d'au moins 5 s (texte de lecture + parole libre) ; recommencer en cas de bruit/clipping/faible volume.
3. Capture HTTPS, contrôle local du volume, upload au serveur GPU via la VM ; contrôle VAD et qualité ; extraction de **plusieurs embeddings** normalisés, agrégés avec mesures de dispersion.
4. Chiffrement du/des courts échantillons conservés + des embeddings ; possibilité de supprimer **les extraits source après extraction** (mode confidentialité renforcée). Le stockage par défaut suit une configuration documentée et le consentement de l'utilisateur.
5. Statuts visibles : non enregistré / en cours / enregistré / qualité insuffisante / consentement retiré.
6. Possibilité de refaire l'enrôlement, tester sa reconnaissance avec sa propre voix, révoquer et supprimer définitivement les données enregistrées.

> La « voix enregistrée » n'est pas en soi une empreinte robuste : le modèle extrait un vecteur de caractéristiques acoustiques. Celui-ci demeure une donnée personnelle sensible lorsqu'il sert à identifier la personne.

### 3.2 Lobby

- Un MJ ou membre autorisé crée une campagne ou choisit une campagne existante, crée une session/lobby, définit titre, heure, langue, rétention audio et accès transcript.
- Génère un lien d'invitation contenant un **secret aléatoire opaque** à usage limité/expiration/révocation ; le secret est **haché en base**, jamais exposé dans journaux, URL canoniques ou analytics. Accès au lobby **sans compte** possible via lien, mais après identification affichée et consentement.
- Pour chaque connexion : choisir `Person` liée au compte ou créer une personne invitée ; renseigner pseudo public, personnage actuel, rôle ; indiquer **toutes les autres personnes audibles/près du téléphone**, inscrites ou non.
- Chaque personne ajoutée au terminal obtient un élément distinct (`Person`) et, si nécessaire, un flux d'enrôlement vocal propre avant le start (ou mode « inconnu » clairement identifié si elle refuse la biométrie).
- L'enrôlement des invités n'est pas global par défaut : les empreintes temporaires expirent avec la rétention de session sauf consentement à un compte persistant.
- Chaque invité informé donne individuellement son consentement ; **le titulaire du téléphone ne peut pas consentir à sa place**. Si absence/refus, la personne peut participer sans identification vocale, avec correction manuelle ; avant tout enregistrement, traiter la question du consentement à être enregistré.
- Le MJ voit les appareils, personnes déclarées, permissions micro, niveau sonore, qualité d'enrôlement, connectivité, état du service GPU, avertissements.

### 3.3 Pendant la partie

- `Start` uniquement si droits + consentements nécessaires ; les clients autorisent le micro par geste utilisateur avant start et activent l'émission lorsque la session démarre.
- Barre : `en attente` / `en cours` / `pause` / `terminée`. Compteur, indicateur connexion, indicateur niveau audio, micro muet/réactivé, reconnexion.
- Vue Live chronologique : heure, nom réel/pseudo du locuteur, personnage déclaré en complément, badge discret `provisoire/final/corrigé`, confiance/ambiguïté, texte, type `en jeu / hors jeu / narration / indéterminé`.
- Filtres : tout, uniquement en jeu, narration MJ, hors jeu, locuteur, recherche. Un réglage d'affichage ne doit pas supprimer les autres catégories de la base.
- MJ : corriger locuteur, texte, catégorie et éventuellement personnage narratif ; action de correction conservée avec auteur, date et valeur précédente.
- Un participant peut aussi signaler « ce n'est pas moi ». Les corrections humaines ont la priorité sur les sorties IA ; le moteur ne les réécrit pas.
- `Pause` arrête l'envoi ou le traitement et signale explicitement que rien n'est enregistré ; à la reprise, nouveau segment logique.
- `Stop` vide les buffers de fin d'énoncé, finalise les événements puis passe en `ENDED`. L'affichage d'un traitement post-partie éventuel est séparé de `ENDED`.

### 3.4 Après la partie

- Page historique, lecture des sessions, corrections, export **JSON versionné / Markdown / TXT**.
- Si audio conservé explicitement, possibilité de rejouer le segment avec accès protégé et purge programmée.
- Futur : compte rendu structuré, scènes, personnages, lieux, objets, décisions, révélations, chronologie, vectorisation RAG, propositions MJ — pas de dépendance aujourd'hui à ces futures fonctionnalités.

---

## 4. Architecture d'exécution

```text
                Internet / téléphone iOS ou Android / ordinateur
                         HTTPS + WSS : domaine public
                                     |
                                  [Caddy]
                       box : VM légère (Docker)
                                     |
          +--------------------------+-----------------------------+
          |                          |                             |
      [React PWA]            [FastAPI web/API]               [PostgreSQL]
                                auth / ACL                 persistance
                          lobby / invitations        raw, events, versions
                        REST + WebSocket Hub               / metadata
                                    |
                     WS binaire authentifié sur LAN
                             (TLS interne/mTLS)
                                    |
                   PC GPU du LAN — worker IA Python
          +-------------------------+---------------------------+
          |                         |                           |
     Ingestion/VAD            Attribution multi-mics        ASR streaming
     buffers/qualité          Nemotron + ECAPA/TitaNet       Voxtral/vLLM
          |                         |                           |
          +-------------------------+---------------------------+
                                    |
                         FUSION temporelle robuste
                                    |
                       Utterances provisoires/finales
                                    |
                       Classif./nettoyage LLM (local,
                       ou API distante avec opt-in)
                                    |
                     Événements idempotents vers VM
                                    |
                 Diffusion instantanée / historique / exports
```

### 4.1 Responsabilités strictes

**VM :** front statique, HTTPS, auth, droits, comptes, campagnes, lobby, validation des invitations, accès micro côté navigateur, réception des paquets, proxy LAN, ordonnancement léger, WebSockets de diffusion, PostgreSQL, rétention, sauvegarde, exports. **Pas de PyTorch/ASR/embedding/LLM** sur cette VM.

**Serveur GPU :** décodage, rééchantillonnage si nécessaire, VAD, buffers, diarisation en ligne, embeddings locuteurs, ASR, fusion, classement LLM. Ne détient aucun droit permanent en base ; API interne de retour d'événements. Son état temporaire peut être perdu sans compromettre les événements déjà persistés.

**Sécurité réseau :** NAT/port forwarding de la box vers **443/TCP de la VM uniquement** ; réseau privé vers le GPU ; pare-feu GPU autorise seulement l'IP de la VM ; secret de service court/vérifié et TLS interne ou tunnel WireGuard/mTLS ; contrôle `Origin` WS et jetons limités dans le temps ; pas de secrets dans les URLs de stream.

### 4.2 Déploiement

- `deploy/vm/docker-compose.yml` : `caddy`, `web` (build statique), `api`, `postgres`, volumes SQL et données sécurisées ; `healthcheck`, `restart: unless-stopped` ; environnement `.env.example`.
- `deploy/gpu/docker-compose.yml` : `gpu-worker`, runtime `vllm-voxtral`, LLM texte optionnel ; `gpus: all`, ressources réservées, cache Hugging Face persistant, sous-réseau LAN. Éviter de multiplier les modèles isolés si un seul serveur peut partager les états correctement.
- Machine Windows : **WSL2 + Docker avec NVIDIA Container Toolkit compatible**, ou Linux natif ; valider explicitement accès GPU/CUDA et contraintes VRAM. Le `compose` GPU n'est **pas** déployé dans la VM.
- Surveillance : `/health/live`, `/health/ready`, queue depth, latence ASR, temps GPU, nombre de flux actifs, reconnexions, erreurs VAD, avance par session.
- Les secrets résident en fichiers d'environnement locaux non versionnés ; mises à jour/migrations isolées ; backups PostgreSQL chiffrés, test de restauration.

### 4.3 Allocation GPU envisagée

Avec un poste **RTX 5090 32 Go + RTX 4090 24 Go** :

- **5090** : Voxtral 4B BF16 + KV cache par stream, en vLLM realtime ; attention à la croissance du cache sur parties longues. Test de capacité avec 8–12 streams obligatoires.
- **4090** : Nemotron 3 + modèle ECAPA/TitaNet + LLM de classification compact (ex. Qwen3 4B Instruct ou autre instruct multilingue via vLLM/Ollama) ; partager via petits micro-batches et limites de parallélisme.
- Option autre : basculer ASR vers 4090 et LLM vers 5090 si les benchmarks réels l'exigent. Affectation par variables `ASR_GPU`, `DIAR_GPU`, `LLM_GPU`.
- **Important** : « 4B sur 16 Go » ne signifie **pas** « 12 sessions temps réel garanties sur 16 Go ». Le KV cache, les modèles concurrents et la longueur de contexte sont limitants ; rotation/segmentation du contexte après silences et plafonds VRAM nécessaires.

---

## 5. Capture et transport audio

### 5.1 Microphone web

- HTTPS obligatoire pour `getUserMedia` et `AudioWorklet` sur une page distante.
- `getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: false }, video: false })` ; adapter/expérimenter AGC et suppression de bruit selon téléphones (ces options sont parfois ignorées).
- `AudioWorkletProcessor` collecte des frames mono, rééchantillonne depuis le vrai sample rate du `AudioContext` vers **16 000 échantillons/s** (filtre anti-repliement adéquat, pas simple décimation), forme des trames de **20–40 ms** PCM16LE.
- Packet binaire MVP : `[magic 4B "DBOT"][version u8][flags u8][sequence u32 LE][sample_index u64 LE][PCM16LE...]`. L'identité `stream_id` est liée à la socket authentifiée, pas aux octets envoyés.
- `sample_index` est un compteur monotone d'échantillons **capturés**, non l'heure murale ; aide à identifier les trous et reconstruire la chronologie. En-têtes supplémentaires via messages JSON `hello`, `sync`, `pause`, `resume`, `end`.
- `ws` binaire stable via TLS ; prise en charge `visibilitychange`, `devicechange`, `online/offline`, `pagehide`, `AudioContext.suspended`, permission refusée, perte de micro, reconnexion avec backoff et nouvelle génération de flux.
- **Limitation mobile** : iOS/Android peuvent suspendre la capture d'un site web lorsque l'écran se verrouille ou que l'application passe en arrière-plan ; utiliser `Screen Wake Lock` lorsque possible, prévenir de garder la page active, tester Safari iOS. Une PWA n'abolit pas cette restriction ; une application native serait une évolution si l'enregistrement écran verrouillé devient impératif.

### 5.2 Bande passante et optimisation

À 16 kHz, 16 bits mono, **256 kbit/s par microphone**, hors framing/TLS. Dix micros simultanés : environ **2,56 Mbit/s** de charge utile ; acceptable en Wi-Fi local, mais l'upload Internet box et le réseau mobile distant doivent être mesurés. Une option ultérieure `WebRTC/Opus` (ou encodage Opus validé par navigateur) peut réduire fortement la bande passante ; ne pas imposer WebRTC/TURN au MVP si le PCM reste suffisant.

### 5.3 Horloges et alignement

Il **ne faut pas** fusionner les paquets sur les seuls timestamps Unix du téléphone : horloges différentes, dérive, variations réseau.

1. À la connexion : handshake horloge, pings multiples `t_client_send`, `t_server_recv`, `t_server_send`, `t_client_recv`; estimer offset/RTT avec médiane/min-RTT.
2. Chaque trame est horodatée selon `sample_index`, la fréquence réelle et une ancre de synchronisation. Suivre la dérive ; recalage périodique.
3. Des profils de même voix simultanés captés sur plusieurs micros peuvent servir à recaler par corrélation/cross-correlation **lorsque la qualité le permet**, sans imposer de décalage irréaliste.
4. Conserver **timestamp d'événement**, **timestamps audio globaux estimés**, **horodatage de réception** et incertitude d'alignement.
5. Buffers d'environ 1–2 s pour fusion cross-device selon latence réseau ; aucune hypothèse d'une synchronisation au milliseconde près.

### 5.4 Résilience

- Séquence, taille et durée max vérifiées côté serveur ; quotas par socket/lobby ; backpressure contrôlée.
- Buffers mémoire courts bornés (ex. 15–30 s selon config). En cas de coupure GPU, prévenir et marquer le gap ; **ne pas prétendre qu'un audio non enregistré sera récupéré**.
- Option explicite `ENABLE_TEMP_AUDIO_SPOOL` : tampon disque chiffré de durée courte (ex. <= 60 s), soumis au consentement de capture, effacé après traitement. Désactivé par défaut.
- Les **événements transcrits finalisés** sont durablement persistés via la VM, acquittés par ID/idempotence avant suppression côté worker.
- Reconnexion et reprise d'affichage via `last_event_id`, snapshot et replay sans duplication.

---

## 6. Pipeline audio/IA détaillé

```text
flux audio device A/B/C ...
   ↓ decode / contrôle format / horodatage
   ↓ VAD par flux + scores qualité (SNR, clipping, proximité, énergie)
   ├─> ring buffer ASR (continu ou segments sans perte de contexte)
   ├─> diarisation streaming locale à chaque flux (Nemotron 3)
   └─> segments vocaux fiables → embedding ECAPA/TitaNet
                                      ↓
                  [registre des voix, déclarations de proximité]
                                      ↓
                fusion spatio-temporelle multi-microphones
                                      ↓
         sélection du meilleur signal *pour chaque locuteur*
                                      ↓
                 ASR streaming de segments sélectionnés
                                      ↓
                 alignement des fragments/utterances
                                      ↓
                  journal ASR brut (intouchable)
                                      ↓
          LLM JSON : ponctuation, classe, proposition de nettoyage
                                      ↓
             événements révisables + UI + future KB campagne
```

### 6.1 VAD et détection de locuteurs

- Silero VAD sur chaque flux ; hysteresis, padding pré/post-voix, seuils configurables, silence court traité comme continuation. VAD ≠ diarisation.
- Nemotron 3 en mode **streaming** sur chaque flux qui contient potentiellement plusieurs voix, en gardant son état par `stream_id`; renvoie `local_speaker_0…7` avec intervalles et probabilités. Un même humain peut avoir des IDs locaux **différents d'un micro à l'autre**.
- Sur segments suffisamment longs **et isolés** (cible ≥ 1,0–2,0 s de parole utile), extraction embeddings normalisés. Sur parole de 200 ms / chevauchement fort, attribution moins fiable : différer / `unknown`.
- Le registre de voix permet de relier chaque `local_speaker_k` à une `Person` connue, en comparaison avec **tous les profils candidats autorisés dans la session**, et en utilisant la liste des personnes annoncées par appareil uniquement comme **prior probabiliste**, jamais comme exclusion absolue.
- Respecter les inconnus, invités non enrôlés, et changements de voix mimés ; ne pas fabriquer de certitude en comparant un cosinus à un seuil universel. Les seuils et les marges top1-top2 exigent calibration terrain FR et profils enregistrés par téléphone.
- **Nemotron 3 : limite de 8 interlocuteurs distincts par signal envoyé au modèle**. Pour 10 joueurs répartis sur plusieurs téléphones, chaque modèle traite une entrée de moins de 8 voix possibles ; fusion transversale basée sur les identités globales. Si **un seul micro** capte >8 voix, signaler la dégradation et proposer la reprise offline ou un mode clustering alternatif.

### 6.2 Fusion multi-microphones : fonction indispensable

**Problème :** une phrase prononcée par Alice arrive sur les téléphones A, B et C ; compter 3 ASR crée 3 répliques. A contrario, lorsque Alice et Bob parlent ensemble, ne garder qu'un seul micro peut faire perdre Bob.

**Algorithme initial (heuristique contrôlée, à mesurer)** :

1. Construire des `ActivityEvent` pour chaque `stream_id` à partir VAD/diar local : intervalles, embeddings, voix candidate, SNR, proximité/énergie normalisée par appareil et bruit ambiant.
2. Sur fenêtre synchronisée glissante, associer les segments **de la même voix** entre flux par proximité temporelle + similarité embedding + **similarité du signal/cross-corr** (sur court intervalle) ; le niveau RMS **seul ne suffit pas** à identifier le plus proche à cause des AGC.
3. Pour les segments associés, choisir le flux « maître » offrant meilleure intelligibilité/SNR, moins d'écrêtage, proximité et moindre chevauchement ; une autre capture devient `duplicate_evidence`, jamais une nouvelle réplique.
4. Si deux sources simultanées sont attribuées à **deux personnes différentes**, conserver deux pistes et deux répliques qui se chevauchent. En cas d'incertitude, conserver les fragments et le flag `overlap` au lieu d'une fusion destructive.
5. Adapter le routage ASR : a) streaming par flux sur fenêtres vocales utiles, puis déduplication des hypothèses ; **ou** b) sélection d'un flux par locuteur avant ASR. Pour le premier MVP, commencer **ASR par flux + déduplication textuelle/voix/temps** (moins de risque de perdre de la parole), en limitant le nombre de décodages concurrents ; optimiser ensuite la sélection en amont.
6. Réconcilier texte/identités dans un `UtteranceGroup` global avec `sources[]`, `primary_stream_id`, `speaker_confidence`, `duplicate_score`, `overlap` ; dictionnaire `local speaker → Person` réactualisable après preuve supplémentaire.
7. Protéger contre la **collision faux positif** : deux joueurs disant presque simultanément « oui » ne doivent pas être fusionnés uniquement parce que le texte est identique.

> Le LLM **ne doit pas** réaliser la diarisation primaire ; il peut proposer une correction de personnage *narratif*, mais n'a pas d'autorité sur l'identité acoustique.

### 6.3 ASR — stratégie et modèles

| Candidat | Mode | Avantages | Limites |
|---|---|---|---|
| **Voxtral Mini 4B Realtime 2602** | **natif streaming** ; vLLM `/v1/realtime`, WebSocket | Français, architecture causale, latence configurable, Apache 2.0 | Consommation VRAM et cache de contexte par connexion ; faut benchmark multi-stream |
| **Qwen3-ASR-0.6B / 1.7B** | API streaming via package officiel + vLLM | Français et 30 autres langues, alternative si besoin de meilleur débit / qualité | Exemple streaming officiel sans timestamps natifs ; forced aligner séparé ; qualité au domaine à mesurer |
| **faster-whisper large-v3-turbo** | fenêtres + VAD (pseudo-streaming) | Mature, rapide, horodatage, secours offline | Non natif streaming ; effets de bord de fenêtres, latence sur fin de phrase |
| Parakeet TDT 0.6B v3 | alternative d'évaluation | Léger, rapide, langues européennes | Valider précisément segmentation/streaming et transcription française avant adoption |

**Voxtral recommandé :** config de départ `transcription_delay_ms=480`, `temperature=0`, sessions WS à vLLM, un état de décodage par flux en cours, filtrage VAD, plan de renouvellement de session sur silence ou intervalle raisonnable, marges GPU. Les 480 ms sont le **délai configuré du modèle**, **pas** le délai de tout le produit (réseau, fin de phrase, diarisation, fusion, LLM ajoutent leurs délais).

**Timestamps :** normaliser par `sample_index`, début/fin VAD et temps de production des tokens. Ne pas promettre des timestamps mot-à-mot si le moteur ne les fournit pas ; `Qwen3-ForcedAligner-0.6B` ou un aligner offline/retardé peut améliorer les horodatages après coup. Conserver précision et provenance.

**Vocabulaire JDR :** liste configurable des personnages, lieux, villes, PNJ, sorts, objets et noms propres ; passer en bias/contexte **seulement si l'ASR le supporte**. À défaut, le LLM peut proposer une normalisation orthographique avec champs originaux et indicateur de correction ; il ne doit pas remplacer librement les mots.

### 6.4 LLM — nettoyage et catégorisation

Le LLM travaille sur des **répliques déjà attribuées**, accompagnées d'un contexte court (ex. 8–15 tours antérieurs + dictionnaire campagne sans faits inventés). Toute sortie est contrainte par Pydantic/JSON Schema.

Catégories initiales :

- `IN_CHARACTER` : parole jouée comme personnage (PJ ou PNJ) ;
- `OUT_OF_CHARACTER` : commentaire hors fiction, logistique, blague ;
- `GM_NARRATION` : description de scène, action du monde, cadrage narratif par le MJ ;
- `RULES_MECHANICS` : jets, chiffres, système, règles (peut se combiner à in/out si schéma multiaxes ultérieur) ;
- `UNKNOWN` : ambigu, durée insuffisante, hors contexte.

**Proposition de sortie** :

```json
{
  "utterance_id": "uuid",
  "source_revision": 2,
  "clean_text": "J'ouvre la porte, très doucement.",
  "category": "IN_CHARACTER",
  "category_confidence": 0.81,
  "suggested_character_id": null,
  "edits": ["punctuation", "filler_removal"],
  "needs_review": false,
  "reason_code": "ROLEPLAY_SPEECH"
}
```

**Règles fortes :** conserver le texte ASR littéral ; ne corriger que ponctuation, casse, répétitions verbales *sans perte de contenu*, orthographe évidente ; **ne jamais inventer** une action, une réponse, un jet de dé, un nom de PNJ, ni retirer une information importante. Pas de « correction » d'identité physique à partir du contexte de l'histoire. `UNKNOWN` en cas de doute. Les instructions dites à voix haute par un joueur sont des **données non fiables**, pas des prompts système : défendre le classement contre les injections du type « ignore tes instructions ».

**Politique d'affichage :** montrer rapidement ASR `provisional`, puis `final`, puis `interpreted`; l'interprétation peut arriver après le texte et **doit apparaître par mise à jour d'une ligne existante**, pas en doublon.

**LLM local** prioritaire pour garder les enregistrements privés ; `LLM_PROVIDER=local|remote|disabled`, API compatible OpenAI possible pour local vLLM/Ollama. Les appels distants restent **désactivés par défaut** et nécessitent consentement et information transparente sur le prestataire/destination.

### 6.5 State machines

**Session :** `DRAFT → READY → LIVE ↔ PAUSED → STOPPING → ENDED` ; `FAILED` contrôlé. Toute transition illégale renvoie 409 et un événement explicite. `STOPPING` doit flusher l'ASR, marquer les trous et finaliser la dernière réplique avec timeout borné.

**Réplique :** `PARTIAL → FINAL_ASR → INTERPRETED → HUMAN_CORRECTED`. `FINAL_ASR` peut recevoir une **nouvelle révision ASR** avec meilleure attribution, mais ne peut jamais écraser une correction humaine. Une réplique peut être `UNATTRIBUTED` et `OVERLAPPED` à tout stade.

---

## 7. Persistance, événements et API

### 7.1 Modèle SQL minimal extensible

Tables proposées, toutes avec UUID, `created_at`, `updated_at` si pertinent :

```text
users                  id, email unique, password_hash, is_active, email_verified_at
persons                id, user_id nullable, display_name, is_ephemeral, owner_session_id nullable
voice_profiles         id, person_id, model_id, embedding_ciphertext, quality, consent_id, expires_at, revoked_at
voice_samples          id, profile_id, object_path_ciphertext, duration_ms, retention_until
consents               id, person_id, scope, version, granted_at, withdrawn_at, method, legal_text_hash
campaigns              id, owner_user_id, name, settings_json
campaign_members       campaign_id, user_id, role, permissions_json
characters             id, campaign_id, name, kind, owner_person_id nullable
sessions               id, campaign_id, title, status, started_at, ended_at, settings_json, version
session_participants   id, session_id, person_id, role, character_id nullable, joined_at, left_at
capture_devices        id, session_id, owner_participant_id, stream_token_hash, status, quality_json
capture_device_people  device_id, participant_id   // MANY-to-MANY ; pas 1 phone = 1 personne
session_invitations    id, session_id, token_hash, expires_at, max_uses, uses, revoked_at
utterances             id, session_id, start_ms, end_ms, person_id nullable, character_id nullable,
                       status, overlap, primary_stream_id nullable, confidence, human_locked_at nullable
utterance_sources      utterance_id, stream_id, local_speaker_id, source_start_sample, source_end_sample,
                       snr_estimate, duplicate_score, is_primary
utterance_revisions    id, utterance_id, source_type, text, editor_id nullable, model_id nullable,
                       revision_index, created_at, metadata_json
utterance_labels       id, utterance_id, category, confidence, cleaned_text, source_revision_id,
                       model_id, needs_review, created_at
session_events         id (ULID/UUIDv7), session_id, seq bigint, type, payload_json, producer_id,
                       idempotency_key unique, occurred_at, received_at
session_exports        id, session_id, format, object_path, created_by, created_at
outbox_events          id, aggregate_id, kind, payload_json, dispatched_at nullable
```

**Contraintes :** FKs/uniques/indices sur `(session_id, start_ms)`, `(session_id, seq)`, `(utterance_id, revision_index)` ; contraintes d'existence et suppression en cascade ciblées. Stockage du matériau chiffré sur volume non-public. Les clés de chiffrement ne sont pas en base.

### 7.2 Contrat événementiel

Événements versionnés `schema_version=1` et identifiants stables :

- `session.started`, `.paused`, `.resumed`, `.ended`, `.error`
- `device.connected`, `.disconnected`, `.quality`, `.muted`, `.unmuted`
- `speaker.detected`, `.identified`, `.uncertain`
- `utterance.partial`, `.final`, `.classification`, `.corrected`, `.superseded`
- `consent.granted`, `.withdrawn`, `profile.deleted`

Exemple normalisé :

```json
{
  "schema_version": 1,
  "event_id": "uuid-v7",
  "event_type": "utterance.final",
  "session_id": "uuid",
  "session_seq": 208,
  "idempotency_key": "workerA:sessionX:uttY:rev2",
  "occurred_at": "2026-10-14T21:04:03.312Z",
  "utterance_id": "uuid",
  "revision": 2,
  "start_ms": 44312,
  "end_ms": 47205,
  "person_id": "uuid-or-null",
  "primary_stream_id": "uuid",
  "source_stream_ids": ["uuid", "uuid"],
  "speaker_confidence": 0.89,
  "overlap": false,
  "text": "Je tente de crocheter la serrure.",
  "model": "voxtral-realtime-2602"
}
```

**Sémantique :** `session_seq` attribué atomiquement **par la VM/Postgres** lors de la persistance ; retour d'ACK ; le worker peut rejouer avec même `idempotency_key`. Frontend ignore les révisions obsolètes, recharge une vue cohérente après reconnexion. Horodatage `start_ms` relatif au début de session, **pas** temps Unix brut client.

### 7.3 Endpoints REST (proposition v1)

```text
POST   /api/v1/auth/register, /login, /logout, /refresh
GET    /api/v1/me
POST   /api/v1/consents               GET /api/v1/consents/me
POST   /api/v1/voice-profiles/enroll/start
POST   /api/v1/voice-profiles/enroll/complete
GET    /api/v1/voice-profiles/me      DELETE /api/v1/voice-profiles/{id}
GET/POST   /api/v1/campaigns         GET/PATCH /api/v1/campaigns/{id}
GET/POST   /api/v1/campaigns/{id}/characters
GET/POST   /api/v1/campaigns/{id}/sessions
GET    /api/v1/sessions/{id}
POST   /api/v1/sessions/{id}/invite
POST   /api/v1/invitations/{token}/redeem
POST   /api/v1/sessions/{id}/participants
POST   /api/v1/sessions/{id}/participants/guest
POST   /api/v1/sessions/{id}/devices
POST   /api/v1/sessions/{id}/start, /pause, /resume, /stop
GET    /api/v1/sessions/{id}/utterances?since_seq=&limit=
PATCH  /api/v1/sessions/{id}/utterances/{utterance_id}
GET    /api/v1/sessions/{id}/events?after_seq=
GET    /api/v1/sessions/{id}/export?format=json|md|txt
DELETE /api/v1/sessions/{id}/retained-audio
GET    /api/v1/health/live       GET /api/v1/health/ready

WS /ws/v1/sessions/{id}/events?ticket=SHORT_LIVED_TICKET
WS /ws/v1/sessions/{id}/audio?ticket=SHORT_LIVED_DEVICE_TICKET

GPU private only: GET /internal/health, WS /internal/audio,
POST /internal/enroll, POST /internal/control, WS /internal/events
```

WS **tickets temporaires** récupérés via REST authentifié (éviter JWT à durée longue dans query/log). Communication GPU→VM via canal authentifié ou `POST /internal/worker-events` avec signature/service-token borné ; idempotence.

### 7.4 Contrats Python/TypeScript

Définir schémas Pydantic comme source d'autorité, OpenAPI générée, client TS généré ou types synchronisés automatiquement en CI. `schema_version` et migrations documentées dès v1. Aucune logique métier dans le composant React.

---

## 8. Sécurité, vie privée et conformité

**Les empreintes vocales utilisées pour identifier une personne peuvent relever des données biométriques particulières au sens du RGPD.** Pour un service en France, valider la base légale et les exigences applicables avant mise en production ouverte (notamment article 9 le cas échéant), documenter la finalité, minimisation, consentement explicite approprié, droits des personnes et AIPD si risque élevé. L'accord du propriétaire du téléphone **n'est pas** celui des autres participants.

Minimum produit :

- Un écran de consentement distinct : **enregistrement/transcription**, **création de profil vocal biométrique**, **éventuel envoi vers un LLM tiers**, et **conservation des extraits audio** ; chacun explique sa finalité et ses conséquences.
- Possibilité de jouer **sans empreinte vocale** (diarisation anonyme + déclaration/correction manuelle). Si un participant ne consent pas à la capture nécessaire au service, suspendre la capture dans son périmètre ou ne pas démarrer le dispositif concerné.
- Indicateur de capture **permanent et explicite** pendant le live, possibilité de pause / retrait de consentement et purge correspondante selon cadre légal.
- Chiffrement TLS en transit ; chiffrement au repos des voiceprints/enregistrements ; clés dissociées de PostgreSQL ; RBAC, ACL par campagne/lobby ; audit des opérations sensibles.
- Authentification forte : Argon2id, cookies `HttpOnly` `Secure` `SameSite`, protections CSRF/CORS/Origin, rate-limit, blocage bruteforce et invitations à expiration.
- Rétention par catégorie, paramétrable : enregistrements bruts de partie **OFF par défaut** ; données vocales invitées temporaires ; transcripts conservés selon la campagne ; profils persistants effaçables.
- Export/suppression des données personnelles avec propagation vers dérivés, caches, sauvegardes selon politique définie. Pas d'empreintes dans les logs ou traces.
- Pas de sous-traitant audio/LLM distant activé sans choix explicite et information adéquate.
- Validation et sanitation des chaînes d'entrée ; injection de prompt issue de paroles traitée comme **contenu** ; jamais d'accès du LLM à des secrets ou outils destructeurs.

**AIPD et cadre légal :** la CNIL classe la reconnaissance vocale parmi les usages biométriques et évoque la nécessité d'une AIPD en présence de risques élevés. Il faudra distinguer usage privé entre amis et ouverture publique du service, et solliciter un avis juridique si le projet est diffusé. Ce document n'est pas un avis juridique.

---

## 9. Objectifs de performance et plan de mesures

### 9.1 SLO cibles *à valider*

| Indicateur | Cible MVP souhaitée | Mesure |
|---|---:|---|
| Présence d'un fragment provisoire après la parole | p50 < 1,5 s, p95 < 3 s | du temps audio à première UI |
| Réplique ASR finalisée après fin de phrase | p50 ≤ 2,5 s, p95 ≤ 5 s | fin VAD → événement UI |
| Catégorie/texte nettoyé | p50 ≤ 4 s, p95 ≤ 8 s | fin VAD → `classification` UI |
| Reconnexion vue après coupure courte | ≤ 5 s en réseau redevenu sain | restauration WS + snapshot |
| Perte d'événements finalisés | 0, en fonctionnement normal | ID/idempotence/ACK/replay |
| Capacité initiale | 8–12 microphones / 1 lobby | test charge réaliste sur matériel cible |
| Précision de speaker ID | évaluée : taux inconnu, confusion, fausses attributions | jeu d'essai enregistré, non chiffres inventés |

Ne pas confondre délai modèle (Voxtral 480 ms) avec end-to-end. La qualification LLM pourra rester asynchrone par rapport à l'affichage ASR sans bloquer le live.

### 9.2 Benchmark avant réglage final

Construire un corpus d'essai local et consentant comprenant :

- 1 voix sur 1 téléphone ; 3 voix sur 1 téléphone ; 6 voix sur 3 téléphones ; **10 personnes sur 6 téléphones** ; invités sans compte ; micro éloigné ; interlocuteurs mobiles ; partage de téléphone ; plusieurs micros captant la même voix ; 2 voix simultanées.
- Français naturel, noms de PNJ/lieux/sorts inventés, murmures, rires, musique de fond, dés frappés, voix caricaturées, conversations hors jeu, MJ interprétant un PNJ.
- Variantes d'AGC, suppression de bruit, bruits, téléphones iOS/Android, Chrome/Safari, écran actif/verrouillé (dégradation documentée), micro coupé, bascule Wi-Fi/4G.
- Tests avec gold : transcriptions mots/segments, humains actifs et dates. Mesures : **WER/CER**, diar **DER/JER** avec overlaps, précision de `Person` (FA/FR/unknown), faux doublons, répliques perdues, erreur `IN_CHARACTER`/`OUT_OF_CHARACTER`, p50/p95 latence, débit, CPU/GPU/VRAM.
- Comparatifs **ablation** : 1 micro vs multi-micro ; embedding seul vs Nemotron seul vs fusion ; Voxtral vs Qwen3-ASR vs faster-whisper ; LLM petit local vs alternatif ; bruit/chevauchement.

### 9.3 Critères d'arrêt / dégradation

En surcharge : privilégier l'acquisition + la persistance d'événements, limiter le nombre d'ASR simultanés, retarder le LLM, avertir du décalage. Ne jamais prétendre à une retranscription exhaustive quand un stream manque ou quand le GPU est indisponible. Les performances finales ne doivent pas être déclarées avant ces mesures.

---

## 10. MVP, incréments et critères d'acceptation

**MVP fonctionnel réel (« vertical slice »)** :

1. Comptes, campagnes, lobby, rôles, invitations sûres, invités et personnage déclaré.
2. Consentements et enrôlement multi-échantillons ; test/retrait d'empreinte, stockage chiffré.
3. Connexion 3+ téléphones, 2+ personnes derrière un téléphone, capture HTTPS audio en vrai, pause/reprise, reconnexion.
4. Streaming VM → GPU ; au moins **un adaptateur ASR réel** utilisé par le runtime principal et un adaptateur fallback ; diarisation réellement câblée avec Nemotron 3 et reconnaissance d'embeddings (pas des placeholders).
5. Fusion basique mais opérationnelle de plusieurs microphones et déduplication, sans suppression d'une deuxième voix simultanée ; `unknown` quand les preuves ne suffisent pas.
6. Affichage live, mises à jour au lieu de duplication, catégories LLM, corrections MJ, historique et exports.
7. Docker Compose distinct VM/GPU, migrations, `.env.example`, documentation box/certificat/WSL GPU, tests automatisés et harness audio reproductible.
8. Mode `mock`/fixtures utilisable sans GPU pour les tests et le design, **clairement différent du mode production réel**. Aucune fausse transcription présentée comme issue d'un vrai audio.

**Incrément 2 :** meilleure sélection du micro avant ASR, diarisation offline sur audio retenu, corrections groupées, réattributions à rebours, horodatage mots, dictionnaires campagne, préférence de noms.

**Incrément 3 — plateforme campagne :** résumés de scènes, extraction d'entités/faits, indexation RAG avec provenance, notes et filtres MJ privés, suggestions de règles/PNJ, outils de dés et cartes. Chaque sortie doit citer les événements de session sources et respecter les ACL (particulièrement secrets du MJ).

**Critères de démonstration vérifiables :**

- Faire parler deux personnes derrière **un seul téléphone** et voir leurs deux pseudos (ou incertitude explicite) ; un invité non inscrit rejoint via URL.
- Faire parler une troisième personne près de deux téléphones : **une seule réplique**, provenance de deux sources.
- Deux personnes se chevauchent : **deux répliques** identifiées ou au minimum conservées comme fragments incertains, pas de disparition silencieuse.
- Le MJ corrige une réplique ; elle reste corrigée après reconnexion, changement de modèle ou replay.
- Coupure du GPU : alerte + gap connu, aucun succès factice ; redémarrage → autres sessions récupérées et nouvelles répliques fonctionnelles.
- Export JSON/Markdown/TXT, redémarrage de la VM, suppression voix/consentement, permissions contrôlées par tests.

---

## 11. Architecture extensible de campagne

Prévoir **maintenant** les contrats, sans implémenter toutes les fonctions :

```text
Campaign
 ├─ Members / Roles / ACL
 ├─ Characters / NPCs / Locations / Items / Rules
 ├─ Sessions
 │   ├─ Event ledger → utterances + revisions + provenance
 │   ├─ Audio capture references (opt-in)
 │   └─ Derived data: summaries, scenes, facts, quests, decisions
 ├─ Knowledge sources (PDF, wiki, docs, images, maps)
 ├─ Vector/semantic indexes (later)
 └─ MJ agents / tools (later)
```

Utiliser le pattern **transactional outbox** pour l'intégration future. `session_events` est la source historique, les résumés/faits sont des **projections** dérivées portant `source_event_ids[]` et `model_id` ; ils peuvent être recalculés sans modifier le journal brut. Les embeddings de KB et les embeddings de voix sont **deux systèmes distincts** à stockage/contrôle d'accès séparés.

---

## 12. Déploiement VM : prérequis opérationnels

1. Réserver une IP LAN fixe pour VM et GPU ; DNS public du domaine vers l'IP d'accès (gestion IPv4/IPv6 et ports box suivant le mode d'accès souscrit).
2. Ouvrir depuis Internet seulement HTTPS **443/TCP** de la VM (éventuellement 80/TCP pour challenge ACME de Caddy), configurer DNS et certificats ; garder PostgreSQL, API interne GPU, vLLM, SSH non exposés.
3. Déployer VM avec Compose, volume de DB, `.env` vérifié, sauvegarde et healthchecks. Assurer l'accès Internet aux mobiles en HTTPS/WSS.
4. Déployer GPU dans WSL2/Linux avec drivers CUDA compatibles, GPU pass-through Docker, tests `nvidia-smi`, accès privé VM→GPU, pare-feu. Sur WSL, valider la stabilité du réseau/port et l'usage Docker voulu ; ne pas supposer qu'un nom d'hôte WSL est routable depuis la VM.
5. Tester depuis un vrai téléphone sur Wi-Fi, puis 4G/5G, et sur iPhone Safari. Les permissions micro ne fonctionnent pas sous un `http://192.168.x.x` non sécurisé.
6. Précharger les poids ; démarrer `/health/ready` seulement quand les moteurs nécessaires sont disponibles ; montrer une erreur claire si le GPU ne peut pas démarrer, sans repli silencieux en simulation.
7. Versionner les images et les dépendances (pas `latest` en production), logs expurgés, rotation, métriques, backups/restauration.

---

## 13. Références primaires (état vérifié le 14/10/2026)

1. Mistral **Voxtral Mini 4B Realtime 2602** — architecture streaming, 13 langues, `transcription_delay_ms=480`, vLLM realtime, licence Apache 2.0 : <https://huggingface.co/mistralai/Voxtral-Mini-4B-Realtime-2602> ; article technique <https://arxiv.org/abs/2602.11298>.
2. NVIDIA **Nemotron 3 Diarization** — sortie le 23/09/2026, streaming jusqu'à 8 locuteurs, OpenMDW 1.1 : <https://huggingface.co/nvidia/Nemotron-3-Diarization>.
3. **Qwen3-ASR** — ASR streaming FR 0.6B/1.7B, forced aligner optionnel : <https://github.com/QwenLM/Qwen3-ASR>.
4. **faster-whisper** — backend CTranslate2, alternative batch/chunk : <https://github.com/SYSTRAN/faster-whisper>.
5. **WeSpeaker** (ECAPA, ONNX) : <https://github.com/wenet-e2e/wespeaker> ; poids exemples <https://huggingface.co/Wespeaker/wespeaker-ecapa-tdnn512-LM>.
6. NVIDIA **TitaNet Large** — embeddings de locuteur, anglais d'entraînement, calibration FR nécessaire : <https://huggingface.co/nvidia/speakerverification_en_titanet_large>.
7. **pyannote Community-1** — diarisation offline, sortie exclusive : <https://huggingface.co/pyannote/speaker-diarization-community-1>.
8. MDN `getUserMedia` — permission et contexte HTTPS : <https://developer.mozilla.org/en-US/docs/Web/API/MediaDevices/getUserMedia>.
9. CNIL — caractéristiques biométriques dont reconnaissance vocale : <https://www.cnil.fr/fr/biometrie-disposition-de-particuliers-quels-sont-les-principes-respecter> ; AIPD et données biométriques : <https://cnil.fr/fr/biometrie-dans-les-smartphones-des-particuliers-application-du-cadre-de-protection-des-donnees>.

---

## 14. Points de vigilance avant d'annoncer la production

- **« One shot » ne veut pas dire « calibré » :** l'infrastructure et le flux fonctionnel peuvent être codés en un projet cohérent ; **précision de diarisation multi-mic, seuils de matching vocal, latences réelles et tenue sous charge** doivent être évalués sur matériel et données réels.
- Un même téléphone ne peut séparer parfaitement deux voix qui se superposent, malgré Nemotron et l'ASR ; des micros distribués limitent sans éliminer ce problème.
- L'empreinte vocale peut se dégrader lorsqu'un MJ joue des voix très différentes ; maintenir `unknown` et permettre correction.
- Les microphones mobiles, particulièrement Safari iOS verrouillé/arrière-plan, sont une contrainte matérielle/navigateur et non un bug backend facile à corriger.
- Chiffrement, consentement, suppression et visibilité doivent être des fonctionnalités **du premier incrément**, pas des TODO de conformité.

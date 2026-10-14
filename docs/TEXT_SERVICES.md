# Correction et tri : deux services indépendants

Le flux audio reste traité par l’ASR. Les répliques finalisées peuvent ensuite suivre `ASR → correction → tri → candidat RAG`. Les deux étapes texte ont des processus, endpoints, configurations, timeouts et diagnostics distincts. Elles n’installent aucun modèle audio ni bibliothèque GPU.

## Service de correction

`POST /internal/correct` reçoit un `TextRequest` lié à la partie, à la réplique et à la révision du worker. Il renvoie un `CorrectionResult` avec texte, statut, modèle et transformations. Le brut ASR reste immuable.

L’interface Python `CorrectionProvider` isole le fournisseur. Deux adaptateurs HTTP sont prêts :

- `openai_chat` pour un endpoint compatible `/v1/chat/completions` ; aucune dépendance au SDK ou à un fournisseur précis.
- `json_http` pour un fournisseur/gateway exposant `/correct`, recevant `raw_text`, `dictionary`, `model` et renvoyant `clean_text`. Les identifiants de partie/réplique restent dans DungeonBot et ne sont pas envoyés au fournisseur.

La politique initiale conserve les mots, noms, nombres et signes ; seuls casse et ponctuation peuvent changer automatiquement. Une correction qui change les faits est rejetée. Les corrections lexicales plus riches restent soumises à validation humaine. Un fournisseur indisponible laisse passer le texte brut vers le tri.

## Service de tri OpenJev

`POST /internal/route` renvoie un `RoutingDecision`. L’adaptateur appelle l’[API OpenJev `/v1/systemone`](https://huggingface.co/openjev/openjev) avec des questions de type `choice` et `noul`. Il vérifie les distributions, le gagnant, les réponses attendues et les seuils. Plusieurs projets portent le nom OpenJev : le contrat HTTP est préparé, sans imposer un dépôt de poids ou installer son runtime.

| Dimension | Exemple de valeurs | Rôle |
|---|---|---|
| Cadre | `IN_GAME`, `OUT_OF_GAME`, `MIXED`, `UNKNOWN` | Distinguer fiction et conversation des joueurs. |
| Intention | `RULES_QUESTION`, `RULES_STATEMENT`, `GAME_ACTION`, `CHARACTER_DIALOGUE`, `GM_NARRATION`, `CAMPAIGN_QUESTION`, `LOGISTICS`, `SOCIAL_OTHER`, `UNKNOWN` | Distinguer une demande de réponse d’une action, narration ou déclaration. |
| Thèmes | Liste configurable, plusieurs thèmes possibles | Combat, magie, intrigue, exploration… Une question de sort peut concerner combat **et** magie. |

Les dimensions restent indépendantes : une question de règle peut être hors jeu. Une affirmation de règle ou un résultat de dés ne déclenche pas une réponse. Les seuils de probabilité/marge sont des paramètres de départ à calibrer sur conversations françaises, sans précision revendiquée.

Le tri ne réécrit jamais la phrase. Un résultat ambigu reste `UNKNOWN`/à vérifier. Une panne de tri conserve la correction et rend la catégorie inconnue. Les catégories existantes de la timeline restent dérivées de ces dimensions pour compatibilité ; les décisions complètes sont conservées dans les événements/révisions et l’export JSON.

## Préparer le RAG sans déclencher une réponse

Une question suffisamment certaine crée seulement un `RAGCandidate` : cible `rules` ou `campaign`, requête, thèmes et référence à la réplique/révision. Aucune recherche ni réponse automatique n’est implémentée par ces services.

Le futur consommateur devra vérifier l’accès courant à la campagne/partie, le registre d’effacement, la révision actuelle et l’application effective de la décision (`automatic_update_applied`). Une réponse après retrait de consentement, effacement ou correction humaine doit être abandonnée. Les règles et connaissances de campagne devront être filtrées par leurs propres ACL, et les réponses citer leurs sources. Les décisions sont des indices de routage, pas des autorisations.

## Exécution locale, sans Docker

```bash
install -m 600 services/text-processing/.env.example .env.text
# Renseigner fournisseur/URL/modèle et, si nécessaire, clé dans .env.text.
# SERVICE_SECRET est lu depuis le .env local existant.
# Deux terminaux indépendants :
make text-correction  # 127.0.0.1:8003
make text-routing     # 127.0.0.1:8004
```

Configurer le backend OpenJev choisi séparément : `ROUTING_BASE_URL` désigne son API de décisions, pas directement le serveur génératif qui peut être placé derrière. Le modèle de correction peut être le LLM local déjà chargé. Les gateways sont désactivées par défaut en l’absence de configuration ; aucune installation de poids ni consommation GPU supplémentaire n’est lancée automatiquement.

Pour brancher les deux services, modifier `.env.gpu` puis relancer seulement le worker lorsque ses captures sont arrêtées :

```dotenv
TEXT_PROCESSING_MODE=split
TEXT_CORRECTION_URL=http://127.0.0.1:8003
TEXT_ROUTING_URL=http://127.0.0.1:8004
TEXT_ROUTING_MODEL=openjev
TEXT_ROUTING_THEMES=["combat","magie","intrigue","exploration"]
TEXT_SERVICE_TIMEOUT_SECONDS=3
```

Le mode `legacy` reste le défaut pour préserver le pipeline déjà utilisé. Après mise à jour du code, relancer aussi l’API pour charger les nouveaux contrats, puis le worker, captures arrêtées. Deux opérations texte simultanées maximum ; requêtes/réponses bornées, provenance revérifiée, échantillons texte sans spill sur disque. Diagnostics séparés dans l’administration. `/health/live` vérifie le processus ; `/health/ready` reste indisponible tant qu’aucune réponse valide du backend n’a été reçue. Une réponse incertaine valide se distingue d’une panne. Les entrées Docker spécifiques à ces deux services ne sont pas ajoutées : ce raccordement est préparé en local, selon la priorité retenue.

Les endpoints internes exigent un secret service fort. Ils écoutent sur loopback par défaut. Pour les séparer sur plusieurs hôtes, utiliser le réseau privé et TLS/WireGuard ; ne pas les publier sur Internet. L’envoi distant exige `TEXT_REMOTE_ENABLED=true` dans le service, `REMOTE_LLM_ENABLED=true` avec fournisseur annoncé dans le worker, **et** le consentement/opt-in courant transmis par la partie. Redirections et destinations publiques déclarées « locales » sont refusées.

## Validation

Les tests couvrent les deux adaptateurs de correction, les faits/nombres, les décisions multidimensionnelles, les thèmes multiples, l’absence de déclenchement sur déclarations, les distributions incohérentes/faibles, les pannes indépendantes, les droits réseau, les corps trop grands et la conservation des décisions dans historique/export avec priorité humaine. Les réponses simulées testent le protocole ; elles ne valident pas les poids OpenJev sur GPU. Les runtimes/poids OpenJev restent à choisir et à qualifier, notamment leurs conditions de licence.

Smoke local exécuté avec deux vrais processus HTTP : correction via Qwen2.5-1.5B-Instruct déjà chargé sur RTX 4090, trois textes synthétiques, une correction acceptée et deux textes inchangés. Le processus de tri a renvoyé un statut indisponible explicite avec OpenJev désactivé, sans candidat RAG. Aucun poids OpenJev installé ou inférence OpenJev revendiquée.

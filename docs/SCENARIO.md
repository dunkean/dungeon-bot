# Scénarios privés et messages du MD

Le suivi est agnostique au système de jeu. Il n'ajoute ni fiches de personnage,
ni moteur de règles, ni jets de dés.

## Utilisation

Dans le lobby, le panneau **Suivi du scénario** est visible au MD. Ouvrir
**Scénario et documents**, créer un scénario puis importer le scénario principal
et ses documents annexes. La bibliothèque appartient à la campagne : ses MD
peuvent la gérer et réutiliser un scénario dans plusieurs parties. Un MD délégué
dans un lobby de la campagne dispose aussi de cette bibliothèque ; le rôle de
fournisseur de calcul seul ne donne pas cet accès. Le scénario
actif et la progression sont propres à chaque partie.

Formats : Markdown, texte UTF-8, PDF avec texte sélectionnable, DOCX. Limites :
1 Mo par fichier, 100 pages PDF, 300 000 caractères extraits par document,
20 documents et un million de caractères par scénario. Les PDF scannés demandent
un OCR externe ; l'application explique ce cas au lieu d'indexer un document vide.
Le texte extrait est consultable avant de suivre la partie. Le fichier original
n'est pas conservé ; le texte, son index et son empreinte SHA-256 sont stockés.

Pour des scènes et préparatifs structurés, utiliser :

```markdown
# Le phare des brumes

## Scène 1 : Le port de Valombre
Situation, indices, personnages et secrets du MD.

### Test : rassurer la gardienne
Déclencheur, difficulté prévue, réussite, échec et conséquences.

### Événement : la cloche sonne
Déclencheur et conséquences.

## Scène 2 : La crypte des marées
Situation suivante et embranchements.

### Rencontre : les sentinelles
Adversaires, intentions, environnement et issues alternatives.
```

Les titres `##` définissent les scènes. Un titre explicite `Scène 1 : …` est
également reconnu dans du texte ou un PDF. Les titres `### Test`,
`### Événement`, `### Rencontre` et leurs équivalents anglais définissent les
préparatifs. Les annexes sont indexées comme références sans créer de scènes.
Un document libre reste interrogeable même s'il ne fournit pas de scènes.
Un exemple complet est livré dans
[`examples/scenarios/le-phare-des-brumes.md`](../examples/scenarios/le-phare-des-brumes.md).

## Suivi pendant la partie

Le panneau s'actualise toutes les cinq secondes. La recherche utilise les douze
dernières répliques finalisées, corrigées et non remplacées (contexte borné),
après vérification du consentement des microphones sources. Les trois dernières
répliques servent à proposer une scène, avec abstention lorsque plusieurs scènes
correspondent. Une question écrite sur une future scène ne fait pas avancer la
partie. Le MD peut confirmer la proposition ou sélectionner une autre scène.
Une scène confirmée reste prioritaire jusqu'à sa modification par le MD.

Le panneau affiche les détails de la scène, les préparatifs non terminés de
cette scène et des deux suivantes, ainsi que les passages pertinents des annexes.
Chaque source indique document, lignes du texte extrait et révision. Les
préparatifs peuvent être marqués terminés puis réouverts. La version du suivi
empêche deux onglets d'écraser silencieusement leurs modifications.

Cette première version utilise une recherche lexicale BM25 et des extraits
exacts. Elle fonctionne sans clé API, sans connexion au PC de calcul et sans GPU.
Elle ne transforme pas les documents libres en un graphe narratif avec un LLM,
ne prédit pas les choix des joueurs et ne déduit pas qu'une rencontre a été jouée.
Les embranchements et les conséquences restent au choix du MD.

## Messages privés

Dans **Messages du MD**, choisir un joueur présent, écrire et envoyer. Chaque
message n'est lisible que par son expéditeur et son destinataire, y compris si
un autre utilisateur est MD ou fournisseur de calcul. Le destinataire peut le
marquer lu ; l'accusé est visible à l'expéditeur. La réception s'actualise toutes
les deux secondes, avec historique paginé et envoi idempotent lors d'une reprise.
Les réponses des joueurs ne sont pas incluses dans ce premier flux MD → joueur.

## Confidentialité et suppression

Documents, réponses du suivi et messages privés ne passent jamais dans le
journal d'événements partagé, les exports de transcription, les agents SRD
publics ou le transport du fournisseur de calcul. Aucun résultat de scénario
contenant la transcription n'est stocké : corrections, remplacement de répliques,
retrait de consentement et effacement sont pris en compte au prochain accès.
Les documents restent privés même si le fournisseur est différent du MD.

Supprimer un document supprime immédiatement son texte et son index. Supprimer
un scénario supprime ses documents et le détache des parties concernées.
Supprimer la campagne supprime les scénarios ; supprimer une partie supprime
son suivi et ses messages. L'effacement d'une personne supprime les messages
qu'elle a envoyés ou reçus via les contraintes de clés étrangères. L'export
personnel contient uniquement les messages dont la personne est partie prenante.
Les sauvegardes restent soumises à la politique d'effacement existante.

## API

- `GET/POST /api/v1/campaigns/{id}/scenarios` : bibliothèque privée du MD de campagne.
- `DELETE /api/v1/scenarios/{id}` : supprimer un scénario et ses documents.
- `GET/POST /api/v1/scenarios/{id}/documents` : liste/import de texte.
- `POST /api/v1/scenarios/{id}/upload?filename=…&kind=scenario|reference` : octets du fichier.
- `GET/DELETE /api/v1/scenarios/{id}/documents/{document_id}` : lire/supprimer.
- `PUT /api/v1/sessions/{id}/scenario` : `{ "scenario_id": "UUID ou null" }`.
- `GET /api/v1/sessions/{id}/scenario` : contexte actuel réservé au MD.
- `POST /api/v1/sessions/{id}/scenario/questions` : `{ "question": "…" }`.
- `PATCH /api/v1/sessions/{id}/scenario/progress` : `expected_version`,
  `current_scene_id` (ou null pour la détection), `completed` (identifiants).
- `GET /api/v1/sessions/{id}/private-messages?before=UUID` : ses messages,
  `unread` et `next_before` ; 100 messages par page.
- `POST /api/v1/sessions/{id}/private-messages` : `recipient_person_id`, `body`,
  `client_id` (UUID stable pour rejouer le même envoi).
- `POST /api/v1/sessions/{id}/private-messages/{message_id}/read` : accusé du destinataire.

Les routes de mutation conservent les protections Origin/CSRF existantes.
Migration : `uv run alembic -c apps/api/alembic.ini upgrade head`.

## Vérification

En environnement de développement installé :

```sh
uv sync --locked
uv run pytest tests/test_scenario_api.py tests/test_scenario_retrieval.py tests/test_scenario_storage.py
cd apps/web
npm ci
npm run typecheck
npm run build
```

Les tests de recherche et stockage se lancent aussi avec `unittest`, sans
démarrer le serveur, le worker, un micro ou le GPU. Ils couvrent les citations,
la priorité du MD, l'ambiguïté, PDF/DOCX, les migrations et les clés étrangères.
Les tests ASGI couvrent les permissions, le fournisseur séparé, les révisions
de transcription, l'effacement, l'idempotence et les exports privés.

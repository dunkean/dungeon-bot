# Assistant du MD

Le plugin `gm-assistant` ajoute un espace **Assistant**, le bouton **Aide-moi
maintenant**, une mémoire de campagne et la réécoute depuis les sources d’une
réplique lorsque son audio a été conservé. Il peut être désactivé dans La table.
Les joueurs disposent uniquement de la vue **Mémoire**, filtrée par le serveur.
Un fournisseur sans rôle joueur ni MD ne peut pas lire ces notes.

## Briefing et suggestions

Le briefing reprend la scène du plugin Scénario avec son origine : confirmée
par le MD ou supposée à partir de la transcription. Les rubriques Markdown
`### PNJ : nom`, `### Indice : titre` et `### Question ouverte : titre` permettent
de structurer les informations. Les indices ont un état découvert ; une nouvelle
révision du document oblige à les vérifier de nouveau. Tests, rencontres et
événements restent des préparatifs possibles, sans déclenchement automatique.

Les suggestions rapprochent les échanges récents des passages du scénario et
des notes. Elles expliquent leur correspondance et conservent leurs sources.
Le MD peut garder un rappel, l’ignorer, le différer de dix minutes ou ouvrir
une proposition de note pour la vérifier. Le mode discret masque les suggestions.
Accepter un rappel ne crée pas de fait canonique et ne déplace pas la scène.

## Mémoire, partage et lexique

Une note contient un titre, un texte, une nature (PNJ, lieu, objet, promesse,
décision, fil ouvert, fait ou lexique), un statut (rumeur, confirmé ou écarté),
des références et une visibilité. Par défaut elle est privée aux MD. Un partage
à la campagne devient lisible par ses joueurs ayant accès à une session ; un
partage ciblé est réservé aux personnes choisies. Les sources documentaires
privées ne sont jamais jointes aux réponses des joueurs. L’aperçu joueur montre
le contenu destiné à la personne sélectionnée sans rien publier.

La recherche parcourt les notes de la campagne (maximum 1 000) et normalise les
accents ; une réponse affiche au maximum 200 résultats. Les versions empêchent
une modification concurrente d’écraser silencieusement une autre révision.

Le lexique associe une graphie correcte à des alias saisis par le MD. Seuls les
termes manuels, confirmés et partagés à la campagne corrigent les nouvelles
répliques automatiques, côté API. Le texte ASR brut, ses hypothèses et les
corrections humaines restent intacts. Les alias concurrents incompatibles sont
rejetés. Il ne s’agit pas d’un réentraînement des modèles de reconnaissance.

Une source effacée, remplacée ou révisée invalide ses notes dérivées : leur
ancien contenu n’est plus renvoyé. L’effacement de voix retire aussi les notes
qui en dérivent, y compris leurs dépendances dans d’autres séances de la même
campagne, et invalide les brouillons de bilan. La suppression de la séance
d’origine ou de l’auteur efface ses notes. Les notes rédigées par la personne
sont incluses dans son export personnel, sans extraits documentaires privés.

## Aide rapide et bilan

**Retrouver** rapproche la demande des documents, de la mémoire et des échanges
actuels. **Préparer** expose la scène et les préparatifs. **Improviser** distingue
les éléments documentés de trois canevas à adapter. Ce mode documentaire et ces
canevas fonctionnent sans GPU ; ils ne prétendent pas être une génération IA.
Si le fournisseur local est prêt, un bouton explicite peut demander une
variation générée avec l’assistant local existant. Seules la demande saisie et
les répliques partagées lui sont transmises ; les documents et notes privés du
MD restent côté site. Les sources et les droits sont revérifiés au retour.

Le bilan travaille sur au plus 1 000 répliques finales encore autorisées. Il
annonce sa couverture, sélectionne des extraits répartis dans la séance et
propose des promesses, décisions et fils ouverts. Le MD choisit les notes à
conserver, peut les réécrire puis valide. Ces notes deviennent confirmées et
restent privées. Une deuxième validation du même brouillon est rejetée ; une
source modifiée impose un nouveau bilan. Le résumé est extractif, sans synthèse
générative automatique.

La réécoute récupère uniquement les échantillons du passage demandé, vérifie
les consentements actuels et refuse les extraits expirés ou incomplets. Elle
ne déclenche aucun enregistrement rétroactif.

## Installation et vérification

Appliquer la migration `a6e07459fddd` après installation des dépendances :

```sh
uv sync --locked
uv run alembic -c apps/api/alembic.ini upgrade head
uv run pytest tests/test_copilot_api.py tests/test_copilot_engine.py tests/test_copilot_storage.py
cd apps/web
npm ci
npm run typecheck
npm run e2e -- copilot.spec.ts
```

Les tests SQL/moteur peuvent aussi tourner avec `unittest`, sans ASGI ni GPU.
Les deux parcours Playwright utilisent des réponses HTTP explicitement simulées
et n’appairent aucun fournisseur. Ils couvrent aperçu privé et ciblé, lexique,
indice découvert, validation du bilan, reprise après erreur et présentation
joueur. Les captures `05` à `07` utilisent cette même démonstration.

Vérification locale : 42 tests moteur/stockage/régression et les deux parcours
navigateur passent. Le nouveau code frontend est contrôlé avec TypeScript et
le bundle React est exécuté dans Chromium. Les tests ASGI complets ne peuvent
pas démarrer ici (`argon2-cffi` absent ; d’autres dépendances API sont également
absentes), et le build de production reste à valider avec `qrcode.react` et
`@tanstack/react-virtual` installés. Les chemins QR, longues chroniques et GPU
réel ne sont pas couverts par la démonstration locale.

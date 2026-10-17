# Interface Valombre

La direction visuelle associe une encre bleue, du laiton, des caractères de
livre de campagne et une illustration originale du port de Valombre. Les
polices sont locales pour garder l'interface utilisable sans service de fontes.
L'illustration a été créée avec l'outil ImageGen intégré ; le prompt exact est
conservé dans `apps/web/public/art/ARTWORK.txt`.

Le carnet d'accueil mène aux campagnes. Une création de campagne utilise une
boîte de dialogue avec gestion du focus. Dans une session, la navigation sépare
**En partie**, **Scénario**, **Combat**, **Messages privés**, **Fiches** et
**La table**. Les brouillons ouvrent la préparation de la table ; une partie en
cours ouvre la chronique. Les informations privées du scénario sont réservées
aux MD. La base, les plugins, les microphones et les consentements restent
dans La table. Les sources et corrections se déplient depuis chaque réplique.

La chronique conserve la lecture par pages et le suivi du direct. Les petites
conversations utilisent le flux naturel du navigateur ; au-delà de 80 répliques,
le composant de virtualisation est chargé à la demande. Le QR code d'invitation
est également chargé à la demande. Les déclarations de plugins sont compatibles
avec l'ancien appel de `PluginSlot` sans filtre d'espace.

Le clavier, les indicateurs de focus, un lien d'accès au contenu, les titres,
les états explicites et la préférence de réduction des animations sont pris en
compte. Sur tablette, le rail devient une navigation horizontale ; sur mobile,
les espaces de session défilent horizontalement et les panneaux passent sur
une colonne.

## Captures et vérifications

Les images de `docs/screenshots` proviennent de l'application React avec des
réponses HTTP et un flux d'événements simulés. Les noms, scènes, personnages,
messages et réponses affichés sont des données de démonstration. Aucun
microphone ni PC de calcul n'a été activé pour cette vérification.

Les parcours vérifiés couvrent la création (ouverture/fermeture de dialogue),
la navigation, la question manuelle, le passage de tour, le bonus d'initiative
issu de la fiche, l'envoi privé et la visibilité limitée des joueurs. Le rendu
est contrôlé sur ordinateur et à 1024, 820 et 390 pixels de largeur.

La compilation des modules UI et plugins avec TypeScript disponible localement
est vérifiée. Le build complet n'est pas validé dans cet environnement : les
paquets `qrcode.react` et `@tanstack/react-virtual` sont absents et le réseau du
terminal ne permet pas leur installation. La prévisualisation ne sollicite ni
le QR code ni la virtualisation des longues conversations ; ces deux chemins
restent à valider avec les dépendances du projet installées.

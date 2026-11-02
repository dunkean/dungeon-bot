# MJ, fournisseur de calcul et joueurs

Trois rôles indépendants peuvent se cumuler. Le compte, l’appareil utilisé
pour piloter et la machine de calcul sont des choses distinctes.

| Rôle | Responsabilité | Appareil | Droits apportés par ce rôle |
| --- | --- | --- | --- |
| MJ | Prépare et dirige la partie, choisit les références, gère les invitations | Navigateur sur PC ou tablette | Démarrage/pause/arrêt, réglages, délégation, assistant MJ |
| Fournisseur de calcul | Prépare les modèles, valide GPU/ASR/diarisation/LLM et connecte sa machine | PC équipé du logiciel Hôte | Appairage et calcul pour ce lobby, sans commandes MJ |
| Joueur | Incarne un personnage et participe à la table | Navigateur sur PC, tablette ou téléphone | Personnage, microphone, pause personnelle, consentements, questions privées à l’agent et messages au MD |

Un MJ peut aussi être joueur et fournir le calcul. Un joueur peut fournir
son GPU pendant que le MJ dirige depuis une tablette. Le fournisseur peut
être extérieur à la table et ne pas avoir de compte joueur.

## Échanges privés et pause personnelle

Dans le fil de la partie, chaque joueur dispose des boutons **Mettre mon enregistrement
en pause**, **Question à l’agent** et **Message au MD**. La pause concerne son appareil
uniquement. Les questions privées à l’agent documentaire et leurs réponses sont visibles
par leur auteur et les MD ; les messages directs uniquement par les deux interlocuteurs.
Le MD les voit dans deux lignes distinctes, « Agent privé » et « Message au MD », et peut
ouvrir leur historique ou répondre au joueur. Ces échanges sont conservés séparément
de la chronique parlée et ne sont pas diffusés aux autres joueurs.

## Inviter directement les joueurs

Dans le lobby, le MD utilise **Inviter des joueurs**, choisit le nombre
d'inscriptions et la validité, puis **Générer le lien d’invitation**. Un même
lien court et son QR code accueillent toute la table : douze inscriptions
et 24 heures par défaut, configurables de 1 à 50 inscriptions et de 1 heure
à 7 jours. Le lien peut être copié, partagé depuis un navigateur compatible
ou désactivé par le MD ; l'historique des invitations reste disponible.

Le lien est hébergé par DungeonBot, sous la forme `/j#code`, sans service de
raccourcissement externe. Les anciens liens `/join#code` restent valables.
Le secret aléatoire est conservé uniquement sous forme de hash en base et
reste dans le fragment d'URL, absent des journaux HTTP.

Un joueur suit le lien ou scanne le QR code, saisit son pseudo et rejoint
immédiatement le lobby. Aucun compte, e-mail ou accord du MD n'est demandé.
Il arrive dans la configuration de sa participation : consentements personnels,
test du microphone et accès à la configuration de sa voix. L'empreinte vocale
reste facultative et chaque consentement est donné par la personne concernée.
Il conserve le statut d'invité et sa durée d'accès habituelle ; un compte
déjà connecté garde son identité.

## Fournisseur participant

Le MJ invite la personne dans le lobby, puis coche « Fournisseur de calcul »
dans ses rôles. Cette personne peut alors créer son lien d’appairage et le
coller dans le logiciel Hôte sur son PC. Elle ne devient pas MJ et ne peut
pas s’attribuer ce droit elle-même. Le rôle Joueur est indépendant ; les
consentements restent individuels et ne sont accordés par aucun de ces rôles.

Les droits MJ hérités de la campagne restent visibles mais ne peuvent pas
être retirés par une case de lobby. Les autres droits MJ de lobby utilisent
le rôle de co-MJ préexistant. Une modification de rôle seule conserve le
personnage déjà choisi.

Retirer au fournisseur sa dernière autorisation de calcul révoque sa liaison
et la coupe immédiatement. Le MJ peut révoquer toute liaison. Un fournisseur
autorisé peut révoquer la liaison qu’il a autorisée ; il ne peut pas révoquer
celle d’une autre personne à la place du MJ. Un remplacement de machine exige
une partie brouillon, prête ou en pause.

## Fournisseur extérieur

Le MJ crée un lien d’appairage dans le lobby et le transmet au fournisseur.
Ce lien est une délégation de calcul, à usage unique et valable dix minutes.
Le fournisseur le colle dans son logiciel Hôte ; il n’a pas à créer le lobby,
à se connecter avec le compte du MJ ou à devenir joueur.

Le credential délivré ensuite est limité au tunnel de calcul de cette partie.
Il n’est pas un cookie utilisateur et n’ouvre pas les API de gestion, de
chronique, de références ou d’assistant MJ. La liaison dépend des droits de la
personne qui l’a autorisée et expire au plus tard après douze heures.

Le MJ peut lancer la partie sans microphone sur sa tablette : il suffit qu’un
microphone de la table soit prêt et consenti, et que le fournisseur annonce
une pile de calcul prête. Le MJ peut aussi préparer son micro s’il souhaite
que sa propre voix soit transcrite.

## Données du MJ et frontière de confiance

La propriété de la campagne reste rattachée au compte propriétaire existant.
Autoriser un fournisseur ou changer son PC ne transfère ni cette propriété,
ni les droits MJ, ni les personnages. Le corpus SRD actuel est public et figé
par partie ; l’import de documents privés du MJ n’est pas encore livré.

Pour cette future fonction, la collection privée devra être rattachée au MJ
ou à la campagne, avec droits de lecture distincts des droits de calcul. La
recherche devra filtrer les collections accessibles avant de sélectionner les
passages. Les passages privés et les réponses dérivées devront conserver leur
visibilité MJ ; ils ne devront pas rejoindre le panneau partagé des joueurs.

Un PC qui exécute un modèle peut techniquement lire ses entrées et ses sorties.
Un droit de calcul n’autorise pas la consultation de la bibliothèque entière
via le site, mais ne rend pas secrets les passages effectivement transmis à
ce PC. Le MJ devra donc choisir quels contenus privés il accepte d’envoyer à
ce fournisseur. Le site reste aussi un tiers de confiance pour le relais audio.

## Modèle et vérification

`SessionParticipant.role` conserve les droits MJ existants ; `is_player` et
`is_compute_provider` ajoutent les capacités indépendantes. L’API expose les
rôles effectifs et `can_supply_compute`, séparé de `can_manage`. Le bail de
calcul vérifie les droits de son autorisateur à la connexion, périodiquement
et avant chaque événement retourné. La migration est
`73bd4126caaa_independent_lobby_roles.py`.

`tests/test_lobby_roles.py` vérifie le MJ sans micro, le joueur fournisseur,
les trois rôles cumulés, les droits refusés, la conservation du propriétaire
et du personnage, la révocation et le fournisseur extérieur sans compte.
`make host-e2e` ajoute un scénario Chromium avec deux comptes, une vue MJ de
tablette, un micro joueur et le logiciel Hôte sur une troisième page. Les
captures sont dans `data/local-host/gm-tablet.png` et `player-provider.png`.

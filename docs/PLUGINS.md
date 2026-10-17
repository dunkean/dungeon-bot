# Plugins DungeonBot · contrat v1

Le noyau gère comptes, rôles, campagnes, lobbies, capture, transcription et
confidentialité. Les extensions sont décrites dans un registre versionné :
`apps/api/dungeonbot/plugin_registry.py`. Les fonctionnalités intégrées utilisent
le même contrat que les extensions installées par l'opérateur.

| Identifiant | Fonction | Dépendances |
| --- | --- | --- |
| `scenario` | Documents, scènes et préparatifs privés du MD | Aucune |
| `gm-assistant` | Briefing, mémoire sourcée, lexique, bilan et aide rapide | Scénario facultatif |
| `private-messages` | Messages privés MD → joueur | Aucune |
| `knowledge` | Recherche et agents documentaires | Une base fournie par un module actif pour les requêtes |
| `system.dnd5e` | Données SRD 5.2.1 et 2014 | Aucune |
| `initiative` | Ordre des combattants et tours | Aucune |
| `character-sheets` | Fiches privées | Aucune |
| `import.fightclub` | Import XML Fight Club 5e | `character-sheets`, `system.dnd5e` |

## Activation par lobby

Le panneau **Plugins du lobby** permet au MD d'activer ou désactiver les
extensions. Les anciens lobbies gardent les fonctionnalités actives par défaut.
Les paramètres sont conservés dans `Session.settings_json.plugins` ; aucune
migration n'est nécessaire pour les drapeaux d'activation. Les données d'une
extension restent stockées lors de sa désactivation.

Les routes de session des extensions passent par une garde serveur : désactiver
un plugin bloque ses API, ses panneaux et ses réactions à la transcription.
Les dépendances sont vérifiées. Désactiver d'abord l'import Fight Club avant
de désactiver les fiches ou D&D. L'API accepte aussi plusieurs drapeaux dans une
seule modification. Les modules de données de jeu sont figés après démarrage.
La bibliothèque de scénarios de campagne reste disponible à ses MD pour préparer
les prochaines parties, indépendamment de l'activation d'un lobby particulier.
Les exports personnels et l'effacement restent disponibles pour les données
d'un utilisateur même lorsqu'une fonctionnalité est désactivée.

Les traitements documentaires revérifient l'activation avant de publier un
résultat : un travail en cours ne publie pas de réponse après désactivation.
Les réponses déjà partagées avant désactivation font partie de l'historique.
Un échec d'une réaction de plugin est isolé par un point de sauvegarde SQL ;
la réplique acceptée par le noyau n'est pas annulée par cet échec.

API : `GET /api/v1/plugins`, `GET /api/v1/sessions/{id}/plugins`,
`PATCH /api/v1/sessions/{id}/plugins` avec
`{"expected_version": 1, "enabled": {"scenario": false}}`.
Le contrôle de version renvoie 409 si un autre onglet a modifié le lobby.

## Écrire un plugin serveur

Installer un paquet Python dans l'environnement de l'API avec un point d'entrée :

```toml
[project.entry-points."dungeonbot.plugins"]
my_extension = "my_extension:plugin"
```

```python
from dungeonbot.plugin_registry import Plugin

def plugin():
    return Plugin(
        id="my-extension",
        name="Mon extension",
        version="1.0.0",
        api_version=1,
        default_enabled=False,
        requires=(),
        capabilities=("gm.example",),
        panels=("lobby",),
        routers=("my_extension.http:router",),
        transcript_hook="my_extension.events:on_transcript",
        lifespan="my_extension.runtime:running",
    )
```

`routers` contient des références `module:attribut` vers des `APIRouter` HTTP.
Les WebSockets restent gérés par le noyau dans cette version du contrat.
Utiliser un paramètre `{session_id}` dans les routes rattachées à une partie.
La garde vérifie l'appartenance à la partie et l'activation ; le gestionnaire
vérifie ensuite ses droits métier avec `session_access(..., manage=True)` pour
une action du MD. Les capacités du manifeste décrivent les accès nécessaires ;
elles ne remplacent pas les contrôles de rôles et ne créent pas de droits.

`transcript_hook(db, session, text, *, utterance)` est une coroutine appelée après
une réplique finalisée, sa classification, sa correction ou son remplacement.
Elle doit traiter `utterance.superseded_by` et les révisions, puis mettre en file
les travaux coûteux. Elle ne doit pas valider elle-même la transaction SQL.
Le noyau protège son écriture avec une transaction imbriquée par extension.
`lifespan(app)` est un gestionnaire de contexte asynchrone : démarrage dans l'ordre
des dépendances, arrêt dans l'ordre inverse, y compris après une erreur.

Les paquets sont découverts au démarrage. Identifiants dupliqués, dépendances
absentes ou cycliques et versions incompatibles sont rejetés. Le code des
extensions ne peut pas masquer une route du noyau ou d'une autre extension :
une collision chemin/méthode est rejetée au démarrage. Le code des
extensions est du code serveur installé par l'opérateur ; aucun téléversement
de code exécutable ni installation de paquet depuis un lobby n'est proposé.
Les migrations d'une extension restent explicites et sont appliquées avant
ouverture du serveur ; désactiver une extension ne supprime pas ses tables.

Un module de jeu peut déclarer `knowledge_roots=("/chemin/vers/mes/bases",)`.
Chaque sous-dossier contient le manifeste et les fichiers vérifiés du contrat
de base documentaire existant. Plusieurs racines sont acceptées ; les identifiants
de base doivent être uniques. Sans module de données, un lobby peut fonctionner
avec `knowledge_base_id=null` et conserver l'audio et la transcription.

## Ajouter un panneau web

Créer un module `apps/web/src/plugins/my-extension.tsx` exportant :

```tsx
import type { UIPlugin } from "../Plugins";
export default {
  id: "my-extension",
  area: "settings",
  panels: { lobby: ({ session }) => <section>Ma fonction pour {session.title}</section> },
} satisfies UIPlugin;
```

Vite découvre ces modules lors du build ; aucun ajout dans `main.tsx` n'est
nécessaire. Les emplacements disponibles sont `lobby` et `timeline`. Les panneaux
reçoivent `session`, `personId` et `privacyEpoch`, et ne s'affichent que lorsque
le serveur annonce le plugin actif. Les plugins serveur sans interface web
restent utilisables par leur API. Après ajout d'un panneau, reconstruire le web.

Les panneaux `lobby` se rangent dans un espace de travail via `area` :
`assistant` (outils du MD et mémoire partagée des joueurs),
`story` (Scénario, réservé aux MD), `combat`, `messages`, `characters` ou
`settings` (La table, valeur par défaut). `timeline` reste à côté de la
chronique pendant la partie. Les espaces des plugins intégrés disparaissent
quand le plugin est désactivé ; si l'espace ouvert disparaît, la navigation
revient à **En partie**. Ces choix d'interface ne remplacent pas les permissions
du serveur ni les gardes du panneau.

## Initiative

La configuration et les parcours de l’assistant sont détaillés dans
[GM_ASSISTANT.md](GM_ASSISTANT.md).

Le MD ajoute des combattants libres ou liés aux personnages de la campagne.
Il saisit un total d'initiative ou demande explicitement un d20 plus un bonus
vérifié. Les valeurs les plus hautes passent en premier ; la priorité d'égalité
est explicite, puis un identifiant stable départage les égalités restantes.
Le MD peut démarrer, avancer, reculer, arrêter, retirer un combattant ou vider
la liste. Les rounds augmentent après le dernier combattant. Un conflit de
version demande de recharger au lieu d'avancer deux fois le même tour.

Les combattants masqués ne sont jamais inclus dans les réponses aux joueurs,
ni dans le journal ou l'export partagé. Lors de leur tour, les joueurs voient
seulement « Au tour du MD ». Les mises à jour sont récupérées toutes les deux
secondes ; seul le MD commande le combat.

## Fiches Fight Club 5e

Dans **Fiches de personnage**, importer un XML exporté par Fight Club 5e,
un personnage par fichier (maximum 1 Mo). Le MD peut importer pour un joueur
présent ; un joueur importe uniquement pour lui-même. Un import crée un
personnage ou remplace la fiche d'un personnage autorisé sans changer son
identité ni son propriétaire. La fiche est privée au propriétaire et aux MD.

L'import reconnaît les enveloppes `<pc version="5"><character>…` ainsi que
`<character>…`, UTF-8 ou UTF-16. Il conserve classes et niveaux, caractéristiques
de base, origine, PV maximum et tous les champs XML : équipement, sorts, traits,
notes et champs inconnus restent consultables. Le format a été vérifié à partir
de [ces exports de personnages](https://github.com/vidalvanbergen/dnd-characters)
et du [convertisseur de fiches](https://github.com/gsainsbury86/fightclub-5e-fill).
Le modèle `examples/characters/fightclub-demo.xml` est un exemple original
minimal fourni avec le projet, sans reprise d'un compendium commercial.

Un bonus d'initiative explicite est repris ; sinon une estimation depuis la
Dextérité de base est clairement signalée. Les bonus de race, équipements,
dons et effets conditionnels ne sont pas un moteur de règles et doivent être
vérifiés par le joueur/MD avant un jet. Les compendiums, documents multi-fiches,
DTD, entités XML, structures trop profondes et nombres invalides sont rejetés.
Le XML n'est jamais exécuté. Les champs sont affichés comme texte échappé.

L'export personnel comprend les fiches possédées. L'effacement d'une personne
supprime ses fiches importées ; la suppression d'un personnage les supprime
par clé étrangère. Le suivi d'initiative disparaît avec sa partie.

Migration requise pour initiative et fiches :
`uv run alembic -c apps/api/alembic.ini upgrade head`.

Tests : `test_plugin_core.py`, `test_fightclub_initiative.py`,
`test_play_plugins_storage.py`, `test_plugins_api.py`, plus les régressions de
scénario et de SRD. Les tests API nécessitent la pile Python de développement.

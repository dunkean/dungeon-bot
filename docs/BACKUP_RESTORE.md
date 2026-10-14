# Sauvegarde chiffrée et restauration locale

Ces outils fonctionnent sans Docker. PostgreSQL est la cible durable ; SQLite est pris en charge pour la démonstration locale. Les clients `pg_dump`/`pg_restore` doivent être de la même version majeure que le serveur, ou d'une version compatible plus récente. Les tests ont restauré réellement PostgreSQL 14.24 ; la CI utilise serveur et clients PostgreSQL 16.

## Préparer et sauvegarder

La configuration applicative vient de `.env` / de l'environnement. Aucun mot de passe PostgreSQL n'est passé dans les arguments ou l'environnement des clients PG : un [passfile privé temporaire](https://www.postgresql.org/docs/14/libpq-pgpass.html) de droits 0600 est utilisé, puis retiré. Les secrets applicatifs ne sont pas transmis à ces processus. Le script ne journalise ni DSN, transcription, empreinte ou clé.

```bash
.venv/bin/python scripts/database_backup.py keygen --key-file data/backup.key
.venv/bin/python scripts/database_backup.py backup \
  --key-file data/backup.key --output data/backups/2026-10-14.dbbak
```

La clé générée a 32 octets aléatoires et des droits 0600. Elle est distincte de `VOICE_ENCRYPTION_KEY` : protéger et conserver **les deux clés** séparément des archives, sur le système de fichiers Linux. Une clé perdue ne permet pas de récupérer les données correspondantes.

PostgreSQL est sauvegardé via [pg_dump au format custom](https://www.postgresql.org/docs/14/app-pgdump.html), puis restauré avec [pg_restore](https://www.postgresql.org/docs/14/app-pgrestore.html) ; SQLite utilise son API de snapshot. Le conteneur utilise [AES-256-GCM](https://cryptography.io/en/44.0.3/hazmat/primitives/aead/#cryptography.hazmat.primitives.ciphers.aead.AESGCM) par blocs bornés, métadonnées authentifiées, séquences contrôlées et marqueur de fin authentifié. Les tests du format DungeonBot refusent une archive tronquée, modifiée, réordonnée ou ouverte avec une mauvaise clé. L'archive est publiée atomiquement après succès ; une sortie existante n'est pas écrasée.

`ERASURE_JOURNAL_DIR` (par défaut `data/erasure-journal`) est un **registre courant séparé des snapshots**. Il contient des intents d'effacement chiffrés par la clé vocale, avec catégorie et hash d'identifiant seulement. Les intents sont écrits et synchronisés sur disque avant le commit SQL. Au démarrage, l'API importe le registre et réapplique les intents absents de la DB ; un rollback ou une restauration ne doit pas annuler un effacement autorisé. Un registre illisible/corrompu empêche le démarrage.

Protéger et répliquer ce répertoire courant séparément des archives historiques. **Ne pas remplacer le registre courant par celui d'un ancien backup.** Une archive ne peut pas savoir seule quels effacements sont survenus depuis sa création. Utiliser un registre distinct par base applicative. Si plusieurs machines doivent lire ce registre, copier l'ensemble du répertoire chiffré avec ses droits et sa clé ; ne pas publier son contenu.

## Rotation

```bash
# Aperçu : ne supprime rien.
.venv/bin/python scripts/database_backup.py prune \
  --directory data/backups --older-than-days 30
# Suppression effective des seules archives .dbbak assez anciennes :
.venv/bin/python scripts/database_backup.py prune \
  --directory data/backups --older-than-days 30 --execute
```

30 jours est le défaut technique du script, configurable. La rotation n'efface ni les clés ni le registre d'effacement. Programmer sauvegarde, copie du registre courant et rotation via le mécanisme de l'opérateur ; aucune tâche automatique n'est installée par ces commandes.

## Restaurer dans une cible séparée

1. Fermer l'accès public et arrêter API/worker pour une restauration de production. Le flag `--offline-restore` confirme cette condition opérationnelle ; il ne peut pas vérifier l'état de machines distantes.
2. Créer une **nouvelle base PostgreSQL vide** avec ses credentials, ou choisir un chemin SQLite inexistant. Ne jamais restaurer par-dessus une base en service.
3. Fournir l'archive, sa clé, la clé vocale d'origine et le **registre courant le plus récent**. Le script vérifie son identité et refuse un registre antérieur au minimum enregistré dans l'archive. Cette vérification ne remplace pas la conservation effective du registre courant.

```bash
# Placer RESTORE_DATABASE_URL dans l'environnement sans la publier ni l'ajouter à Git.
# PostgreSQL : base déjà créée et vide ; SQLite : nouveau chemin de fichier.
.venv/bin/python scripts/database_backup.py restore \
  --key-file data/backup.key --backup data/backups/2026-10-14.dbbak \
  --latest-erasure-journal data/erasure-journal \
  --target-erasure-journal data/restored-erasure-journal \
  --offline-restore
```

La cible est donnée par `RESTORE_DATABASE_URL`, séparée de `DATABASE_URL`. Un fichier SQLite existant ou une base PostgreSQL non vide est refusé. L'archive est complètement authentifiée avant de toucher la cible. Le registre source reste intact ; une copie courante est constituée pour la cible.

Le script migre le schéma, applique les effacements et la rétention, supprime les anciennes sessions de connexion/tickets/enrôlements, révoque les invitations et **retire les anciennes autorisations de campagne**. Les participants sont laissés hors session, les captures suspendues et les anciennes parties live terminées. Les chroniques conservées restent lisibles après réattribution de droits. Les sessions restaurées sont scellées contre les callbacks d'anciens workers/spools ; les corrections humaines restent possibles. Commencer une nouvelle partie pour une nouvelle capture.

Une ancienne sauvegarde peut précéder un transfert de propriété d'un compte ensuite effacé. Dans ce cas, un utilisateur inactif sans email/mot de passe personnel sert uniquement de référence SQL pour la campagne. L'opérateur lui attribue un propriétaire actuel après contrôle. Cet utilisateur ne peut pas se connecter.

4. Si une étape échoue, garder la cible fermée et recommencer avec une autre cible vide après diagnostic. Le script ne supprime pas automatiquement une cible partiellement restaurée.
5. Basculer `DATABASE_URL` et `ERASURE_JOURNAL_DIR` vers la cible et son **nouveau registre courant**. Vérifier les droits avant de rouvrir le réseau.

```bash
# Après vérification de l'identité et des droits actuels :
.venv/bin/python scripts/manage.py recover-campaign-owner \
  --campaign-id UUID_DE_LA_CAMPAGNE --email proprietaire-actuel@example.org
# Réattribuer ensuite les autres membres depuis l'interface de campagne.
# Un opérateur peut être créé séparément ; ce rôle ne donne aucune ACL transcript.
.venv/bin/python scripts/manage.py grant-admin --email operateur@example.org
.venv/bin/python scripts/manage.py lookup-user --email operateur@example.org
```

Ces opérations locales nécessitent l'accès aux secrets et à la DB. `grant-admin` ouvre les diagnostics, sans accès implicite aux campagnes. Le propriétaire de campagne rétabli peut lire/exporter ses chroniques ; les anciens participants ne regagnent pas automatiquement leurs droits.

## Preuves et limites

Les tests automatisés couvrent le conteneur chiffré, la corruption/troncature/mauvaise clé, la persistance d'un intent après rollback, le maintien d'une nouvelle génération de consentement, la rotation et une restauration historique **SQLite et PostgreSQL réels** avec effacement survenu après le backup. Ils vérifient données vocales et paroles supprimées, anciennes connexions/droits fermés, identité effacée non connectable, chronique restante et récupération contrôlée du propriétaire. Le registre source ne change pas durant le test de restauration.

La copie hors machine, sa fréquence, sa surveillance, la conservation des clés et un exercice complet sur l'infrastructure VM/WSL restent à organiser dans le déploiement. Les scripts ne garantissent pas la survie d'un registre qui serait perdu avec la machine ni la suppression de copies déjà téléchargées chez des destinataires externes. Aucune conformité juridique automatique n'est revendiquée.

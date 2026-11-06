# Effacement et rétention

## Consentement sur papier

Dans un lobby à lien de table, le consentement est recueilli **sur papier par l’organisateur du lobby** : chaque joueur signe une feuille avant de jouer, et l’application ne pose aucune question. Elle ne voit pas cette feuille et ne peut pas vérifier qu’elle a été signée : la responsabilité de la recueillir, de la conserver et d’en informer chacun est celle de l’organisateur.

L’application enregistre, pour chaque personne qui rejoint la table ou ouvre un micro, une ligne `consents` par portée (`capture`, `voiceprint`, `session_audio`, `remote_llm`) avec `method="paper"`, l’heure et l’empreinte du texte. Toutes les vérifications existantes s’appliquent à ces lignes comme à un consentement donné à l’écran. L’option de prestataire externe (`remote_llm_opt_in`) est donc active par défaut dans ces lobbys ; l’organisateur peut la couper.

Le retrait reste possible à tout moment dans « Ma voix & mes données » et s’applique immédiatement. Un retrait n’est pas annulé automatiquement : une personne qui a retiré une portée ne la retrouve qu’en rejoignant de nouveau la table, pas au redémarrage de l’API, à l’ouverture d’un micro ni à la reconnexion silencieuse de son téléphone. L’effacement d’une personne supprime ses lignes, et rien ne les recrée tant qu’elle ne rejoint pas la table. L’export personnel les inclut. La notice « Partie enregistrée » et la notification de micro sur Android restent affichées. Hors lien de table, chacun consent à l’écran comme avant.

## Échanges hors conversation

Le bouton « Mettre mon enregistrement en pause » coupe le microphone de cet appareil :
ses pistes audio sont désactivées et ses paquets PCM ne sont plus envoyés. La partie et
les autres appareils continuent. Une reprise de partie par le MD conserve cette pause
personnelle. Un autre microphone partagé peut toujours capter les voix à proximité.

Les messages joueur–MD sont conservés en base, avec l’expéditeur, le destinataire,
l’heure et un accusé de lecture. Seuls ces deux destinataires peuvent les consulter ;
un autre MD ou un fournisseur de calcul ne reçoit pas automatiquement le message.

Les questions privées à l’agent documentaire et leurs réponses sourcées sont conservées
dans `knowledge_jobs` avec `visibility=private`. Le joueur auteur et les MD actuels du
lobby peuvent les consulter. La vue MD les distingue des messages directs et du fil
parlé. Les questions publiques et celles issues de la transcription restent publiques.

Ces deux historiques privés sont exclus des événements partagés, snapshots et exports
de chronique, ainsi que du contexte de l’assistant de transcription. L’export personnel
inclut les messages envoyés/reçus et les questions privées de la personne. Son effacement
supprime ces données, y compris dans la vue MD. Ils suivent aussi la suppression de la
partie et sa rétention de chronique. Les cinquante dernières questions privées sont
consultables dans le lobby ; leur conservation en base n’est pas limitée à cette vue.

## Chat du lobby

Les messages du chat sont conservés en base (`chat_messages`, `chat_recipients`) avec leur auteur, l’heure et leurs destinataires. Un message commençant par `@Nom` n’est visible que de son expéditeur et de ses destinataires, y compris face aux MD et à l’organisateur. Les joueurs installés sur le même téléphone partagent cet écran : un message privé adressé à l’un d’eux s’affiche sur ce téléphone. Le texte n’entre jamais dans le journal partagé : l’événement `chat.message` ne porte que l’identifiant du message, ce qui révèle à chacun qu’un message existe, pas son contenu ni ses destinataires.

Les réponses de l’agent aux questions de table sont recopiées dans le chat pour toute la table, avec le nom de la personne qui a posé la question. Les questions privées restent hors du chat.

Le chat est exclu des exports de chronique et du contexte de l’assistant. L’export personnel inclut les messages écrits et les messages privés reçus. L’effacement d’une personne supprime ce qu’elle a écrit, les réponses à ses questions, les messages privés dont elle était l’unique destinataire, sa ligne dans les résultats d’initiative et sa place à la table ; un message privé à plusieurs personnes reste visible des autres, sans elle. Un texte d’un autre participant qui la citerait n’est pas réécrit. Le chat suit la suppression de la partie et sa rétention de chronique.

Les jets de sauvegarde et la liste de PNJ d’une fiche ne sont servis qu’à sa personne (et aux joueurs de son téléphone), au MJ assis à la table et aux organisateurs. Les noms de PNJ deviennent publics au lancement de `/init`. L’ordre d’initiative et le tour courant sont gardés dans la partie, hors de ce que le serveur renvoie aux clients ; effacer une personne la retire de cet ordre.

## Merlin, l’assistant appelé par son nom

Une réplique finale qui commence par le nom de l’assistant et se lit comme une demande (voir [GM_ASSISTANT.md](GM_ASSISTANT.md)) devient une question publique, comme un appui sur le bouton de question vocale. Seule cette réplique part vers l’agent de règles, sans le nom ; quand le nom et la question arrivent en deux répliques, seule la seconde part. Aucune question de règles, écrite ou parlée, ne porte les répliques de la table : seule la relecture décrite plus bas le fait, sur demande explicite.

La question apparaît dans le chat de tous, avec le nom de la personne attribuée ; une voix non attribuée reste sans nom. Comme toute question de table, elle est conservée dans `knowledge_jobs` et le journal partagé porte son texte (`knowledge.queued`). L’événement `wake.heard` ne porte que l’identifiant de la réplique. Rien n’est journalisé de la transcription, et l’API ne garde en mémoire que des horodatages par personne, en nombre borné.

Le traitement revérifie les consentements des micros sources de la réplique avant la réponse. Sans l’option de lobby « prestataire externe » (`remote_llm_opt_in`, active par défaut pour un lien de table), le texte d’une réplique captée ne part pas vers le prestataire, même si l’agent en ligne du site est configuré : la réponse vient de l’agent local ou d’un extrait de la base. Avec cette option, chaque personne déclarée sur le micro doit avoir son consentement `remote_llm`, sinon la question est abandonnée. Les questions écrites et le bouton de question vocale sont des gestes explicites : ils gardent leur comportement.

Effacer une réplique efface la question qui en découle, sa réponse et leurs copies dans le chat, y compris quand la question était sans nom.

## Relecture des dernières répliques

« Merlin, regarde les 5 derniers dialogues et dis-moi… » et `/ask 5 …` sont le seul parcours qui envoie à un modèle ce que les autres ont dit. Le serveur joint les N dernières répliques finales (10 par défaut, 50 au plus, 500 caractères par réplique, 8 000 au total), sous la forme « personne : texte corrigé ». Il en écarte les répliques partielles, remplacées, effacées ou écartées par la curation, ainsi que la réplique qui pose la question. Les messages privés et le chat ne sont jamais joints.

Vers le prestataire en ligne, il faut l’option de lobby `remote_llm_opt_in`, et chaque réplique n’est jointe que si la personne attribuée a son consentement `remote_llm` actif. Une réplique sans personne attribuée est jointe sous le nom « Inconnu » dans un lobby à lien de table, couvert par le papier, et retirée ailleurs. S’il ne reste rien, ou si l’agent en ligne est coupé, la question passe à l’agent du PC hôte, qui reste dans le lobby et reçoit toutes les répliques de la fenêtre. Sans l’un ni l’autre, seule la personne qui a demandé reçoit un message discret.

La réponse est publique dans le chat, comme une réponse de règles, et indique le nombre de répliques lues. Elle répète ce qui a été dit : elle n’entre pas dans le journal partagé, et effacer l’une de ses répliques efface la réponse, la question et leurs copies dans le chat. Le contenu n’est jamais journalisé.

## Jets de sauvegarde secrets

`/save dex 14` est réservé au MJ et aux organisateurs, à l’écrit uniquement. Le résultat (`save` dans `chat_messages`) contient le jet de chaque joueur assis. Il n’est servi qu’aux organisateurs et à la personne de la place MJ, selon le rôle au moment de la lecture : un MJ retiré de sa place ne le lit plus, et un joueur qui tient la place du MJ sur un téléphone partagé non plus. Il est exclu de tous les exports personnels, celui du MJ compris, puisqu’il porte les jets de tous. Le journal partagé ne porte que son identifiant, comme pour un message privé : un joueur peut voir qu’un message existe, pas son contenu ni sa nature. Effacer une personne retire sa ligne.

## Reprendre un personnage

Le lien de table suffit pour reprendre un personnage invité, même tenu par un autre appareil : le propriétaire du lobby a choisi cette simplicité. Reprendre ajoute une connexion : un personnage peut être connecté depuis plusieurs appareils à la fois, chacun avec son propre microphone, et tous alimentent la même personne, avec son empreinte vocale et ses consentements. L’utilisateur du nouvel appareil n’a pas à consentir de nouveau, et les appareils déjà connectés le restent : aucun n’est prévenu ni déconnecté. Qui détient le lien peut donc, en prenant un personnage invité, lire ses messages privés, télécharger son export personnel (empreinte comprise) et l’effacer : ce lien se partage comme une clé de la table, et se renouvelle depuis le lobby. Un compte qui reprend un personnage invité garde sa connexion, et son microphone reste enregistré à son nom : c’est lui qui consent, et ces consentements sont enregistrés pour son compte. Un personnage lié à un compte ne peut pas être repris ainsi, car il porte les droits et les données de ce compte. Un joueur ajouté à un téléphone (« Ajouter un joueur ») y reste rattaché sans changer l’identité du téléphone.

Quitter une place (`POST /sessions/{id}/seats/{seat}/leave`) ne touche ni à l’empreinte vocale ni aux consentements. Un invité qui quitte déconnecte seulement cet appareil : le personnage reste assis et sa voix reste protégée par la règle des personnages assis. Un compte qui quitte sa place n’est plus un locuteur et retrouve son empreinte à sa prochaine place ; ses microphones s’arrêtent, sur toutes ses connexions. En revanche, une place libérée par l’organisateur n’est plus protégée : l’empreinte de cet invité suit alors la purge normale.

## Parcours individuels

`GET /api/v1/me/export` télécharge l'identité, les consentements, les références vocales personnelles (embeddings et éventuels extraits PCM), les répliques attribuées à cette personne et ses messages (voir plus haut). Aucun mot de passe, jeton, secret de chiffrement ou profil d'autrui n'est exporté. Les enregistrements de micros mélangés ne sont pas inclus. Une réplique UNKNOWN ne peut pas être attribuée personnellement avec certitude.

`GET /api/v1/me/deletion-preview` affiche la portée de l'effacement. `DELETE /api/v1/me` exige la confirmation `SUPPRIMER` ; un compte inscrit doit fournir son mot de passe actuel. CSRF et Origin restent obligatoires. Un invité peut effacer son identité sans compte.

Un microphone partagé contient potentiellement plusieurs personnes : sans séparation acoustique fiable, DungeonBot efface **toutes les répliques provenant des microphones qui incluaient la personne**, et leurs sources/révisions/classifications/audio conservé. L'interface affiche cette règle et les nombres concernés avant l'effacement. Les fragments d'autres micros sans lien avec la personne restent présents.

Le compte, ses sessions de connexion, ses tickets, sa participation, ses consentements, profils, extraits et enrôlements sont effacés. Les événements et l'outbox gardent leur séquence avec les payloads concernés retirés ; leurs anciennes clés d'idempotence sont remplacées par des hashes. Les métadonnées d'exports concernés sont supprimées. Les personnages narratifs restent des éléments de campagne, sans propriétaire personnel. Le texte d'une réplique conservée qui mentionnerait une personne hors de ces liens n'est pas réécrit automatiquement ; le MJ peut la corriger ou supprimer la partie.

Le propriétaire d'une campagne doit d'abord la transférer à un autre membre inscrit actif (`POST /api/v1/campaigns/{id}/transfer`) ou la supprimer. La suppression de compte ne détruit donc pas silencieusement les campagnes de la table. Le transfert garde la campagne et laisse l'ancien propriétaire co-MJ. La suppression de campagne exige que ses captures soient arrêtées.

## Propagation et rejouabilité

L'effacement des données et les tombstones sont commités dans la même transaction. Les tombstones contiennent uniquement la catégorie et un SHA256 d'identifiant, sans voix ni transcription. Ils empêchent un vieux worker, un spool ou une réponse ASR/LLM tardive de recréer un fragment effacé. La vérification se fait également sous le verrou de journal : une arrivée concurrente ne contourne pas l'effacement.

Les commandes privées destinées au worker sont conservées dans `worker_commands`, indépendamment des lignes de personne/session supprimées. Le dispatcher les réessaie toutes les cinq secondes ; il efface la commande après un ACK valide. Le statut opérateur expose le nombre de commandes en attente. Si le GPU est indisponible, la DB est déjà purgée et les anciens événements sont rejetés avec un ACK d'effacement ; la purge mémoire/spool du worker reprend à sa reconnexion.

Le worker ferme les flux concernés sans finaliser une nouvelle réplique, retire audio/embeddings/candidats des buffers et caches, annule les classifications en attente et efface les événements chiffrés correspondants de son spool. Un ACK d'effacement est terminal ; une session inconnue sans tombstone ne justifie pas une perte silencieuse d'événements. Un nouveau profil vocal est rechargé dans les seuls flux des sessions auxquelles la personne participe actuellement.

Un événement `privacy.erased` force les autres navigateurs autorisés à recharger un snapshot, vider l'ancienne timeline et fermer les corrections ouvertes. Une ancienne page historique en cours de téléchargement ne peut pas réinsérer ses lignes après cet événement. Les microphones partagés effacés et leurs anciennes déclarations sont retirés de la vue ; les participants restants peuvent préparer un nouveau groupe sans recharger la page. Les changements de compte/effacements sont propagés aux autres onglets du même navigateur sans transmettre de secret. Quitter l'enrôlement annule une prise inachevée, ferme le microphone et ne l'envoie pas au serveur.

## Durées techniques

- Audio brut de partie : OFF par défaut ; seulement en mémoire pendant la capture.
- Queue VM : au plus 1 500 trames par microphone (30 s de PCM en trames de 20 ms), en mémoire seulement ; queue worker bornée par `QUEUE_FRAMES`. Après une coupure, un client peut renvoyer jusqu'à 30 s d'audio déjà capturé. La VM écarte tout ce qui a été capté pendant une pause de partie ou avant son démarrage, ainsi que ce qui a déjà été transmis.
- Tour de parole worker : `MAX_TURN_SECONDS` (20 s par défaut). Après finalisation, waveform/embedding de fusion gardés en RAM au plus `FUSION_FINALIZE_RETENTION_SECONDS` (15 s par défaut, plafond 30 s), puis purgés par le job chaque seconde. Ce délai permet les finalisations concurrentes ; `FUSION_WINDOW_MS` (2 s) limite séparément l'écart temporel entre segments comparés. L'effacement d'une personne/session purge immédiatement les caches concernés.
- Bridge Qwen optionnel : une seule prise par connexion, au plus 25 s, buffers d'état libérés à la fermeture. Cache multimodal et cache de préfixe vLLM désactivés pour éviter leur réutilisation entre prises. Les allocations physiques CPU/GPU ne sont pas une garantie d'effacement sécurisé de la mémoire par l'OS/pilote.
- Extraits de référence : opt-in séparé ; `VOICE_SAMPLE_DAYS` (7 jours par défaut).
- Profils invités et connexion invitée : `GUEST_TTL_HOURS` (24 h par défaut). L'expiration invalide aussi les candidats du worker.
- Exception des personnages assis : un lobby à lien de table est une campagne. Arrêter la partie n'en termine rien, et l'organisateur peut la relancer des semaines plus tard. **Les empreintes vocales des personnes assises sont donc conservées, sans échéance automatique, jusqu'à ce que l'organisateur supprime le lobby, libère la place, ou que la personne soit effacée.** Le job de rétention repousse à chaque passage l'expiration de leur profil vocal, et ne supprime ni ce profil ni leurs enrôlements en cours, que la partie soit arrêtée ou non : un lobby oublié garde ces empreintes jusqu'à sa suppression. Dès que la place est libérée ou le lobby supprimé, plus rien ne prolonge le profil : il est purgé comme les autres, au plus tard `GUEST_TTL_HOURS` après le dernier passage. Le retrait du consentement et l'effacement s'appliquent immédiatement, assis ou non. La connexion d'un invité assis dure 400 jours, le maximum d'un cookie de navigateur ; passé ce délai, ou pour une connexion plus ancienne, l'appareil reprend son personnage par le lien de table qu'il a gardé, sans rien demander.
- Liens : le lien de table et le lien organisateur durent autant que le lobby, jusqu'à ce que l'organisateur les renouvelle. Le lien de table reste utilisable partie arrêtée.
- Une partie arrêtée n'enregistre rien : seule la capture s'arrête. Le chat, les commandes et les questions de règles restent disponibles.
- Audio de partie conservé : durée de session de 1 à 30 jours, avec consentement de chacun ; purge explicite disponible.
- Chronique : `transcript_retention_days` de la session ; sans durée configurée, conservation jusqu'à suppression explicite. Cette durée ne s'applique pas à un lobby à lien de table, qui n'est jamais terminé : seul l'organisateur le supprime.
- Job de rétention : `RETENTION_INTERVAL_SECONDS` (une heure par défaut). Un matériau expiré peut attendre ce job avant l'effacement physique en base ; l'accès audio vérifie aussi l'expiration.
- Tombstones : conservés afin d'empêcher les rejouages d'anciens spools et sauvegardes. Aucun transcript/audio n'y est stocké.

## Sauvegardes et copies externes

L'effacement SQL est logique ; PostgreSQL et les anciennes sauvegardes peuvent contenir d'anciennes pages jusqu'à leur rotation. Les clés et sauvegardes doivent être protégées séparément. L'opérateur doit définir une durée de sauvegarde, garder le registre d'effacement récent séparément des snapshots historiques et **réappliquer ce registre avant d'ouvrir une base restaurée**. Ne pas réouvrir une ancienne sauvegarde en se fiant uniquement à ses anciens tombstones.

Les scripts locaux de sauvegarde/restauration et de réapplication du registre ont été testés sur SQLite et PostgreSQL ; voir [BACKUP_RESTORE.md](BACKUP_RESTORE.md). La réplication hors machine et un exercice VM restent à organiser. Les exports déjà téléchargés et les copies chez un prestataire distant ne sont pas sous le contrôle de cette base ; leur suppression exige la politique de ces destinataires. Aucun prestataire distant n'est activé par défaut.

Cette description technique ne constitue pas une validation juridique ni une conformité automatique. Les exigences de finalité, information/consentement et analyse d'impact évoquées dans les spécifications doivent être traitées avant une ouverture publique.

Le registre courant chiffré est écrit avant commit dans `ERASURE_JOURNAL_DIR`, puis réconcilié au démarrage. Il doit être conservé séparément des snapshots. L’effacement d’une ancienne génération de consentement/profil ne révoque pas une nouvelle génération explicitement créée après reconsentement. Les restaurations révoquent les accès anciens et scellent les callbacks ML des parties historiques.

La purge des extraits de partie désactive également `retain_audio`. Les écritures de buffers VM et les changements de consentement/purge prennent le même verrou de session : un buffer en cours ne peut pas réinsérer l’audio après ce commit. Un nouveau démarrage en DRAFT/READY exige une configuration explicite et les consentements courants pour réactiver la conservation.

Les lecteurs privés n’utilisent pas d’URL publique : téléchargement authentifié, Blob local, arrêt/annulation et révocation de l’URL à la fermeture ou après changement de confidentialité. Les onglets du même navigateur rechargent leurs vues après retrait/purge ; les abonnés d’une partie réagissent aussi aux événements de consentement/audio. La date d’expiration désactive le lecteur local et l’accès serveur reste vérifié à chaque téléchargement.

Les exports de chronique sont lus dans un snapshot SQL cohérent, par lots de 100, sans spill de transcript sur disque. Une seconde transaction vérifie les accès et le dernier événement d’effacement avant chaque lot et avant validation finale. Un changement invalide l’envoi restant ; les premiers octets déjà délivrés restent une copie externe. Les journaux HTTP de corrélation ne contiennent ni paramètres de recherche, ni corps, ni identifiants de personne, ni secrets.

Les candidats d’identification automatique exigent à la fois un profil/consentement biométrique courant, un consentement capture actif et une participation courante. Le retrait de capture retire les candidats du worker via une commande durable ; handshake et callbacks tardifs revérifient ces droits. Réautoriser la capture renouvelle les candidats du profil conservé, sans imposer un nouvel enrôlement. Le test personnel de profil est une opération biométrique distincte, autorisée par le consentement voiceprint ; son échantillon temporaire n’est pas stocké.

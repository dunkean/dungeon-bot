# Application Android DungeonBot

Garde le micro ouvert écran éteint. L'application affiche le site dans une WebView, mais une fois le
micro démarré, un service de premier plan capture l'audio et parle lui-même au serveur : il ne dépend
plus de la page, qu'Android peut suspendre.

Un seul APK sert tous les lobbies : l'adresse vient du lien de table. Le lien et son origine sont
mémorisés, et l'application rouvre directement le lobby.

## Organisation

- `protocol/` : Kotlin pur, sans dépendance Android. Paquets audio, synchronisation d'horloge,
  reconnexion, tampon circulaire. C'est le code testé sur JVM.
- `app/` : WebView, pont `DungeonBotAndroid`, service micro, `AudioRecord`.

## Compilation (Windows)

Prérequis : SDK Android (plateforme 35, build-tools 35.0.0) et JDK 17. Android Studio n'est pas nécessaire.

```powershell
$env:JAVA_HOME = "C:\Program Files\Java\jdk-17.0.4.1"
cd apps\android
"sdk.dir=$($env:LOCALAPPDATA -replace '\\','/')/Android/Sdk" | Out-File -Encoding ascii local.properties
.\gradlew.bat :protocol:test        # tests JVM
.\gradlew.bat assembleDebug         # app\build\outputs\apk\debug\app-debug.apk
.\gradlew.bat assembleRelease       # APK signé, copié vers apps\web\public\app\dungeonbot.apk
```

Le build du site copie `public/app/dungeonbot.apk` dans `dist/app/`, servi à `/app/dungeonbot.apk`. Ce
fichier est ignoré par Git : un déploiement qui ne synchronise que les fichiers suivis ne l'emporte pas,
il faut le copier à la main dans `apps/web/dist/app/dungeonbot.apk` sur le serveur.

### Signature

Une mise à jour ne s'installe par-dessus la précédente que si la clé est la même. La clé vit hors du
dépôt, dans `~/.dungeonbot/` :

```powershell
keytool -genkeypair -keystore $HOME\.dungeonbot\android-release.jks -storetype PKCS12 `
  -alias dungeonbot -keyalg RSA -keysize 4096 -validity 10000 -dname "CN=DungeonBot, O=DungeonBot, C=FR"
```

Puis `~/.dungeonbot/android-keystore.properties` :

```properties
storeFile=C:/Users/<vous>/.dungeonbot/android-release.jks
storePassword=...
keyAlias=dungeonbot
keyPassword=...
```

**Sauvegardez ces deux fichiers.** Sans eux, il faudra désinstaller l'application pour la mettre à jour.

## Installation

Le MJ envoie un seul lien, `https://dungeonbot.example.org/t#jeton`.

- **Application déjà installée :** toucher le lien ouvre directement le lobby.
- **Pas encore installée :** le lien ouvre le navigateur. Touchez « Installer l'app » tout en haut de la
  page, autorisez la source inconnue si Android le demande, puis ouvrez l'app. Le lien a été copié au
  moment du toucher : l'app le trouve dans le presse-papiers et ouvre le lobby toute seule.
- **Si ce n'est pas le cas :** revenez au navigateur et touchez « Ouvrir dans l'app », ou collez le lien
  sur le premier écran de l'app.

Par USB :

```powershell
& "$env:LOCALAPPDATA\Android\Sdk\platform-tools\adb.exe" -s <série> install -r app\build\outputs\apk\release\app-release.apk
```

Acceptez ensuite le micro et les notifications. Le menu « ⋮ » en haut à droite permet de changer de lien.

Le micro doit être démarré **application ouverte** : Android 14 l'interdit depuis l'arrière-plan. Ensuite,
éteignez l'écran. La notification permanente indique l'état et propose Couper et Arrêter.

## Liens de table

Android n'ouvre l'app sans passer par le navigateur que s'il a vérifié `/.well-known/assetlinks.json` sur
le site, en HTTPS, avec l'empreinte de la clé de signature. Le fichier doit donc être en ligne **avant**
l'installation de l'app.

Si le lien s'ouvre quand même dans le navigateur, c'est que la vérification a échoué. Corrigez-le une fois :
menu « ⋮ » > « Ouvrir les liens de table dans l'app », ou Réglages > Applications > DungeonBot > Ouvrir par
défaut, puis ajoutez `dungeonbot.example.org`. En attendant, « Ouvrir dans l'app » reste disponible sur la page.

```powershell
adb -s <série> shell pm get-app-links fr.dungeonbot.android
adb -s <série> shell pm verify-app-links --re-verify fr.dungeonbot.android
```

N'importe quel site peut déclencher un lien profond. Seul `dungeonbot.example.org` s'ouvre donc sans question
(`-PdeepLinkHost=<hôte>` pour un autre déploiement, à reporter aussi dans `assetlinks.json`). Pour tout
autre site, ou s'il remplacerait un site déjà enregistré, l'app demande confirmation en affichant l'adresse.
Le presse-papiers suit la même règle : un lien vers un autre site remplit seulement le champ. Coller un lien
à la main fonctionne pour tout site HTTPS.

## Xiaomi (MIUI, HyperOS)

Ce sont les systèmes qui coupent le plus agressivement. Sans ces réglages, attendez-vous à perdre le
micro écran éteint. Le menu « ⋮ » > « Réglages Xiaomi pour garder le micro » ouvre les bons écrans quand
ils existent, sinon les informations de l'application. À faire une seule fois :

1. **Démarrage automatique** : activez-le pour DungeonBot.
2. **Économie de batterie** : choisissez « Pas de restriction ».
3. **Applications récentes** : appuyez longuement sur DungeonBot, puis touchez le cadenas.

Si `adb install` échoue, activez « Installer via USB » dans les options de développement (il faut parfois
une carte SIM et un compte Mi connecté).

## Samsung (One UI)

1. Réglages > Applications > DungeonBot > Batterie : choisissez « Non restreinte ».
2. Réglages > Batterie > Limites d'utilisation en arrière-plan : retirez DungeonBot des applications en
   veille et en veille profonde, et désactivez « Mettre les applications inutilisées en veille ».

## Diagnostic

Sans jamais enregistrer ni extraire d'audio :

```powershell
adb -s <série> logcat -s DungeonBotMic
adb -s <série> shell dumpsys activity services fr.dungeonbot.android
adb -s <série> shell dumpsys audio
```

Toutes les 10 secondes, `DungeonBotMic` écrit une ligne `rate` :

```text
rate window=0.9998 total=0.9999 sent=1500 lost=0 buffered=0 reconnects=0 silenced=false
```

- `window`, `total` : échantillons capturés rapportés au temps réel. Doit rester très proche de 1.
- `lost` : trames perdues faute de place dans le tampon de 20 s.
- `buffered` : trames en attente du réseau.
- `silenced=true` : Android rend le micro muet parce qu'une autre application l'utilise.

## Réseau

Pendant une coupure, l'audio reste en mémoire, jamais sur le disque, dans un tampon de 20 s. Il est envoyé
au retour du réseau avec ses index d'échantillons d'origine. Au-delà de 20 s, le plus ancien est perdu.
Couper le micro efface le tampon : rien de ce qui précède ne part ensuite.

Une connexion peut se figer sans jamais se fermer. Le client la considère perdue après 6 s sans aucun
message du serveur pendant l'envoi (15 s micro coupé), l'abandonne sans attendre sa fermeture et se
reconnecte aussitôt, puis renvoie ce que le serveur n'a pas confirmé. Les tentatives suivantes s'espacent
jusqu'à 2 s, avec un peu de hasard pour que les téléphones ne réessaient pas tous ensemble.

Pendant une pause de partie, le téléphone n'envoie plus rien et efface son tampon : rien de ce qui est
capté pendant la pause ne quitte le téléphone, même après la reprise. La notification affiche « Partie en
pause ». Le micro reste ouvert, car rien ne garantit qu'Android le rouvre écran éteint, mais les trames sont
jetées sur le téléphone. La connexion reste ouverte et interroge le serveur toutes les 3 s : la capture
reprend seule, écran éteint, dans les 3 s qui suivent la reprise de la partie.

## Test contre une API locale

`LiveApiTest` fait passer le vrai code de `protocol/` par la vraie API, à travers un relais qui provoque
blocages et coupures. `scripts/live_api.py` lance une API de démonstration sur sa propre base SQLite, avec
un worker factice : ni `data/`, ni vrai worker, ni GPU. Sans `-PliveApi`, le test est ignoré.

```powershell
# Terminal 1, depuis la racine du dépôt (WSL) ; <dossier> doit exister
wsl.exe -- bash -lc 'cd /path/to/dungeon-bot && export PYTHONPATH=apps/api:packages/contracts:packages/knowledge:services/gpu-worker:services/text-processing && .venv/bin/python apps/android/scripts/live_api.py <dossier WSL>'

# Terminal 2, depuis apps\android, une fois <dossier>\live.json écrit
.\gradlew.bat :protocol:test --tests '*LiveApiTest*' -PliveApi=<dossier Windows>\live.json
```

Créez un fichier `stop` dans le dossier pour arrêter l'API. Relancez-la avant chaque essai : le serveur
retient jusqu'où chaque micro a été reçu, et le test repart de l'échantillon 0.

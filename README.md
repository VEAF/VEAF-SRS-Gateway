# VEAF-SRS-Gateway

Passerelle SRS persistante pour les serveurs DCS de la VEAF.

Elle remplace l'appel à `DCS-SR-ExternalAudio.exe` que font les missions à chaque message : un service tient des connexions permanentes avec chaque serveur SRS et y parle par synthèse vocale (Piper) ou en lisant un fichier MP3/OGG.
Plus de fenêtre ni de process par message, plus de texte qui passe par le shell.

Statut : étape (a), « parler », implémentée ; réception en mode Gateway implémentée, sans transcription ; client web (étape c) implémenté, avec son composant sur le site.
La transcription est reportée.
L'étude complète est dans [docs/ETUDE.md](docs/ETUDE.md), l'API dans [docs/API.md](docs/API.md).

Licence : GPL-3.0 (voir `LICENSE`).

## Ce que fait le service

- Des canaux d'émission nommés (`[[channels]]`) : chaque canal ouvre ses connexions sur chaque serveur SRS, sous son nom (« VEAF Missions 1, 2, 3 »).
  La configuration livrée n'a que `missions`, 3 connexions ; une requête choisit son canal par le champ `channel`.
- Chaque connexion est permanente : synchro TCP, voix UDP, `PING` TCP toutes les 30 s, ping UDP toutes les 15 s, reconnexion automatique avec une attente qui double jusqu'à 60 s.
- Au repos, une connexion est en coalition 0, sans radio.
  Pendant un message, elle prend la coalition et la position du message, et garde le nom de son canal : `name` ne sert qu'aux journaux.
- Une fréquence ne porte qu'une émission de la passerelle à la fois sur un serveur, tous canaux confondus, dans l'ordre d'arrivée.
  Des fréquences différentes parlent en même temps, dans la limite des connexions de chaque canal.
  Une connexion émet un message à la fois : trames Opus de 40 ms calées sur l'horloge, numéros de paquet croissants.
  Détail et raisons : [docs/API.md](docs/API.md), « Précisions de l'implémentation ».
- File bornée par canal et par serveur (`max_queue`, 20 par défaut) : au-delà, réponse 429.
- Synthèse Piper sur un seul thread, cache disque des messages déjà dits (même texte, même voix).
- Règle « parler radio » pour les voix françaises : sigles dits comme un mot ou épelés selon l'usage, nombres, fréquences et coordonnées dits selon la phraséologie de la DGAC (« unité », « décimale »).
  Détail, sources et réglages (`[speech]`) : [docs/API.md](docs/API.md), « Parler radio ».
- Réception : une connexion d'écoute par serveur, marquée `Gateway`, qui reçoit toutes les transmissions.
  Elle les assemble par émetteur et par fréquence et ignore celles de la passerelle.
  Sans enregistrement, elle ne garde aucun audio : seulement les transmissions en cours et les 50 dernières (métadonnées), en mémoire.
  Les pilotes la voient comme un spectateur de plus, « VEAF Écoute », dans la liste des clients.
  Une interface interne d'abonnement par fréquence prépare le client web.
  Détail : [docs/API.md](docs/API.md), « Ajout du 2026-12-07 (quater) : réception ».
- Transpondeurs : la connexion d'écoute garde le transpondeur que SRS diffuse pour chaque pilote (codes des modes 1 à 4, IDENT), et `GET /transponders` le sert au bot, un par avion, avec l'identifiant DCS de l'avion.
  La SITAC du site s'en sert pour qu'un contrôleur reconnaisse un contact. Détail : [docs/API.md](docs/API.md), « Ajout du 2026-12-14 : transpondeurs ».
- Enregistrement, seulement sur les serveurs `record = true` (aucun par défaut) : chaque émission, son Opus tel que reçu et une ligne d'index (fréquence, émetteur, heure réelle et heure mission), gardée 30 jours puis effacée.
  Le site liste les émissions d'une période, lit l'une d'elles ou le mixage de toute la période en Ogg Opus (ou en MP3 à débit constant, pour Tacview, avec au choix l'effet radio du client SRS), et efface sur demande la voix d'une personne.
  Pour rejouer un vol sur la SITAC (lot FEAT-RADIO-RECORDING-REPLAY de VMCT). Les joueurs sont prévenus par le message du jour, la connexion SRS et une page de la doc VMCT.
  Détail : [docs/API.md](docs/API.md), « Ajout du 2026-12-18 : enregistrement ».
- API HTTP : `POST /say`, `POST /play`, `GET /health`, `GET /activity`, `GET /transponders`, `/recordings`, avec une clé en en-tête `X-API-Key` ; une clé par client (le bot, le site), dont le nom apparaît dans les journaux.
- Client web : un membre du site écoute et parle depuis son navigateur, par un WebSocket relayé par le nginx du site.
  Le site demande un ticket à usage unique (`POST /web/tickets`) ; chaque utilisateur web devient un client virtuel SRS, « WEB <pseudo> », que les pilotes voient et entendent.
  La passerelle relaie l'Opus tel quel dans les deux sens, sans le décoder.
  Elle donne aussi au navigateur la liste des pilotes humains connectés à SRS, avec leurs radios : le site peut ainsi « suivre un pilote » (ses radios prennent les fréquences du pilote, en direct).
  Détail : [docs/API.md](docs/API.md), « Ajout du 2026-12-07 (quinquies) : client web » ; mesure de charge : [docs/ETUDE.md](docs/ETUDE.md), §13.

## Choix techniques

| Sujet | Choix | Raison |
|---|---|---|
| Voix par défaut | `fr_FR-siwis-medium` (Piper) | Les messages de VEAF sont en français, et la règle « parler radio » ne s'applique qu'aux voix françaises. Celle du spike S1. |
| Voix anglaise | `en_GB-cori-medium` | Le défaut de l'exe actuel (`en-GB`, voix féminine). Cori est une voix féminine britannique de qualité medium, entraînée sur des enregistrements LibriVox du domaine public (jeu de données Hi-Fi TTS, licence CC BY 4.0). Choisie par `voice`. |
| Rééchantillonnage | Filtre polyphase à sinus cardinal fenêtré, en NumPy | Piper sort du 22 050 Hz, SRS veut du 16 kHz. Même méthode que `scipy.signal.resample_poly`, sans ajouter SciPy. Écart à une sinusoïde idéale < 1 %, repliement atténué de plus de 40 dB (tests). |
| Décodage MP3/OGG | `ffmpeg` du système | Paquet Debian compilé pour le x86-64 de base : sûr sur tout CPU x86-64, contrairement à une roue pip dont on ne connaît pas les options de compilation. Décode MP3, Vorbis et Opus, et rééchantillonne en 16 kHz mono en un seul passage. Le format est imposé (`-f mp3` ou `-f ogg`) d'après les premiers octets : ffmpeg ne devine aucun autre format. |
| Opus | `libopus0` du système, par ctypes | Même réglage que SRS : 16 kHz, mono, mode VoIP, trames de 40 ms. |

### Versions figées et CPU de docker2

Depuis le 2026-12-07, la VM docker2 expose le CPU de l'hôte, un i9-9900K : SSE4.2, AVX, AVX2 et FMA (passage fait par Mitch).
Avant, c'était un `kvm64` générique, sans SSE4 ni AVX, sur lequel **NumPy 2.4 refusait de démarrer** (il exige x86-64-v2) : d'où NumPy 2.3 (mesure S1 bis, `docs/ETUDE.md` §10).
La contrainte NumPy < 2.4 ne vient donc plus du CPU. Les versions restent figées telles quelles ; les monter est un changement à part, à vérifier au premier lancement sur docker2.
Les versions exactes sont figées dans `requirements.lock` (image) et `requirements-dev.lock` (tests), générés par :

```powershell
uv pip compile pyproject.toml --python-version 3.12 --python-platform x86_64-manylinux_2_28 --no-header -o requirements.lock
```

```powershell
uv pip compile pyproject.toml --extra dev --python-version 3.12 --python-platform x86_64-manylinux_2_28 --no-header -o requirements-dev.lock
```

Les versions (onnxruntime 1.32.0 notamment) sont celles du jour ; leur démarrage se vérifie au premier lancement sur docker2 (voir « Déploiement »).

## Configuration

Copier `config.example.toml` en `config.toml` (hors git) et l'adapter.
Le fichier est cherché dans cet ordre : option `--config`, variable `SRS_GATEWAY_CONFIG`, `./config.toml`.

Une clé d'API n'est jamais dans le fichier ni dans le dépôt.
Chaque client de l'API a sa clé, dans une variable d'environnement que la configuration nomme :

```toml
[[clients]]
name = "bot"                      # plugin srsgateway de DCSServerBot
key_env = "SRS_GATEWAY_KEY_BOT"

[[clients]]
name = "site"                     # backend de www.veaf.org
key_env = "SRS_GATEWAY_KEY_SITE"
```

Chaque requête est attribuée au client dont elle porte la clé : son nom apparaît dans la ligne « Émission … du client bot … » de chaque message, et au démarrage (« Clients de l'API : bot, site »).
Un refus `401` est journalisé avec la méthode, le chemin et l'adresse de l'appelant (seule l'adresse du pair, « via … », est toujours fiable : voir `docs/API.md`), jamais avec la clé reçue.
Une variable absente, une clé trop courte ou deux clients avec la même clé arrêtent le démarrage.

Sans bloc `[[clients]]`, la passerelle accepte une seule clé, sous le nom `default` :

- variable d'environnement `SRS_GATEWAY_API_KEY` (prioritaire) ;
- ou `api_key_file` dans `[gateway]` : un fichier qui ne contient que la clé.

Avec des blocs `[[clients]]`, ces deux réglages sont ignorés (un avertissement le dit au démarrage), sauf si un client nomme `SRS_GATEWAY_API_KEY` dans son `key_env`.

Une clé fait au moins 16 caractères. Pour en générer une :

```powershell
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Les canaux se déclarent par des blocs `[[channels]]` (`id`, `name`, `connections`).
Sans bloc, la passerelle crée `missions` (« VEAF Missions », 3 connexions).
`config.example.toml` donne en commentaire `atc` (4 connexions) et `web` (2 connexions).
Chaque connexion est un client SRS de plus sur chaque serveur : 3 connexions et 6 serveurs font 18 clients.

La réception ouvre une connexion d'écoute de plus par serveur, sauf si le bloc `[[servers]]` dit `receive = false`.
La section `[reception]` règle son nom (`name`, « VEAF Écoute »), le silence qui ferme une transmission (`close_after_ms`, 300), la taille de l'historique (`history`, 50 par serveur) et la file de chaque abonné (`subscriber_queue`, 50 paquets).

L'enregistrement se met en marche serveur par serveur, par `record = true` dans son bloc `[[servers]]` (il demande `receive = true`).
Ne le mettre que sur un serveur dont les joueurs sont prévenus : message du jour, connexion SRS, page de la doc VMCT.
La section `[recording]` règle le dossier (`dir`, `/data/recordings` dans l'exemple, dans le volume `/data`), la conservation (`retention_days`, 30), les clients qui lisent et effacent (`clients`, `["site"]`), la longueur maximale d'une émission (`max_transmission_s`, 300), d'un mixage (`max_mix_s`, 6 h) et d'une période listée (`max_list_s`, 24 h), et la place libre en dessous de laquelle plus rien n'est écrit (`min_free_mb`, 1024).
Au démarrage, le journal dit en avertissement quels serveurs sont enregistrés.
Compter une dizaine de Mo par soirée et par serveur enregistré (`docs/API.md`, « Volume et charge »).

La section `[web]` règle le client web : clients qui demandent des tickets (`ticket_clients`, `["site"]`), préfixe de l'indicatif (`"WEB "`), nombre de sessions (`max_sessions`, 20 ; `max_sessions_per_server`, 10), durée maximale d'une émission (`max_tx_s`, 60), nombre de fréquences d'une même émission (`max_tx_frequencies`, 4) et fréquences de garde réservées aux admins.

Les voix Piper (`<voix>.onnx` et `<voix>.onnx.json`) vont dans `voices_dir`.
Une voix listée dans `allowed_voices` mais absente du disque est ignorée, avec un avertissement ; la voix par défaut doit être là, sinon le service ne démarre pas.

## Lancement local (Windows)

Prérequis : Python 3.12, [uv](https://docs.astral.sh/uv/), `ffmpeg` dans le `PATH`, et `opus.dll` (dans le dossier `ExternalAudio` du zip de la release SRS).

1. Créer l'environnement :

   ```powershell
   uv venv --python 3.12 .venv
   ```

   ```powershell
   uv pip install --python .venv -r requirements-dev.lock
   ```

   ```powershell
   uv pip install --python .venv --no-deps -e .
   ```

2. Télécharger les voix :

   ```powershell
   .venv\Scripts\python -m piper_tts.download_voices --download-dir voices en_GB-cori-medium fr_FR-siwis-medium
   ```

3. Écrire `config.toml` (depuis `config.example.toml`) avec `voices_dir = "voices"`, `cache_dir = "cache"`, et sous `[opus]` le chemin de `opus.dll`.

4. Lancer :

   ```powershell
   $env:SRS_GATEWAY_API_KEY = "<la clé>"; .venv\Scripts\srs-gateway --config config.toml
   ```

5. Essayer avec un serveur SRS **local** déclaré dans `config.toml` (`host = "127.0.0.1"`, `srs_port = 5002`), sur sa fréquence de test 108.0 (écho à l'émetteur seul) :

   ```powershell
   Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8080/say -Headers @{ "X-API-Key" = $env:SRS_GATEWAY_API_KEY } -ContentType "application/json" -Body '{"srs_port": 5002, "frequencies": [108.0], "text": "Radio check"}'
   ```

## Tests

```powershell
$env:OPUS_LIBRARY = "<chemin>\opus.dll"; .venv\Scripts\python -m pytest -q
```

- Sans `OPUS_LIBRARY`, les tests cherchent la libopus du système (c'est le cas sous Linux et en CI).
- Les tests de synthèse réelle demandent les voix dans `voices/` (ou `SRS_GATEWAY_VOICES_DIR`) ; sans elles, ils sont sautés.
- Le test d'intégration lance un vrai serveur SRS 2.4.1.0 sur `127.0.0.1:5998` et vérifie qu'un pilote bleu entend la passerelle, qu'un pilote rouge ne l'entend pas (sécurité par coalition), que deux fréquences parlent en même temps, et que deux canaux sur une même fréquence passent l'un après l'autre.
  Il vérifie aussi la réception : la connexion d'écoute entend un pilote bleu et un pilote rouge, ignore les messages de la passerelle, et apparaît aux pilotes comme un spectateur.
  Il est sauté sans `SRS_SERVER_EXE` :

  ```powershell
  $env:SRS_SERVER_EXE = "<chemin>\SRS-Server-Commandline.exe"; .venv\Scripts\python -m pytest -q tests\test_integration_srs.py
  ```

- Lint : `.venv\Scripts\ruff check .` et `.venv\Scripts\ruff format --check .`

La CI GitHub Actions lance le lint, tous les tests (voix téléchargées et mises en cache) et la construction de l'image Docker.

## Déploiement prévu sur docker2

Rien n'est déployé par ce dépôt. Le déploiement est fait par la session ou la personne qui pilote l'étape (a).

`Dockerfile` : base `python:3.12-slim`, `libopus0` et `ffmpeg` de Debian, versions figées, utilisateur sans droits.
`docker-compose.yml` : exemple pour docker2.

- Port HTTP interne `8080` (`listen_port` ; le contrôle de santé de l'image suit ce réglage), publié sur `127.0.0.1:8090` pour un contrôle depuis docker2 lui-même.
- Volume `/data` : voix (`/data/voices`) et cache (`/data/cache`).
- `config.toml` monté en lecture seule sur `/config/config.toml` ; clés dans un fichier `.env` à côté du compose (hors git), passé en entier au conteneur (`env_file`).
- Bornes : 1 CPU, 1 Go de mémoire. Mesure locale : environ 460 Mo avec les deux voix chargées.

### Exposition HTTPS

Le proxy de docker2 est `nginx-proxy`, avec `acme-companion` pour les certificats Let's Encrypt.
La passerelle y est exposée sous `https://docker2.veaf.org`.
Le proxy atteint le conteneur par le réseau Docker externe `webproxy`, sur son port interne `8080`.

Ces réglages vont dans un `docker-compose.override.yml` à côté du compose, hors git :

```yaml
services:
  srs-gateway:
    environment:
      VIRTUAL_HOST: docker2.veaf.org
      VIRTUAL_PORT: "8080"
      LETSENCRYPT_HOST: docker2.veaf.org
    networks:
      - default
      - webproxy

networks:
  webproxy:
    external: true
```

Seule la machine DCS a le droit d'appeler la passerelle (`docs/ETUDE.md` §8.2).
Le filtre est un fichier du proxy, `vhost.d/docker2.veaf.org`, que `nginx-proxy` inclut dans le bloc `server` de ce nom :

```nginx
allow <adresse IP de la machine DCS>;
deny all;
```

Ni la clé ni l'adresse IP ne vont dans le dépôt.

### Client web : réseau du site

Le navigateur n'atteint pas la passerelle directement : le nginx du site relaie `/srs/ws` vers `srs-gateway:8080`.
La passerelle doit donc être aussi sur le réseau Docker du site, `website_default`.
Dans `docker-compose.override.yml`, en plus de `webproxy` :

```yaml
services:
  srs-gateway:
    networks:
      - default
      - webproxy
      - website_default

networks:
  website_default:
    external: true
```

Le client `site` de `[[clients]]` doit exister : c'est sa clé qui demande les tickets (`[web] ticket_clients`).

### Étapes

Dans le dossier du compose sur docker2 :

1. Construire l'image : `docker compose build`.
2. Vérifier qu'elle démarre sur le CPU de docker2 (NumPy, onnxruntime, libopus) :
   `docker compose run --rm srs-gateway python -c "import numpy, onnxruntime, piper_tts; from srs_gateway.opus import load_library; load_library(); print('ok')"`.
3. Télécharger les voix dans le volume :
   `docker compose run --rm srs-gateway python -m piper_tts.download_voices --download-dir /data/voices en_GB-cori-medium fr_FR-siwis-medium`.
4. Démarrer : `docker compose up -d`, puis contrôler `GET /health` avec la clé.
5. Premier essai réel sur la fréquence de test 108.0 d'un serveur (écho à l'émetteur seul, personne d'autre n'entend).

### Passage aux clés par client

Avant : une seule clé, `SRS_GATEWAY_API_KEY` dans `.env`, partagée par le bot et le site.
Après : le bot et le site ont chacun leur clé ; l'ancienne disparaît.
L'ancienne clé reste acceptée pendant le passage, sous le nom `ancienne` : aucun client n'est coupé, et les journaux disent qui l'utilise encore.

Sur docker2, dans le dossier du compose :

1. Mettre à jour `docker-compose.yml` avec la version du dépôt : elle passe tout `.env` au conteneur (`env_file`). L'ancienne ne passait que `SRS_GATEWAY_API_KEY`.
2. Générer deux clés, une pour le bot et une pour le site (commande plus haut, une fois par clé).
3. Les ajouter à `.env`, à côté de `SRS_GATEWAY_API_KEY`, qui ne change pas :

   ```sh
   SRS_GATEWAY_KEY_BOT=<clé du bot>
   SRS_GATEWAY_KEY_SITE=<clé du site>
   ```

4. Ajouter à `config.toml` :

   ```toml
   [[clients]]
   name = "bot"
   key_env = "SRS_GATEWAY_KEY_BOT"

   [[clients]]
   name = "site"
   key_env = "SRS_GATEWAY_KEY_SITE"

   [[clients]]                       # à retirer à l'étape 9
   name = "ancienne"
   key_env = "SRS_GATEWAY_API_KEY"
   ```

5. Reconstruire et relancer : `docker compose build`, puis `docker compose up -d`.
6. Contrôler le démarrage : `docker compose logs srs-gateway | grep "Clients de l'API"` doit afficher `bot, site, ancienne` (ligne de niveau `INFO` : `log_level` à `INFO`, la valeur par défaut).
7. Donner sa clé à chaque client :
   - machine DCS : la clé du bot dans la configuration du plugin `srsgateway` de DCSServerBot, puis relancer le plugin ;
   - site : la clé du site dans la variable `SRS_GATEWAY_KEY` du backend de www.veaf.org, puis le relancer.
8. Faire parler chaque client une fois, puis lire le journal : `docker compose logs srs-gateway | grep Émission`.
   Chaque ligne doit dire `du client bot` ou `du client site`, aucune `du client ancienne`.
9. Retirer le bloc `ancienne` de `config.toml` et la ligne `SRS_GATEWAY_API_KEY` de `.env`, puis `docker compose up -d`.
   Le journal de démarrage doit afficher `Clients de l'API : bot, site`.

Retour arrière : retirer les blocs `[[clients]]` de `config.toml` et avoir `SRS_GATEWAY_API_KEY` dans `.env` (après l'étape 9, l'y remettre, et donner cette clé aux deux clients) ; la passerelle revient à la clé unique (`default`).

Le dossier `spikes/` contient les scripts de preuve de concept jetables de l'étude.

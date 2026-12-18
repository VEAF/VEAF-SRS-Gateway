# Étude — passerelle SRS VEAF

Date : 2026-12-07.
Statut : étude. L'étape (a) est implémentée ; ses écarts avec l'étude sont au §11.
Nom de travail du projet : `VEAF-SRS-Gateway` (voir décision D1).

## 0. Résumé

La passerelle est un service persistant qui parle le protocole de SRS sans lancer `DCS-SR-ExternalAudio.exe`.
Elle sert trois usages, livrés dans cet ordre : (a) parler par TTS, (b) écouter et transcrire, (c) client SRS dans le navigateur.

Ce que la lecture du code de SRS 2.4.1.0 change par rapport à l'idée de départ :

1. Le protocole est simple : du JSON ligne par ligne en TCP, et des paquets Opus en UDP sur le même port. Aucun chiffrement réseau.
2. Le serveur SRS ne contrôle ni la portée ni la ligne de vue : c'est le client qui reçoit qui les calcule. Un émetteur sans position est entendu partout.
3. Depuis la 2.3.x, SRS a un **mode Gateway** prévu pour ce genre d'outil : un client marqué `Gateway` reçoit toutes les transmissions du serveur, toutes fréquences et coalitions. Le même mode permet de déclarer des clients « virtuels » sur une seule connexion. C'est exactement ce qu'il faut pour (b) et (c).
4. Le mot de passe EAM ne sert pas à la passerelle : le serveur croit la coalition que le client déclare, et la sécurité par coalition est désactivée sur les 6 serveurs VEAF.
5. Un projet existant fait déjà SRS + STT + TTS : **SkyEye** (Go, MIT, actif). Il sert de référence et de mesure, pas forcément de base.

Reco assumée : un **service Python autonome** (asyncio + FastAPI), en conteneur sur **docker2** (à côté du site), avec une connexion SRS par serveur en mode Gateway et la TTS par **Piper**.
La STT (faster-whisper) est **reportée** : c'est la seule brique lourde, et les serveurs n'ont pas de GPU (§6, §8).
Le détail et les alternatives sont au §5 ; les décisions à prendre sont dans la conclusion.

## Sources lues

- SRS : dépôt `ciribob/DCS-SimpleRadioStandalone`, commit `d71501c` du 2026-11-28, licence GPL-3.0. Fichiers cités par leur chemin dans ce dépôt.
- Version SRS en production : 2.4.1.0 sur les 6 serveurs (relevé par l'API du bot le 2026-12-07).
- Réglages SRS VEAF : `VEAF-Servers/users/veaf/Saved Games/*/Config/SRS.cfg`.
- VMCT : `src/scripts/veaf/veafRadio.lua` (`_transmitViaSRS`), `src/scripts/community/DCS-SimpleTextToSpeech.lua`.
- DCSServerBot VEAF : `Scripts/net/DCSServerBot/DCSServerBot.lua` (`dcsbot.sendBotTable`), `services/music`.
- Site : `VEAF/website-2026`, branche `main` du 2026-12-06 (FastAPI, Vue 3, Leaflet, JWT).
- SkyEye : dépôt `dharmab/skyeye`, `pkg/simpleradio`, `docs/ADMIN.md`.
- Métadonnées GitHub (licence, dernière activité) relevées par l'API GitHub le 2026-12-07.

Ce qui n'est pas sourcé est marqué « estimation » ou « à mesurer ».

---

## 1. Le protocole SRS

### 1.1 Vue d'ensemble

Un client SRS ouvre deux canaux vers le **même port** du serveur (5002, 5102, 5202, 5302, 5402, 5502 chez VEAF) :

| Canal | Transport | Contenu |
|---|---|---|
| Synchro | TCP | Messages JSON, un par ligne (`\n`), UTF-8 |
| Voix | UDP | Paquets binaires : Opus + fréquences + identifiants |

Il n'y a **aucun chiffrement** ni authentification au niveau réseau.
Le champ « Encryption » des paquets voix simule le chiffrement des radios en jeu ; ce n'est pas de la cryptographie.

Sources : `Common/Network/Client/TCPClientHandler.cs`, `Common/Network/Server/UDPVoiceRouter.cs` (écoute UDP sur `GetServerPort()`).

### 1.2 Synchro TCP

Format : `NetworkMessage` sérialisé en JSON (`System.Text.Json`, noms de propriétés en PascalCase), suivi de `\n`.
Source : `Common/Models/NetworkMessage.cs`.

Champs : `Client`, `MsgType`, `Clients`, `ServerSettings`, `ExternalAWACSModePassword`, `Version`.

Types de messages (`MsgType`, entier) :

| Valeur | Nom | Sens |
|---|---|---|
| 0 | UPDATE | Métadonnées d'un client, sans radios |
| 1 | PING | Maintien de connexion |
| 2 | SYNC | Le client s'annonce ; le serveur répond avec la liste des clients et ses réglages |
| 3 | RADIO_UPDATE | Métadonnées + radios d'un client |
| 4 | SERVER_SETTINGS | Réglages du serveur |
| 5 | CLIENT_DISCONNECT | Un client est parti |
| 6 | VERSION_MISMATCH | Version refusée |
| 7 | EXTERNAL_AWACS_MODE_PASSWORD | Demande EAM ; réponse avec la coalition obtenue |
| 8 | EXTERNAL_AWACS_MODE_DISCONNECT | Sortie volontaire du mode EAM |
| 9 | GATEWAY_CLIENT_FULL_UPDATE | Déclare ou met à jour un client virtuel (mode Gateway) |
| 10 | GATEWAY_CLIENT_METADATA_UPDATE | Métadonnées d'un client virtuel |
| 11 | GATEWAY_CLIENT_DISCONNECT | Retire un client virtuel |

Déroulé d'une connexion (`TCPClientHandler.ClientSyncLoopAsync`) :

1. Le client ouvre le TCP et envoie `SYNC` avec son état (`SRClientBase` : `ClientGuid`, `Name`, `Coalition`, `RadioInfo`, `LatLngPosition`, `AllowRecord`, `Seat`, `Gateway`…).
2. Le serveur répond `SYNC` avec tous les clients connectés, ses réglages et sa version, puis diffuse le nouveau client aux autres.
3. Ensuite, le client envoie `RADIO_UPDATE` quand ses radios changent, `UPDATE` quand ses métadonnées changent, et au moins un message toutes les 180 s (`Constants.CLIENT_UPDATE_INTERVAL_LIMIT`).
4. Le client reçoit en continu les `UPDATE`, `RADIO_UPDATE` et `CLIENT_DISCONNECT` des autres : il tient donc l'annuaire de qui est sur quelle fréquence.

Le `ClientGuid` est un « ShortGuid » de 22 caractères ASCII (`Common/Models/ShortGuid.cs`).

Le serveur ne déconnecte pas un client inactif : `LastMessageReceived` est écrit mais jamais lu (`SRSClientSession.cs`).
Le délai d'inactivité de 600 s est un réglage **du client** (`GlobalSettingsStore.cs`, `IdleTimeOut`), donc à notre main.

### 1.3 Voix UDP

Mise en route (`Common/Network/Client/UDPVoiceHandler.cs`) :

1. Le client envoie au port UDP du serveur un paquet de 22 octets : son GUID en ASCII.
2. Le serveur note l'adresse source comme port voix du client et renvoie les mêmes 22 octets.
3. Le client répète ce ping toutes les 15 s ; il refait la mise en route s'il ne reçoit rien pendant 42 s.

Format d'un paquet voix (`Common/Models/UDPVoicePacket.cs`, entiers en little-endian) :

| Segment | Champ | Taille |
|---|---|---|
| En-tête | Longueur totale du paquet | 2 octets (UInt16) |
| | Longueur de l'audio | 2 octets (UInt16) |
| | Longueur du bloc fréquences | 2 octets (UInt16) |
| Audio | Trame Opus | variable |
| Fréquences (×N) | Fréquence en Hz | 8 octets (double) |
| | Modulation (0 AM, 1 FM, 2 INTERCOM, 3 DISABLED, 4 HAVEQUICK, 5 SATCOM, 6 MIDS, 7 SINCGARS) | 1 octet |
| | Chiffrement simulé (0 = aucun) | 1 octet |
| Fixe | UnitId | 4 octets (UInt32) |
| | Numéro de paquet | 8 octets (UInt64) |
| | Nombre de retransmissions | 1 octet |
| | GUID du client d'origine de la transmission | 22 octets ASCII |
| | GUID du client émetteur | 22 octets ASCII |

Un paquet porte **plusieurs fréquences** : une seule trame audio part sur toutes à la fois.
Le serveur identifie l'émetteur par les 22 derniers octets.

### 1.4 Opus

- Encodage côté émetteur : 16 kHz, mono, trames de 40 ms (640 échantillons), mode `Voip` de libopus.
  Sources : `Common/Constants.cs` (`MIC_SAMPLE_RATE`, `MIC_INPUT_AUDIO_LENGTH_MS`), `DCS-SR-ExternalAudio/Audio/AudioGenerator.cs` (`OpusEncoder.Create(16000, 1, Application.Voip)`).
- Débit : celui par défaut de libopus, rien n'est forcé dans ExternalAudio.
- Décodage côté récepteur : à 48 kHz mono (`Common/Audio/Providers/AudioProvider.cs`), avec un tampon de gigue de 50 ms (`Constants.JITTER_BUFFER`).
- Cadence d'émission : un paquet toutes les 40 ms, soit 25 paquets par seconde (`ExternalAudioClient.SendAudioAsync`).

Point important pour la STT : les effets radio (bruit, filtre, saturation) sont appliqués **à la réception**, par chaque client.
Le paquet transporte la voix du micro, au plus débruitée par le préprocesseur Speex de l'émetteur : c'est le meilleur cas pour la reconnaissance.
Source : la chaîne d'effets est dans `Common/Audio/Providers/ClientEffectsPipeline.cs`, appelée par le mixage de réception `RadioMixingProvider.cs`.

### 1.5 Versions

- Le serveur refuse un client de version inférieure à `1.9.0.0` (`UpdaterChecker.MINIMUM_PROTOCOL_VERSION`), et le client refuse un serveur de version inférieure.
  Il n'y a pas de refus d'un client plus récent.
- La passerelle doit envoyer un champ `Version`. Envoyer la version du serveur cible (2.4.1.0) est le choix le plus sûr.
- Le drapeau `Gateway` date de la 2.3.2.0 (commit « Add a new Gateway flag » du 2025-09-28, release 2.3.2.0 du même jour).
- Les clients virtuels (`GATEWAY_CLIENT_*`) arrivent avec les commits « DIS Gateway changes » (2025-11-23) et « Finish DIS support » (2025-12-28) ; première release qui les contient probablement : 2.3.4.0 du 2026-01-04 (à confirmer, déduit des dates).
- VEAF tourne en 2.4.1.0 : tout est disponible.

Risque : les serveurs SRS VEAF sont en `autoupdate: true` (config du bot).
Une mise à jour de SRS peut casser la passerelle sans prévenir. Voir §9, risques.

---

## 2. Rejoindre un serveur hors DCS

### 2.1 Ce que fait vraiment le serveur

Lecture de `Common/Network/Server/ServerSync.cs` et `UDPVoiceRouter.cs` :

- **Coalition** : le serveur enregistre la coalition que le client déclare dans `SYNC` ou `RADIO_UPDATE`, sans la contrôler.
  Le mot de passe EAM ne sert qu'à transformer un mot de passe en coalition (bleu = 2, rouge = 1) ; un client peut aussi déclarer sa coalition directement.
- **Routage d'un paquet voix** : pour chaque autre client, le serveur l'envoie si :
  1. la fréquence est une fréquence « lobby globale » (`GLOBAL_LOBBY_FREQUENCIES`), ou le destinataire est marqué `Gateway` ;
  2. sinon, si la sécurité par coalition est désactivée ou si les coalitions sont égales, et si une radio du destinataire peut entendre cette fréquence, cette modulation et ce chiffrement (`RadioInfo.CanHearTransmission`).
- Les fréquences de test (`TEST_FREQUENCIES`) renvoient le paquet **à l'émetteur seul** : c'est un écho.
- Le serveur ignore l'audio d'un spectateur (coalition 0) si `SPECTATORS_AUDIO_DISABLED` est vrai, et l'audio d'un client mis en sourdine.
- Le serveur **ne vérifie pas** que l'émetteur a une radio réglée sur la fréquence où il parle.

### 2.2 Portée et ligne de vue

Elles sont calculées **par le client qui reçoit** (`DCS-SR-Client/Audio/Managers/UDPClientAudioProcessor.cs`, `HasLineOfSight` et `InRange`).
Si l'émetteur ou le récepteur n'a pas de position valide, le client considère que le signal passe.
Le client qui reçoit doit aussi connaître l'émetteur dans son annuaire : `InRange` rend « faux » pour un GUID inconnu.

Conséquences :

- Une émission de la passerelle **sans position** est entendue par tous les pilotes réglés sur la fréquence, quelle que soit la distance.
- Avec une position (`LatLngPosition`), comme le fait VMCT aujourd'hui (`-L -O -A`), la portée et le relief jouent comme pour un vrai poste.
- Pour écouter, la passerelle n'a aucun calcul de portée à faire : elle reçoit tout ce que le serveur lui route.

### 2.3 Réglages des serveurs VEAF

Relevé dans les 6 `SRS.cfg` (mots de passe non reproduits ici) :

| Réglage | Valeur | Effet pour la passerelle |
|---|---|---|
| `EXTERNAL_AWACS_MODE` | True partout | Inutile pour la passerelle (voir 2.1) |
| `COALITION_AUDIO_SECURITY` | False partout | Tout client entend toutes les coalitions |
| `SPECTATORS_AUDIO_DISABLED` | false partout | Un émetteur coalition 0 est relayé |
| `LOS_ENABLED`, `DISTANCE_ENABLED` | True, sauf private2 | Calcul côté pilote ; joue si on envoie une position |
| `GLOBAL_LOBBY_FREQUENCIES` | 248.22, 30.0, 127.0 | Entendues de tous |
| `TEST_FREQUENCIES` | 108.00 (247.2, 120.3 sur private2) | Écho : idéal pour un premier test sans déranger personne |
| `TRANSMISSION_LOG_ENABLED` | false | Le journal natif du serveur est coupé |

### 2.4 Ce qu'il faut pour entendre et émettre

**Entendre une fréquence donnée**, deux façons :

1. Client normal : déclarer des radios réglées sur les fréquences voulues dans `RadioInfo.radios`. Limite : 11 radios, dont la n° 0 est l'intercom (`Constants.MAX_RADIOS`).
2. Client `Gateway = true` : le serveur envoie tout ; la passerelle trie elle-même. Aucune limite de fréquences.

**Émettre** : être connecté (SYNC fait, sinon les pilotes ne connaissent pas le GUID), avoir fait la mise en route UDP, puis envoyer les paquets toutes les 40 ms avec la liste des fréquences.
Coalition : celle qui convient au message (0 spectateur, 1 rouge, 2 bleu), sans mot de passe.

**Plusieurs identités sur une connexion** (pour (c)) : la passerelle déclare des clients virtuels par `GATEWAY_CLIENT_FULL_UPDATE`.
Le serveur les montre aux autres comme des clients normaux, accepte leurs paquets voix venant du port de la passerelle, et ne leur route rien (`if (client.Value.GatewayClient || ip == null) continue;`) : la passerelle distribue elle-même ce qu'ils doivent entendre.
C'est le mécanisme que SRS a créé pour son pont DIS.

Transparence : la passerelle apparaît dans la liste des clients SRS, sous le nom qu'on lui donne (« VEAF Passerelle » par exemple).
Les pilotes voient donc qu'une écoute existe.

---

## 3. Clients SRS existants hors de l'exe

Relevé GitHub du 2026-12-07.

| Projet | Langage | Licence | Dernière activité | Ce qu'il fait | Intérêt pour nous |
|---|---|---|---|---|---|
| `ciribob/DCS-SimpleRadioStandalone` (Common, ExternalAudio, Mobile) | C# .NET 10 | GPL-3.0 | 2026-11 | Référence du protocole ; client mobile MAUI | Référence absolue ; voir §5 sur la réutilisation |
| `dharmab/skyeye` (`pkg/simpleradio`) | Go | MIT | 2026-12, v1.10.1 | Bot GCI : client SRS complet, STT whisper.cpp, TTS Piper | La meilleure référence lisible et testée ; mesures STT publiées |
| `DCS-gRPC/rust-server` (`srs/`) | Rust | AGPL-3.0 | 2026-09 | Module SRS + TTS (cloud et Windows) dans DCS-gRPC | Écarté par David (trop lourd, ne sert pas le site) |
| `uriba107/HoundTTS` | C++ | MIT | 2026-11 | Extension DLL pour DCS : TTS Piper/SAPI/Azure/Google directement vers SRS | Alternative à (a) seul, côté mission ; ne fait ni (b) ni (c) |
| `Neodyn/Project-DARKSTAR` | C# | GPL-3.0 | 2026-12 | Assistant vocal qui rejoint SRS en EAM | Jeune (2026-09), à suivre |
| `neboman11/overlordbot-local` | Python | AGPL-3.0 | 2026-11 | Réécriture d'OverlordBot, « investigation » du protocole | Jeune, 0 étoile ; à lire pour le Python |
| `GruffyPuffy/dcs-atc` | Python | MIT | 2026-12 | « Petit bricolage » d'ATC d'entraînement sur SRS | Exemple Python léger |
| `KanikaBreed/dcs-srs-rust` | Rust | GPL-3.0 | 2026-11 | Client radio multiplateforme | Créé il y a 3 semaines |
| `uriba107/srs-tunes` | Rust | MIT | 2026-02 | Bot musique vers SRS | Exemple d'émission seule |
| `Fox3Luck/Radio-Mod` | HTML | aucune | 2026-02 | Application web de diffusion audio/TTS vers SRS | Pas de licence : on ne peut rien en reprendre |
| `shalevohad/DCS-SRS-RecordingClient` | C# | aucune | 2025-10 | Client d'enregistrement | Idem |

Constat :

- Aucune bibliothèque Python de référence, maintenue et adoptée. Les projets Python existants sont récents et confidentiels.
- Aucun client web SRS ouvert et utilisable.
- Le DCSServerBot VEAF lance lui aussi l'exe : son service `music` appelle `DCS-SR-ExternalAudio.exe` (`services/music/README.md`). La passerelle pourrait le servir plus tard.

---

## 4. La TTS de `DCS-SR-ExternalAudio.exe`

Source : `DCS-SR-ExternalAudio/Audio/AudioGenerator.cs` et `Client/Program.cs`.

Moteurs :

1. **Local Windows** (`System.Speech`, SAPI) : choix de la voix par nom (`-V`) ou par indices (genre, culture). C'est le moteur par défaut.
2. **Google Cloud TTS** si on passe un fichier de clés (`-G`), avec SSML possible (`-z`).
3. **Azure Speech** si on passe clé et région (`-a`).
4. Lecture d'un **MP3 ou OGG** (`-i`), rééchantillonné en 16 kHz mono.

Chaîne : texte → PCM 16 bits 16 kHz mono → trames Opus de 40 ms → un paquet toutes les 40 ms.
Valeurs par défaut : culture `en-GB`, genre `female`, coalition 1, port 5002, nom `DCS-STTS`, UnitId 1000.

L'exe ne se connecte qu'en local : l'adresse est fixée à `IPAddress.Loopback`, l'option d'adresse est commentée.

Ce que VMCT envoie aujourd'hui (`veafRadio._transmitViaSRS`) : texte ou fichier, fréquences, modulations, coalition, port, nom, position éventuelle.
Pas de voix ni de culture : c'est donc la voix SAPI choisie par les défauts (`en-GB`, féminine).
L'appel passe par `os.execute('start /min …')`, ce qui ouvre une fenêtre et démarre un process .NET à chaque message, et demande de nettoyer le texte des caractères dangereux pour le shell.
Appelants relevés : `veafRadio.lua`, `veafGroundAI.lua`, `CTLD.lua`, `DCS-SimpleTextToSpeech.lua`.

Ce qu'on peut réutiliser :

- La chaîne audio (16 kHz, Opus Voip, 40 ms) : à reproduire à l'identique.
- Les moteurs : SAPI n'est accessible qu'en .NET ou par COM sous Windows ; Google et Azure ont des SDK Python.
- Le code lui-même seulement si la passerelle est en GPL-3.0 (voir D3).

Proposition de moteur pour la passerelle : **Piper** (TTS neuronale locale, hors ligne, rapide sur CPU).
Voix françaises publiées : `fr_FR-siwis`, `fr_FR-tom`, `fr_FR-upmc`, `fr_FR-gilles`, `fr_FR-mls` (fichier `voices.json` de `rhasspy/piper-voices`, 190 voix au total).
Le projet Piper a migré vers `OHF-Voice/piper1-gpl` (GPL-3.0, actif) ; l'ancien dépôt `rhasspy/piper` (MIT) est archivé.
SAPI reste possible en option pour garder les voix actuelles.

---

## 5. Langage et forme recommandés

### 5.1 Ce que la réutilisation du code SRS coûte vraiment

Le code client de SRS (`Common`) est construit autour de singletons : `ConnectedClientsSingleton.Instance`, `SyncedServerSettings.Instance`, `EventBus.Instance`.
`TCPClientHandler` vide l'annuaire global à sa création.
On ne peut donc **pas** ouvrir 5 connexions vers 5 serveurs dans un même process avec ce code tel quel.
Il faut réécrire la couche client dans tous les cas, ou lancer un process par serveur.
Le protocole est petit : la couche client fait de l'ordre de 600 à 1 000 lignes dans n'importe quel langage (estimation, d'après la taille de `pkg/simpleradio` de SkyEye et des fichiers SRS lus).

### 5.2 Options

**Option A — Python, service autonome (reco).**

- asyncio pour les 5 connexions et la cadence de 40 ms ; FastAPI pour le REST et le WebSocket.
- Opus par `libopus` (paquet `opuslib` ou équivalent) ; TTS par `piper-tts` ; STT par `faster-whisper` dans un process séparé.
- Pour : même langage que DCSServerBot et le backend du site (FastAPI, JWT) ; meilleur écosystème STT ; l'outillage VEAF Python existe.
- Contre : il faut écrire le client SRS (aucune bibliothèque fiable) ; le GIL impose de sortir la STT dans un autre process.

**Option B — .NET 10, service autonome.**

- Reprend le format des paquets et les modèles JSON de SRS presque tels quels.
- SAPI natif, donc les voix actuelles à l'identique.
- Contre : la couche client est à réécrire quand même (5.1) ; code GPL-3.0 si on recopie ; STT moins outillée ; langage moins présent chez VEAF.

**Option C — Go, en partant de `pkg/simpleradio` de SkyEye.**

- Client SRS testé et maintenu, licence MIT, STT et TTS déjà branchées.
- Contre : langage absent chez VEAF ; on suit un projet tiers ; il faut quand même écrire le mode Gateway, le REST et le WebSocket.

**Option D — plugin DCSServerBot.**

- Pour : pas de nouveau service à installer ; accès direct aux événements des missions.
- Contre : le bot redémarre souvent (mises à jour, `autoupdate`) et couperait les radios ; la STT chargerait le process du bot ; le pont `sendBotTable` reste nécessaire de toute façon. Écarté pour le service ; un **petit** plugin reste utile comme pont (§9, étape a).

### 5.3 Coût de 5 connexions persistantes

- TCP : une socket par serveur ; un `PING` ou une mise à jour au moins toutes les 180 s ; les annuaires reçus font quelques Ko par client et par changement.
- UDP : un ping de 22 octets toutes les 15 s par serveur.
- En mode Gateway, la passerelle reçoit **toutes** les transmissions : 25 paquets/s par personne qui parle, de l'ordre de 100 octets chacun, soit quelques dizaines de kbit/s par émetteur actif (estimation, débit Opus non forcé).
- Émission TTS : 25 paquets/s par message en cours.

Conclusion : la charge réseau et CPU du relais est négligeable devant un serveur DCS. Seule la STT pèse (§6).

---

## 6. STT

### 6.1 Moteur

Reco : **Whisper**, modèle multilingue (pas `.en`), par `faster-whisper` (CTranslate2, licence MIT, actif).
Alternative : `whisper.cpp` (MIT, actif), celui qu'utilise SkyEye.
API cloud (OpenAI ou autre) possible, mais elle envoie la voix des membres à un tiers : contraire à la règle « pas plus que ce qu'ils entendent déjà » (voir D6).

### 6.2 Découpage des transmissions

SRS donne le découpage gratuitement : une transmission = une suite de paquets du même émetteur, avec des numéros consécutifs.
Une transmission se ferme après environ 300 ms sans paquet (valeur à régler).
Pas besoin de détection d'activité vocale : c'est l'alternat (PTT) qui découpe.
Chaque transmission donne une ligne de journal : heure, serveur, fréquence(s), modulation, nom de l'émetteur (depuis l'annuaire SRS), coalition, texte.

### 6.3 Besoin CPU/GPU et latence

Mesures publiées par SkyEye (`docs/ADMIN.md`), whisper.cpp, modèle anglais :

| Machine | Modèle | Temps de reconnaissance par message |
|---|---|---|
| AMD 5900X | small.en | 1,0 à 2,0 s |
| AMD 5900X | medium.en | 3,5 à 5 s |
| EPYC, 4 cœurs dédiés | small.en | 3 à 3,5 s |
| EPYC, 2 cœurs dédiés | small.en | 5 à 6 s |

SkyEye déconseille la STT sur CPU **sur la même machine que DCS**, et demande au moins 4 cœurs dédiés.
Sur GPU, environ 2 Go de VRAM suffisent et la cohabitation avec DCS est possible.

Pour VEAF :

- Le modèle multilingue `small` a la même taille que `small.en` ; le temps devrait être du même ordre (à mesurer).
- `faster-whisper` en int8 est réputé plus rapide que whisper.cpp sur CPU (à mesurer, pas de chiffre sourcé ici).
- Le journal SITAC tolère quelques secondes de retard : une file d'attente suffit, le temps réel n'est pas requis.
- Le matériel de la machine DCS n'est pas documenté dans les dépôts : CPU, cœurs libres et GPU sont **inconnus**. Les 5 process DCS occupent 4 à 15 Go de RAM chacun (relevé du 2026-12-07).

### 6.4 Qualité attendue

Favorable : voix propre (pas d'effets radio dans les paquets), transmissions courtes et bien découpées.
Défavorable : phraséologie, indicatifs, noms de terrains (« Kobuleti », « Batumi »), chiffres épelés, mélange FR/EN dans une même transmission, micros de qualité variable.
Leviers : forcer la langue par serveur ou par fréquence (la détection automatique se trompe sur les messages courts) ; donner une « invite initiale » avec le vocabulaire (indicatifs VEAF, terrains de la carte, « QNH », « break »).
SkyEye fait la même chose (`pkg/recognizer/prompt.go`).
Qualité réelle sur des échanges VEAF : **à mesurer** (spike S2).

---

## 7. Client web

### 7.1 Architecture

```
Navigateur (Vue, page SITAC)            Passerelle                       Serveur SRS
  micro → AudioEncoder Opus  ──WSS──▶  vérifie le jeton et les droits ──UDP──▶ paquet voix (client virtuel)
  haut-parleur ◀ AudioDecoder ◀─WSS──  filtre par fréquences abonnées ◀─UDP──  tout le trafic (mode Gateway)
```

- Un WebSocket sécurisé par utilisateur, derrière le proxy HTTPS de docker2 (`nginx-proxy`).
- Descente : la passerelle reçoit tout en mode Gateway, garde les paquets des fréquences auxquelles l'utilisateur est abonné et les lui envoie tels quels (Opus 16 kHz). Pas de décodage côté serveur.
- Montée : le navigateur encode en Opus 16 kHz mono, trames de 40 ms, par WebCodecs `AudioEncoder` ; la passerelle met la trame dans un paquet SRS au nom du client virtuel de l'utilisateur.
- Chaque utilisateur web est un client virtuel (`GATEWAY_CLIENT_FULL_UPDATE`) : les pilotes le voient sous son indicatif, par exemple « WEB Zip ».

WebRTC à la place du WebSocket : moins de latence en cas de pertes (UDP), annulation d'écho incluse, mais il faut un serveur WebRTC (aiortc en Python), STUN, souvent TURN, et plus de code.
Reco : WebSocket d'abord ; WebRTC seulement si la latence mesurée gêne.

### 7.2 Latence

Estimation, non mesurée : trame 40 ms + tampon de gigue navigateur 50 à 100 ms + réseau + traitement, soit 150 à 300 ms de bout en bout.
C'est du même ordre qu'un client SRS natif, qui a lui aussi 40 ms de trame et 50 ms de tampon.
Le TCP du WebSocket ajoute des à-coups si le réseau de l'utilisateur perd des paquets.

### 7.3 Mixage de plusieurs radios

Dans le navigateur, avec Web Audio :

- un décodeur Opus par émetteur en cours ;
- un `GainNode` par radio (volume), un `StereoPannerNode` par radio (gauche, droite, centre, comme le client SRS) ;
- en option, un effet « radio » léger (filtre passe-bande, bruit) pour retrouver l'ambiance SRS.

### 7.4 Alternat (push-to-talk)

- Une touche ou un bouton par radio ; l'émission part sur la fréquence de la radio choisie.
- Comportement à copier de SRS : pas de réception sur la radio qui émet (`IRL_RADIO_TX`).
- La passerelle refuse un paquet montant si l'utilisateur n'a pas le droit d'émettre sur cette fréquence.

### 7.5 Authentification et permissions

- Le site (FastAPI, JWT déjà en place, rôles Discord liés aux comptes) émet un jeton court, signé, pour la passerelle.
- Contenu proposé : identifiant du membre, indicatif, serveurs autorisés, droit d'écoute, droit d'émission, éventuellement fréquences autorisées.
- La passerelle vérifie la signature et la date d'expiration ; elle n'a pas besoin de la base du site.
- Règle de départ : écoute réservée aux membres VEAF ; émission réservée à un rôle à définir (D8).

Compatibilité navigateurs : encodage et décodage Opus 16 kHz en trames de 40 ms vérifiés dans Chromium 156, Firefox 161 et WebKit iOS 18.7 (spike S3, §10). Repli pour un navigateur trop ancien : le navigateur envoie du PCM et la passerelle encode.

---

## 8. Hébergement

### 8.1 Où

Décision de David (2026-12-07) : ménager la machine DCS, déjà chargée. Pas de GPU sur les serveurs.

Reco : **la passerelle sur docker2** (VM Debian du même hyperviseur, qui héberge déjà le site et la base du bot).

- La passerelle est un client SRS comme un autre : elle rejoint `srs.veaf.org` sur les ports 5002 à 5502, ouverts à tous en TCP et UDP (`VEAF-Servers/docs/PARE-FEU.md`). Aucun port à ouvrir sur la machine DCS.
- L'exe actuel ne sait parler qu'à `127.0.0.1` ; notre client n'a pas cette limite.
- Elle est à côté du backend du site : utile pour (b) et (c).
- Linux convient : Piper et Opus y tournent (prouvé par S1 bis). Seule l'option SAPI (voix Windows) disparaît.
- Limite mesurée (S1 bis) : le CPU virtuel de docker2 est en `kvm64`, sans SSE4 ni AVX ; Piper y coûte environ 1 s de CPU par seconde de voix. Voir §10 et la décision D10.
  2026-12-07 : levée, la VM expose désormais le CPU de l'hôte (i9-9900K, AVX2) ; voir D10.
- Le pont depuis le bot devient un appel HTTPS de la machine DCS vers docker2, avec une clé, comme le site appelle déjà le bot dans l'autre sens.

Charge restant sur la machine DCS : le serveur SRS route les paquets vers un client de plus par serveur, ce qu'il fait déjà pour chaque pilote.

Réserve : docker2 partage l'hyperviseur avec la VM DCS.
Si les cœurs physiques ne sont pas réservés à chaque VM, une charge lourde sur docker2 prend quand même du CPU à DCS.
Ça ne compte pas pour le relais et la TTS (légers), mais ça compte pour la STT : voir §6.3.

La **STT** est reportée. Si elle revient, ce sera dans un process séparé, sur une machine dont les cœurs ne sont pas partagés avec DCS, ou par une API externe (voir D6).

### 8.2 Exposition

| Point d'accès | Qui l'appelle | Exposition |
|---|---|---|
| `POST /say`, `POST /play` | Plugin du bot, depuis la machine DCS | HTTPS sur docker2 (`nginx-proxy`, `https://docker2.veaf.org`), avec clé ; filtré sur l'adresse de la machine DCS par `vhost.d` |
| Journal des transcriptions (lecture) | Backend du site | Derrière le proxy HTTPS de docker2, avec clé d'API, comme la RestAPI de DCSServerBot |
| WebSocket du client web | Navigateurs des membres | Derrière le proxy HTTPS de docker2 en `wss://`, avec le jeton du site |

Aucune clé n'est stockée dans le dépôt : fichier de configuration local hors git, comme pour le bot.

### 8.3 Données personnelles

La transcription crée un écrit horodaté de ce qu'ont dit des joueurs identifiés par leur indicatif.
À décider avant l'étape (b) : durée de conservation, qui lit le journal, et l'information des joueurs (description des serveurs, règlement).
Ce n'est pas un avis juridique ; la question relève du RGPD.

---

## 9. Découpage et estimation

Estimations en jours de travail de session, non sourcées, à prendre comme ordre de grandeur.

### Étape a — Parler (TTS)

Contenu :

1. Client SRS : synchro TCP, mise en route UDP, émission, reconnexion automatique, 5 serveurs.
2. TTS Piper (voix FR et EN), lecture de MP3/OGG, cache des messages répétés.
3. API REST `POST /say` et `POST /play` (serveur, fréquences, modulations, coalition, nom, position, voix, texte ou fichier).
4. Plugin DCSServerBot minimal : écoute un événement envoyé par `dcsbot.sendBotTable`, appelle la passerelle.
5. VMCT : `veafRadio._transmitViaSRS` passe par `dcsbot.sendBotTable` quand le bot est là, et garde `os.execute` en repli.
6. Service Windows (démarrage auto, journaux).

Charge : 6 à 10 jours.
Gain immédiat : plus de fenêtre CMD, plus de process lancé par message, plus de texte qui passe par le shell.

Ordre retenu après la décision du 2026-12-07 : a, puis c, puis b plus tard (STT reportée).
L'écoute brute en mode Gateway, sans transcription, est légère : elle est livrée le 2026-12-07, juste avant c (§12).

### Étape b — Écouter et transcrire (reportée)

Contenu :

1. ~~Mode Gateway sur les 5 connexions ; tri par fréquence ; assemblage des transmissions.~~ Fait le 2026-12-07, avant la STT, pour l'étape (c) : §12.
2. Worker STT `faster-whisper`, file d'attente, langue et vocabulaire par serveur.
3. Stockage du journal (base de la passerelle ou base du site) ; API de lecture.
4. Panneau du journal sur la page SITAC (Vue).

Charge : 8 à 12 jours, plus la décision matérielle (D6).
Réutilise : le client SRS de l'étape a.

### Étape c — Client web

Contenu :

1. WebSocket, jetons du site, permissions.
2. Clients virtuels SRS par utilisateur ; relais montant et descendant.
3. Composant Vue : radios, volumes, stéréo, alternat, indicateur « qui parle ».
4. Tests de latence et de charge (combien d'auditeurs simultanés).

Charge : 12 à 20 jours.
Réutilise : la réception Gateway (§12, livrée le 2026-12-07) et l'émission de l'étape a.

### Risques

| Risque | Effet | Parade |
|---|---|---|
| Mise à jour automatique de SRS qui change le protocole | Passerelle coupée | Tests du format sur des messages réels ; alerte si la version SRS change ; envisager de figer la version |
| STT trop lourde sur la machine DCS | Les serveurs DCS ralentissent | Mesurer avant (S2) ; cœurs réservés ; machine séparée ou GPU |
| Qualité de transcription médiocre en FR radio | Journal peu utile | Mesure S2 sur de vrais échanges ; invite de vocabulaire ; modèle `medium` si le matériel suit |
| Mode Gateway peu utilisé en dehors du pont DIS de SRS | Comportement mal testé | Repli sur un client normal à 10 radios pour l'écoute. 2026-12-07 : réception Gateway vérifiée contre un serveur 2.4.1.0 local (§12) ; reste à voir en vrai sur les serveurs VEAF |
| Données personnelles | Plainte, gêne des joueurs | Règles de conservation et d'information avant (b) |
| WebCodecs Opus absent d'un navigateur | Client web inutilisable sur ce navigateur | Levé par S3 pour les trois moteurs à jour ; repli PCM pour un navigateur ancien |

---

## 10. Spikes

### Résultat de S1 (2026-12-07, en local)

Montage : serveur `SRS-Server-Commandline.exe` 2.4.1.0 de la release officielle, port 5999, sécurité par coalition **activée**, fréquence de test 108.0, EAM activé.
Client : `spikes/s1_protocol/s1_protocol.py`, environ 350 lignes Python (asyncio, numpy, Opus par la `opus.dll` de la release SRS, Piper 1.9.0 avec la voix `fr_FR-siwis-medium`).
Quatre clients : émetteur bleu, récepteur bleu et récepteur rouge réglés sur 251.0 AM, client Gateway en coalition 0 sans radio.

Verdict : **15 vérifications sur 15**.

| Test | Résultat |
|---|---|
| Connexion, SYNC, mise en route UDP, annuaire | OK, serveur annoncé 2.4.1.0 |
| T1 émission TTS sur 251.0 AM, coalition bleue | Récepteur bleu : 185/185 paquets ; rouge : 0 ; Gateway : 185/185 ; émetteur : 0 |
| T2 fréquence de test 108.0 | Écho à l'émetteur 56/56 ; récepteur bleu : 0 ; Gateway : 56/56 |
| T3 client virtuel `WEB Spike` porté par la connexion Gateway | Visible dans l'annuaire du récepteur bleu ; entendu 69/69 ; pas par le rouge ; retrait propre |
| T4 mot de passe EAM | Bon mot de passe : coalition 2 ; mauvais : 0 |

Ce que S1 prouve :

- Le protocole décrit aux §1 et §2 est juste, octet par octet : le récepteur relit fréquence, modulation et GUID d'origine.
- La coalition déclarée sans mot de passe est acceptée : l'émetteur bleu n'a jamais donné de mot de passe et passe la sécurité par coalition.
- Le client Gateway reçoit tout, toutes coalitions et fréquences, y compris la fréquence de test.
- Les clients virtuels marchent comme prévu pour (c).
- Le client Gateway reçoit aussi les paquets de ses propres clients virtuels : la passerelle devra les filtrer.
- Le TCP du serveur écoute sur `0.0.0.0` même avec `--serverBindIP 127.0.0.1` (seul l'UDP suit l'option), comme le code le laissait prévoir.

Mesures, sur le PC de David (16 threads), à refaire sur docker2 :

| Mesure | Valeur |
|---|---|
| Phrase de 7,4 s (« Ici la tour de Kobuléti… ») : synthèse Piper | 0,18 s de temps réel, 1,4 s de CPU cumulé sur plusieurs threads (premier appel, chargement compris) |
| Encodage Opus de 185 trames | 0,04 s |
| Taille moyenne d'une trame Opus | 81 octets, soit environ 16 kbit/s de voix |
| Cadence d'émission | 40,07 ms en moyenne, 47,9 ms au pire |
| CPU pour émettre les 7,4 s | 0,06 s |
| Audio reçu et décodé | 7,4 s, non silencieux (RMS 5 400 sur 32 767) |

Fichiers d'écoute produits (hors git) : `spikes/s1_protocol/out/t1_rx_bleu.wav` et `t3_rx_bleu_virtuel.wav`.
Le rééchantillonnage du spike est une simple interpolation linéaire ; la passerelle utilisera un vrai rééchantillonneur.

### Résultat de S1 bis (2026-12-07, docker2 vers Public 1)

Montage : `spikes/s1_protocol/s1bis_live.py`, dans un conteneur `python:3.12-slim` jetable sur docker2, vers `srs.veaf.org:5002` (Public 1, aucun joueur connecté).
Un seul client, coalition 0, sans drapeau Gateway, aucune radio ; une phrase sur la fréquence de test 108.00, dont le serveur ne renvoie le son qu'à l'émetteur.
Après l'essai, le dossier et l'image ont été supprimés de docker2.

Verdict : **écho 98 sur 98**.

| Mesure | Valeur |
|---|---|
| Version annoncée par le serveur | 2.4.1.0 |
| Connexion (TCP, SYNC, mise en route UDP) | 0,1 s |
| Cadence d'émission | 40,0 ms en moyenne, 41,8 ms au pire |
| CPU pour émettre 3,9 s de voix | 0,04 s |
| Piper, phrase de 3,9 s, deuxième appel | 1,33 s de temps réel, 4,1 s de CPU cumulé (les 4 vCPU pleins pendant 1,3 s) |

**Constat bloquant pour docker2 : son CPU virtuel est le modèle générique « Common KVM processor » (type `kvm64` de l'hyperviseur).**
Il n'expose ni SSSE3, ni SSE4, ni AVX (`/proc/cpuinfo`).

- NumPy 2.4 refuse de démarrer (il exige x86-64-v2) ; il a fallu revenir à NumPy 2.3.
- Piper tourne, mais sans les instructions vectorielles : environ 1 s de CPU par seconde de voix, contre environ 0,2 s sur le PC de David (mesure S1, plusieurs threads, à comparer avec prudence).
- Toute la pile Python scientifique tend vers x86-64-v2 au minimum : rester en `kvm64` coince la passerelle sur de vieilles versions.
- Avec des vCPU partagés, chaque message TTS occupe les 4 vCPU de docker2 pendant plus d'une seconde, et peut donc prendre du CPU à DCS.

Parades, de la plus efficace à la plus simple :

1. Passer le type de CPU de la VM docker2 en `host` (ou au moins `x86-64-v2-AES`, idéalement `x86-64-v3` pour AVX2) dans l'hyperviseur. Demande un redémarrage de la VM, qui héberge le site et la base du bot.
2. Limiter Piper à 1 thread : la charge s'étale sur un seul cœur au lieu de quatre ; le message part un peu plus tard (synthèse phrase par phrase pendant l'émission).
3. Mettre en cache les messages répétés (ATIS, messages fixes des missions).
4. Prendre une voix Piper « low », plus légère.

### Résultat de S3 (2026-12-07, navigateurs : Chromium, Firefox, WebKit iOS)

Page : `spikes/s3_browser/index.html`, autonome, publiée aussi en artifact privé pour les tests sur Firefox, Safari et iPhone.
Elle lance les tests au chargement, sur un signal généré (440 Hz + 1200 Hz), puis propose un test sur une vraie voix (micro ou fichier audio).
Elle décode aussi 25 trames produites par libopus natif avec les réglages de SRS (16 kHz, mono, 40 ms, VoIP, débit par défaut), fabriquées par `spikes/s3_browser/make_ref_packets.py` : c'est ce que la passerelle relaiera tel quel vers le navigateur.
Chaque paquet est vérifié par son en-tête Opus (TOC, RFC 6716 §3.1), qui donne le mode et la durée réelle, sans croire l'API sur parole.
Le contenu décodé est vérifié par la présence des deux tons (filtre de Goertzel).

| Capacité | Chromium 156 (Windows) | Firefox | WebKit iOS 18.7 (app Claude) |
|---|---|---|---|
| API `AudioEncoder` / `AudioDecoder` | OK | OK (161, Windows) | OK |
| Encodeur 16 kHz mono 40 ms VoIP (`isConfigSupported`) | OK, toutes les options reconnues | OK, mais `application` et `signal` ignorées | OK, mais `application` et `signal` ignorées ; sort quand même du SILK |
| Décodeur 16 kHz et 48 kHz | OK | OK | OK |
| Décodage des trames libopus natif (SILK WB 40 ms) | OK | OK | OK |
| Paquets de 40 ms en sortie d'encodeur | OK, SILK WB, un paquet de 40 ms | OK, CELT WB, deux trames de 20 ms par paquet | OK, SILK WB, un paquet de 40 ms |
| Taille des trames | 39 à 151 octets, 96 en moyenne, 19 kbit/s (natif : 112 octets) | 304 à 319 octets, 64 kbit/s | 63 à 211 octets, 134 en moyenne, 27 kbit/s |
| Débit forcé à 24 kbit/s (`bitrate: 24000`) | OK, 26 kbit/s | OK, 26 kbit/s, SILK et CELT mêlés | OK, 21,5 kbit/s, SILK |
| Aller-retour encodage puis décodage | OK | OK | OK, sortie au taux demandé (16 kHz) |
| Temps par trame | 0,26 ms à l'encodage, 0,07 ms au décodage | 0,16 ms et 0,20 ms | 0,31 ms et 0,06 ms |
| Voix réelle | OK par fichier, 17 kbit/s | OK par le micro, `AudioContext` à 16 kHz direct, 58 kbit/s, écoute bonne | non testée (optionnel) |

Constats utiles pour l'étape (c) :

1. Chrome rend du 48 kHz au décodage, même quand le décodeur est configuré à 16 kHz.
   Le client doit lire `AudioData.sampleRate` et ne jamais supposer le taux qu'il a demandé.
   C'est sans gêne : un `AudioContext` tourne en général à 48 kHz.
2. L'encodeur rend un paquet de plus que de blocs de 40 ms donnés (51 pour 50) : `flush()` vide le tampon d'anticipation de libopus.
   Au relâchement de l'alternat, ce dernier paquet part avec le reste.
3. `application: 'voip'` et `frameDuration: 40000` sont honorés : le paquet sort en SILK bande large, 40 ms d'un bloc, comme celui de SRS.
4. Le cadre des artifacts refuse le micro ; sur le site VEAF, le micro passera par la permission normale du navigateur.
   La page prend donc aussi un fichier audio, pour tester la chaîne complète sur une vraie voix.
5. Firefox ignore `application: 'voip'` : il encode en CELT, deux trames de 20 ms par paquet de 40 ms, à 64 kbit/s par défaut.
   Un client SRS décode ce paquet sans difficulté (un décodeur Opus lit tous les modes), mais le débit triple, et le serveur SRS le relaie à chaque client à l'écoute.
   Le client web doit donc fixer `bitrate: 24000` : Firefox le respecte (26 kbit/s mesurés) et repasse alors en partie en SILK, comme Chromium.
6. Dans Firefox, un `AudioContext` à 16 kHz accepte directement la source micro : pas de rééchantillonnage à écrire.

7. Sur iOS, tous les navigateurs (Safari, Firefox, Chrome) tournent sur WebKit, imposé par Apple ; la page privée ne s'ouvre que dans l'app Claude, qui l'affiche aussi avec WebKit.
   Le test iPhone a donc été fait dans l'app Claude (iOS 18.7) : il vaut pour Safari iOS, à la réserve près qu'une vue web d'app peut masquer quelques API (non constaté ici).
   WebKit ignore lui aussi `application`, mais sort du SILK de lui-même ; il rend l'audio décodé au taux demandé (16 kHz), là où Chromium et Firefox rendent du 48 kHz.

Chrome et Edge partagent le moteur de Chromium et n'ont pas été testés à part ; Safari macOS non testé.
Verdict : **Opus 16 kHz en trames de 40 ms passe dans les trois moteurs**, en montée et en descente ; le repli PCM n'est pas nécessaire pour les navigateurs à jour.
Règles pour l'étape (c) : fixer `bitrate: 24000`, lire `AudioData.sampleRate` à chaque sortie du décodeur.

#### Repli si Opus manque dans un navigateur

Si l'encodeur manque, le navigateur envoie du PCM et la passerelle encode, avec la libopus déjà utilisée à l'étape (a).
Coût en débit montant par utilisateur, pendant qu'il émet seulement (alternat) :

| Format envoyé par le navigateur | Débit montant |
|---|---|
| Opus 16 kHz, 40 ms (WebCodecs) | environ 20 kbit/s (mesuré : 17 à 19 kbit/s) |
| PCM 16 bits, 16 kHz, mono | 256 kbit/s |
| PCM 8 bits µ-law, 16 kHz, mono | 128 kbit/s |

256 kbit/s tient sur toute connexion fixe et sur la 4G ; le coût est la charge CPU d'un encodeur Opus par émetteur sur docker2, faible (un encodage libopus de 40 ms prend moins d'une milliseconde, estimation tirée du 0,26 ms mesuré dans Chromium).
Autre repli, sans changer la passerelle : un encodeur Opus en WebAssembly dans la page (libopus compilée, quelques centaines de Ko à charger), qui garde les 20 kbit/s.

Si le décodeur manque, le repli PCM coûte cher en descente : 256 kbit/s par fréquence écoutée et par auditeur, et un décodage par auditeur sur la passerelle.
Le décodeur Opus en WebAssembly est alors le meilleur repli : la passerelle reste un simple relais.

### Spikes restants (non lancés)
- **S2 — STT.** Télécharger `faster-whisper` et les modèles `small` et `medium` (quelques centaines de Mo) ; mesurer le temps et la qualité sur des transmissions VEAF réelles, sur une machine comparable à celle des serveurs.

---

## 11. Implémentation de l'étape (a) : ce qui s'écarte de l'étude

Date : 2026-12-07. Code dans `src/srs_gateway/`, API dans `docs/API.md`.

1. **Canaux nommés et une émission par fréquence**, pas un émetteur unique par serveur.
   Un client SRS qui reçoit a un seul décodeur Opus et un seul tampon de gigue par GUID émetteur (`DCS-SR-Client/Audio/Managers/AudioManager.cs`, `_clientsBufferedAudio[OriginalClientGuid]`), et le tampon range les trames par numéro de paquet (`Common/Audio/Providers/JitterBufferProviderInterface.cs`).
   Un GUID ne peut donc émettre qu'un message à la fois.
   La passerelle ouvre des canaux (`[[channels]]`), chacun avec plusieurs connexions SRS par serveur, sous son nom numéroté (« VEAF Missions 1, 2, 3 ») ; la configuration livrée n'a que `missions`, 3 connexions.
   Sur un serveur, une fréquence ne porte qu'une émission de la passerelle à la fois, tous canaux confondus, dans l'ordre d'arrivée ; des fréquences différentes parlent en même temps, dans la limite des connexions du canal.
   File bornée par canal et par serveur (20) : au-delà, 429.
   Détail dans `docs/API.md`, ajouts du 2026-12-07 et « Précisions de l'implémentation ».
2. **Annonce de l'émetteur** : avant chaque message, la connexion qui émet envoie un `RADIO_UPDATE` avec la coalition, la position et la radio 1 réglée sur la première fréquence, comme l'exe ; elle garde le nom de son canal (`SHOW_TRANSMITTER_NAME` est à `false` chez VEAF, `name` sert aux journaux) et revient ensuite au repos (coalition 0, radios coupées).
3. **Voix par défaut** : `en_GB-cori-medium` (féminine, britannique, CC BY 4.0), pour rester proche du défaut de l'exe (`en-GB`, féminine).
4. **Décodage MP3/OGG par `ffmpeg` de Debian**, pas par une bibliothèque Python : le paquet Debian est compilé pour le x86-64 de base, donc sûr sur kvm64.
5. **Rééchantillonnage** par un filtre polyphase écrit en NumPy, sans SciPy.
6. **Synthèse du message entier avant émission**, pas phrase par phrase : sur kvm64, Piper produit à peu près une seconde de voix par seconde de CPU (S1 bis) ; émettre pendant la synthèse ferait des trous au milieu des messages. Le message part donc avec un retard de l'ordre de sa durée sur docker2 (estimation, à mesurer), nul quand il est en cache.
7. **Pas de service Windows** (point 6 de l'étape a au §9) : la passerelle tourne en conteneur sur docker2 (§8).

8. **SYNC renvoyé** : SRS 2.4.1.0 perd parfois sa réponse au `SYNC` quand plusieurs clients se présentent au même instant (`ServerSettingsStore.ToDictionary()` lève « Collection was modified » dans `HandleRadioClientsSync`) ; la passerelle renvoie son `SYNC` après 2 s au lieu d'attendre la fin du délai de connexion.

Résultat du test d'intégration contre un serveur SRS 2.4.1.0 local (sécurité par coalition activée, Piper `en_GB-cori-medium`, canaux `missions` ×3 et `atc` ×1, 4 connexions) : un récepteur bleu entend toutes les trames émises, un rouge aucune, la numérotation est continue, l'annuaire montre « VEAF Missions n » et jamais le `name` du message ; 251.0 et 124.0 parlent en même temps, et un message du canal `atc` sur 251.0 attend la fin de celui de `missions` sans se mêler.

## 12. Réception en mode Gateway (étape b, point 1)

Date : 2026-12-07. Code dans `src/srs_gateway/receiver.py`, API dans `docs/API.md`, « Ajout du 2026-12-07 (quater) : réception ».
Faite avant la STT, parce que le client web (étape c) en a besoin.

1. **Une connexion d'écoute par serveur**, marquée `Gateway`, distincte des connexions qui émettent.
   Le serveur garde le client tel qu'il l'a reçu au premier message (`ServerSync.HandleConnectedClient`) : le drapeau part dans le `SYNC`.
   Elle se reconnecte comme les autres ; `receive = false` la coupe sur un serveur.
2. **Ce que voient les pilotes** : une ligne « VEAF Écoute », spectateur, dans la liste des clients, et un client de plus au compteur.
   Le client SRS ne lit pas le drapeau `Gateway` (aucune occurrence dans `DCS-SR-Client`) : il l'affiche comme un client ordinaire.
   Toutes ses radios sont coupées : le compteur « clients sur la fréquence » ne la compte pas.
   Le protocole ne permet pas de la cacher : tout client connecté est dans la liste.
3. **Assemblage** : une transmission par GUID d'origine et par fréquence, fermée après 300 ms de silence (réglable).
   Les paquets des connexions de la passerelle sont ignorés ; l'intercom aussi.
   Le nom et la coalition viennent de l'annuaire du serveur, que la connexion d'écoute suit (`SYNC`, `UPDATE`, `RADIO_UPDATE`, `CLIENT_DISCONNECT`).
4. **Aucun audio gardé** (§8.3) : les transmissions en cours et les 50 dernières par serveur, en mémoire, métadonnées seulement.
   Depuis le 2026-12-18, un serveur `record = true` enregistre ses émissions (lot FEAT-RADIO-RECORDING-REPLAY de VMCT, `docs/API.md`, « Ajout du 2026-12-18 : enregistrement ») : les règles du §8.3 y sont tranchées (conservation 30 jours, joueurs prévenus).
   Le nom des émetteurs y figure : `GET /activity` les montre, avec leur coalition, à tout client qui a une clé.
5. **Abonnements** pour l'étape (c) : par serveur et par ensemble de fréquences, Opus brut, file bornée qui jette les plus vieux paquets.
6. **« Fréquence occupée »** : connue (`busy`), pas encore une règle d'émission ; l'option « attendre que la fréquence se libère » est décrite dans `docs/API.md`.

Vérifié contre un serveur `SRS-Server-Commandline.exe` 2.4.1.0 local, sécurité par coalition activée (`tests/test_integration_srs.py`) :

- un pilote bleu voit la connexion d'écoute en coalition 0, avec `Gateway: true` ;
- elle entend un pilote bleu sur 251.0 (10 paquets sur 10) et un pilote rouge sur 124.0 (8 sur 8), avec leurs noms et coalitions ;
- elle ignore toutes les trames d'un message `/say` de la passerelle (compteur `own` égal aux trames émises).

Mesure de charge (`spikes/s4_reception_load/load_rx.py`), 2026-12-07, sur le PC de David (Ryzen 7 7800X3D), pas sur docker2.
Un processus fait le faux serveur et les émetteurs ; la réception tourne seule dans un autre, mesurée sur 30 s après 5 s de chauffe.
Chaque émetteur envoie 25 paquets/s de 81 octets d'Opus (taille mesurée en S1), 10 s de parole puis 0,5 s de silence.

| Émetteurs simultanés | Abonnés (2 fréquences chacun) | Paquets reçus | CPU de la réception | Mémoire du processus |
|---|---|---|---|---|
| 0 | 0 | 0/s | 0,05 à 0,1 % d'un cœur | 27,1 Mo |
| 10 | 0 | 237/s | 0,5 à 0,7 % d'un cœur | 27,4 Mo |
| 10 | 20 (28 500 paquets livrés) | 238/s | 0,5 à 1,1 % d'un cœur | 27,1 Mo |
| 30 | 20 | 713/s | 2,0 à 3,1 % d'un cœur | 27,7 Mo |

Deux passages par ligne ; la fourchette donne les deux valeurs.
La mémoire est celle de tout le processus Python (interpréteur et modules compris) : le trafic ne la fait pas grossir.
Sur le i9-9900K de docker2, plus lent cœur pour cœur, la charge devrait rester de l'ordre de 1 à 2 % d'un cœur pour 10 émetteurs (estimation, non mesurée).
Le faux serveur ne fait pas le travail du vrai : le coût réseau du serveur SRS n'est pas compté ici.


## 13. Client web (étape c)

Date : 2026-12-07. Code dans `src/srs_gateway/web.py`, API dans `docs/API.md`, « Ajout du 2026-12-07 (quinquies) : client web ».
Le composant du site (page Radio, « Radio en direct ») est dans le dépôt `website-2026`.

Ce qui s'écarte du §7 :

1. **Ticket à usage unique plutôt que jeton signé** (§7.5).
   Le backend du site demande un ticket à la passerelle avec sa clé (`POST /web/tickets`) ; le ticket sert une fois, dans les 60 s.
   Pas de secret partagé à gérer entre le site et la passerelle, et la passerelle n'a toujours pas besoin de la base du site.
   Le navigateur envoie le ticket dans le premier message du WebSocket, jamais dans l'URL : les relais HTTP (nginx du site, `nginx-proxy`) journalisent les URL.
   Le droit n'étant vérifié qu'au ticket, une session dure au plus 2 h (`max_session_s`) ; le composant du site redemande alors un ticket et se reconnecte seul.
2. **Le navigateur passe par le site**, pas par `nginx-proxy` de docker2 vers la passerelle : le nginx du site relaie `/srs/ws` vers `srs-gateway:8080` sur le réseau Docker `website_default`.
   La passerelle reste non publique.
3. **Droits** : écoute et émission demandent toutes deux le rôle radio du site ; bannissements et limite de débit du site s'appliquent ; la garde (243.0, 121.5) est réservée aux admins.
   Un bannissement ferme la session web en cours (`/web/kick`).
4. **Pas de repli PCM** : un navigateur sans WebCodecs voit un message « navigateur non compatible ».
5. **Pas d'effet « radio »** (§7.3) : le son est joué tel quel.
6. **Clients virtuels redéclarés** : SRS 2.4.1.0 ignore un `GATEWAY_CLIENT_FULL_UPDATE` sur un GUID connu (mesuré : les radios restent coupées).
   Pour un nouveau réglage, la passerelle retire puis redéclare le client virtuel.
7. **Les utilisateurs web comptent comme des pilotes** pour `/activity` et `busy` : leurs GUID ne sont pas dans `own_guids`.

Vérifié :

- contre un serveur `SRS-Server-Commandline.exe` 2.4.1.0 local (`tests/test_integration_srs.py`, `test_web_client_as_virtual_client`) : un pilote bleu voit « WEB Zip » avec sa radio, la suit quand elle change de réglage et entend sa voix, un pilote rouge ne l'entend pas (sécurité par coalition) ; l'utilisateur web entend le bleu et pas le rouge ;
- dans Chromium, page de test jetable contre SRS 2.4.1.0 et la passerelle en local : une sinusoïde passe par le vrai chemin du micro du composant (MediaStream, AudioWorklet, rééchantillonnage à 16 kHz, `AudioEncoder` à 24 kbit/s), monte par un premier WebSocket, traverse SRS, redescend vers une seconde session et se décode ; 76 trames émises, 76 reçues, 76 décodées (48 kHz en sortie, amplitude intacte), environ 23 kbit/s ;
- pas encore : Firefox et Safari avec le composant réel, un vrai micro, un client SRS de pilote à l'oreille, et docker2.

Mesure de charge (`spikes/s5_web_load/load_web.py`), 2026-12-07, sur le PC de David (Ryzen 7 7800X3D), pas sur docker2.
Un vrai serveur SRS 2.4.1.0 local, la passerelle dans son propre processus, deux pilotes qui parlent sans arrêt sur 251.0 et 124.0 (25 paquets/s de 81 octets d'Opus), N navigateurs simulés réglés sur 251.0, 124.0 et 30.0.
Dans les deux dernières lignes, quelques navigateurs émettent aussi en continu sur 30.0 (25 trames/s de 96 octets).
Mesure sur 30 s après 5 s de chauffe, deux passages ; la fourchette donne les deux valeurs.

| Navigateurs | Dont émettent | CPU de la passerelle | Mémoire de la passerelle | Descente par navigateur | CPU du serveur SRS |
|---|---|---|---|---|---|
| 0 | 0 | 0,3 à 0,4 % d'un cœur | 67 Mo | — | 0,9 % |
| 10 | 0 | 3,4 à 4,2 % | 70 Mo | 37 kbit/s | 0,7 % |
| 20 | 0 | 6,6 à 8,1 % | 73 Mo | 37 à 38 kbit/s | 0,8 à 0,9 % |
| 50 | 0 | 15,0 à 15,2 % | 84 à 85 Mo | 37 kbit/s | 0,9 à 1,1 % |
| 100 | 0 | 29,3 à 31,7 % | 96 Mo | 37 kbit/s | 0,6 à 1,1 % |
| 20 | 2 | 11,6 à 11,7 % | 73 Mo | 76 kbit/s | 1,7 à 2,1 % |
| 50 | 5 | 38,3 à 41,5 % | 80 à 82 Mo | 135 kbit/s | 1,9 à 3,1 % |

Aucune session perdue.
Ce qui coûte, c'est le nombre de voix descendues : environ 0,12 à 0,15 % d'un cœur par navigateur et par émetteur entendu, et 18,5 kbit/s par voix entendue.
Les deux pilotes de la mesure parlent sans arrêt : c'est un cas pessimiste ; sur un serveur VEAF, une ou deux voix à la fois est l'ordinaire.
Le serveur SRS ne voit presque rien : la passerelle reçoit chaque paquet une fois, quel que soit le nombre de navigateurs.
La passerelle tourne sur un seul cœur (une boucle asyncio) : vers 600 à 800 couples « navigateur, voix » en même temps, elle approcherait le cœur entier (extrapolation, non mesurée).
Sur le i9-9900K de docker2, plus lent cœur pour cœur, compter un peu plus (estimation, non mesurée).
Limite livrée : 20 sessions au total, 10 par serveur (`[web]`), soit moins de 10 % d'un cœur dans le cas pessimiste ; à relever après une mesure sur docker2.

### Instabilités connues du test d'intégration SRS (2026-12-07)

`test_integration_srs` perd parfois un paquet voix : 89 reçus sur 90 envoyés, via le vrai serveur SRS en local, sur cette PR comme sur `main`.
Lors de dix passages de `main`, le serveur SRS du test est aussi resté une fois injoignable 10 s sur le port 5998, et les tests suivants n'ont pas pu se connecter.
La cause des deux n'est pas trouvée.
On les laisse de côté : à reprendre si des pertes de paquets se voient en vrai, sur un serveur VEAF.

---

## 14. Suivre un pilote (presets radio, lot 1, 2026-12-08)

Besoin : sur le site, un membre choisit un pilote humain, et ses radios web prennent les fréquences de ce pilote, puis suivent ses changements.

- Source : les messages SRS que la connexion d'écoute reçoit déjà (`SYNC`, `RADIO_UPDATE`), avec `RadioInfo` (`PlayerRadioInfoBase`).
  `receiver.py` ne gardait que le nom et la coalition ; il garde désormais `unit`, `unitId` et les radios AM et FM réglées.
- Vérifié sur un vrai serveur SRS 2.4.1.0 local (le 2026-12-08) : un client qui se déclare avec `unit` `F-16C_50` et deux radios est rediffusé à la connexion d'écoute avec `RadioInfo` complet ; un `RADIO_UPDATE` porte la nouvelle fréquence ; un `UPDATE` arrive sans `RadioInfo`.
  Le message d'un vrai client SRS dans un vrai avion n'a pas été relevé (pas de DCS sur ce poste) : les valeurs de `unit` et `unitId` viennent du script `DCS-SimpleRadioStandalone.lua` de SRS 2.4.1.0.
- Filtre : voir `docs/API.md`, « Suivre un pilote ».
- Revue de la PR 8 : `GatewayClient` n'est que dans le `SYNC` (le serveur ne le recopie pas dans les `RADIO_UPDATE`), donc la réception s'en souvient ; la liste envoyée retire les veilles qu'un `tune` refuserait (FM, hors des gardes) et s'arrête à `max_radios`, pour que le suivi ne soit jamais refusé en bloc ; elle part au plus une fois par seconde et par session, le dernier état gardé.
- Le navigateur fait le suivi (des `tune` ordinaires) : la passerelle n'a ni état ni règle de plus, et chaque changement de fréquence d'un pilote suivi coûte une redéclaration du client web, au plus une toutes les 5 s comme les autres (§13).

## Inconnues restantes

1. Pas de GPU (David, 2026-12-07). Le CPU virtuel de docker2 était en `kvm64`, sans SSE4 ni AVX (mesure S1 bis) ; il expose le CPU de l'hôte (i9-9900K, AVX2) depuis le 2026-12-07 (D10). Les vCPU des VM sont probablement partagés sur l'hyperviseur (David, 2026-12-07, à confirmer) : une charge lourde sur docker2 prend alors du CPU à DCS.
2. Le temps et la qualité réels de la STT en français radio (S2).
3. ~~La prise en charge d'Opus par WebCodecs dans Firefox et Safari (S3).~~ Levée le 2026-12-07 : OK dans Chromium, Firefox et WebKit iOS (§10) ; Safari macOS non testé, même moteur qu'iOS.
4. La première release SRS qui contient les clients virtuels du mode Gateway (déduite des dates : 2.3.4.0).
5. ~~Le comportement des clients SRS des pilotes face à un client `Gateway` (affichage, éventuels effets de bord), non testé.~~ Levée en partie le 2026-12-07 (§12) : le client SRS 2.4.1.0 ne lit pas le drapeau et l'affiche comme un spectateur ordinaire ; reste à voir en vrai sur les serveurs VEAF.
6. Le temps CPU réel de Piper par message sur docker2 (estimation : une fraction de seconde par phrase ; à mesurer).

---

## Conclusion — décisions à prendre

**D1 — Nom du dépôt et création sur GitHub.**
Options :
- `VEAF-SRS-Gateway` : dit ce que c'est ; « Gateway » est aussi le nom du mode SRS qu'on utilise.
- `VEAF-Radio` : plus court, mais vague (VMCT a déjà `veafRadio`).
- `VEAF-SRS-Relay` : met l'accent sur (c), oublie (a) et (b).
Reco : garder `VEAF-SRS-Gateway`, dépôt public dans l'org VEAF. Je ne le crée qu'avec ton go.

**D2 — Langage.**
- Python (reco) : même langage que le bot et le site ; meilleure STT ; client SRS à écrire (600 à 1 000 lignes), avec SkyEye et SRS comme références.
- .NET : voix SAPI à l'identique et modèles SRS proches ; mais client à réécrire quand même (singletons), langage moins présent chez VEAF.
- Go depuis SkyEye : client SRS déjà testé ; mais langage absent chez VEAF et dépendance à un projet tiers.
- Plugin du bot : écarté pour le service (redémarrages du bot, charge STT) ; gardé comme simple pont.

**D3 — Licence.**
- GPL-3.0 (reco) : permet de recopier du code SRS (GPL) et de Piper (GPL) sans souci ; cohérent avec l'écosystème.
- MIT : plus permissif ; on ne pourrait alors que lire SRS, pas le recopier ; Piper resterait un composant séparé.

**D4 — Mode d'écoute.**
- Client `Gateway` (reco) : un seul client par serveur reçoit tout ; aucune limite de fréquences ; base naturelle de (c).
- Client normal à 10 radios : comportement très éprouvé ; limité à 10 fréquences par connexion ; (c) demanderait une connexion SRS par utilisateur web.
- On ne fait pas (b) : la passerelle reste un émetteur TTS.

**D5 — Moteur TTS.**
- Piper (reco) : local, gratuit, voix FR et EN correctes, multiplateforme.
- SAPI : voix identiques à aujourd'hui, Windows seulement, qualité ancienne.
- Google ou Azure : meilleure qualité, mais clés, coût et texte envoyé à un tiers.
Les deux premiers peuvent coexister (paramètre « voix »).

**D6 — Où tourne la STT.** Reportée (David, 2026-12-07). Pas de GPU.
Quand elle reviendra :
- CPU de docker2 : rien à acheter ; risque de prendre du CPU à DCS si l'hyperviseur partage les cœurs.
- Machine séparée (hors de cet hyperviseur) : isole la charge ; coût d'une machine.
- API cloud : aucune charge chez nous ; voix des membres envoyée à un tiers, coût à la minute.
Cœurs probablement partagés (David, 2026-12-07) : la STT sur docker2 prendrait du CPU à DCS.
Reco : ne pas la mettre sur docker2 ; choisir entre machine séparée et API cloud quand elle reviendra, après la mesure S2.

**D7 — Autoriser les spikes.**
- S1 sur la fréquence de test 108.00 d'un serveur live (écho à l'émetteur seul, personne n'entend) ou sur un serveur SRS local téléchargé.
- S2 : téléchargement de faster-whisper et de modèles (quelques centaines de Mo) ; il me faut aussi des enregistrements de vrais échanges VEAF, ou ton accord pour en capter.
- S3 : page de test locale, sans téléchargement.
Reco : S1 en local d'abord, puis sur 108.00 ; S2 et S3 avant de figer (b) et (c).

**D8 — Périmètre de l'étape c.**
- Écoute seule d'abord (reco) : moins de risques, aucun impact sur les pilotes ; l'émission arrive dans un second temps.
- Écoute et émission d'un coup : le besoin complet ; demande de décider quel rôle Discord peut parler.

**D10 — Type de CPU de la VM docker2 (après S1 bis).**
- Passer en `host` ou `x86-64-v3` : Piper bien plus rapide, pile Python à jour ; demande un redémarrage de docker2 (site, base du bot), à faire par l'administrateur de l'hyperviseur.
- Garder `kvm64` : rien à toucher ; Piper limité à 1 thread, cache des messages répétés, NumPy figé avant 2.4.
Reco : demander le passage en `host` à l'occasion d'une maintenance ; en attendant, Piper sur 1 thread avec cache.
2026-12-07 : fait. Mitch a passé la VM sur le CPU de l'hôte, un i9-9900K (SSE4.2, AVX, AVX2, FMA) ; NumPy < 2.4 n'est plus imposé par le CPU (versions pas encore montées) ; le coût de Piper sur ce CPU reste à mesurer.

**D9 — Données personnelles (avant l'étape b).**
Durée de conservation du journal, qui le lit, comment les joueurs sont informés.
Reco : conservation courte (durée d'une mission ou 7 jours), lecture réservée aux membres, une ligne dans la description des serveurs.

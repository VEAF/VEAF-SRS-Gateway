# Contrat de l'étape (a) — passerelle SRS VEAF

Écrit le 2026-12-07 par la session d'étude de `VEAF-SRS-Gateway`, qui pilote l'étape (a).
Étude complète : [`docs/ETUDE.md`](ETUDE.md).
Ce contrat est figé : une session qui veut le changer le dit à la session pilote au lieu de le changer seule.

## Chaîne

Mission (VMCT `veafRadio`) → `dcsbot.sendBotTable` → plugin `srsgateway` de DCSServerBot (machine DCS) → HTTPS → passerelle (docker2) → SRS (`srs.veaf.org`, ports 5002 à 5502).

## Mission → bot (Lua, environnement de mission)

`dcsbot.sendBotTable(msg)` avec `msg.command` égal à `"srsSay"` ou `"srsPlay"`.

| Champ | Type | Obligatoire | Sens |
|---|---|---|---|
| `command` | `"srsSay"` ou `"srsPlay"` | oui | |
| `text` | chaîne | pour `srsSay` | Texte à dire |
| `file` | chaîne | pour `srsPlay` | Chemin du MP3/OGG **sur la machine DCS** |
| `frequencies` | chaîne `"251.0,124.0"` (MHz) | oui | Comme l'argument `-f` d'aujourd'hui |
| `modulations` | chaîne `"AM,FM"` | non, défaut `"AM"` | Une par fréquence, ou une seule pour toutes |
| `coalition` | entier 0, 1, 2 | non, défaut 0 | |
| `name` | chaîne | non | Nom de l'émetteur, pour les journaux de la passerelle (voir « Ce que voient les pilotes ») |
| `voice` | chaîne | non | Nom de voix Piper ; défaut côté passerelle |
| `lat`, `lon`, `alt` | nombres | non | Position de l'émetteur (degrés, mètres) ; absente = entendu sans limite de portée |

Le texte, le nom et le chemin viennent parfois d'un marqueur F10 : ce sont des données hostiles (voir le commentaire de `veafRadio._transmitViaSRS`).
Plus de shell dans la chaîne : pas besoin de les nettoyer pour le shell, mais le plugin ne lit un fichier **que dans une liste blanche de dossiers** configurée, et la passerelle borne la longueur du texte.

## Bot → passerelle (HTTP)

Authentification : en-tête `X-API-Key`. URL de base et clé dans la configuration du plugin (jamais dans le dépôt).
Le serveur SRS visé est désigné par son port (`srs_port`) ; la passerelle a la table port → hôte dans sa configuration.

`POST /say` (JSON) :

```json
{
  "srs_port": 5002,
  "frequencies": [251.0, 124.0],
  "modulations": ["AM", "AM"],
  "coalition": 2,
  "name": "ATIS Kobuleti",
  "text": "…",
  "voice": null,
  "position": {"lat": 41.93, "lon": 41.86, "alt": 18}
}
```

- `frequencies` en MHz ; `modulations` de même longueur, ou un seul élément pour toutes ; valeurs `AM`, `FM`.
- `voice` et `position` facultatifs (`null` ou absents).
- `channel` facultatif : canal d'émission (ajout du 2026-12-07, voir plus bas) ; absent = `missions`.

`POST /play` (multipart/form-data) : champ `meta` = le même JSON que `/say` sans `text` ni `voice` ; champ `file` = le MP3 ou OGG (10 Mo au plus).

Réponses :

| Code | Cas |
|---|---|
| 202 | Accepté, mis en file : `{"id": "…", "queued": <messages devant lui sur ses fréquences, voir « Sens de queued »>}` |
| 400 | Requête invalide, canal inconnu compris (détail dans `{"detail": …}`) |
| 401 | Clé absente ou fausse |
| 404 | `srs_port` inconnu de la passerelle |
| 413 | Texte ou fichier trop gros |
| 429 | File du canal pleine sur ce serveur SRS, `{"detail": …}` (ajout du 2026-12-07) |
| 503 | Serveur SRS visé non connecté |

`GET /health` (avec clé) : `{"servers": [{"srs_port": 5002, "connected": true, "srs_version": "2.4.1.0", "connections_up": 3, "connections_total": 3}]}`.
`connected` est vrai quand chaque canal a au moins une connexion en état d'émettre sur ce serveur ; les deux compteurs (ajout de l'implémentation) disent combien de connexions sont prêtes sur combien.

Le plugin n'attend pas la fin de l'émission : 202 suffit. En cas d'erreur, il journalise et n'insiste pas (pas de nouvel essai en boucle).

## Ajout du 2026-12-07 : émetteurs par serveur

Le client SRS des pilotes a un seul décodeur et un seul tampon par GUID émetteur (`AudioManager.cs` l.601) : un même GUID ne peut pas parler sur deux fréquences en même temps.
La passerelle tient donc un petit pool de connexions émettrices par serveur (défaut 3, noms « VEAF Passerelle 1, 2, 3 »).
Une fréquence reste en série ; des fréquences différentes partent en parallèle.
La file est bornée par serveur (défaut 20) : au-delà, 429.

## Ajout du 2026-12-07 (bis) : canaux nommés

Idée de David : des canaux d'émission nommés, par usage.
La configuration de la passerelle déclare des canaux : identifiant, nom SRS, nombre de connexions (par exemple `missions` « VEAF Missions » ×3, `atc` « VEAF ATC », `web` « VEAF Web »).
Ils remplacent le pool unique de l'ajout précédent.
Seul `missions` est livré à l'étape (a).
`/say` et `/play` gagnent un champ facultatif `channel` (défaut `missions` ; canal inconnu : 400).
La file, `queued` et la limite (429) se comptent par canal et par serveur.
Le plugin du bot n'envoie pas `channel` : il ne change pas.

## Ajout du 2026-12-07 (ter) : une fréquence, une émission

Il remplace la dernière phrase sur la file de l'ajout (bis).

- Sur un serveur SRS, une fréquence ne porte qu'une émission de la passerelle à la fois, **tous canaux confondus** : deux canaux ne parlent jamais en même temps sur la même fréquence.
- Les messages passent dans leur ordre d'arrivée.
  Un message à plusieurs fréquences attend qu'elles soient toutes libres, sans interblocage ni famine.
- Le nombre de connexions d'un canal borne seulement le nombre de fréquences différentes que ce canal fait parler en même temps.
- `queued` = nombre de messages devant celui-ci, sur ce serveur, qui attendent ou occupent au moins une de ses fréquences.
- La borne de file (défaut 20, `max_queue`) se compte par canal et par serveur ; au-delà, 429.

## Précisions de l'implémentation

Cette partie ne change pas le contrat : elle dit comment la passerelle l'applique.

### Ordre des contrôles

1. Clé (`401`), avant toute lecture du corps.
2. Taille du corps (`413`), sans lire au-delà de la borne.
3. Format et valeurs (`400`).
4. Longueur du texte nettoyé (`413`) ; fichier de `/play` au-delà de 10 Mo (`413`).
5. `srs_port` inconnu (`404`).
6. Canal inconnu, nom trop long, voix inconnue (`400`).
7. Serveur SRS non connecté (`503`), puis file du canal pleine sur ce serveur (`429`).
8. Pour `/play` : décodage du fichier (`400` s'il est illisible), puis mise en file (`202`, ou `429` si la file s'est remplie pendant le décodage).

Le texte de `/say` est synthétisé après la réponse `202` : une synthèse qui échoue est journalisée, le message est abandonné, la file continue.

### Valeurs acceptées

| Champ | Règle |
|---|---|
| `srs_port` | Un port présent dans `[[servers]]` de la configuration |
| `frequencies` | De 1 à `max_frequencies` (10 par défaut) ; chaque valeur entre 0 et 10 000 MHz |
| `modulations` | `AM` ou `FM` (casse indifférente) ; un élément pour toutes, ou un par fréquence ; absent = `["AM"]` |
| `coalition` | 0, 1 ou 2 ; absent = 0 |
| `channel` | Un identifiant de `[[channels]]` de la configuration ; absent = `default_channel` (`missions`) |
| `name` | Au plus 64 caractères ; absent ou vide = nom du canal ; sert aux journaux seulement |
| `text` | Non vide, au plus `max_text_chars` (1 000 par défaut) après nettoyage |
| `voice` | Une voix de `allowed_voices` présente sur le disque ; absent = `default_voice` (`en_GB-cori-medium`) |
| `position` | `lat` entre -90 et 90, `lon` entre -180 et 180, `alt` en mètres (0 par défaut) |
| `file` | MP3 ou OGG (Vorbis ou Opus), reconnu à ses premiers octets ; coupé à `max_audio_seconds` (180 s) |

Les caractères de contrôle (sauts de ligne compris) du texte et du nom sont remplacés par des espaces.
Les champs inconnus sont ignorés.
Un `400` ne renvoie jamais le texte reçu : il peut venir d'un marqueur F10.

### Canaux et connexions

Chaque canal ouvre `connections` connexions SRS sur chaque serveur, chacune avec son GUID, sous le nom du canal, numéroté s'il y en a plusieurs (« VEAF Missions 1 », « VEAF Missions 2 »…).
La configuration livrée n'a que `missions` (« VEAF Missions », 3 connexions) ; `atc` et `web` y sont en exemple, en commentaire.
Aucune borne haute sur le nombre de connexions d'un canal.

Une connexion n'émet qu'un message à la fois.
Raison : un client SRS qui reçoit a un seul décodeur Opus et un seul tampon de gigue par émetteur (`DCS-SR-Client/Audio/Managers/AudioManager.cs`, `_clientsBufferedAudio[OriginalClientGuid]`), rangé par numéro de paquet.
Deux émissions simultanées du même GUID mêleraient le son chez un pilote réglé sur les deux fréquences, et feraient des trous dans la numérotation chez un pilote réglé sur une seule.

### Ordonnancement

Une file par serveur SRS, dans l'ordre d'arrivée, tous canaux confondus.
Un message part quand son audio est prêt, qu'aucune de ses fréquences n'est occupée ni réservée par un message plus ancien, et qu'une connexion de son canal est libre.
Un message qui ne peut pas partir réserve ses fréquences : aucun message arrivé après lui ne le double sur l'une d'elles.
Il ne garde rien pendant qu'il attend : pas d'interblocage, et chaque fréquence se libère à la fin de l'émission en cours, donc pas de famine.
La synthèse commence dès la mise en file : elle avance pendant que d'autres messages passent.
Quand un canal n'a plus aucune connexion prête depuis 15 s, ses messages en attente sont abandonnés et journalisés ; une coupure plus brève ne fait que les retarder.

### Sens de `queued`

`queued` compte les messages qui, au moment de l'accepter, sont en cours d'émission ou en attente sur ce serveur et partagent au moins une fréquence avec lui, tous canaux confondus.
`queued` = 0 : il part dès que son audio est prêt et qu'une connexion de son canal est libre.
Un message sur une autre fréquence ne compte pas : il peut partir en même temps.

### Ce que voient les pilotes

Pendant un message, la connexion qui l'émet s'annonce sous la `coalition` et la `position` du message, radio 1 réglée sur la première fréquence, comme l'exe ExternalAudio.
Elle garde le nom de son canal : `name` ne la renomme pas.
Chez VEAF, `SHOW_TRANSMITTER_NAME` est à `false` : les pilotes ne voient de toute façon pas le nom de l'émetteur ; `name` sert aux journaux de la passerelle.
Elle revient ensuite à son état de repos : coalition 0, sans position, radios coupées.
Au repos, en coalition 0, elle n'entend ni n'émet rien.
Un message en coalition 0 est relayé à tous parce que `SPECTATORS_AUDIO_DISABLED` est à `false` chez VEAF ; s'il passait à `true`, le serveur ne relaierait plus ces messages.

### Comportement face au serveur SRS 2.4.1.0

Le serveur perd parfois sa réponse au `SYNC` quand plusieurs clients se présentent au même instant (`ServerSettingsStore.ToDictionary()` lève « Collection was modified » dans `HandleRadioClientsSync`).
La passerelle renvoie alors son `SYNC` après 2 s, sans couper la connexion.
Le `PING` TCP part sans `Client`, comme celui du client SRS officiel : le serveur journalise à chaque fois une `NullReferenceException` dans `HandleConnectedClient`, sans conséquence.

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
| `name` | chaîne | non | Nom de l'émetteur dans SRS |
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

`POST /play` (multipart/form-data) : champ `meta` = le même JSON que `/say` sans `text` ni `voice` ; champ `file` = le MP3 ou OGG (10 Mo au plus).

Réponses :

| Code | Cas |
|---|---|
| 202 | Accepté, mis en file : `{"id": "…", "queued": <messages devant lui dans la file du serveur SRS>}` |
| 400 | Requête invalide (détail dans `{"detail": …}`) |
| 401 | Clé absente ou fausse |
| 404 | `srs_port` inconnu de la passerelle |
| 413 | Texte ou fichier trop gros |
| 429 | File du serveur SRS pleine (ajout du 2026-12-07) |
| 503 | Serveur SRS visé non connecté |

`GET /health` (avec clé) : `{"servers": [{"srs_port": 5002, "connected": true, "srs_version": "2.4.1.0"}]}`.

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

## Précisions de l'implémentation

Cette partie ne change pas le contrat : elle dit comment la passerelle l'applique.

### Ordre des contrôles

1. Clé (`401`), avant toute lecture du corps.
2. Taille du corps (`413`), sans lire au-delà de la borne.
3. Format et valeurs (`400`).
4. Longueur du texte nettoyé (`413`) ; fichier de `/play` au-delà de 10 Mo (`413`).
5. `srs_port` inconnu (`404`).
6. Nom trop long, voix inconnue (`400`).
7. Serveur SRS non connecté (`503`).
8. Pour `/play` : décodage du fichier (`400` s'il est illisible), puis mise en file (`202`).

Le texte de `/say` est synthétisé après la réponse `202` : une synthèse qui échoue est journalisée, le message est abandonné, la file continue.

### Valeurs acceptées

| Champ | Règle |
|---|---|
| `srs_port` | Un port présent dans `[[servers]]` de la configuration |
| `frequencies` | De 1 à `max_frequencies` (10 par défaut) ; chaque valeur entre 0 et 10 000 MHz |
| `modulations` | `AM` ou `FM` (casse indifférente) ; un élément pour toutes, ou un par fréquence ; absent = `["AM"]` |
| `coalition` | 0, 1 ou 2 ; absent = 0 |
| `name` | Au plus 64 caractères ; absent ou vide = nom de la passerelle (« VEAF Passerelle ») |
| `text` | Non vide, au plus `max_text_chars` (1 000 par défaut) après nettoyage |
| `voice` | Une voix de `allowed_voices` présente sur le disque ; absent = `default_voice` (`en_GB-cori-medium`) |
| `position` | `lat` entre -90 et 90, `lon` entre -180 et 180, `alt` en mètres (0 par défaut) |
| `file` | MP3 ou OGG (Vorbis ou Opus), reconnu à ses premiers octets ; coupé à `max_audio_seconds` (180 s) |

Les caractères de contrôle (sauts de ligne compris) du texte et du nom sont remplacés par des espaces.
Les champs inconnus sont ignorés.
Un `400` ne renvoie jamais le texte reçu : il peut venir d'un marqueur F10.

### Sens de `queued`

La passerelle émet **un message à la fois par serveur SRS**, toutes fréquences confondues.
`queued` compte donc les messages devant celui-ci sur ce serveur, en cours d'émission compris.

Raison : la passerelle a un seul identifiant (GUID) par serveur SRS, et un client SRS qui reçoit a un seul décodeur Opus et un seul tampon de gigue par émetteur (`DCS-SR-Client/Audio/Managers/AudioManager.cs`, `_clientsBufferedAudio[OriginalClientGuid]`).
Deux émissions simultanées du même GUID sur deux fréquences mêleraient le son chez un pilote réglé sur les deux, et feraient des trous dans la numérotation chez un pilote réglé sur une seule.
Aujourd'hui, l'exe prend un GUID neuf par message et n'a pas cette contrainte : un long message sur une fréquence retarde désormais un message sur une autre fréquence du même serveur.
Parade possible à l'étape (c) : un client virtuel du mode Gateway par émission.

### Ce que voient les pilotes

Pendant un message, la passerelle s'annonce sous le `name`, la `coalition` et la `position` du message, radio 1 réglée sur la première fréquence, comme l'exe ExternalAudio.
Elle revient ensuite à son état de repos : « VEAF Passerelle », coalition 0, radios coupées.


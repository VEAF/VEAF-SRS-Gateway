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
Chaque client de l'API (le bot, le site) a sa propre clé : la passerelle sait ainsi qui envoie chaque message (voir « Clients et clés »).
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

`GET /health` (avec clé) : `{"servers": [{"srs_port": 5002, "connected": true, "srs_version": "2.4.1.0", "connections_up": 3, "connections_total": 3, "receiving": true}]}`.
`connected` est vrai quand chaque canal a au moins une connexion en état d'émettre sur ce serveur ; les deux compteurs (ajout de l'implémentation) disent combien de connexions sont prêtes sur combien.
`receiving` (ajout de la réception) : la connexion d'écoute de ce serveur est prête ; `null` quand la réception est coupée sur ce serveur (`receive = false`).
La connexion d'écoute ne compte pas dans `connections_up` ni dans `connected`, qui ne parlent que de l'émission.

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

### Clients et clés

La configuration déclare les clients de l'API, chacun avec un nom et la variable d'environnement de sa clé (`[[clients]]`, `name`, `key_env` : voir le README).
Une clé reçue est comparée en temps constant à toutes les clés déclarées, à chaque requête.
La requête est attribuée au client dont elle porte la clé :

- le nom du client apparaît dans la ligne « Émission » de chaque message de `/say` et `/play` : `Émission 0eaf07769a6e du client bot par « VEAF Missions 1 » sur …` ;
- un refus est journalisé sans la clé reçue : `Refus 401 POST /say depuis 203.0.113.7 (via 172.18.0.5), client inconnu : clé fausse` (la dernière adresse de `X-Forwarded-For`, puis l'adresse du pair entre parenthèses).
  **Seule l'adresse du pair (« via … ») est toujours fiable.** Quand le pair est nginx-proxy (réseau `webproxy`), l'adresse en tête est celle que le proxy a vue. Sur un appel direct (`127.0.0.1:8090`, réseau Docker), l'en-tête vient entièrement de l'appelant, et l'adresse en tête peut être inventée.

Sans section `[[clients]]`, une seule clé est acceptée (`SRS_GATEWAY_API_KEY`), sous le nom `default`.
Une clé fait au moins 16 caractères ; deux clients ne peuvent pas avoir la même clé (le service ne démarre pas).
La réponse ne change pas : `401`, « clé absente ou fausse », quel que soit le client.

### Ordre des contrôles

1. Clé (`401`), avant toute lecture du corps.
2. Taille du corps (`413`), sans lire au-delà de la borne.
3. Format et valeurs (`400`).
4. Longueur du texte nettoyé (`413`) ; fichier de `/play` au-delà de 10 Mo (`413`).
5. `srs_port` inconnu (`404`).
6. Canal inconnu, nom trop long, voix inconnue (`400`).
7. Serveur SRS non connecté (`503`), puis file du canal pleine sur ce serveur (`429`).
8. Pour `/play` : décodage du fichier (`400` s'il est illisible), puis mise en file (`202`, ou `429` si la file s'est remplie pendant le décodage).

Le son d'un `/say` est coupé à `max_audio_seconds` (180 s), comme un fichier de `/play` : les silences d'une coordonnée allongent beaucoup un texte qui en contient plusieurs.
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
| `voice` | Une voix de `allowed_voices` présente sur le disque ; absent = `default_voice` (`fr_FR-siwis-medium`) |
| `position` | `lat` entre -90 et 90, `lon` entre -180 et 180, `alt` en mètres (0 par défaut) |
| `file` | MP3 ou OGG (Vorbis ou Opus), reconnu à ses premiers octets ; coupé à `max_audio_seconds` (180 s) |

Les caractères de contrôle (sauts de ligne compris) du texte et du nom sont remplacés par des espaces.
Avant la synthèse, `[[` et `]]` du texte sont aussi remplacés par des espaces, quelle que soit la voix : Piper lirait ce qu'ils entourent comme des phonèmes bruts, et un bloc mal formé ferait échouer le message. Seule la règle « parler radio » en produit (le chiffre 5). Les journaux gardent le texte reçu.
Les champs inconnus sont ignorés.
Un `400` ne renvoie jamais le texte reçu : il peut venir d'un marqueur F10.

### Parler radio

Avant la synthèse, la passerelle réécrit le texte comme un opérateur le dirait à la radio : c'est la règle « parler radio » (`src/srs_gateway/radio_speech.py`, version 8).
Elle vaut pour tous les canaux et toutes les requêtes `/say` dont la voix est française (`fr_…`).
Avec une voix d'une autre langue, le texte part tel quel : la règle produit des mots français.
Le contrat ne change pas : le champ `text` reste le texte écrit, et les journaux gardent ce texte-là.
Le cache TTS est indexé sur le texte réécrit et ses silences : un changement de la règle ou des pauses ne ressert jamais un ancien rendu.

Référence : manuel de phraséologie de la DGAC, chapitre 1 (12 octobre 2017), conforme à SERA.14035 : <https://www.sia.aviation-civile.gouv.fr/pub/media/reglementation/file/p/h/phraseo_chap01_2017.pdf>.

| Écrit | Dit | Source |
|---|---|---|
| `1` dans un numéro | « unité » | manuel §1-C1 |
| `5` dans un numéro | « cinq », donné à Piper en phonèmes, k doublé, accent secondaire (`[[ sˌɛ̃kk ]]`) ; une ponctuation qui suit entre dans le bloc (`[[ sˌɛ̃kk, ]]`), sinon Piper la perd. Une quantité (« cinq minutes ») reste écrite en lettres | choix de David à l'écoute (2026-12-07) : la voix `fr_FR-siwis-medium` dit le k final de « cinq » quatre fois plus faible que celui de « lac », on entendait « sein ». Avec l'accent tonique (`sˈɛ̃kk`), elle le disait 4 demi-tons plus haut que les autres chiffres, « comme si elle le criait » ; l'accent secondaire le ramène à leur hauteur, k gardé |
| `cap 060`, `transpondeur 2000`, `squawk 7700`, `radiale 182` | un numéro, chiffre par chiffre, zéro de tête compris : « zéro six zéro », « deux zéro zéro zéro » | manuel §1-E ; décision de David (2026-12-07) pour `transpondeur 2000`, dit chiffre par chiffre et non « deux mille » |
| `QNH 1013`, `QFE 998`, `QNH 29.92`, `QNH 2992`, `QNH 1013 hPa`, `QNH 29.92 inHg` | « QNH mille treize hectopascals », « QFE neuf cent quatre-vingt-dix-huit hectopascals », « QNH vingt-neuf point quatre-vingt-douze pouces » : le calage en mots, avec son unité. Des pouces : une valeur de 25 à 35 avec deux décimales, 4 chiffres de 2500 à 3500, ou une unité de pouces écrite (`inHg`, `pouces`) ; des hectopascals sinon. Une unité écrite (`hPa`, `hectopascals`, `inHg`, `pouces`) n'est pas doublée | décision de David (2026-12-07), contraire au manuel §1-E (chiffre par chiffre) |
| `10 minutes`, `2345 pieds`, `250 nœuds`, `15 nm`, `1 minute` | une quantité, en mots : « dix minutes », « deux mille trois cent quarante-cinq pieds », « deux cent cinquante nœuds », « quinze nm », « une minute » | décision de David (2026-12-07) |
| `niveau 100`, `niveau 180`, `FL350` | « cent », « unité huit zéro », « trois cinq zéro » : chiffre par chiffre, sauf un multiple de cent dit en mots | manuel §1-E (« niveau 100 : niveau cent », « niveau 180 : niveau unité huit zéro ») |
| `118.000`, `118.050`, `118,1` | « unité unité huit décimale zéro », « … décimale zéro cinq », « … décimale unité » : les zéros de fin tombent, une décimale reste | manuel §1-F |
| `N30°33.345 E032°45.444` | « Nord trois zéro degrés trois trois minutes décimale trois quatre cinq, Est zéro trois deux degrés quatre cinq minutes décimale quatre quatre quatre » | décision de David (2026-12-07) ; dite lentement, voir plus bas |
| `N41°36'12"` | « … trois six minutes unité deux secondes » | même règle |
| `N3645.252 E02536.525` | format DCS sans signe degré (DDMM.mmm, DDDMM.mmm), dit comme `N36°45.252 E025°36.525` ; les décimales sont exigées | même règle |
| `36 S XA 79153 42692`, `36SXA7915342692`, `36S XA 7915 4269` | « trente-six Sierra · X-ray · Alpha · sept · neuf · unité · cinq · trois · quatre · deux · six · neuf · deux » : coordonnée MGRS, la zone en mots, la bande et le carré en alphabet OTAN, easting et northing chiffre par chiffre ; dite lentement comme une coordonnée géographique (silence de groupe entre zone et bande, carré, easting, northing ; silence de symbole entre les deux lettres du carré et entre les chiffres). Reconnue seulement si : zone 1 à 60, bande C à X sans I ni O, collée à la zone (`36S`) ou isolée par des espaces des deux côtés (`36 S XA`), carré colonne A à Z et ligne A à V sans I ni O, easting et northing de même longueur (2 à 5 chiffres) ; « 2 SAM 10 km » ou « 2 GBU 12 » ne sont pas pris pour du MGRS | décision de David (2026-12-07) |
| `trafic 11 heures` | « onze heures » : une quantité ; c'est aussi le code horaire du manuel | manuel §1-E |
| `500€`, `1 €`, `12,50 €`, `0,50 €`, `12$`, `50 %`, `2,5 %`, `1 500 €`, `1.000 €` | « cinq cents euros », « un euro », « douze euros cinquante », « cinquante centimes », « douze dollars », « cinquante pour cent », « deux virgule cinq pour cent », « mille cinq cents euros », « mille euros » : un nombre suivi de `€`, `$` ou `%`, collé ou séparé par une espace, est une quantité, et le symbole se dit en mots. Devant `€` ou `$`, une espace entre les milliers est comprise (sauf après un mot de numéro : `cap 270 500 €` est un cap, puis un montant), et trois chiffres après le point ou la virgule sont des milliers | décision de David (2026-12-07) : `500€` se disait « cinq zéro zéro », le symbole n'étant pas vu comme un mot |
| `14h30`, `9h05`, `14h`, `1h` | « quatorze heures trente », « neuf heures cinq », « quatorze heures », « une heure » : une heure de 0 à 23 h, minutes facultatives ; `48h` reste « quarante-huit h » | décision de David (2026-12-07) |
| `-15°C`, `180°`, `vent 180 degrés` | « moins unité cinq degrés », « unité huit zéro degrés » : un nombre de degrés est un numéro | manuel §1-E |
| `A-10`, `F-16`, `B-52`, `MiG-29`, `Su-27`, `SA-6` | « ah disse », « èf seize », « bé cinquante-deux », « Mig vingt-neuf », « S-U vingt-sept », « S-A sisse » : une désignation d'avion ou de système (1 à 3 majuscules, ou un préfixe de la liste `MiG`, `Su`, `Mi`, `Ka`, `Tu`, `Il`, `Yak`, `An`, `Be` ; un tiret ; un nombre ; `Uzi-1` n'en est pas une) se dit lettres puis nombre en mots. Une lettre seule se dit par son nom (« ah », « bé », « èf »… : seul, « A » serait lu comme le verbe) ; des majuscules restent un sigle, épelé ; `MiG` et `Yak` se disent comme un mot (`MiG` écrit « Mig » pour Piper, sinon « mi jé ») ; les autres préfixes de la liste sont épelés (« S-U », « M-I », « K-A »…), choix de David à l'écoute ; le nombre garde sa consonne finale, que Piper tait devant une consonne (« un dix repéré » : `dˈi`) : `10` s'écrit « disse » (choix de David à l'écoute), `6` « sisse » et `8` « huite » (mesurés sur les phonèmes : `sˈi`, `yˈi` sinon) | décision de David (2026-12-07) : « A-10 » se disait « A … unité zéro » |
| `piste 13`, `piste 09L`, `runway 27R` | « piste treize », « piste neuf L », « runway vingt-sept R » : le numéro de piste en mots, zéro de tête ôté ; la lettre collée (L, R, C) se dit par son nom | décision de David (2026-12-07), contraire au manuel §1-E (chiffre par chiffre) |
| `F16`, `Enfield 1-1`, `Enfield 11` | « F unité six », « Enfield unité unité » : un code ou un indicatif | règle des nombres |
| `3 bandits`, `1 cible` | « trois bandits », « une cible » : suivi d'un mot, on compte quelque chose | règle des nombres |
| `VHF`, `UHF`, `QNH`, `GBU`, `IFF`, `RTB` | épelés, chaque lettre par son nom, donné à Piper en phonèmes (graphie plus bas) : un sigle qui ne se prononce pas (critère plus bas) | manuel §1-C2 et §1-D ; usage français, décision de David (2026-12-07) |
| `SAM`, `SEAD`, `NOTAM`, `OTAN`, `ATIS`, `CAS` | comme un mot : un sigle qui se prononce (critère plus bas). Un S final est redoublé (`CASS`, `ATISS`) : lu à la française, il serait muet (« sa », « ati ») | usage français, décision de David (2026-12-07) |
| `VEAF`, `ILS`, `ONU`, `VOR`, `INS`, `AIM` | épelés, bien qu'ils se prononcent selon le critère : l'usage les épelle | liste `speech.spelled` ; `AIM` ajouté à l'écoute de David (2026-12-07) |
| `OK` ; `BREAK`, `STOP`, `PAN`, `ROGER`, `BRA`, `BOGEY`… | toujours comme un mot, quoi que dise le critère : mots de procédure radio et de brevity | liste `speech.words` |
| `AAA`, `MANPADS`, `JDAM`, `HUD`, `SAR`, `CSAR` | « triple, A » (la virgule sépare le A, sinon « tripla »), « manpad », « jidam », « heud », « sizar », « sizar » | lexique par défaut ; corrections de David à l'écoute du corpus (2026-12-07) |
| `FAC`, `HARM` | `[[ fˈakk ]]`, `[[ ˈaʁmm ]]` : en phonèmes, consonne finale doublée. Les phonèmes d'espeak étaient justes, mais la voix affaiblissait la consonne (« fa », « ahreuh ») ; même remède que pour le k de « cinq » | lexique par défaut ; écoute de David (2026-12-07) |
| `AWACS` | `[[ ˈaˈuˈaks ]]`, « a-ou-akss » : la voix avalait le w de `awˈaks` (« ahacs ») ; un u accentué le remplace | lexique par défaut ; WAV 124, choisi parmi 119 à 124 (2026-12-07) |
| `ONU` | `[[ ˈo ˈɛn ˈy ]]`, « o-èn-u » : épelé, ses voyelles se liaient (« oh nue ») ; une espace entre les lettres, dans le bloc, les sépare | lexique par défaut ; WAV 126, choisi à l'écoute par David parmi 125 à 129 (2026-12-07) |
| `JTAC` | « jitac » (sinon Piper dit « jeutac ») | lexique par défaut, choisi à l'oreille par David |
| `p'tit`, `p'tits`, `pt'it`, `pt'its` (apostrophe droite ou typographique) | écrits « ptit », « ptits » pour Piper, qui les dit « pti » ; sinon il dit « pitit » ou épelle « pé té i » | lexique par défaut (2026-12-07) |

Ce que le manuel ne tranche pas, décidé ici :

- **Un sigle se dit comme un mot s'il se prononce, épelé sinon** (usage français, décision de David du 2026-12-07). Le critère (`pronounceable`) est déterministe : au moins 3 lettres dont une voyelle (A, E, I, O, U, Y) ; avant la première voyelle, une seule consonne ou un début de mot possible (BL, BR, CH, CL, CR, DR, FL, FR, GL, GR, PH, PL, PR, SC, SK, SL, SM, SN, SP, ST, SW, TH, TR, VR, WR, SCR, SPR, STR) ; au plus deux consonnes de suite entre deux voyelles ; après la dernière voyelle, au plus deux consonnes, et deux seulement si elles finissent un mot (CK, CS, CT, KS, LD, LK, LM, LS, LT, MP, MS, ND, NG, NK, NS, NT, PS, RC, RD, RG, RK, RM, RN, RS, RT, SK, SP, ST, TS). Il a été choisi sur un corpus de 54 sigles d'aviation militaire et de DCS, figé dans `tests/test_radio_speech.py` (`SIGLES`). Ce qu'il rate passe par `speech.spelled` (toujours épelé), `speech.words` (toujours un mot) ou le lexique. Un sigle dit comme un mot est lu à la française : son S final, muet, est redoublé (`CAS` → `CASS`) ; une voyelle lue à la française (`HUD` : « ud ») ou une consonne que la voix affaiblit (`FAC`, `HARM`) passe par le lexique. Le corpus a été validé à l'écoute par David le 2026-12-07 (WAV 113 à 118), avec 15 corrections appliquées en version 8.
- **Un sigle, c'est 2 à 5 majuscules sans accent, seules** (pas collées à une minuscule : `MiG` reste un mot). Un mot de 6 majuscules ou plus (« ATTENTION ») se lit comme un mot : c'est un mot écrit en capitales, pas un sigle. Raison : un message de mission écrit en capitales ne doit pas être épelé mot à mot ; les sigles de la radio tiennent en 5 lettres.
- **Une quantité se dit en mots, un numéro chiffre par chiffre** (décision de David du 2026-12-07). Un nombre est une quantité quand il est suivi d'une unité (pieds, ft, mètres, nœuds, kt, minutes, secondes, heures, milles, nm, km, collée ou non : `12km`, `1h`). Un nombre est un numéro quand il suit un mot de numéro (cap, transpondeur, squawk, code, radiale, « sur »), quand il a un zéro de tête, quand il est collé à des lettres devant (`F16`) ou relié par un tiret (`1-1`), ou quand il est suivi de « degrés ». Le niveau suit le manuel : chiffre par chiffre, sauf un multiple de cent. Les mots de quantité au féminin (minute, seconde, heure, cible) font « une », « vingt et une ».
- **Un nombre sans unité ni mot de numéro** : suivi d'un mot, c'est une quantité (« 3 bandits » : on compte quelque chose) ; seul ou en fin de phrase, c'est un numéro (« Enfield 11 », « Mission 12 »). Raison : un nombre isolé, dans un message de mission, est presque toujours un indicatif ou un repère ; un nombre devant un nom compte ce nom. Pour forcer l'autre lecture, écrire l'unité ou le mot de numéro.
- **Un nombre décimal est un numéro** (`118.050` : « décimale zéro cinq »), sauf suivi d'une unité : `1,05 km` se dit « un virgule zéro cinq km ».
- **Au-delà de 999 999 999**, un nombre se dit chiffre par chiffre, même devant une unité.
- **Les décimales d'une coordonnée se disent toutes**, zéros de fin compris : elles portent la précision. Celles d'une fréquence ou d'un Mach suivent le manuel §1-F (zéros de fin omis).
- **Le point et la virgule sont tous deux des séparateurs décimaux** : `118.1` et `118,1` se disent pareil. Ne pas écrire de séparateur de milliers (`3,500` se dirait « trois décimale cinq »).
- **Alphabet OTAN** (MGRS) : écrit pour que la voix le dise bien. Lus tels quels, six mots sortent mal ; ils sont écrits `Foxtrott`, `Inndia`, `Djouliette`, `Novèmbeur`, `Roméo`, `Iouniform`, et `Québec` avec son é. À l'écoute de David (2026-12-07), trois autres sortaient faux : Mike « mique », Papa « para », Zulu « zülü ». Ils sont donnés en phonèmes, `[[ mˈajk ]]` et `[[ pˈapa ]]`, et écrits `Zoulou`.
- **« Est » s'écrit « Èst » pour Piper** : écrit « Est », la voix le prononce comme le verbe (« è »).

Graphie d'un sigle épelé, depuis la version 8 (2026-12-07) : **un bloc de phonèmes**, le nom de chaque lettre à la suite, sans espace (`VEAF` → `[[ vˈeˈøˈaˈɛf ]]`, table `LETTER_PHONEMES`). Avec des tirets (`V-E-A-F`, version 7), espeak lisait le sigle comme un texte et perdait des lettres : le T de `R-T-B` (`ˈɛʁbˈe`, « air bé ») et de `A-T-C` (`asˈe`), le E de `V-E-A-F` (`ə`), le I de `I-L-S` lié au L (`jˈɛlˈɛs`, « y laisse »). Les phonèmes de chaque lettre sont ceux qu'espeak donne pour son nom ; E est `ø` (« euh »). `UHF`, `VHF` et `QNH` reçoivent exactement les phonèmes d'avant, validés à l'écoute. Une élision collée au sigle entre dans le bloc (`l'ATC` → `[[ lˈatˈesˈe ]]`) : seul devant le bloc, « l' » serait lu comme la lettre L (« èl »).

Historique : graphies essayées en version 7, dans des phrases, à l'oreille de David avec `fr_FR-siwis-medium` ; les tirets avaient été retenus, les points, les noms de lettres en texte (« vé-e-a-èf ») et les lettres synthétisées une par une avaient été rejetés.

| Graphie | Ce que fait Piper |
|---|---|
| `VEAF` | « vif » : lu comme un mot anglais ; `UHF` donne « uf » |
| `V E A F` | une lettre par mot : pause anormale entre les lettres (« VH … F ») |
| `V-E-A-F` | retenue en version 7 : `UHF` et `VHF` sont parfaits. Limites connues : une voyelle suivie d'une lettre qui commence par une voyelle se lie (`I-L-S` → « yèlès ») ; `VEAF` sonne « vaf », d'où le conseil d'éviter ce sigle dans les messages pour le moment ; `JTAC` passe par le lexique (« jitac ») |
| `V.E.A.F` | rejetée à l'écoute : « vaf », « vachef » |

Une coordonnée se dit lentement, pour laisser au pilote le temps de noter (décision de David du 2026-12-07).
La passerelle synthétise chaque symbole à part, retire le silence que Piper met autour, et recolle les morceaux avec un silence :

| Où | Défaut | Réglage |
|---|---|---|
| entre deux symboles d'un même groupe (« trois », « zéro ») | 0,25 s | `pause_symbol` |
| entre deux groupes : hémisphère, degrés, minutes, décimales, secondes ; et avant et après la coordonnée | 0,375 s | `pause_group` |
| entre la latitude et la longitude | 0,75 s | `pause_lat_lon` |

`N30°33.345 E032°45.444` : « Nord » · « trois · zéro · degrés » · « trois · trois · minutes » · « décimale · trois · quatre · cinq » ‖ « Èst » · …, soit 19,6 s à l'antenne pour « Cible en N30°33.345 E032°45.444, au sol. », au lieu de 9,3 s sans pause (mesuré le 2026-12-07).
Ces défauts sont la moitié des premiers réglages (0,5 / 0,75 / 1,5 s), jugés trop lents à l'écoute par David le 2026-12-07.
Un silence réglé à 0 laisse le texte d'un seul tenant à cet endroit.
Le silence de Piper est retiré au-dessous d'un niveau de 300 (sur des fenêtres de 10 ms) au début d'un morceau, et de 60 seulement à la fin : l'explosion d'une consonne finale (le k de « cinq ») est faible, et un seuil de 300 la coupait (`SILENCE_END_RMS`, `src/srs_gateway/tts.py`).
Les fréquences et les autres nombres n'ont pas de silence.

`[speech]` dans la configuration :

- `spelled` : sigles toujours épelés, même s'ils se prononcent selon le critère. Par défaut : `VEAF`, `ILS`, `ONU`, `VOR`, `INS`. La liste du fichier remplace celle par défaut.
- `words` : sigles toujours dits comme un mot, même si le critère les épellerait. La liste du fichier remplace celle par défaut : `SEAD`, `JTAC`, `NOTAM`, `OK`, `AWACS`, `BREAK`, `STOP`, `PAN`, `ROGER`, `WILCO`, `COPY`, `CHECK`, `CLEAR`, `ABORT`, `HOLD`, `BRA`, `BOGEY`, `CLEAN`, `FENCE`, `ANGEL`, `TALLY`, `BLIND`, `BINGO`, `JOKER`, `MERGE`, `SPIKE`, `NAKED`, `GROUP`, `LEAD`, `TRAIL`, `HOT`, `COLD`, `BEAM`, `DRAG`, `CAP`. Un mot de 6 lettres ou plus n'est jamais épelé, il n'a pas besoin d'y être (`MAYDAY`, `SPLASH`).
- `pause_symbol`, `pause_group`, `pause_lat_lon` : les silences d'une coordonnée, en secondes, de 0 à 10.
- `[speech.lexicon]` : remplacements mot pour mot, appliqués avant la règle, pour imposer une prononciation. Par défaut : `JTAC = "jitac"`, `AAA = "triple A"`, `MANPADS = "manpad"` et les formes de « p'tit » (voir le tableau). Une section dans le fichier remplace ce défaut en entier. Le texte de remplacement passe ensuite par la règle.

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

## Ajout du 2026-12-07 (quater) : réception

La passerelle écoute chaque serveur SRS, sans transcription.
C'est la brique de l'étape (c) (client web) ; la STT reste reportée.

### Connexion d'écoute

- Une connexion de plus par serveur, distincte de celles qui émettent, avec le drapeau SRS `Gateway`.
  Le serveur lui envoie toutes les transmissions, toutes fréquences et coalitions (`UDPVoiceRouter.GenerateOutgoingPacket` : `if (global || client.Value.Gateway)`).
- Le serveur garde le drapeau tel qu'il l'a reçu dans le premier message, le `SYNC` (`ServerSync.HandleConnectedClient`) : la connexion l'envoie donc dès le `SYNC`.
- Elle se reconnecte toute seule, comme les connexions qui émettent.
  Un serveur éteint (5402, souvent) donne seulement des essais espacés jusqu'à 60 s dans les journaux.
- Elle n'émet jamais de voix.
- Elle tient l'annuaire du serveur (réponse `SYNC`, `UPDATE`, `RADIO_UPDATE`, `CLIENT_DISCONNECT`) pour mettre un nom et une coalition sur chaque transmission.
- Réglages : `[reception]` (nom, délai de fermeture, historique, file des abonnés) et `receive` par serveur (défaut `true`).

### Ce que voient les pilotes

Vérifié dans le code SRS 2.4.1.0 et contre un serveur SRS 2.4.1.0 local (test d'intégration).

- La liste des clients (fenêtre « Client List » du client SRS) montre une ligne de plus : « VEAF Écoute », spectateur.
  Le client SRS des pilotes ne lit pas le drapeau `Gateway` : il l'affiche comme un client ordinaire.
- Le nombre de clients connectés compte un client de plus par serveur.
- Le compteur « clients sur la fréquence » (`SHOW_TUNED_COUNT`) ne la compte pas : toutes ses radios sont coupées.
- Les pilotes n'entendent rien d'elle : elle n'émet pas.
- Le protocole ne permet pas de la cacher de la liste : tout client connecté y figure.

### Assemblage

- Une transmission est une suite de paquets du même émetteur (GUID d'origine) sur la même fréquence (au hertz près ; deux fréquences à moins de 500 Hz sont la même pour SRS).
- Un paquet à plusieurs fréquences ouvre une transmission par fréquence.
- Elle se ferme après `close_after_ms` sans paquet (300 ms par défaut).
- Les paquets de la passerelle sont ignorés : GUID d'origine ou d'envoi parmi ceux de ses connexions.
- L'intercom (conversation interne d'un équipage) et les radios coupées sont ignorés.
- Sans enregistrement (`record = true`, voir [« Ajout du 2026-12-18 : enregistrement »](#recording)), aucun audio n'est gardé.
  La passerelle garde seulement les transmissions en cours et les `history` dernières (50 par défaut) par serveur, en mémoire : début, fin, durée, fréquence, modulation, chiffrement, nom de l'émetteur, coalition, nombre de paquets.
  Un redémarrage efface tout.

### `GET /activity`

Avec clé. Paramètre facultatif `srs_port` (serveur inconnu : 404).

```json
{"servers": [{
  "srs_port": 5002, "reception": true, "connected": true, "clients_known": 14,
  "busy_frequencies_mhz": [251.0],
  "active": [{"id": 12, "frequency_mhz": 251.0, "modulation": "AM", "encrypted": false, "sender": "Zip",
              "coalition": 2, "started_at": "2026-12-07T20:31:04.120Z", "ended_at": null,
              "duration_s": 3.4, "packets": 86}],
  "history": [ ... ],
  "stats": {"packets": 5120, "own": 740, "invalid": 0, "skipped": 0, "transmissions": 31}
}]}
```

- `active` : transmissions en cours, de la plus ancienne à la plus récente ; `ended_at` vaut `null`.
- `history` : transmissions fermées, de la plus récente à la plus ancienne.
- `sender` vaut `null` si le GUID n'est pas (encore) dans l'annuaire.
- `busy_frequencies_mhz` : fréquences où quelqu'un d'autre que la passerelle parle en ce moment.
- `stats` : compteurs depuis le démarrage ; `own` compte les paquets de la passerelle revenus et ignorés.
- Un serveur sans réception : `{"srs_port": 5402, "reception": false}`.

Le point d'accès sert à vérifier la réception sans STT.
Il montre les noms et les coalitions des deux camps à tout client qui a une clé (le bot, le site) : à garder en tête avant d'ouvrir une clé à un nouveau client.

### Interface interne (pour l'étape c)

`ServerReceiver` (`src/srs_gateway/receiver.py`), un par serveur, dans `gateway.links[srs_port].receiver` :

- `subscribe(frequencies_hz, maxsize=None, include_own=False)` rend un abonnement.
  On l'ouvre par `async with` (il se ferme alors même si le consommateur est annulé), et on le lit par `async for heard in sub` ou `await sub.get()` (`SubscriptionClosed` une fois fermé).
  Chaque `Heard` porte l'Opus brut du paquet, les fréquences de l'abonnement qu'il touche, leurs modulations et chiffrements, le GUID d'origine, le nom et la coalition de l'émetteur, le numéro de paquet.
- La file d'un abonné est bornée (`subscriber_queue`, 50 paquets, 2 s de voix) : si l'abonné traîne, les plus vieux paquets partent (`sub.dropped` les compte).
- Deux relais qui retransmettent le même émetteur sur la même fréquence livrent deux fois le même paquet : un consommateur qui joue le son dédoublonne sur (GUID d'origine, numéro de paquet).
- `sub.set_frequencies(...)` change les fréquences écoutées ; `sub.close()` termine l'abonnement.
- `include_own=True` : l'abonné reçoit aussi les paquets de la passerelle (un utilisateur web entendrait ainsi les messages TTS sur sa fréquence).
  `own_guids` est un ensemble modifiable ; l'étape (c) n'y met finalement pas ses clients virtuels (voir « Ajout du 2026-12-07 (quinquies) »).
- `busy(freq_hz)` dit si quelqu'un d'autre que la passerelle parle sur cette fréquence ; `busy_frequencies()` les liste.
- Le chiffrement n'est pas filtré : l'abonné reçoit le numéro de clé et décide (le client SRS ne joue un paquet chiffré que si sa radio a la même clé).

### Option à décider plus tard : attendre que la fréquence se libère

La passerelle sait maintenant si quelqu'un parle sur une fréquence.
Elle n'en fait **pas** une règle d'émission : un message part comme avant, même si un pilote parle.
Option pour plus tard : avant d'émettre, attendre que `busy` soit faux sur toutes les fréquences du message, avec un délai maximal (par exemple 10 s) au-delà duquel le message part quand même.
Ce que ça change : un message de mission ne couvre plus un pilote en train de parler.
Ce que ça coûte : un message peut partir en retard ; une fréquence très bavarde le retarde jusqu'au délai maximal.

## Ajout du 2026-12-07 (quinquies) : client web

Un membre VEAF connecté au site écoute et parle sur les fréquences SRS depuis son navigateur.
Le site demande un ticket à la passerelle ; le navigateur ouvre un WebSocket avec ce ticket, sur l'origine du site (le nginx du site relaie vers la passerelle, qui n'est pas publique).
Chaque utilisateur web est un client virtuel SRS : les pilotes le voient sous l'indicatif « WEB <pseudo> ».

### Chaîne

```
Navigateur ──HTTPS──▶ backend du site ──POST /web/tickets (clé du site)──▶ passerelle
Navigateur ──WSS /srs/ws, puis {"type": "auth", "ticket": …}──▶ nginx du site ──▶ passerelle /web/ws ──UDP──▶ serveur SRS
```

Le site vérifie les droits avant de demander le ticket (rôle radio, bannissements, limite de débit, garde réservée aux admins).
La passerelle ne connaît pas les comptes du site : elle applique ce que le ticket dit.

### `POST /web/tickets`

Clé d'un client listé dans `[web] ticket_clients` (défaut : `site`) ; un autre client reçoit 403.

```json
{"user": "42", "nickname": "Zip", "srs_port": 5002, "transmit": true, "guard": false, "tx_per_minute": 10}
```

- `user` : identifiant stable de l'utilisateur côté site (1 à 64 caractères parmi `A-Z a-z 0-9 _ . : -`).
  Un utilisateur a une session à la fois : en ouvrir une seconde ferme la première (code 4409).
- `nickname` : pseudo, nettoyé (caractères de contrôle retirés, longueur bornée par `max_name_chars` avec le préfixe).
- `transmit` : droit d'émettre ; `guard` : droit d'émettre sur les fréquences de garde (`guard_frequencies_mhz`, 243.0 et 121.5) ; `tx_per_minute` : émissions par minute, 0 sans limite.
- Réponse 201 : `{"ticket": "…", "expires_in": 60, "callsign": "WEB Zip"}`.
  Le ticket sert une fois, dans les `ticket_ttl_s` secondes.
  Il ne passe jamais dans une URL : le navigateur l'envoie dans le premier message du WebSocket.
  Les relais HTTP (nginx du site, `nginx-proxy` de docker2) journalisent les URL, dans leur journal d'accès comme dans leur journal d'erreurs ; le ticket n'y apparaît donc pas.
  En défense, un filtre masque aussi `ticket=…` dans les journaux d'uvicorn, pour un client qui le mettrait encore dans l'URL.
- Refus : 400 (champ invalide), 404 (serveur inconnu), 503 (serveur sans réception), 429 (plus de place : `max_sessions` au total ou `max_sessions_per_server` sur ce serveur ; la session que l'utilisateur remplacerait ne compte pas).

### `POST /web/kick` et `GET /web/sessions`

Même règle de clé que les tickets : un client absent de `ticket_clients` reçoit 403, sur les deux routes.

- `POST /web/kick` `{"user": "42"}` ferme les sessions de l'utilisateur (code 4410) et annule ses tickets pas encore utilisés ; réponse `{"closed": n}`.
  Le site l'appelle quand il bannit quelqu'un de la radio.
- `GET /web/sessions` : `{"sessions": [...], "max_sessions": 20, "max_sessions_per_server": 10}`.
  Chaque session donne `user`, `callsign`, `srs_port`, `client`, `transmit`, `coalition`, `radios`, `transmitting`, `opened_at` et des compteurs (`down_packets`, `down_bytes`, `dropped_down`, `up_packets`, `up_dropped`, `transmissions`).
- `GET /health` donne `web_sessions` par serveur.

### WebSocket `/web/ws`

La passerelle accepte la connexion, puis attend le ticket dans le premier message, sous 5 s : `{"type": "auth", "ticket": "…"}`.
Un paramètre `ticket` dans l'URL est ignoré.
Un refus (pas de message dans le délai, autre message, ticket refusé) envoie `{"type": "error", "message": …}` et ferme avec un code :

| Code | Sens |
|---|---|
| 4400 | Trame illisible ou message invalide |
| 4401 | Ticket absent, inconnu, expiré ou déjà servi |
| 4408 | Durée maximale de session atteinte (`max_session_s`) : redemander un ticket au site |
| 4409 | Remplacée par une autre session du même utilisateur |
| 4410 | Fermée par le site (`/web/kick`) |
| 4429 | Plus de place |
| 4503 | Serveur SRS sans réception |
| 1001 | Arrêt de la passerelle |

Messages texte (JSON) de la passerelle :

- `hello` : `callsign`, `srs_port`, `transmit`, `guard`, `guard_frequencies_mhz`, `max_radios`, `max_tx_s`, `max_tx_frequencies`, `max_session_s`, `tx_per_minute`, `connected` (lien de la passerelle avec le serveur SRS), `protocol` (2 : trames de type 2 comprises ; 3 : message `pilots` en plus).
- `pilots` : `pilots`, la liste des pilotes qu'on peut suivre (voir « Suivre un pilote »), envoyée juste après `hello`, puis à chaque changement.
- `status` : `connected` change.
- `tuned` : réponse à `tune`, avec `coalition` et `radios` tels qu'appliqués.
- `speaker` : `id`, `name`, `coalition` d'un émetteur, envoyé avant sa première trame (et quand son nom change).
- `tx_denied` : `radio` et `reason`, une émission refusée ou coupée ; `radio` est la première radio en cause.
- `error` : `message`, une erreur qui ne ferme pas la connexion (réglage invalide).

Message texte du navigateur : `{"type": "tune", "coalition": 2, "radios": [{"freq_mhz": 251.0, "modulation": "AM", "guard_mhz": 243.0}]}`.
De 0 à `max_radios` radios ; `coalition` 0, 1 ou 2.
La radio i du navigateur est la radio i+1 du client virtuel.
`guard_mhz` (facultatif, `null` ou absent : pas de veille) met la radio en veille sur une fréquence de garde de `guard_frequencies_mhz` : c'est le `secFreq` d'une radio SRS.
Seulement sur une radio AM, comme les gardes : sinon `error`.
`tuned` le renvoie pour chaque radio.

Trames binaires (petit-boutiste) :

- Descente, type 1 : `u8` type (1), `u16` masque des radios qui entendent, `u32` numéro de l'émetteur (celui du message `speaker`), `u32` bits bas du numéro de paquet SRS, puis une trame Opus telle que reçue (16 kHz, mono, 40 ms).
- Descente, type 2 : `u8` type (2), `u16` masque des radios qui entendent, `u16` masque des radios qui l'entendent sur leur veille de garde, `u32` numéro de l'émetteur, `u32` bits bas du numéro de paquet, puis la trame Opus.
  La passerelle n'envoie le type 2 que si une radio entend sur sa veille : un navigateur qui ne règle aucune veille ne reçoit que du type 1.
- Montée, type 2 : `u8` type (2), `u16` masque des radios qui émettent sur leur fréquence, `u16` masque des radios qui émettent sur leur fréquence de garde (`guard_mhz`), puis une trame Opus (16 kHz, mono, 40 ms, 1275 octets au plus).
  Bit i : radio i du navigateur.
- Montée, type 1 (ancien format, gardé pendant le déploiement : la passerelle passe avant le site) : `u8` type (1), `u8` index de la radio, puis la trame Opus.
  Équivaut au type 2 avec le seul bit de cette radio, sans garde.

### Écoute

- Une trame descend si l'utilisateur l'entendrait dans SRS : même fréquence (à 500 Hz près), même modulation, en clair.
- Veille de garde, comme SRS (`PlayerRadioInfoBase.CanHearTransmission`) : une radio entend aussi sa fréquence de garde, à 500 Hz près, sans condition de modulation.
  Sa fréquence passe avant : un paquet sur les deux compte comme reçu sur la fréquence.
- Une seule radio par segment, comme SRS : la première par index qui l'entend, sur sa fréquence ou sinon sur sa garde.
  Trois radios en veille de 243.0 jouent donc un appel une seule fois ; une radio réglée sur 243.0 l'entend sur sa fréquence si elle vient avant les radios en veille.
  Reçu sur la garde, il descend en type 2, et le navigateur l'affiche en rouge comme SRS.
  Les paquets chiffrés ne descendent pas : le navigateur n'a pas de clé.
- Sécurité par coalition : la passerelle lit `COALITION_AUDIO_SECURITY` et `GLOBAL_LOBBY_FREQUENCIES` dans les réglages du serveur.
  Quand elle est active, l'utilisateur n'entend que sa coalition, sauf sur les fréquences de lobby.
  Limite connue : l'utilisateur choisit librement sa coalition dans `tune`, le ticket ne la borne pas.
  Sans effet chez VEAF, où `COALITION_AUDIO_SECURITY` est coupée sur tous les serveurs (`docs/ETUDE.md` §2.3) : tout client SRS y entend déjà tous les camps.
  Avant d'activer cette sécurité sur un serveur, ajouter au ticket les coalitions permises, choisies par le site, et les imposer dans `tune`.
- Les radios qui émettent n'entendent rien pendant l'émission, comme SRS (`IRL_RADIO_TX`).
- La voix de l'utilisateur ne lui revient pas ; les doublons (deux relais du même paquet) sont écartés.
- Les messages de la passerelle (`/say`, `/play`) descendent aussi : un utilisateur web les entend sur sa fréquence.

### Émission

- Une émission commence à la première trame montante et finit après 300 ms sans trame, quand les radios de la trame changent (masques, ou index du type 1), ou à un `tune`.
- Plusieurs radios à la fois, comme l'émission simultanée de SRS (`UDPClientAudioProcessor.Send`) : un seul paquet SRS par trame, avec un segment par fréquence.
  Deux radios sur la même fréquence et la même modulation donnent un seul segment.
  Au plus `max_tx_frequencies` fréquences (4 : dans SRS, la radio choisie et 3 radios en simultané, `MaxSimultaneousTransmissions`).
- Émission sur la garde : le bit de garde d'une radio émet sur sa fréquence de veille ; seul un ticket `guard` le peut, comme une radio réglée sur 243.0 ou 121.5.
- Contrôlée à son début, fréquence par fréquence : droit d'émettre, radio réglée (et veille réglée pour un bit de garde), garde, nombre de fréquences, lien SRS, nombre d'émissions par minute.
  Un seul refus refuse toute l'émission : `tx_denied` avec `reason` parmi `no_right`, `expired`, `not_tuned`, `guard`, `too_many`, `frame_too_big`, `not_connected`, `rate` ; les trames de cette émission sont jetées.
- Coupée après `max_tx_s` secondes (`too_long`).
- Les fréquences sont figées au début : un `tune` pendant l'émission ne les déplace pas (sinon on pourrait glisser sur la garde après le contrôle).
- Débit borné à 25 trames par seconde, avec une avance de 10.
- La passerelle met la trame dans un paquet SRS au nom du client virtuel, sans la décoder.

### Suivre un pilote

Ajout du 2026-12-08 (protocole 3).
La connexion d'écoute garde, pour chaque client SRS, les radios que le serveur diffuse dans `SYNC` et `RADIO_UPDATE` (`RadioInfo` : `unit`, `unitId`, `radios`).
Un `UPDATE` arrive sans `RadioInfo` (le serveur retire les radios des métadonnées) : les radios connues restent.
Format relevé sur un vrai serveur SRS 2.4.1.0 local : fréquences en Hz (entiers), `secFreq` pour la veille, `unit` et `unitId` dans `RadioInfo`.

Un client est un pilote qu'on peut suivre quand toutes ces conditions tiennent :

- il n'est pas une connexion de la passerelle (écoute, émetteurs TTS) ni un client web de cette passerelle ;
- il n'est pas un client virtuel d'une passerelle (`GatewayClient`).
  Le serveur ne met ce drapeau que dans le `SYNC`, pas dans les `RADIO_UPDATE` qu'il rediffuse (`ServerSync.SendFullRadioUpdate`) : un client vu passerelle le reste ;
- son `unit` n'est ni vide (ExternalAudio), ni `EXTERNAL`, `WEB` (nos clients), ni `EAM` (AWACS externe du client SRS) ;
- son `unitId` est celui d'un avion : entre 1 et 99 999 999, et pas 100000 (clients externes).
  Les places sans avion (spectateur, maître du jeu, commandant, JTAC, observateur) ont un `unitId` à partir de 100000001 (`DCS-SimpleRadioStandalone.lua`) ;
- il a au moins une radio AM ou FM réglée, hors intercom (radio 0).

Message `pilots`, trié par coalition (bleus, rouges, neutres) puis par nom :

```json
{"type": "pilots", "pilots": [
  {"id": "sbEoCj7iQIWrN4Qcqojx4g", "name": "Zip", "coalition": 2, "unit": "F-16C_50",
   "radios": [{"index": 1, "freq_mhz": 251.0, "modulation": "AM", "guard_mhz": 243.0, "encrypted": false, "name": ""}]}
]}
```

- `id` : le GUID SRS du pilote, que tout client SRS voit déjà.
- `radios` : ses radios AM et FM réglées, `max_radios` au plus ; `index` de 1 à 10 dans SRS.
- `guard_mhz` : sa veille (`secFreq`), seulement sur une radio AM et sur une des `guard_frequencies_mhz` ; sinon `null` (pas de veille, veille FM comme les 40,5 MHz de l'ARC-182, ou veille hors des gardes).
  Ainsi chaque liste `radios` se reprend telle quelle dans un `tune` : une veille que le `tune` refuserait ferait refuser tout le réglage.
- La liste repart quand un pilote arrive, part, change de nom, de coalition, d'avion ou de réglage radio ; un déplacement ne la renvoie pas.
  Elle part au plus une fois par seconde et par session (`PILOTS_MIN_INTERVAL_S`) : une molette tournée dans le cockpit fait plusieurs `RADIO_UPDATE` par seconde.
  Un changement retenu n'est pas perdu : le dernier état part au passage suivant de la boucle de descente, qui regarde la liste à chaque paquet et au moins une fois par seconde, donc une à deux secondes après le message SRS.

Le suivi lui-même se fait dans le navigateur : il règle ses radios sur celles du pilote par des `tune` ordinaires, à chaque nouvelle liste.
La passerelle ne garde aucun état de suivi.

### Clients virtuels

- Déclarés par `GATEWAY_CLIENT_FULL_UPDATE` sur la connexion d'écoute du serveur, retirés par `GATEWAY_CLIENT_DISCONNECT` ; le serveur les retire aussi quand la connexion d'écoute tombe, et la passerelle les redéclare à la reconnexion.
- Mesuré contre SRS 2.4.1.0 : un `FULL_UPDATE` sur un GUID déjà connu ne change pas ses radios.
  Pour un nouveau réglage, la passerelle retire le client virtuel puis le redéclare, 0,5 s après le dernier `tune`, jamais pendant une émission.
- Chaque redéclaration est diffusée à tous les pilotes du serveur (le client disparaît puis revient dans leur liste).
  Le premier réglage d'une session part aussitôt, 0,5 s après le `tune` : les pilotes voient les fréquences dès la connexion, et dès la reconnexion après 4408.
  Les suivants ont lieu au plus une fois toutes les 5 s par session (`REDECLARE_MIN_S`) : les `tune` faits entre-temps sont regroupés, et la redéclaration suivante porte le dernier réglage.
  Le navigateur reçoit `tuned` tout de suite et entend ses nouvelles fréquences tout de suite ; seuls les pilotes voient le changement jusqu'à 5 s plus tard.
  Choix fait plutôt qu'un plafond de `tune` par minute : aucun réglage n'est refusé, et la liste des pilotes ne peut pas clignoter plus vite.
- Les pilotes le voient dans la liste des clients, sous « WEB <pseudo> », dans la coalition choisie.
- Ses GUID ne sont **pas** dans `own_guids` (contrairement à ce que prévoyait la note de l'interface interne) : un utilisateur web qui parle apparaît dans `/activity` et rend la fréquence occupée pour `busy`, comme un pilote.

### Durée maximale de session

Le droit radio n'est vérifié qu'à la délivrance du ticket ; le site ferme la session lui-même seulement au bannissement.
Pour qu'un droit retiré autrement (rôle enlevé, compte désactivé) finisse par s'appliquer, une session dure au plus `max_session_s` (2 h).
À l'échéance, plus aucune émission ne commence (`tx_denied`, raison `expired`) ; la passerelle laisse finir l'émission acceptée en cours, `max_tx_s` + 0,3 s au plus, puis ferme avec le code 4408 dans tous les cas.
Elle n'attend pas une émission refusée : le navigateur qui parle après l'échéance est fermé aussitôt.
Le composant du site redemande alors un ticket et se reconnecte tout seul, avec les mêmes radios ; un refus du site s'affiche comme à la connexion.

### Limites connues

- **Coalition libre** : voir « Écoute » ; sans effet tant que `COALITION_AUDIO_SECURITY` est coupée (vérifié sur les 6 serveurs VEAF le 2026-12-07).
- **Mute perdu à la redéclaration** : un admin SRS qui coupe le micro d'un client web (mute serveur) le perd quand la passerelle redéclare ce client après un nouveau réglage, puisque c'est un client neuf pour le serveur.
  Parade côté site : le bannissement radio, qui ferme la session (`/web/kick`).
- **Client fantôme** : si la session se ferme pendant une déclaration en cours (`declare_virtual`), le serveur peut garder le client virtuel déclaré juste après le retrait.
  Il disparaît quand la connexion d'écoute se reconnecte (le serveur retire alors tous ses clients virtuels) ; pas de nettoyage plus fin pour l'instant.
- **Navigateur fermé brutalement** : un envoi en cours lève une exception de déconnexion ; la session se termine en silence (journal en DEBUG), sans « Exception in ASGI application ».

### Réglages `[web]`

| Clé | Défaut | Sens |
|---|---|---|
| `enabled` | `true` | Client web actif |
| `ticket_clients` | `["site"]` | Clients de l'API qui demandent des tickets |
| `callsign_prefix` | `"WEB "` | Préfixe de l'indicatif |
| `max_sessions` | 20 | Sessions web au total |
| `max_sessions_per_server` | 10 | Sessions web par serveur SRS |
| `max_radios` | 10 | Radios par session |
| `ticket_ttl_s` | 60 | Validité d'un ticket |
| `max_tx_s` | 60 | Durée maximale d'une émission |
| `max_session_s` | 7200 | Durée maximale d'une session (2 h) ; ensuite fermeture 4408, et le navigateur redemande un ticket au site, qui revérifie le droit |
| `guard_frequencies_mhz` | `[243.0, 121.5]` | Fréquences réservées aux tickets `guard`, et seules veilles de garde acceptées |
| `max_tx_frequencies` | 4 | Fréquences d'une même émission |

Mesure de charge : `docs/ETUDE.md`, §13.

## Ajout du 2026-12-14 : transpondeurs {#transponders}

Pour la fiche de contact du contrôleur de la SITAC (lot FEAT-CAMPAIGN-SITAC-CONTROLLER de VMCT, tickets 15 et 17) : un contrôleur demande au pilote un code de transpondeur et un IDENT, et reconnaît le contact sur la carte.

### Ce que SRS diffuse

Lu dans le source de SRS 2.4.1.0 (`ciribob/DCS-SimpleRadioStandalone`, tag `2.4.1.0`), et relevé le 2026-12-14 sur le serveur de la campagne (`clients-list.json`).

- Le transpondeur de chaque client est dans `RadioInfo.iff` (`Common/Models/Player/Transponder.cs`), que le serveur rediffuse avec chaque `RADIO_UPDATE` et chaque `SYNC` (`ServerSync.SendFullRadioUpdate`).
  Le client SRS envoie un `RADIO_UPDATE` dès qu'il change (`DCSRadioSyncHandler.ProcessRadioInfoAsync`), sinon toutes les 60 s.
- `status` : 0 éteint, 1 normal, 2 IDENT. Le client repasse en normal au bout de 40 s d'IDENT.
- `mode1`, `mode2`, `mode3` : un entier, -1 pour un mode éteint ; le code écrit en chiffres décimaux, zéros de tête perdus (0400 arrive en `400`).
- `mode4` : un booléen.
- `control` vaut toujours 2 sur le réseau, et la passerelle l'ignore.
  L'enum `IFFControlMode` dit 0 cockpit, 1 overlay SRS, 2 pas de transpondeur, mais `Transponder.Copy()` ne recopie pas `control` et le client envoie au serveur une copie (`DCSPlayerRadioInfo.ConvertToRadioBase`).
  Relevé : un F-16C_50 en M3 7000 et M4, `status` 1, arrive avec `control` 2.
- Un `UPDATE` arrive sans `RadioInfo` : le transpondeur connu reste.

### `GET /transponders`

Clé `X-API-Key` comme les autres routes ; `srs_port` obligatoire.

```json
{"srs_port": 5002, "reception": true, "connected": true, "transponders": [
  {"unit_id": 16777729, "unit": "F-16C_50", "names": ["Zip"], "coalition": 2,
   "mode1": "51", "mode2": null, "mode3": "4201", "mode4": true, "ident": false}
]}
```

- Un élément par avion : `unit_id` est `RadioInfo.unitId`, l'identifiant d'objet DCS de l'avion (`LoGetPlayerPlaneId`), celui que la mission lit dans `id_` ; `names` donne les noms SRS de son équipage.
- Seuls les humains dans un avion comptent, comme pour [suivre un pilote](#suivre-un-pilote), mais sans condition sur les radios.
- Un transpondeur éteint (`status` 0) ne figure pas : seul `status` décide, `control` n'y change rien.
- Les codes sont du texte, zéros de tête remis : `mode1` sur 2 chiffres, `mode2` et `mode3` sur 4 ; `null` pour un mode éteint.
- `ident` est vrai pendant l'IDENT.
- Dans un biplace, chaque siège est un client SRS sur le même `unitId` : la passerelle prend le transpondeur du siège avant, celui de l'arrière dans un F-14 (le RIO le règle), comme l'export LotATC de SRS (`ServerState.cs`).
- `srs_port` inconnu : 404. Réception coupée sur ce serveur : `{"srs_port": …, "reception": false, "transponders": []}`.

## Ajout du 2026-12-18 : enregistrement {#recording}

Pour rejouer un vol avec ses radios sur la SITAC du site, et les joindre au Tacview (lot FEAT-RADIO-RECORDING-REPLAY de VMCT, ticket 01 ; décisions D1 à D8 dans son `PRD.md`).
Les voix sont des données personnelles : rien n'est enregistré sans `record = true` sur le serveur.

### Ce qui est enregistré

- Seulement sur les serveurs `record = true` dans `[[servers]]` (D1, défaut `false`). Ailleurs, rien n'est écrit, et la réception reste comme avant.
  `record = true` demande `receive = true`.
- Chaque émission terminée : ses trames Opus telles que reçues, sans réencodage, sans le silence qui l'entoure (D7). Une émission est assemblée comme dans la réception : un émetteur, une fréquence, fermée après `close_after_ms` de silence.
- Ce qui a été émis, pas ce qu'un pilote a entendu : ni distance, ni relief, ni effets radio (D5). Les émissions chiffrées sont enregistrées avec leur indicateur `encrypted`.
- Les messages de la passerelle (`/say`, `/play`) et la radio du site sont enregistrés aussi, marqués par `kind` (D6) :
  - `srs` : un client SRS (pilote, contrôleur, AWACS…) ;
  - `gateway` : un message de la passerelle ; `sender` est le nom de sa connexion (« VEAF Missions 1 »), celui que voient les pilotes ;
  - `web` : la radio du site, enregistrée au moment où la passerelle l'envoie, avec l'identifiant de membre du site (pour l'effacement).
- L'intercom et les radios coupées ne le sont pas, comme dans la réception.
- Une émission plus longue que `max_transmission_s` (300 s) n'est gardée que jusque-là (`truncated`) : un micro bloqué ne remplit pas le disque.
- Index : serveur, fréquence, modulation, chiffrement, coalition, nom SRS de l'émetteur, type et identifiant DCS de son avion (`unit`, `unit_id`, seulement pour un humain dans un avion), début et fin en heure réelle, heure mission au début (D8).

### Heure mission (D8)

SRS ne connaît pas l'heure mission. Le bot la donne :

```
PUT /recordings/clock
{"srs_port": 5002, "mission_time_s": 3725.4, "paused": false}
```

- Chaque émission qui commence prend l'heure mission du dernier relevé, avancée du temps réel écoulé, sauf en pause (l'horloge mission s'arrête, l'horloge réelle non).
- Sans relevé depuis 5 min, ou sans relevé du tout, `mission_time_s` vaut `null` : la relecture se cale alors sur l'heure réelle.
- Un relevé toutes les 30 s et à chaque pause ou reprise suffit.
- Le plugin `srsgateway` du bot l'envoie depuis le 2026-12-18 (VEAF/DCSServerBot#35) : toutes les minutes, au démarrage, à la pause et à la reprise d'une mission. L'heure mission est le temps modèle de DCS, en secondes depuis le début de la mission.
- Réponse : `{"srs_port": 5002, "recording": true}`, ou `false` pour un serveur non enregistré (le relevé est ignoré) ; `srs_port` inconnu : 404.
- Toute clé déclarée peut l'envoyer.

### Lecture et effacement

Seuls les clients nommés dans `[recording].clients` (défaut `["site"]`) lisent et effacent ; un autre reçoit 403.
Les heures sont en ISO 8601 ; sans fuseau, en UTC.

`GET /recordings?srs_port=5002&since=2026-12-18T19:00:00Z&until=2026-12-18T22:30:00Z[&frequencies=251.0&frequencies=124.0][&coalitions=2&coalitions=0]`

```json
{"srs_port": 5002, "recording": true, "transmissions": [
  {"id": 812, "srs_port": 5002, "started_at": "2026-12-18T20:31:04.120Z", "ended_at": "2026-12-18T20:31:07.520Z",
   "duration_s": 3.4, "mission_time_s": 3725.4, "frequency_mhz": 251.0, "modulation": "AM", "encrypted": false,
   "coalition": 2, "sender": "Zip", "unit": "F-16C_50", "unit_id": 16777729, "kind": "srs", "truncated": false}
]}
```

- Les émissions qui touchent la période, dans l'ordre où elles ont commencé ; au plus 10 000.
- `frequencies` (MHz, facultatif, au plus `max_frequencies`) : seulement celles-là, à 500 Hz près.
- `coalitions` (facultatif, ajouté le 2026-12-19) : seulement les émissions de ces camps, 0 (neutres et spectateurs), 1 (rouges), 2 (bleus) ; une autre valeur : 400.
  Une émission sans coalition connue ne sort qu'en l'absence de ce filtre.
- Période à l'envers, ou plus longue que `max_list_s` (24 h) : 400. `srs_port` inconnu : 404.
- Serveur non enregistré : `{"srs_port": …, "recording": false, "transmissions": []}`.

`GET /recordings/{id}/audio` : l'émission en Ogg Opus (`audio/ogg`), lisible par un navigateur.
Les trames sont celles reçues ; un paquet perdu devient 40 ms de silence. Émission inconnue : 404 ; fichier absent ou abîmé : 500.

`GET /recordings/mix?srs_port=5002&since=…&until=…[&frequencies=…][&coalitions=…][&format=mp3][&effects=radio]` : une piste de toute la période, émissions décodées, additionnées et réencodées.
`frequencies` et `coalitions` filtrent comme dans la liste. Le site demande ainsi une piste par camp pour le zip du Tacview : `coalitions=2&coalitions=0` pour les bleus, `coalitions=1&coalitions=0` pour les rouges.
La seconde n de la piste est l'heure `since` + n : c'est la piste à poser sous un Tacview ou une relecture.
Au plus `max_mix_s` (6 h) ; un seul mixage à la fois (sinon 429), calculé en entier avant d'être servi ; serveur non enregistré : 404.
Le silence ne coûte presque rien ; la parole coûte un décodage et un encodage : mesuré 13 s de CPU pour 3 h dont 30 min de parole, sur le PC de David (Ryzen 7 7800X3D), sans doute le double sur docker2.

`format` (facultatif, ajouté le 2026-12-21) choisit le format de la piste :

| `format` | Réponse | Pour qui | Taille |
|---|---|---|---|
| `ogg` (par défaut) | Ogg Opus, `audio/ogg` | un navigateur | le silence ne coûte presque rien : 9 Mo pour 6 h de silence |
| `mp3` | MP3 à débit constant, `audio/mpeg` | Tacview | 32 kbit/s, mono 16 kHz : 14,4 Mo par heure, silence compris |

Tacview lit l'audio par les décodeurs de Windows, qui n'en ont aucun pour l'Opus ; il déconseille le MP3 à débit variable, qui se cale mal.
Le MP3 n'a ni en-tête Xing/Info ni étiquette ID3 : rien que des trames de 144 octets (36 ms), et sa durée se lit à sa taille.
L'encodeur (`libmp3lame` du `ffmpeg` de l'image) retarde la voix d'environ 70 ms et termine la piste par une trame complétée : le fichier dure jusqu'à 0,15 s de plus que la période.
L'encodage MP3 coûte en plus du mixage : mesuré 13 s pour 6 h de silence sur le même PC, contre 2,5 s en Ogg.
Une autre valeur de `format` : 400 ; ffmpeg absent ou en échec : 500.

`effects` (facultatif, ajouté le 2026-12-21) choisit le son des émissions :

| `effects` | Ce qu'on entend | Pour qui |
|---|---|---|
| `none` (par défaut) | la voix brute, telle qu'émise | la SITAC du site, qui la fait écouter au débriefing |
| `radio` | la voix comme dans le client SRS : filtrée, saturée, avec son souffle et ses clics | les pistes des replays Tacview |

Le client SRS ajoute l'effet chez celui qui écoute ; la passerelle enregistre la voix avant lui, donc sans effet.
Avec `radio`, le mixage le refait, émission par émission, avant d'additionner : chaque émission a sa modulation et sa fréquence, donc son effet.
Il reprend les réglages par défaut du client SRS (dépôt ciribob/DCS-SimpleRadioStandalone, commit db2a8b1 du 2026-12-14) :

- le modèle de radio ARC-210, celui que le client donne à tout le monde : passe-haut 1 700 Hz, bosse à 2,8 kHz, passe-bas 5,5 kHz, saturation, compresseur, gain ;
- le souffle : bruit blanc au-dessus de 25 MHz, bruit rose en dessous ; plus fort quand la fréquence est basse (vers -57 dBFS à 251 MHz, -46 dBFS à 30 MHz, entre les mots) ;
- en FM, la tonalité OTAN (150 Hz), que le filtre de la radio rend presque inaudible, comme dans SRS ;
- l'intercom, le MIDS et le SATCOM : le modèle intercom, sans souffle ;
- le filtre de la radio qui reçoit (270 Hz à 4,5 kHz) ;
- les clics de début et de fin d'émission (fichiers du client, 26 ms) : le clic de fin suit la dernière trame.

Le chiffrement, la tonalité HAVE QUICK, le bruit de cabine et la perte de signal avec la distance ne sont pas rejoués : ils dépendent de celui qui écoute, ou de données que l'enregistrement n'a pas.
La voix sort plus forte (environ +10 dB) et un peu écrêtée, comme dans SRS. Le souffle est tiré de l'identifiant de l'émission : la même piste redemandée est identique.
Coût : 6,5 s de CPU pour 72 min de parole (1 080 émissions de 4 s), sur le PC de David. Une piste de 6 h ainsi chargée passe de 32 à 39 s en Ogg (+20 %) et de 20 à 29 s en MP3 (+45 %) ; sans doute le double sur docker2.
Le détail et les sources de chaque réglage sont en tête de `src/srs_gateway/radio_effect.py`. Une autre valeur d'`effects` : 400.

`POST /recordings/mix` : la même piste, faite de morceaux de l'heure réelle (ajouté le 2026-12-21, VEAF/website-2026#347).
Un serveur vide se met en pause ; le Tacview n'en garde rien, son horloge (l'heure mission) s'arrête quand l'heure réelle continue.
Le site place la radio d'un Tacview avec des segments, un par plage où la mission tournait :

```json
{"srs_port": 5002, "length_s": 816.8, "coalitions": [2, 0],
 "segments": [{"since": "2026-12-20T19:33:55Z", "until": "2026-12-20T19:34:59Z", "at_s": 0},
              {"since": "2026-12-20T21:25:38Z", "until": "2026-12-20T21:30:48Z", "at_s": -56}]}
```

- La piste dure `length_s` secondes. Un segment prend les émissions qui **commencent** entre `since` et `until`, et place chacune à la seconde `at_s` + (son début − `since`) ; `at_s` peut être négatif (l'émission n'est alors entendue qu'à partir de 0).
- Une émission d'aucun segment est laissée de côté : celles faites pendant une pause n'y sont pas. Une émission dans deux segments n'est placée qu'une fois, par le premier.
- `frequencies` et `coalitions` filtrent comme ailleurs ; `format` (`ogg` par défaut, ou `mp3`) choisit le format et `effects` (`none` par défaut, ou `radio`) le son, comme pour `GET`.
- 1 à 1 000 segments ; `length_s` au plus `max_mix_s` ; du début du premier segment à la fin du dernier, au plus `max_list_s` ; un segment dont `until` ne suit pas `since` : 400. Serveur non enregistré : 404 ; un seul mixage à la fois (429), comme `GET`.

`POST /recordings/delete` : efface sur demande (D3).

```json
{"sender": "Zip", "srs_port": 5002, "since": "2026-12-01T00:00:00Z", "until": "2026-12-18T23:59:59Z"}
```

- Une personne se désigne par `sender` (nom SRS, sans tenir compte de la casse) ou `site_user` (identifiant de membre, pour la radio du site) ; ou des émissions par `ids`.
  Au moins l'un des trois, sinon 400. `srs_port`, `since` et `until` restreignent.
- Le fichier et la ligne d'index partent ensemble. Réponse : `{"deleted": 3}`. Chaque effacement est journalisé avec le client qui l'a demandé.

### Conservation (D3)

Un balayage horaire efface les émissions commencées il y a plus de `retention_days` (30 jours).
`GET /activity` donne pour un serveur enregistré `"recording": {"active", "pending", "recorded", "bytes", "errors", "skipped_low_disk", "purged", "deleted"}`, et `null` sinon.

### Stockage

- Dans `[recording].dir` (`/data/recordings` dans l'image, donc dans le volume `/data`) : `index.sqlite3`, puis `<srs_port>/<AAAA-MM-JJ>/<id>.rec`.
- Un `.rec` est `SRSREC1\n` suivi, par trame, de son rang de 40 ms depuis le début de l'émission (uint32), sa longueur (uint16) et l'Opus. Le rang vient du numéro de paquet : un paquet en retard reprend sa place ; un relais qui renvoie le même paquet est écarté.
- L'écoute n'attend jamais le disque : elle assemble en mémoire, un fil à part écrit.
- Sous `min_free_mb` (1 Go) libres, plus rien n'est écrit, et le journal le dit en erreur (au plus toutes les 10 min).

### Volume et charge

- Taille : la voix SRS fait environ 81 octets par trame de 40 ms (mesure S1), soit 2 Ko/s ; avec le cadrage et l'index, 836 Ko sur disque pour 679 Ko d'Opus (spike S4). Compter **environ 10 Mo par heure de parole**.
- Une soirée de 3 h avec une quinzaine de pilotes parle de l'ordre d'une heure, toutes fréquences confondues : **une dizaine de Mo par soirée et par serveur** (estimation, non mesurée sur un vrai vol). Trente jours de vols quotidiens sur un serveur font quelques centaines de Mo. docker2 avait 11 Go libres le 2026-12-18.
- Charge (`spikes/s4_reception_load/load_rx.py … DIR`, 30 s après 5 s de chauffe, PC de David) : 10 émetteurs simultanés, 0,42 % d'un cœur sans enregistrement, 0,47 % avec ; 30 émetteurs, 0,94 % puis 1,62 %. Aucun paquet perdu, aucune erreur d'écriture.

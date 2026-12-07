"""Règle « parler radio » : le texte tel qu'un opérateur le dirait à la radio, juste avant Piper.

Référence : manuel de phraséologie de la DGAC, chapitre 1 (12 octobre 2017), conforme à SERA.14035,
https://www.sia.aviation-civile.gouv.fr/pub/media/reglementation/file/p/h/phraseo_chap01_2017.pdf

- Un nombre est soit une quantité, soit un numéro (décision de David du 2026-12-07) :
  - une quantité se dit en mots : « 10 minutes » → « dix minutes », « 2345 pieds » → « deux mille
    trois cent quarante-cinq pieds » ;
  - un numéro (coordonnée, fréquence, cap, transpondeur, indicatif, code) se dit chiffre par
    chiffre : 1 se dit « unité » (§1-C1), le zéro de tête se dit, la virgule se dit « décimale »
    (§1-C1, §1-F).
  Le mot autour du nombre décide (`RadioSpeech._integer`) ; un niveau de vol suit le manuel §1-E.
  Deux décisions de David contraires au manuel : la piste en mots (« piste treize »), et le calage QNH
  ou QFE en mots avec son unité (« mille treize hectopascals », « vingt-neuf point quatre-vingt-douze
  pouces », `_pressure`).
- Fréquences : décimales sans les zéros de fin, au moins une (§1-F : 118.000 → « unité unité huit
  décimale zéro », 118.050 → « … décimale zéro cinq »).
- Coordonnées : tout chiffre par chiffre, zéros de tête compris, décimales toutes dites (décision de
  David du 2026-12-07) : N30°33.345 → « Nord trois zéro degrés trois trois minutes décimale trois
  quatre cinq ». Dites lentement, pour laisser au pilote le temps de noter : un silence entre deux
  symboles, un plus long entre deux groupes (hémisphère, degrés, minutes, décimales, secondes), un plus
  long encore entre la latitude et la longitude (décision de David du 2026-12-07).
- Un nombre suivi de « € », « $ » ou « % » (collé ou non) est une quantité, et le symbole se dit en
  mots : « 500€ » → « cinq cents euros », « 50 % » → « cinquante pour cent ».
- Désignation d'avion ou de système (1 à 3 majuscules, ou un préfixe russe connu, un tiret, un nombre) :
  les lettres, puis le nombre en mots (décision de David du 2026-12-07) : « A-10 » → « ah disse »,
  « F-16 » → « èf seize », « SA-6 » → « S-A six ». Une lettre majuscule seule se dit par son nom.
- Coordonnées MGRS (« 36 S XA 79153 42692 ») : la zone en mots, la bande et le carré en alphabet OTAN,
  easting et northing chiffre par chiffre, avec les silences d'une coordonnée (décision de David du
  2026-12-07) : « trente-six Sierra · X-ray · Alpha · sept · neuf · unité · cinq · trois · quatre … ».
- Sigles (2 à 5 majuscules), selon l'usage français (décision de David du 2026-12-07) : dits comme un mot
  quand ils se prononcent (SAM, NOTAM, OTAN), épelés sinon (UHF, QNH, GBU) ; critère dans `pronounceable`.
  Deux listes forcent un cas que le critère rate : `words` (toujours un mot), `spelled` (toujours épelé).

La règle ne vaut que pour les voix françaises : elle produit des mots français.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum

RULE_VERSION = 8


class Pause(StrEnum):
    """Repères de silence posés dans le texte pendant la réécriture.

    Des caractères de contrôle : l'API les remplace par des espaces dans le texte reçu, et la règle
    les retire en entrée ; ils ne peuvent donc pas venir de l'appelant.
    """

    SYMBOL = "\x01"  # entre deux symboles d'un même groupe (« trois », « zéro »)
    GROUP = "\x02"  # entre deux groupes (« Nord », « trois zéro degrés », « trois trois minutes »…)
    LAT_LON = "\x03"  # entre la latitude et la longitude


DEFAULT_PAUSES = {Pause.SYMBOL: 0.25, Pause.GROUP: 0.375, Pause.LAT_LON: 0.75}
_PAUSES_RE = re.compile("([\x01\x02\x03])")
# Retiré du texte de l'appelant : nos repères de pause, et les bornes d'un bloc de phonèmes de Piper
# (« [[ … ]] » : un bloc mal formé ou un phonème inconnu peut faire échouer la synthèse). Nos blocs :
# `FIVE`, Mike et Papa de `NATO`, les sigles épelés (`spell`), FAC et HARM du lexique.
_CALLER_RE = re.compile("[\x01\x02\x03]|\\[\\[|\\]\\]")


def clean(text: str) -> str:
    """Le texte de l'appelant sans repère de pause ni borne de bloc de phonèmes."""
    return _CALLER_RE.sub(" ", text)


_AROUND_PAUSE_RE = re.compile(" ?([\x01\x02\x03]) ?")

# Un chiffre dit seul (numéro, coordonnée, fréquence). Le 5 est donné à Piper en phonèmes, k doublé :
# la voix fr_FR-siwis dit le k final de « cinq » quatre fois plus faible que celui de « lac », et on
# entend « sein ». Accent secondaire `ˌ` : avec l'accent tonique `ˈ`, la voix le disait 4 demi-tons plus
# haut que les autres chiffres, « comme si elle le criait ». Choisi à l'écoute par David le 2026-12-07
# (WAV 92 ; `docs/API.md`, « Parler radio »).
FIVE = "[[ sˌɛ̃kk ]]"
DIGITS = ("zéro", "unité", "deux", "trois", "quatre", FIVE, "six", "sept", "huit", "neuf")

# Mots en majuscules toujours dits comme un mot, même si `pronounceable` les épellerait (OK : deux
# lettres). Les mots de procédure radio et de brevity sont listés pour qu'aucun changement du critère ne
# les fasse épeler. Au-delà de 5 lettres, un mot en capitales n'est jamais épelé.
DEFAULT_WORDS = (
    *("SEAD", "JTAC", "NOTAM", "OK", "AWACS"),
    *("BREAK", "STOP", "PAN", "ROGER", "WILCO", "COPY", "CHECK", "CLEAR", "ABORT", "HOLD"),
    *("BRA", "BOGEY", "CLEAN", "FENCE", "ANGEL", "TALLY", "BLIND", "BINGO", "JOKER", "MERGE"),
    *("SPIKE", "NAKED", "GROUP", "LEAD", "TRAIL", "HOT", "COLD", "BEAM", "DRAG", "CAP"),
)

# Remplacements par défaut, choisis à l'oreille par David (2026-12-07) : Piper dit « jeutac » sinon.
# « p'tits » : Piper épelle « pt'its » (« pé té i ») et lit « p'tits » à l'anglaise (« pitits ») ;
# « ptits » sort « pti » (phonèmes vérifiés le 2026-12-07). Apostrophe droite et typographique.
_ELISIONS = {
    f"{form.replace('_', apostrophe)}": form.replace("_", "")
    for apostrophe in ("'", "’")
    for form in ("p_tit", "p_tits", "pt_it", "pt_its")
}
# Sigles toujours épelés, même s'ils se prononcent selon le critère : l'usage les épelle.
DEFAULT_SPELLED = ("VEAF", "ILS", "ONU", "VOR", "INS", "AIM")
# Sigles dits autrement qu'à la lecture, corrigés à l'écoute du corpus par David (2026-12-07, WAV 113 à 118).
# FAC et HARM : la voix affaiblit leur consonne finale, pourtant bien dans les phonèmes (« fa », « ahreuh ») ;
# elle est doublée, comme le k de `FIVE`. AAA : la virgule sépare « triple » du « A » (sinon « tripla »).
# AWACS : la voix avalait le w (« ahacs ») ; un u accentué en fait trois syllabes, « a-ou-akss » (WAV 124,
# deuxième écoute du 2026-12-07 ; variantes 119 à 123). ONU : épelé, les voyelles se liaient (« oh nue ») ;
# un coup de glotte `ʔ` avant chaque lettre qui commence par une voyelle donne trois syllabes dans 5 synthèses
# sur 5 (WAV 128 ; variantes 125 à 129).
_SIGLE_LEXICON = {
    "AAA": "triple, A",
    "MANPADS": "manpad",
    "JDAM": "jidam",
    "HUD": "heud",
    "SAR": "sizar",
    "CSAR": "sizar",
    "FAC": "[[ fˈakk ]]",
    "HARM": "[[ ˈaʁmm ]]",
    "AWACS": "[[ ˈaˈuˈaks ]]",
    "ONU": "[[ ˈoʔˈɛnʔˈy ]]",
}
DEFAULT_LEXICON = {"JTAC": "jitac", **_SIGLE_LEXICON, **_ELISIONS}

# Mot avant le nombre qui en fait un numéro (décision de David ; manuel §1-E pour la radiale).
_NUMBER_BEFORE = {
    "cap",
    "heading",
    "qnh",
    "qfe",
    "transpondeur",
    "squawk",
    "code",
    "radiale",
    "radial",
}
# Piste : le nombre en mots, zéro de tête ôté, suffixe gardé (« piste 09L » → « piste neuf L »). Décision
# de David du 2026-12-07, contraire au manuel §1-E qui dit la piste chiffre par chiffre.
_RUNWAY = {"piste", "runway"}
# Niveau de vol : chiffre par chiffre, sauf les multiples de cent (manuel §1-E : « niveau 100 : cent »,
# « niveau 180 : unité huit zéro »).
_FLIGHT_LEVEL = {"niveau", "fl"}
# Mot après le nombre qui en fait une quantité (décision de David), avec les abréviations courantes.
_QUANTITY_AFTER = {
    *("pied", "pieds", "ft", "mètre", "mètres", "m", "nœud", "nœuds", "noeud", "noeuds", "kt", "kts"),
    *("minute", "minutes", "min", "mn", "seconde", "secondes", "s", "sec", "heure", "heures", "h"),
    *("mille", "milles", "nm", "nautique", "nautiques", "km", "kilomètre", "kilomètres"),
}
# Mot après le nombre qui en fait un numéro : un angle ou une température se dit chiffre par chiffre
# (manuel §1-E : « cap 180 : unité huit zéro », « 18 °C : unité huit »).
_NUMBER_AFTER = {"degré", "degrés"}
# Quantités au féminin : « 1 minute » → « une minute ».
_FEMININE = {"minute", "minutes", "min", "seconde", "secondes", "heure", "heures", "h", "cible", "cibles"}

# « Est » seul, Piper le dit comme le verbe (« è ») : « Èst » se dit [ɛst] (mesuré le 2026-12-07).
_HEMISPHERES = {"N": "Nord", "S": "Sud", "E": "Èst", "W": "Ouest", "O": "Ouest"}

# N30°33.345 · N 41°36'12" · E032°45.444' · N41°36'12.5"
_COORD = (
    r"(?<![\w])([NSEWO])\s?(\d{1,3})\s?°\s?(\d{1,2})(?:[.,](\d+))?\s?['′]?"
    r"""(?:\s?(\d{1,2})(?:[.,](\d+))?\s?(?:"|″|''))?"""
)
# Format DCS, sans signe degré : N3645.252 (DDMM.mmm) · E02536.525 (DDDMM.mmm). Les décimales sont
# exigées : sans elles, « N3645 » pourrait être autre chose. Deux groupes vides gardent la forme de _COORD.
_DCS_LAT = r"(?<![\w])([NS])\s?(\d{2})(\d{2})[.,](\d+)()()(?!\d)"
_DCS_LON = r"(?<![\w])([EWO])\s?(\d{3})(\d{2})[.,](\d+)()()(?!\d)"
_SEP = r"[\s,;/]+"
# MGRS : zone 1 à 60, bande C à X sans I ni O, carré de 100 km (colonne A à Z, ligne A à V, sans I ni O),
# easting et northing de même longueur (2 à 5 chiffres), séparés par une espace ou collés.
# « 36 S XA 79153 42692 », « 36SXA7915342692 », « 36S XA 7915 4269 ».
# La bande est collée à la zone (« 36S »), ou isolée par des espaces des deux côtés (« 36 S XA ») : sinon
# « 2 SAM 10 km », « 2 GBU 12 », « 1 FAC 12 » ressembleraient à une coordonnée.
_MGRS_RE = re.compile(
    r"(?<![\w.,])([1-9]|[1-5]\d|60)(?:([C-HJ-NP-X])\s?|\s([C-HJ-NP-X])\s)([A-HJ-NP-Z])([A-HJ-NP-V])\s?"
    r"(\d{2,5}\s\d{2,5}|\d{4,10})(?![\w]|[.,]\d)"
)
# Alphabet OTAN, écrit pour que fr_FR-siwis le dise bien (phonèmes vérifiés le 2026-12-07) : lus à la
# française, Romeo, India, Juliett, November, Foxtrot et Uniform sortaient « romeuo », « inn » nasal,
# « julliette », « novembé », « foxtro », « unifor ». Écoute de David (WAV 95) : Mike sortait « mique »,
# Papa « para », Zulu « zülü ». Mike et Papa en phonèmes : leurs phonèmes étaient justes, c'est la voix
# qui les rendait mal ; mesuré sur 5 synthèses, l'attaque de `[[ mˈajk ]]` a l'énergie d'un « a » (70 %
# entre 500 et 1 000 Hz, contre 1 % pour « Mike »), et `[[ pˈapa ]]` le creux d'un p entre ses deux
# voyelles (48 dB, contre 13 dB pour « Papa »).
NATO = dict(
    zip(
        "ABCDEFGHIJKLMNOPQRSTUVWXYZ",
        (
            *("Alpha", "Bravo", "Charlie", "Delta", "Echo", "Foxtrott", "Golf", "Hotel", "Inndia"),
            *("Djouliette", "Kilo", "Lima", "[[ mˈajk ]]", "Novèmbeur", "Oscar"),
            *("[[ pˈapa ]]", "Québec", "Roméo"),
            *("Sierra", "Tango", "Iouniform", "Victor", "Whiskey", "X-ray", "Yankee", "Zoulou"),
        ),
        strict=True,
    )
)
_COORD_PAIR_RES = [re.compile(_COORD + _SEP + _COORD), re.compile(_DCS_LAT + _SEP + _DCS_LON)]
_COORD_RES = [re.compile(_COORD), re.compile(_DCS_LAT), re.compile(_DCS_LON)]
_DEGREES_RE = re.compile(r"(\d)\s?°(?:\s?C\b)?")
_MINUS_RE = re.compile(r"(?<![\w-])-(?=\d)")
# Heure du jour : « 14h30 », « 9h05 », « 14 h » (0 à 23 h, minutes facultatives)
_TIME_RE = re.compile(r"(?<![\w.,])([01]?\d|2[0-3])\s?h\s?([0-5]\d)?(?!\w)")
# Calage altimétrique (`_pressure`) : « QNH 1013 », « QFE : 29.92 », « QNH 2992 inHg » (unité écrite prise).
_PRESSURE_RE = re.compile(
    r"(?<![\w])((?i:QNH|QFE))(\s*:?\s*)(\d{2,4})(?:[.,](\d{1,3}))?"
    r"(?:\s?((?i:hPa|hectopascals?|inHg|pouces?))(?![\w]))?(?![\w]|[.,]\d)"
)
_INCH_UNITS = {"inhg", "pouce", "pouces"}
# Nombre suivi d'un symbole d'unité : « 500€ », « 1 € », « 50 % », « 12,50 $ », « 1 500 € » (espace,
# insécable ou fine entre les milliers ; pour « € » et « $ » seulement, voir `RadioSpeech._symbol`).
_SYMBOL_RE = re.compile(r"(?<![\w.,])(\d{1,3}(?:[ \u00a0\u202f]\d{3})+|\d+)(?:[.,](\d+))?\s?([€$%])")
_THOUSANDS_SEP_RE = re.compile(r"[ \u00a0\u202f]")
# Symbole → (singulier, pluriel, sous-unité au singulier, au pluriel)
_CURRENCIES = {"€": ("euro", "euros", "centime", "centimes"), "$": ("dollar", "dollars", "cent", "cents")}
_DECIMAL_RE = re.compile(r"(?<![\d.,])(\d+)[.,](\d+)(?![\d]|[.,]\d)")
# Désignation d'avion ou de système : A-10, F-16, B-52, SA-6, KJ-2000 (1 à 3 majuscules), MiG-29, Su-27,
# Mi-24, Ka-50, Tu-22, Il-76, Yak-52, An-26, Be-12 (préfixes en casse mêlée, liste fermée : « Uzi-1 » n'en est
# pas une), un tiret, un nombre. Pas un indicatif (« Enfield 1-1 » : un nombre avant le tiret).
DESIGNATION_PREFIXES = ("MiG", "Su", "Mi", "Ka", "Tu", "Il", "Yak", "An", "Be")
# Préfixes dits comme un mot ; les autres sont épelés : « S-U vingt-sept » (décision de David, 2026-12-07).
DESIGNATION_WORDS = {"MiG": "Mig", "Yak": "Yak"}  # « MiG » écrit « Mig » : sinon Piper dit « mi jé »
_DESIGNATION_RE = re.compile(rf"(?<![\w-])([A-Z]{{1,3}}|{'|'.join(DESIGNATION_PREFIXES)})-(\d+)(?!\d|[.,]\d)")
# Nom d'une lettre majuscule dite seule. Seul, « a » est lu comme le verbe, « e » muet, « s » perdu :
# « ah », « euh », « èss » (deuxième série d'écoute, 2026-12-07).
LETTER_NAMES = dict(
    zip(
        "ABCDEFGHIJKLMNOPQRSTUVWXYZ",
        (
            *("ah", "bé", "cé", "dé", "euh", "èf", "jé", "ache", "i", "ji", "ka", "èl", "èm"),
            *("èn", "o", "pé", "ku", "èr", "èss", "té", "u", "vé", "double vé", "ixe", "i grec", "zèd"),
        ),
        strict=True,
    )
)
# Nom d'une lettre épelée, en phonèmes (`spell`). Écrit en texte, Piper perdait des lettres : le T de
# « R-T-B » (`ˈɛʁbˈe`) et de « A-T-C » (`asˈe`), le E de « V-E-A-F » (`ə`), le I de « I-L-S » (`j`).
# Phonèmes d'espeak pour le nom de chaque lettre ; E est « euh » (`ø`, choix de David : « vé euh ah èffe »).
# UHF, VHF et QNH reçoivent les mêmes phonèmes qu'avant (`ˈyˈaʃˈɛf`), validés à l'écoute.
LETTER_PHONEMES = dict(
    zip(
        "ABCDEFGHIJKLMNOPQRSTUVWXYZ",
        (
            *("ˈa", "bˈe", "sˈe", "dˈe", "ˈø", "ˈɛf", "ʒˈe", "ˈaʃ", "ˈi", "ʒˈi", "kˈa", "ˈɛl", "ˈɛm"),
            *("ˈɛn", "ˈo", "pˈe", "kˈy", "ˈɛʁ", "ˈɛs", "tˈe", "ˈy", "vˈe", "dˈubləvˈe", "ˈiks", "iɡʁˈɛk"),
            "zˈɛd",
        ),
        strict=True,
    )
)
# Un entier, avec le tiret qui le colle à un mot : Enfield 1-1, 1-ALPHA (le tiret disparaît).
_INTEGER_RE = re.compile(r"(?:(?<=[^\W\d_])-)?(\d+)(?:-(?=\w))?")
_WORD_BEFORE_RE = re.compile(r"([^\W\d_]+)\W*$")
# Un bloc de phonèmes du lexique compte comme un mot : « 1 FAC » → « un [[ fˈakk ]] ».
_WORD_AFTER_RE = re.compile(r"^[^\S\n]*(?:\[\[ )?([^\W\d_]+)")
_LETTERS_BEFORE_RE = re.compile(r"([^\W\d_]+)-?$")
_SIGLE_RE = re.compile(r"(?<![\w.])[A-Z]{2,5}(?![\w])")
_SPACES_RE = re.compile(r"[ \t]{2,}")
# Élision collée à un bloc de phonèmes : « l'ATC ». Seul devant le bloc, espeak lit « l' » comme la lettre
# (`ˈɛl` : « contactez èl a-té-cé », phonèmes vérifiés le 2026-12-07). La consonne entre dans le bloc.
_ELISION_BEFORE_BLOCK_RE = re.compile(r"(?<![\w])(qu|[cdjlmnst])['’]\[\[ ", re.IGNORECASE)
_ELIDED = {"qu": "k", "c": "s", "d": "d", "j": "ʒ", "l": "l", "m": "m", "n": "n", "s": "s", "t": "t"}
_BLOCK_PUNCT_RE = re.compile(r" ?\]\]\s*([,.;:!?])")


def digits(number: str) -> str:
    """« 032 » → « zéro trois deux »."""
    return " ".join(DIGITS[int(d)] for d in number)


_UNITS = (
    *("zéro", "un", "deux", "trois", "quatre", "cinq", "six", "sept", "huit", "neuf", "dix"),
    *("onze", "douze", "treize", "quatorze", "quinze", "seize"),
)
_TENS = {2: "vingt", 3: "trente", 4: "quarante", 5: "cinquante", 6: "soixante"}
MAX_CARDINAL = 999_999_999


def _below_100(n: int) -> str:
    if n <= 16:
        return _UNITS[n]
    if n < 20:
        return f"dix-{_UNITS[n - 10]}"
    if n < 70:
        tens, unit = divmod(n, 10)
        return _TENS[tens] + ("" if unit == 0 else " et un" if unit == 1 else f"-{_UNITS[unit]}")
    if n < 80:
        return "soixante et onze" if n == 71 else f"soixante-{_below_100(n - 60)}"
    return "quatre-vingts" if n == 80 else f"quatre-vingt-{_below_100(n - 80)}"


def _below_1000(n: int, final: bool) -> str:
    """`final` : rien ne suit (« deux cents », « quatre-vingts ») ; sinon « deux cent mille »."""
    hundreds, rest = divmod(n, 100)
    if hundreds == 0:
        words = _below_100(rest)
        return words[:-1] if not final and words.endswith("vingts") else words
    head = "cent" if hundreds == 1 else f"{_UNITS[hundreds]} cent"
    if rest:
        return f"{head} {_below_1000(rest, final)}"
    return f"{head}s" if final and hundreds > 1 else head


def cardinal(n: int, feminine: bool = False) -> str:
    """Un entier en toutes lettres, orthographe traditionnelle : 2345 → « deux mille trois cent
    quarante-cinq ». Au-delà de `MAX_CARDINAL`, chiffre par chiffre."""
    if n > MAX_CARDINAL:
        return digits(str(n))
    if n == 0:
        return "zéro"
    millions, rest = divmod(n, 1_000_000)
    thousands, units = divmod(rest, 1000)
    parts = []
    if millions:
        parts.append(f"{_below_1000(millions, False)} million{'s' if millions > 1 else ''}")
    if thousands:
        parts.append("mille" if thousands == 1 else f"{_below_1000(thousands, False)} mille")
    if units:
        parts.append(_below_1000(units, True))
    words = " ".join(parts)
    return f"{words}e" if feminine and words.endswith("un") else words


def flight_level(number: str) -> str:
    """Niveau de vol, manuel §1-E : chiffre par chiffre, sauf un multiple de cent (« niveau 100 : cent »)."""
    n = int(number)
    return cardinal(n) if n and n % 100 == 0 and not number.startswith("0") else digits(number)


def decimal(whole: str, fraction: str, keep_zeros: bool = False) -> str:
    """« 251.000 » → « deux cinq unité décimale zéro » (zéros de fin omis, au moins une décimale)."""
    if not keep_zeros:
        fraction = fraction.rstrip("0") or "0"
    return f"{digits(whole)} décimale {digits(fraction)}"


def _symbols(number: str) -> list[str]:
    return [DIGITS[int(d)] for d in number]


def _coordinate(m: re.Match, offset: int = 0) -> str:
    """Une latitude ou une longitude : ses groupes et ses symboles séparés par des repères de pause."""
    hemi, deg, minutes, min_frac, sec, sec_frac = m.groups()[offset : offset + 6]
    groups = [[_HEMISPHERES[hemi]], [*_symbols(deg), "degrés"], [*_symbols(minutes), "minutes"]]
    if min_frac:
        groups.append(["décimale", *_symbols(min_frac)])
    if sec:
        groups.append([*_symbols(sec), "secondes"])
        if sec_frac:
            groups.append(["décimale", *_symbols(sec_frac)])
    return Pause.GROUP.join(Pause.SYMBOL.join(g) for g in groups)


def _mgrs(m: re.Match) -> str:
    """Une coordonnée MGRS, avec les repères de pause d'une coordonnée ; le texte tel quel si l'easting et
    le northing n'ont pas la même longueur."""
    zone, glued_band, spaced_band, column, row, numbers = m.groups()
    band = glued_band or spaced_band
    parts = numbers.split()
    if len(parts) == 1:
        half, odd = divmod(len(numbers), 2)
        parts = [] if odd or half > 5 else [numbers[:half], numbers[half:]]
    if len(parts) != 2 or len(parts[0]) != len(parts[1]):
        return m.group(0)
    groups = [
        f"{cardinal(int(zone))} {NATO[band]}",
        Pause.SYMBOL.join((NATO[column], NATO[row])),
        *(Pause.SYMBOL.join(_symbols(p)) for p in parts),
    ]
    return f"{Pause.GROUP}{Pause.GROUP.join(groups)}{Pause.GROUP}"


def _tidy(text: str) -> str:
    """Espaces simples, pas d'espace avant une virgule ou un point. Une ponctuation qui suit un bloc de
    phonèmes (`FIVE`) entre dans le bloc : juste après « ]] », Piper la perd, avec sa pause, et colle le
    mot suivant au bloc (« piste 05, QNH » → « sˈɛ̃kkkˈyˈɛnˈaʃ », mesuré le 2026-12-07)."""
    text = re.sub(r" ([,.])", r"\1", _SPACES_RE.sub(" ", text))
    return _BLOCK_PUNCT_RE.sub(r"\1 ]]", text).strip()


def _quantity_decimal(whole: str, fraction: str) -> str:
    """« 1,05 » quantité → « un virgule zéro cinq »."""
    fraction = fraction.rstrip("0") or "0"
    zeros = len(fraction) - len(fraction.lstrip("0"))
    tail = ["zéro"] * zeros + ([cardinal(int(fraction))] if int(fraction) else [])
    return f"{cardinal(int(whole))} virgule {' '.join(tail) or 'zéro'}"


def _symbol(whole: str, fraction: str | None, symbol: str) -> str:
    """Un nombre suivi de « € », « $ » ou « % » : une quantité, le symbole dit en mots.

    « 500€ » → « cinq cents euros », « 1 € » → « un euro », « 12,50 € » → « douze euros cinquante »,
    « 0,50 € » → « cinquante centimes », « 2,5 % » → « deux virgule cinq pour cent ».
    Devant « € » ou « $ », trois chiffres après un point ou une virgule sont des milliers : « 1.000 € »
    → « mille euros » (un montant n'a jamais trois décimales). Sauf derrière un zéro : « 0,005 € » →
    « zéro virgule zéro zéro cinq euro »).
    """
    whole = _THOUSANDS_SEP_RE.sub("", whole)
    if symbol == "%":
        said = _quantity_decimal(whole, fraction) if fraction else cardinal(int(whole))
        return f"{said} pour cent"
    singular, plural, cent, cents_plural = _CURRENCIES[symbol]
    if fraction and len(fraction) == 3 and int(whole):
        whole, fraction = whole + fraction, None
    n = int(whole)
    if fraction and len(fraction) > 2:
        return f"{_quantity_decimal(whole, fraction)} {singular if n < 2 else plural}"
    cents = int(fraction.ljust(2, "0")) if fraction else 0
    if n == 0 and cents:
        return f"{cardinal(cents)} {cent if cents == 1 else cents_plural}"
    said = cardinal(n)
    unit = singular if n < 2 else plural
    if said.endswith(("million", "millions")):  # « un million d'euros »
        unit = f"d'{unit}" if unit[0] in "aeiouy" else f"de {unit}"
    return f"{said} {unit} {cardinal(cents)}" if cents else f"{said} {unit}"


def _time(m: re.Match) -> str:
    """« 14h30 » → « quatorze heures trente », « 9h05 » → « neuf heures cinq », « 1h » → « une heure »."""
    hours = int(m.group(1))
    said = f"{cardinal(hours, feminine=True)} {'heure' if hours < 2 else 'heures'}"
    minutes = int(m.group(2) or 0)
    return f"{said} {cardinal(minutes, feminine=True)}" if minutes else said


def _pressure(m: re.Match) -> str:
    """Calage altimétrique en mots, avec son unité (décision de David du 2026-12-07) :
    « QNH 1013 » → « QNH mille treize hectopascals » ; « QNH 29.92 » ou « QNH 2992 » → « QNH vingt-neuf
    point quatre-vingt-douze pouces ». Des pouces : une unité de pouces écrite, une valeur de 25 à 35 avec
    deux décimales, ou 4 chiffres de 2500 à 3500. Une unité écrite n'est pas doublée."""
    sigle, sep, whole, fraction, unit = m.groups()
    unit = (unit or "").lower()
    inches = unit in _INCH_UNITS or (
        not unit
        and (
            (fraction is not None and len(fraction) == 2 and 25 <= int(whole) <= 35)
            or (fraction is None and len(whole) == 4 and 2500 <= int(whole) <= 3500)
        )
    )
    if inches and fraction is None and len(whole) == 4:
        whole, fraction = whole[:2], whole[2:]
    if inches and fraction is not None:
        hundredths = f"zéro {cardinal(int(fraction[1]))}" if fraction[0] == "0" else cardinal(int(fraction))
        said = f"{cardinal(int(whole))} point {hundredths} pouces"
    else:
        number = cardinal(int(whole)) if fraction is None else _quantity_decimal(whole, fraction)
        said = f"{number} {'pouces' if inches else 'hectopascals'}"
    return f"{sigle}{sep}{said}"


# Dernier mot d'un nombre dont Piper tait la consonne finale devant une consonne (« un dix repéré » →
# `dˈi`, « six » → `sˈi`, « huit » → `yˈi`) ; écrit pour qu'il la garde (`dˈis`, `sˈis`, `yˈit`).
# « disse » choisi à l'écoute par David (WAV 108, 2026-12-07) ; six et huit mesurés sur les phonèmes.
_FINAL_CONSONANT = {"dix": "disse", "six": "sisse", "huit": "huite"}
_LAST_NUMBER_WORD_RE = re.compile(r"(?<![^\s-])(dix|six|huit)$")


def designation(m: re.Match) -> str:
    """« A-10 » → « ah disse », « F-16 » → « èf seize », « MiG-29 » → « Mig vingt-neuf », « Su-27 » →
    « S-U vingt-sept ». Le nombre garde sa consonne finale : « disse », « sisse », « huite »
    (`_FINAL_CONSONANT`) ; c'est un nom, pas une quantité devant un nom.

    Une lettre seule se dit par son nom ; des majuscules (« SA ») restent un sigle, épelé ensuite ; un
    préfixe en casse mêlée est dit comme un mot s'il est dans `DESIGNATION_WORDS` (MiG, Yak), épelé sinon.
    """
    letters, number = m.groups()
    if len(letters) == 1:
        said = LETTER_NAMES[letters]
    elif letters.isupper():
        said = letters
    else:
        said = DESIGNATION_WORDS.get(letters) or spell(letters.upper())
    number_said = _LAST_NUMBER_WORD_RE.sub(lambda w: _FINAL_CONSONANT[w.group(1)], cardinal(int(number)))
    return f"{said} {number_said}"


_VOWELS = frozenset("AEIOUY")
# Débuts de mot possibles en français (ou dans un mot anglais courant) : deux ou trois consonnes.
_ONSETS = frozenset(
    {"BL", "BR", "CH", "CL", "CR", "DR", "FL", "FR", "GL", "GR", "PH", "PL", "PR", "SC", "SK", "SL", "SM"}
    | {"SN", "SP", "ST", "SW", "TH", "TR", "VR", "WR", "SCR", "SPR", "STR"}
)
# Fins de mot possibles : deux consonnes après la dernière voyelle.
_CODAS = frozenset(
    {"CK", "CS", "CT", "KS", "LD", "LK", "LM", "LS", "LT", "MP", "MS", "ND", "NG", "NK", "NS", "NT", "PS"}
    | {"RC", "RD", "RG", "RK", "RM", "RN", "RS", "RT", "SK", "SP", "ST", "TS"}
)


def pronounceable(sigle: str) -> bool:
    """Un sigle en majuscules se dit-il comme un mot ? Critère déterministe (`docs/API.md`, « Sigles ») :

    - au moins 3 lettres, dont une voyelle (A, E, I, O, U, Y) ;
    - avant la première voyelle, une consonne, ou un début de mot possible (`_ONSETS` : TR, ST, STR…) ;
    - entre deux voyelles, au plus deux consonnes ;
    - après la dernière voyelle, au plus deux consonnes, et deux seulement si elles finissent un mot
      (`_CODAS` : RM, ST, CS…).

    SAM, NOTAM, OTAN, AWACS, HARM se prononcent ; UHF, QNH, GBU, JDAM, ECM, IFF, DME s'épellent.
    """
    if len(sigle) < 3 or not any(c in _VOWELS for c in sigle):
        return False
    runs = re.findall(r"[^AEIOUY]+", sigle)
    head = runs[0] if sigle[0] not in _VOWELS else ""
    tail = runs[-1] if sigle[-1] not in _VOWELS else ""
    if len(head) > 1 and head not in _ONSETS:
        return False
    if len(tail) > 2 or (len(tail) == 2 and tail not in _CODAS):
        return False
    inner = runs[1 if head else 0 : len(runs) - (1 if tail else 0)]
    return all(len(r) <= 2 for r in inner)


def spell(sigle: str) -> str:
    """Sigle épelé pour Piper : un bloc de phonèmes, le nom de chaque lettre (`LETTER_PHONEMES`) à la
    suite, sans espace : « VEAF » → `[[ vˈeˈøˈaˈɛf ]]`. Chaque lettre est dite, aucune n'est lue à la
    française (`docs/API.md`, « Parler radio »). Les tests l'écrivent « V-E-A-F », la graphie d'avant.
    """
    return f"[[ {''.join(LETTER_PHONEMES[letter] for letter in sigle)} ]]"


def said_as_word(sigle: str) -> str:
    """Un sigle dit comme un mot, S final redoublé : lu à la française, un S final est muet (« CAS » :
    `sˈa`, « ATIS » : `atˈi`) ; « CASS » donne `kˈas`, « ATISS » `atˈis`."""
    return f"{sigle}S" if sigle.endswith("S") else sigle


@dataclass(frozen=True)
class RadioSpeech:
    """Règle « parler radio ». `words` : toujours dits comme un mot ; `spelled` : toujours épelés ;
    `lexicon` : mot → texte dit."""

    words: frozenset[str] = field(default_factory=lambda: frozenset(DEFAULT_WORDS))
    spelled: frozenset[str] = field(default_factory=lambda: frozenset(DEFAULT_SPELLED))
    lexicon: Mapping[str, str] = field(default_factory=lambda: dict(DEFAULT_LEXICON))
    pauses: Mapping[Pause, float] = field(default_factory=lambda: dict(DEFAULT_PAUSES))

    @classmethod
    def create(
        cls,
        words: Iterable[str] = DEFAULT_WORDS,
        lexicon: Mapping[str, str] | None = None,
        pauses: Mapping[Pause, float] | None = None,
        spelled: Iterable[str] = DEFAULT_SPELLED,
    ):
        lexicon = DEFAULT_LEXICON if lexicon is None else lexicon
        return cls(
            words=frozenset(words),
            spelled=frozenset(spelled),
            lexicon=dict(lexicon),
            pauses={**DEFAULT_PAUSES, **(pauses or {})},
        )

    def sigle(self, sigle: str) -> str:
        """Un sigle (2 à 5 majuscules) tel qu'il se dit : comme un mot, ou épelé."""
        if sigle in self.words:
            return said_as_word(sigle)
        if sigle in self.spelled or not pronounceable(sigle):
            return spell(sigle)
        return said_as_word(sigle)

    @staticmethod
    def applies_to(voice: str) -> bool:
        return voice.lower().startswith("fr")

    def apply(self, text: str, voice: str) -> str:
        """Texte → texte dit par Piper, sans les silences. Pour une voix non française, seulement nettoyé
        (`clean`)."""
        if not self.applies_to(voice):
            return clean(text)
        return self.transform(text)

    def transform(self, text: str) -> str:
        """Le texte réécrit sur une ligne : un silence devient une espace (une virgule entre latitude et
        longitude)."""
        marked = self._marked(text).replace(Pause.LAT_LON, ", ")
        marked = marked.replace(Pause.SYMBOL, " ").replace(Pause.GROUP, " ")
        return _tidy(marked)

    def segments(self, text: str, voice: str) -> list[str | float]:
        """Ce que Piper dit, morceau par morceau : du texte à synthétiser, ou un silence en secondes.

        Un silence réglé à 0 ne coupe pas le texte. Un texte sans coordonnée donne un seul morceau.
        """
        if not self.applies_to(voice):
            return [clean(text)]
        out: list[str | float] = []
        for part in _PAUSES_RE.split(self._marked(text)):
            if part in DEFAULT_PAUSES:
                seconds = self.pauses[Pause(part)]
                if seconds > 0:
                    if out and isinstance(out[-1], str):
                        out.append(seconds)
                    elif out:  # deux silences de suite : le plus long
                        out[-1] = max(out[-1], seconds)
                    continue  # pas de silence en tête
                part = ", " if part == Pause.LAT_LON else " "
            if out and isinstance(out[-1], str):
                out[-1] += part
                continue
            if out:  # après un silence, la virgule qui suivait la coordonnée n'a plus d'objet
                part = part.lstrip(" ,;")
            if part.strip(" .,;"):  # une ponctuation seule ne se synthétise pas
                out.append(part)
        if out and not isinstance(out[-1], str):
            out.pop()  # pas de silence en queue
        return [_tidy(p) if isinstance(p, str) else p for p in out]

    def _marked(self, text: str) -> str:
        """Le texte réécrit, avec les repères de pause (`Pause`) des coordonnées."""
        text = clean(text)  # avant le lexique : sa sortie est de la configuration, pas de l'appelant
        if self.lexicon:
            text = self._lexicon_re().sub(lambda m: self.lexicon[m.group(0)], text)
        group = Pause.GROUP
        for pair_re in _COORD_PAIR_RES:
            text = pair_re.sub(
                lambda m: f"{group}{_coordinate(m)}{Pause.LAT_LON}{_coordinate(m, 6)}{group}", text
            )
        for coord_re in _COORD_RES:
            text = coord_re.sub(lambda m: f"{group}{_coordinate(m)}{group}", text)
        text = _MGRS_RE.sub(_mgrs, text)
        text = _DEGREES_RE.sub(lambda m: f"{m.group(1)} degrés", text)
        text = _MINUS_RE.sub("moins ", text)
        text = _TIME_RE.sub(lambda m: f" {_time(m)} ", text)
        text = _PRESSURE_RE.sub(lambda m: f" {_pressure(m)} ", text)
        source = text
        text = _SYMBOL_RE.sub(lambda m: f" {self._symbol(m, source)} ", source)
        text = _DESIGNATION_RE.sub(lambda m: f" {designation(m)} ", text)
        source = text  # le mot autour d'un nombre se lit dans le texte d'avant la substitution
        text = _DECIMAL_RE.sub(lambda m: f" {self._decimal(m, source)} ", source)
        source = text
        text = _INTEGER_RE.sub(lambda m: f" {self._integer(m, source)} ", source)
        text = _SIGLE_RE.sub(lambda m: self.sigle(m.group(0)), text)
        text = _ELISION_BEFORE_BLOCK_RE.sub(lambda m: f"[[ {_ELIDED[m.group(1).lower()]}", text)
        text = _SPACES_RE.sub(" ", text)
        text = _AROUND_PAUSE_RE.sub(r"\1", text)  # pas d'espace autour d'un repère
        return _tidy(text)

    @staticmethod
    def _context(text: str, start: int, end: int) -> tuple[str, str, str, str]:
        """Le mot avant, le mot après (en minuscules), et les lettres collées avant et après le nombre.
        Fenêtres bornées : le coût ne dépend pas de la longueur du texte."""
        window_before = text[max(0, start - 40) : start]
        window_after = text[end : end + 40]
        before = _WORD_BEFORE_RE.search(window_before)
        after = _WORD_AFTER_RE.search(window_after)
        glued_before = _LETTERS_BEFORE_RE.search(window_before)
        glued_after = re.match(r"[^\W\d_]+", window_after)
        return (
            before.group(1).lower() if before else "",
            after.group(1).lower() if after else "",
            glued_before.group(1) if glued_before else "",
            glued_after.group(0) if glued_after else "",
        )

    @classmethod
    def _symbol(cls, m: re.Match, text: str) -> str:
        """Un nombre suivi de « € », « $ » ou « % » (`_symbol`). Des groupes séparés par une espace ne
        forment un seul nombre que devant « € » ou « $ », et pas après un mot de numéro : « cap 270 500 € »
        est un cap, puis un montant ; « 20 50 % » deux nombres."""
        whole, fraction, symbol = m.groups()
        groups = _THOUSANDS_SEP_RE.split(whole)
        if len(groups) > 1:
            before = cls._context(text, m.start(1), m.end(1))[0]
            if symbol == "%" or before in _NUMBER_BEFORE or before in _FLIGHT_LEVEL or before == "sur":
                return f"{' '.join(groups[:-1])} {_symbol(groups[-1], fraction, symbol)}"
        return _symbol(whole, fraction, symbol)

    @classmethod
    def _decimal(cls, m: re.Match, text: str) -> str:
        """Un nombre décimal : une quantité (« 1,5 km » → « un virgule cinq km ») ou un numéro."""
        _, after, _, glued_after = cls._context(text, m.start(), m.end())
        if (glued_after or after).lower() in _QUANTITY_AFTER:
            return _quantity_decimal(m.group(1), m.group(2))  # 1,05 → « un virgule zéro cinq »
        return decimal(m.group(1), m.group(2))

    @classmethod
    def _integer(cls, m: re.Match, text: str) -> str:
        """Un entier : quantité en mots, ou numéro chiffre par chiffre (`docs/API.md`, « Parler radio »)."""
        number = m.group(1)
        before, after, glued_before, glued_after = cls._context(text, m.start(1), m.end(1))
        start = m.start(1)  # « 1-1 » : le second nombre suit un tiret collé, c'est aussi un code
        hyphen = m.group(0).endswith("-") or (
            start >= 2 and text[start - 1] == "-" and text[start - 2].isalnum()
        )
        if glued_before.lower() in _FLIGHT_LEVEL or (not glued_before and before in _FLIGHT_LEVEL):
            return flight_level(number)
        if not glued_before and not hyphen and before in _RUNWAY:
            return cardinal(int(number))  # la lettre collée (L, R, C) reste, dite par son nom
        if glued_before or hyphen or (number.startswith("0") and len(number) > 1):
            return digits(number)  # code (F16, 37T, Enfield 1-1) ou zéro de tête
        if glued_after:
            unit = glued_after.lower()
            return (
                cardinal(int(number), feminine=unit in _FEMININE)
                if unit in _QUANTITY_AFTER
                else digits(number)
            )
        if before in _NUMBER_BEFORE:
            return digits(number)
        if after in _QUANTITY_AFTER:
            return cardinal(int(number), feminine=after in _FEMININE)
        if after in _NUMBER_AFTER or before == "sur":
            return digits(number)
        if after:  # suivi d'un mot : on compte quelque chose (« 3 bandits »)
            return cardinal(int(number), feminine=after in _FEMININE)
        return digits(number)  # seul : un numéro (« Mission 12 », « Enfield 11 »)

    def _lexicon_re(self) -> re.Pattern:
        alternatives = "|".join(re.escape(w) for w in sorted(self.lexicon, key=len, reverse=True))
        return re.compile(rf"(?<![\w])(?:{alternatives})(?![\w])")

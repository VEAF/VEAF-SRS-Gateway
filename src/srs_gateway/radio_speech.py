"""Règle « parler radio » : le texte tel qu'un opérateur le dirait à la radio, juste avant Piper.

Référence : manuel de phraséologie de la DGAC, chapitre 1 (12 octobre 2017), conforme à SERA.14035,
https://www.sia.aviation-civile.gouv.fr/pub/media/reglementation/file/p/h/phraseo_chap01_2017.pdf

- Chiffres : 1 se dit « unité » (§1-C1). La virgule se dit « décimale » (§1-C1, §1-F).
- Nombres : chiffre par chiffre, sauf les multiples de cent et de mille (§1-E) : « trois mille cinq
  cents », « unité deux mille ». Après cap, piste, QNH, transpondeur, radiale, les multiples de cent
  se disent chiffre par chiffre (§1-E : « cap 100 : unité zéro zéro ») ; ceux de mille restent en
  mots (« QNH 1000 : mille », « transpondeur 2000 : deux mille »).
- Nombres décimaux (fréquences, Mach) : partie entière chiffre par chiffre, « décimale », puis les
  décimales sans les zéros de fin, au moins une (§1-F : 118.000 → « unité unité huit décimale zéro »,
  118.050 → « … décimale zéro cinq »).
- Coordonnées : tout chiffre par chiffre, zéros de tête compris, décimales toutes dites (décision de
  David du 2026-12-07) : N30°33.345 → « Nord trois zéro degrés trois trois minutes décimale trois
  quatre cinq ». Dites lentement, pour laisser au pilote le temps de noter : un silence entre deux
  symboles, un plus long entre deux groupes (hémisphère, degrés, minutes, décimales, secondes), un plus
  long encore entre la latitude et la longitude (décision de David du 2026-12-07).
- Code horaire : « 11 heures » → « onze heures » (§1-E, exception à la règle des chiffres).
- Sigles (2 à 5 majuscules) : épelés (§1-C2, §1-D), sauf ceux de la liste des mots.

La règle ne vaut que pour les voix françaises : elle produit des mots français.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum

RULE_VERSION = 2


class Pause(StrEnum):
    """Repères de silence posés dans le texte pendant la réécriture.

    Des caractères de contrôle : l'API les remplace par des espaces dans le texte reçu, et la règle
    les retire en entrée ; ils ne peuvent donc pas venir de l'appelant.
    """

    SYMBOL = "\x01"  # entre deux symboles d'un même groupe (« trois », « zéro »)
    GROUP = "\x02"  # entre deux groupes (« Nord », « trois zéro degrés », « trois trois minutes »…)
    LAT_LON = "\x03"  # entre la latitude et la longitude


DEFAULT_PAUSES = {Pause.SYMBOL: 0.5, Pause.GROUP: 0.75, Pause.LAT_LON: 1.5}
_PAUSES_RE = re.compile("([\x01\x02\x03])")
_AROUND_PAUSE_RE = re.compile(" ?([\x01\x02\x03]) ?")

DIGITS = ("zéro", "unité", "deux", "trois", "quatre", "cinq", "six", "sept", "huit", "neuf")

# Sigles dits comme un mot : SEAD et JTAC (décision de David), NOTAM (manuel §1-D), OK et AWACS (usage).
DEFAULT_WORDS = ("SEAD", "JTAC", "NOTAM", "OK", "AWACS")

# Remplacements par défaut, choisis à l'oreille par David (2026-12-07) : Piper dit « jeutac » sinon.
DEFAULT_LEXICON = {"JTAC": "jitac"}

# Mots après lesquels un nombre se dit toujours chiffre par chiffre (manuel §1-E).
_DIGIT_KEYWORDS = {
    "cap",
    "heading",
    "piste",
    "runway",
    "qnh",
    "qfe",
    "transpondeur",
    "squawk",
    "code",
    "radiale",
    "radial",
}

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
_COORD_PAIR_RES = [re.compile(_COORD + _SEP + _COORD), re.compile(_DCS_LAT + _SEP + _DCS_LON)]
_COORD_RES = [re.compile(_COORD), re.compile(_DCS_LAT), re.compile(_DCS_LON)]
_DEGREES_RE = re.compile(r"(\d)\s?°(?:\s?C\b)?")
_MINUS_RE = re.compile(r"(?<![\w-])-(?=\d)")
_HYPHEN_RE = re.compile(r"(?<=\w)-(?=\d)|(?<=\d)-(?=\w)")  # F-16, SA-6, Enfield 1-1
_DECIMAL_RE = re.compile(r"(?<![\d.,])(\d+)[.,](\d+)(?![\d]|[.,]\d)")
_INTEGER_RE = re.compile(r"\d+")
_CLOCK_RE = re.compile(r"(?<![\d.,])(1[0-2]|0?[1-9])(?=\s*heures?\b)")
_CLOCK = ("", "une", "deux", "trois", "quatre", "cinq", "six", "sept", "huit", "neuf", "dix", "onze", "douze")
_WORD_BEFORE_RE = re.compile(r"([A-Za-zÀ-ÿ]+)\W*$")
_SIGLE_RE = re.compile(r"(?<![\w.])[A-Z]{2,5}(?![\w])")
_SPACES_RE = re.compile(r"[ \t]{2,}")


def digits(number: str) -> str:
    """« 032 » → « zéro trois deux »."""
    return " ".join(DIGITS[int(d)] for d in number)


def _hundreds(n: int) -> str:
    """Multiple de cent, au moins 100 et moins de 100 000 : « deux cents », « unité deux mille »."""
    thousands, hundreds = divmod(n, 1000)
    hundreds //= 100
    parts = []
    if thousands == 1:
        parts.append("mille")
    elif thousands:
        parts.append(f"{digits(str(thousands))} mille")
    if hundreds == 1:
        parts.append("cent")
    elif hundreds:
        parts.append(f"{digits(str(hundreds))} cents")
    return " ".join(parts)


def integer(number: str, digit_by_digit: bool = False) -> str:
    """Un entier selon le manuel §1-E. `digit_by_digit` : cap, QNH… (seuls les milliers restent en mots)."""
    n = int(number)
    step = 1000 if digit_by_digit else 100
    if not number.startswith("0") and 100 <= n < 100_000 and n % step == 0:
        return _hundreds(n)
    return digits(number)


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


def spell(sigle: str) -> str:
    """Sigle épelé pour Piper : « V.E.A.F ».

    Graphie mesurée le 2026-12-07 avec fr_FR-siwis-medium (`docs/API.md`, « Parler radio ») : avec des
    points, espeak dit les lettres en un seul mot, comme il épelle de lui-même « VHF ». Avec des espaces,
    chaque lettre devient un mot et la voix marque des pauses (« VH … F »).
    """
    return ".".join(sigle)


@dataclass(frozen=True)
class RadioSpeech:
    """Règle « parler radio ». `words` : sigles dits comme un mot ; `lexicon` : mot → texte dit."""

    words: frozenset[str] = field(default_factory=lambda: frozenset(DEFAULT_WORDS))
    lexicon: Mapping[str, str] = field(default_factory=lambda: dict(DEFAULT_LEXICON))
    pauses: Mapping[Pause, float] = field(default_factory=lambda: dict(DEFAULT_PAUSES))

    @classmethod
    def create(
        cls,
        words: Iterable[str] = DEFAULT_WORDS,
        lexicon: Mapping[str, str] | None = None,
        pauses: Mapping[Pause, float] | None = None,
    ):
        lexicon = DEFAULT_LEXICON if lexicon is None else lexicon
        return cls(frozenset(words), dict(lexicon), {**DEFAULT_PAUSES, **(pauses or {})})

    @staticmethod
    def applies_to(voice: str) -> bool:
        return voice.lower().startswith("fr")

    def apply(self, text: str, voice: str) -> str:
        """Texte → texte dit par Piper, sans les silences. Inchangé pour une voix non française."""
        if not self.applies_to(voice):
            return text
        return self.transform(text)

    def transform(self, text: str) -> str:
        """Le texte réécrit sur une ligne : un silence devient une espace (une virgule entre latitude et
        longitude)."""
        marked = self._marked(text).replace(Pause.LAT_LON, ", ")
        marked = marked.replace(Pause.SYMBOL, " ").replace(Pause.GROUP, " ")
        return re.sub(r" ([,.])", r"\1", _SPACES_RE.sub(" ", marked)).strip()

    def segments(self, text: str, voice: str) -> list[str | float]:
        """Ce que Piper dit, morceau par morceau : du texte à synthétiser, ou un silence en secondes.

        Un silence réglé à 0 ne coupe pas le texte. Un texte sans coordonnée donne un seul morceau.
        """
        if not self.applies_to(voice):
            return [text]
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
        return [
            re.sub(r" ([,.])", r"\1", _SPACES_RE.sub(" ", p)).strip() if isinstance(p, str) else p
            for p in out
        ]

    def _marked(self, text: str) -> str:
        """Le texte réécrit, avec les repères de pause (`Pause`) des coordonnées."""
        text = _PAUSES_RE.sub(" ", text)
        if self.lexicon:
            text = self._lexicon_re().sub(lambda m: self.lexicon[m.group(0)], text)
        group = Pause.GROUP
        for pair_re in _COORD_PAIR_RES:
            text = pair_re.sub(
                lambda m: f"{group}{_coordinate(m)}{Pause.LAT_LON}{_coordinate(m, 6)}{group}", text
            )
        for coord_re in _COORD_RES:
            text = coord_re.sub(lambda m: f"{group}{_coordinate(m)}{group}", text)
        text = _DEGREES_RE.sub(lambda m: f"{m.group(1)} degrés", text)
        text = _MINUS_RE.sub("moins ", text)
        text = _HYPHEN_RE.sub(" ", text)
        text = _DECIMAL_RE.sub(lambda m: f" {decimal(m.group(1), m.group(2))} ", text)
        text = _CLOCK_RE.sub(lambda m: _CLOCK[int(m.group(1))], text)
        source = text  # le mot qui précède un nombre se lit dans le texte d'avant la substitution
        text = _INTEGER_RE.sub(lambda m: f" {self._integer(m, source)} ", source)
        text = _SIGLE_RE.sub(lambda m: m.group(0) if m.group(0) in self.words else spell(m.group(0)), text)
        text = _SPACES_RE.sub(" ", text)
        text = _AROUND_PAUSE_RE.sub(r"\1", text)  # pas d'espace autour d'un repère
        return re.sub(r" ([,.])", r"\1", text).strip()

    @staticmethod
    def _integer(m: re.Match, text: str) -> str:
        before = _WORD_BEFORE_RE.search(text[max(0, m.start() - 40) : m.start()])  # fenêtre bornée
        keyword = before is not None and before.group(1).lower() in _DIGIT_KEYWORDS
        return integer(m.group(0), digit_by_digit=keyword)

    def _lexicon_re(self) -> re.Pattern:
        alternatives = "|".join(re.escape(w) for w in sorted(self.lexicon, key=len, reverse=True))
        return re.compile(rf"(?<![\w])(?:{alternatives})(?![\w])")

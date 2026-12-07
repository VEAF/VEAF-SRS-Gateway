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
  quatre cinq ».
- Code horaire : « 11 heures » → « onze heures » (§1-E, exception à la règle des chiffres).
- Sigles (2 à 5 majuscules) : épelés (§1-C2, §1-D), sauf ceux de la liste des mots.

La règle ne vaut que pour les voix françaises : elle produit des mots français.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

RULE_VERSION = 1

DIGITS = ("zéro", "unité", "deux", "trois", "quatre", "cinq", "six", "sept", "huit", "neuf")

# Sigles dits comme un mot : SEAD et JTAC (décision de David), NOTAM (manuel §1-D), OK et AWACS (usage).
DEFAULT_WORDS = ("SEAD", "JTAC", "NOTAM", "OK", "AWACS")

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
_COORD_PAIR_RE = re.compile(_COORD + r"[\s,;/]+" + _COORD)
_COORD_RE = re.compile(_COORD)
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


def _coordinate(m: re.Match, offset: int = 0) -> str:
    hemi, deg, minutes, min_frac, sec, sec_frac = m.groups()[offset : offset + 6]
    parts = [_HEMISPHERES[hemi], digits(deg), "degrés", digits(minutes), "minutes"]
    if min_frac:
        parts += ["décimale", digits(min_frac)]
    if sec:
        parts += [digits(sec), "secondes"]
        if sec_frac:
            parts += ["décimale", digits(sec_frac)]
    return " ".join(parts)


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
    lexicon: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def create(cls, words: Iterable[str] = DEFAULT_WORDS, lexicon: Mapping[str, str] | None = None):
        return cls(frozenset(words), dict(lexicon or {}))

    @staticmethod
    def applies_to(voice: str) -> bool:
        return voice.lower().startswith("fr")

    def apply(self, text: str, voice: str) -> str:
        """Texte → texte dit par Piper. Inchangé pour une voix non française."""
        if not self.applies_to(voice):
            return text
        return self.transform(text)

    def transform(self, text: str) -> str:
        if self.lexicon:
            text = self._lexicon_re().sub(lambda m: self.lexicon[m.group(0)], text)
        text = _COORD_PAIR_RE.sub(lambda m: f" {_coordinate(m)}, {_coordinate(m, 6)} ", text)
        text = _COORD_RE.sub(lambda m: f" {_coordinate(m)} ", text)
        text = _DEGREES_RE.sub(lambda m: f"{m.group(1)} degrés", text)
        text = _MINUS_RE.sub("moins ", text)
        text = _HYPHEN_RE.sub(" ", text)
        text = _DECIMAL_RE.sub(lambda m: f" {decimal(m.group(1), m.group(2))} ", text)
        text = _CLOCK_RE.sub(lambda m: _CLOCK[int(m.group(1))], text)
        source = text  # le mot qui précède un nombre se lit dans le texte d'avant la substitution
        text = _INTEGER_RE.sub(lambda m: f" {self._integer(m, source)} ", source)
        text = _SIGLE_RE.sub(lambda m: m.group(0) if m.group(0) in self.words else spell(m.group(0)), text)
        text = _SPACES_RE.sub(" ", text)
        return re.sub(r" ([,.])", r"\1", text).strip()

    @staticmethod
    def _integer(m: re.Match, text: str) -> str:
        before = _WORD_BEFORE_RE.search(text[max(0, m.start() - 40) : m.start()])  # fenêtre bornée
        keyword = before is not None and before.group(1).lower() in _DIGIT_KEYWORDS
        return integer(m.group(0), digit_by_digit=keyword)

    def _lexicon_re(self) -> re.Pattern:
        alternatives = "|".join(re.escape(w) for w in sorted(self.lexicon, key=len, reverse=True))
        return re.compile(rf"(?<![\w])(?:{alternatives})(?![\w])")

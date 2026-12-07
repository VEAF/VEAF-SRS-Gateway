"""Règle « parler radio » : un cas par règle, exemples du manuel DGAC (chapitre 1, 2017) quand il y en a."""

import pytest

from srs_gateway import radio_speech
from srs_gateway.radio_speech import (
    DIGITS,
    FIVE,
    Pause,
    RadioSpeech,
    cardinal,
    decimal,
    digits,
    flight_level,
    spell,
)

FR, EN = "fr_FR-siwis-medium", "en_GB-cori-medium"
rule = RadioSpeech.create()


def say(text: str) -> str:
    return rule.apply(text, FR)


@pytest.fixture(autouse=True)
def readable_five(request, monkeypatch):
    """Les attentes écrivent « cinq » ; Piper reçoit le 5 en phonèmes (`FIVE`), testé à part."""
    if request.node.name != "test_five_is_given_to_piper_in_phonemes":
        monkeypatch.setattr(radio_speech, "DIGITS", tuple("cinq" if d == FIVE else d for d in DIGITS))


@pytest.fixture(autouse=True)
def readable_spelling(request, monkeypatch):
    """Attentes : un sigle épelé s'écrit « Q-N-H » ; Piper le reçoit en phonèmes (`spell`), testé à part."""
    if not request.node.name.startswith("test_spell"):
        monkeypatch.setattr(radio_speech, "spell", "-".join)


def test_five_is_given_to_piper_in_phonemes():
    assert FIVE == "[[ sˌɛ̃kk ]]"
    assert digits("5") == FIVE
    assert say("cap 05") == f"cap zéro {FIVE}"
    assert say("Contactez sur 251.500") == f"Contactez sur deux {FIVE} unité décimale {FIVE}"
    # Ponctuation après le bloc : dedans, sinon Piper la perd et colle le mot suivant
    assert say("cap 05, transpondeur 15") == f"cap zéro [[ sˌɛ̃kk, ]] transpondeur unité {FIVE}"
    assert say("cap 05.") == "cap zéro [[ sˌɛ̃kk. ]]"
    assert say("cap 05 ; QNH") == "cap zéro [[ sˌɛ̃kk; ]] Q-N-H"
    assert rule.segments("N30°35.5 E032°45.5, au sol", FR)[-1] == "au sol"
    assert all(
        FIVE in s or "[[" not in s for s in rule.segments("N30°35.5 E032°45.5", FR) if isinstance(s, str)
    )
    assert (
        say("5 minutes, 25 pieds, 1,5 km") == "cinq minutes, vingt-cinq pieds, un virgule cinq km"
    )  # cardinaux


def test_digits_one_is_unite_and_leading_zero_is_said():
    assert digits("1") == "unité"
    assert digits("032") == "zéro trois deux"
    assert digits("0123456789") == "zéro unité deux trois quatre cinq six sept huit neuf"


@pytest.mark.parametrize(
    ("number", "said"),
    [  # orthographe traditionnelle
        (0, "zéro"),
        (1, "un"),
        (16, "seize"),
        (17, "dix-sept"),
        (21, "vingt et un"),
        (71, "soixante et onze"),
        (77, "soixante-dix-sept"),
        (80, "quatre-vingts"),
        (81, "quatre-vingt-un"),
        (91, "quatre-vingt-onze"),
        (100, "cent"),
        (200, "deux cents"),
        (201, "deux cent un"),
        (1000, "mille"),
        (2000, "deux mille"),
        (3500, "trois mille cinq cents"),
        (2345, "deux mille trois cent quarante-cinq"),
        (80000, "quatre-vingt mille"),
        (200000, "deux cent mille"),
        (1_000_000, "un million"),
        (2_300_000, "deux millions trois cent mille"),
    ],
)
def test_cardinal(number, said):
    assert cardinal(number) == said


def test_cardinal_feminine_and_too_big():
    assert cardinal(1, feminine=True) == "une"
    assert cardinal(21, feminine=True) == "vingt et une"
    assert cardinal(1_000_000_000) == "unité zéro zéro zéro zéro zéro zéro zéro zéro zéro"


@pytest.mark.parametrize(
    ("number", "said"),
    [  # manuel §1-E : niveau 100 « cent », niveau 180 « unité huit zéro »
        ("100", "cent"),
        ("200", "deux cents"),
        ("180", "unité huit zéro"),
        ("350", "trois cinq zéro"),
        ("050", "zéro cinq zéro"),
    ],
)
def test_flight_level(number, said):
    assert flight_level(number) == said


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("piste 13", "piste treize"),
        ("piste 05", "piste cinq"),
        ("piste 31", "piste trente et un"),
        ("piste 09L", "piste neuf L"),
        ("piste 27R, vent calme", "piste vingt-sept R, vent calme"),
        ("runway 26", "runway vingt-six"),
        ("piste 27 et 09", "piste vingt-sept et zéro neuf"),  # seul le nombre qui suit « piste »
    ],
)
def test_runway_said_in_words(text, said):
    """Décision de David (2026-12-07), contraire au manuel §1-E : « piste 13 » se dit « piste treize »."""
    assert say(text) == said


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("QNH 1013", "Q-N-H mille treize hectopascals"),
        ("QNH 1000", "Q-N-H mille hectopascals"),
        ("QFE : 998", "Q-F-E : neuf cent quatre-vingt-dix-huit hectopascals"),
        ("QNH 1013.2", "Q-N-H mille treize virgule deux hectopascals"),
        ("QNH 29.92", "Q-N-H vingt-neuf point quatre-vingt-douze pouces"),
        ("QNH 29,92", "Q-N-H vingt-neuf point quatre-vingt-douze pouces"),
        ("QNH 2992", "Q-N-H vingt-neuf point quatre-vingt-douze pouces"),
        ("QFE 3005", "Q-F-E trente point zéro cinq pouces"),
        # une unité écrite n'est pas doublée
        ("QNH 1013 hPa", "Q-N-H mille treize hectopascals"),
        ("QNH 1013hPa", "Q-N-H mille treize hectopascals"),
        ("QNH 1013 hectopascals", "Q-N-H mille treize hectopascals"),
        ("QNH 29.92 inHg", "Q-N-H vingt-neuf point quatre-vingt-douze pouces"),
        ("QNH 29.92 pouces", "Q-N-H vingt-neuf point quatre-vingt-douze pouces"),
        ("QNH 1013, cap 135", "Q-N-H mille treize hectopascals, cap unité trois cinq"),  # cap : numéro
        ("QNH 10130", "Q-N-H unité zéro unité trois zéro"),  # pas un calage : numéro, comme avant
    ],
)
def test_pressure_said_in_words_with_its_unit(text, said):
    """Décision de David (2026-12-07) : le calage en mots, avec l'unité ; des pouces de 25 à 35 avec deux
    décimales, ou 4 chiffres de 2500 à 3500."""
    assert say(text) == said


def test_davids_sentences():
    assert say("Ici VEAF, ILS piste 13, QNH 1013.") == (
        "Ici V-E-A-F, I-L-S piste treize, Q-N-H mille treize hectopascals."
    )
    assert say("Ici VEAF, ILS piste 09L, QNH 29.92.") == (
        "Ici V-E-A-F, I-L-S piste neuf L, Q-N-H vingt-neuf point quatre-vingt-douze pouces."
    )


@pytest.mark.parametrize(
    ("text", "said"),
    [  # un numéro se dit chiffre par chiffre (manuel §1-E : cap, transpondeur, radiale)
        ("cap 100", "cap unité zéro zéro"),
        ("Cap 180", "Cap unité huit zéro"),
        ("transpondeur 2400", "transpondeur deux quatre zéro zéro"),
        ("transpondeur 2000", "transpondeur deux zéro zéro zéro"),
        ("squawk 7700", "squawk sept sept zéro zéro"),
        ("radiale 182", "radiale unité huit deux"),
        ("contactez sur 30", "contactez sur trois zéro"),
        ("Enfield 11", "Enfield unité unité"),  # nombre seul : un indicatif
        ("Mission 12", "Mission unité deux"),
        ("Enfield 1-1 contactez", "Enfield unité unité contactez"),
        ("2-4 en vue", "deux quatre en vue"),
        ("vent 180 degrés", "vent unité huit zéro degrés"),
        ("cap 060 pour 10 minutes", "cap zéro six zéro pour dix minutes"),
    ],
)
def test_numbers_said_digit_by_digit(text, said):
    assert rule.transform(text) == said


@pytest.mark.parametrize(
    ("text", "said"),
    [  # manuel §1-E : niveau
        ("niveau 100", "niveau cent"),
        ("niveau 180", "niveau unité huit zéro"),
        ("FL350", "F-L trois cinq zéro"),
        ("FL 100", "F-L cent"),
    ],
)
def test_flight_levels_in_context(text, said):
    assert rule.transform(text) == said


@pytest.mark.parametrize(
    ("text", "said"),
    [  # une quantité se dit en mots
        ("10 minutes", "dix minutes"),
        ("1 minute", "une minute"),
        ("21 heures", "vingt et une heures"),
        ("trafic 11 heures", "trafic onze heures"),  # code horaire, manuel §1-E
        ("Montez 3500 pieds", "Montez trois mille cinq cents pieds"),
        ("2345 pieds", "deux mille trois cent quarante-cinq pieds"),
        ("3500 ft", "trois mille cinq cents ft"),
        ("à 15 nm", "à quinze nm"),
        ("250 nœuds", "deux cent cinquante nœuds"),
        ("12km", "douze km"),
        ("3 bandits", "trois bandits"),  # nombre suivi d'un mot : on compte
        ("1 bandit", "un bandit"),
        ("1 cible", "une cible"),
        ("1,05 km", "un virgule zéro cinq km"),
        ("2,5 nm", "deux virgule cinq nm"),
    ],
)
def test_quantities_said_in_words(text, said):
    assert rule.transform(text) == said


@pytest.mark.parametrize(
    ("text", "said"),
    [  # manuel §1-F
        ("118.000", "unité unité huit décimale zéro"),
        ("118.005", "unité unité huit décimale zéro zéro cinq"),
        ("118.010", "unité unité huit décimale zéro unité"),
        ("118.025", "unité unité huit décimale zéro deux cinq"),
        ("118.050", "unité unité huit décimale zéro cinq"),
        ("118.100", "unité unité huit décimale unité"),
        ("118,1", "unité unité huit décimale unité"),  # virgule française
        ("133.375", "unité trois trois décimale trois sept cinq"),
        ("30.0", "trois zéro décimale zéro"),
    ],
)
def test_frequencies(text, said):
    assert rule.transform(text) == said


def test_decimal_keeps_zeros_on_request():
    assert decimal("33", "300", keep_zeros=True) == "trois trois décimale trois zéro zéro"


def test_frequency_in_a_sentence():
    assert say("Contactez Paris 133.375 maintenant.") == (
        "Contactez Paris unité trois trois décimale trois sept cinq maintenant."
    )


def test_several_frequencies():
    assert say("251.000, 124.5 et 30.0") == (
        "deux cinq unité décimale zéro, unité deux quatre décimale cinq et trois zéro décimale zéro"
    )


def test_coordinates_example_from_david():
    assert say("N30°33.345 E032°45.444") == (
        "Nord trois zéro degrés trois trois minutes décimale trois quatre cinq, "
        "Èst zéro trois deux degrés quatre cinq minutes décimale quatre quatre quatre"
    )


def test_coordinate_decimals_keep_trailing_zeros():
    assert say("N30°33.300") == "Nord trois zéro degrés trois trois minutes décimale trois zéro zéro"


def test_coordinates_degrees_minutes_seconds():
    assert say("N 41°36'12\" W 041°36'05.5\"") == (
        "Nord quatre unité degrés trois six minutes unité deux secondes, "
        "Ouest zéro quatre unité degrés trois six minutes zéro cinq secondes décimale cinq"
    )


@pytest.mark.parametrize(("letter", "name"), [("N", "Nord"), ("S", "Sud"), ("E", "Èst"), ("O", "Ouest")])
def test_hemispheres(letter, name):
    assert say(f"{letter}12°34") == f"{name} unité deux degrés trois quatre minutes"


def test_coordinate_in_a_sentence():
    assert say("Cible en N42°10.5 E041°52.75, au sol.") == (
        "Cible en Nord quatre deux degrés unité zéro minutes décimale cinq, "
        "Èst zéro quatre unité degrés cinq deux minutes décimale sept cinq, au sol."
    )


@pytest.mark.parametrize(
    ("text", "said"),
    [  # manuel §1-E : température, vent, cap
        ("-15°C", "moins unité cinq degrés"),
        ("0°C", "zéro degrés"),
        ("vent 180°", "vent unité huit zéro degrés"),
    ],
)
def test_degrees_and_minus(text, said):
    assert say(text) == said


def test_degrees_keep_the_space_after():
    assert say("vent 180° Cap 090, tournez 15° à droite") == (
        "vent unité huit zéro degrés Cap zéro neuf zéro, tournez unité cinq degrés à droite"
    )


@pytest.mark.parametrize(
    ("text", "said"),
    [  # unité collée au nombre
        ("12km", "douze km"),
        ("48h", "quarante-huit h"),  # pas une heure du jour : une quantité
        ("F16", "F unité six"),
        ("16F", "unité six F"),
    ],
)
def test_letters_stuck_to_numbers(text, said):
    assert say(text) == said


@pytest.mark.parametrize(
    ("text", "said"),
    [  # heure du jour
        ("Décollage à 14h30", "Décollage à quatorze heures trente"),
        ("14h", "quatorze heures"),
        ("9h05", "neuf heures cinq"),
        ("14 h 30", "quatorze heures trente"),
        ("1h", "une heure"),
        ("0h21", "zéro heure vingt et une"),
        ("12h00.", "douze heures."),
        ("trafic 11 heures", "trafic onze heures"),  # « heures » écrit : règle des quantités
    ],
)
def test_time_of_day(text, said):
    assert say(text) == said


def test_hyphen_between_letters_and_numbers():
    assert say("Enfield 1-1, F-16, SA-6") == "Enfield unité unité, èf seize, S-A sisse"


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("Un A-10 repéré", "Un ah disse repéré"),
        ("F-16", "èf seize"),
        ("B-52", "bé cinquante-deux"),
        ("MiG-29", "Mig vingt-neuf"),
        ("Su-27", "S-U vingt-sept"),
        ("Yak-52", "Yak cinquante-deux"),
        ("Tu-22, An-26, Be-12", "T-U vingt-deux, A-N vingt-sisse, B-E douze"),
        ("SA-6", "S-A sisse"),
        ("AH-64", "A-H soixante-quatre"),
        ("deux F-15 en CAP", "deux èf quinze en CAP"),
        ("E-3, KC-135", "euh trois, K-C cent trente-cinq"),
        ("Enfield 1-1", "Enfield unité unité"),  # un indicatif : nombre-tiret-nombre, inchangé
        ("Uzi-1", "Uzi unité"),  # casse mêlée hors de la liste des préfixes : pas une désignation
        ("Mi-24, Ka-50, Il-76", "M-I vingt-quatre, K-A cinquante, I-L soixante-seize"),
        ("KJ-2000", "K-J deux mille"),
        ("F16", "F unité six"),  # sans tiret : un code
        ("porte-avions", "porte-avions"),
        ("ABCD-12", "A-B-C-D unité deux"),  # 4 lettres : pas une désignation
    ],
)
def test_aircraft_designation(text, said):
    assert say(text) == said


def marked(text: str) -> str:
    """Le texte réécrit, repères visibles : « / » entre deux groupes, « · » entre deux symboles."""
    return rule._marked(text).replace(Pause.GROUP, " / ").replace(Pause.SYMBOL, " · ")


MGRS_SAID = (
    "trente-six Sierra / X-ray · Alpha / sept · neuf · unité · cinq · trois"
    " / quatre · deux · six · neuf · deux"
)


@pytest.mark.parametrize("text", ["36 S XA 79153 42692", "36SXA7915342692", "36S XA 79153 42692"])
def test_mgrs(text):
    assert marked(text) == f" / {MGRS_SAID} / "


def test_mgrs_in_davids_sentence():
    assert marked("Un A-10 repéré : 36 S XA 79153 42692") == f"Un ah disse repéré : / {MGRS_SAID} / "
    segments = rule.segments("Un A-10 repéré : 36 S XA 79153 42692", FR)
    assert segments[:5] == ["Un ah disse repéré :", 0.375, "trente-six Sierra", 0.375, "X-ray"]
    assert segments[5:8] == [0.25, "Alpha", 0.375]


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("4Q FJ 12 34", " / quatre Québec / Foxtrott · Djouliette / unité · deux / trois · quatre / "),
        ("60X VV 12 34", " / soixante X-ray / Victor · Victor / unité · deux / trois · quatre / "),
    ],
)
def test_mgrs_bounds(text, said):
    assert marked(text) == said


@pytest.mark.parametrize(
    "text",
    [
        "61S XA 79153 42692",  # zone au-delà de 60
        "36I XA 79153 42692",  # bande I
        "36S XW 79153 42692",  # ligne du carré au-delà de V
        "36S XA 7915 42692",  # easting et northing de longueurs différentes
        "36S XA 1 2",  # un seul chiffre
        "36 SXA 7915342692",  # bande ni collée à la zone, ni isolée
        "36S XA 12",
        "2 SAM 10 km au nord",  # bande ni collée à la zone, ni isolée
        "2 GBU 12 sur la cible",
        "1 FAC 12",
        "2 CAP 10",
        "1 KUB 12",
        "36S XA 791534269",  # nombre impair de chiffres
        "36S XA 79153426921234",  # plus de 10 chiffres
        "A36S XA 79153 42692",  # collé à une lettre
    ],
)
def test_not_mgrs(text):
    assert "X-ray" not in rule.transform(text)


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("2 SAM 10 km au nord", "deux SAM dix km au nord"),
        ("2 GBU 12 sur la cible", "deux G-B-U douze sur la cible"),
        ("1 FAC 12", "un [[ fˈakk ]] unité deux"),
    ],
)
def test_not_mgrs_said_as_before(text, said):
    assert say(text) == said


def test_nato_words_fixed_by_ear():
    """Écoute de David (WAV 95) : Mike sortait « mique », Papa « para », Zulu « zülü »."""
    assert (radio_speech.NATO["M"], radio_speech.NATO["P"], radio_speech.NATO["Z"]) == (
        "[[ mˈajk ]]",
        "[[ pˈapa ]]",
        "Zoulou",
    )
    assert (
        marked("32T MP 12 34")
        == " / trente-deux Tango / [[ mˈajk ]] · [[ pˈapa ]] / unité · deux / trois · quatre / "
    )


def test_nato_alphabet_covers_the_alphabet():
    assert len(radio_speech.NATO) == 26 and radio_speech.NATO["X"] == "X-ray"


@pytest.mark.parametrize(
    "text", ["ça va les p'tits clous ?", "ça va les pt'its clous ?", "ça va les p’tits clous ?"]
)
def test_familiar_elision_of_petit(text):
    assert say(text) == "ça va les ptits clous ?"
    assert say(text.replace("its ", "it ")) == "ça va les ptit clous ?"


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("A-10", "ah disse"),  # choisi par David à l'écoute (WAV 108)
        ("F-110", "èf cent disse"),
        ("SA-8", "S-A huite"),
        ("SA-18", "S-A dix-huite"),
        ("Su-26", "S-U vingt-sisse"),
        ("F-15", "èf quinze"),
        ("SA-17", "S-A dix-sept"),  # « dix » non final : inchangé
    ],
)
def test_designation_number_keeps_its_final_consonant(text, said):
    assert say(text) == said


def test_letter_names_cover_the_alphabet():
    assert len(radio_speech.LETTER_NAMES) == 26 and radio_speech.LETTER_NAMES["A"] == "ah"


def test_hyphen_between_words_is_kept():
    assert say("porte-avions") == "porte-avions"


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("VEAF", "V-E-A-F"),
        ("Ici VEAF Missions", "Ici V-E-A-F Missions"),
        ("en VHF ou en UHF.", "en V-H-F ou en U-H-F."),
        ("FM", "F-M"),
        ("QNH", "Q-N-H"),
    ],
)
def test_sigles_are_spelled(text, said):
    assert say(text) == said


def test_spell_gives_each_letter_in_phonemes():
    assert spell("ILS") == "[[ ˈiˈɛlˈɛs ]]"  # le I n'est plus lié au L (`jˈɛlˈɛs`)
    assert spell("RTB") == "[[ ˈɛʁtˈebˈe ]]"  # le T est dit (`ˈɛʁbˈe`)
    assert spell("VEAF") == "[[ vˈeˈøˈaˈɛf ]]"  # « vé euh ah èffe »
    # Mêmes phonèmes qu'avec les tirets, validés à l'écoute par David
    assert spell("UHF") == "[[ ˈyˈaʃˈɛf ]]"
    assert spell("VHF") == "[[ vˈeˈaʃˈɛf ]]"
    assert spell("QNH") == "[[ kˈyˈɛnˈaʃ ]]"


def test_spell_letters_cover_the_alphabet():
    assert "".join(radio_speech.LETTER_PHONEMES) == "ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def test_spell_in_a_sentence_keeps_its_punctuation():
    """Comme pour `FIVE` : la ponctuation qui suit le bloc entre dedans."""
    assert say("Ici VEAF, piste 2") == "Ici [[ vˈeˈøˈaˈɛf, ]] piste deux"
    assert say("Contact SU-27") == "Contact [[ ˈɛsˈy ]] vingt-sept"


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("contactez l'ATC", "contactez [[ lˈatˈesˈe ]]"),  # pas « èl a-té-cé »
        ("L’ILS est coupé", "[[ lˈiˈɛlˈɛs ]] est coupé"),
        ("pas d'IFF", "pas [[ dˈiˈɛfˈɛf ]]"),
        ("qu'UHF", "[[ kˈyˈaʃˈɛf ]]"),
        ("le FAC, l'AWACS", "le [[ fˈakk, ]] [[ lˈaˈuˈaks ]]"),  # bloc du lexique aussi
        ("l'ATIS", "l'ATISS"),  # un sigle dit comme un mot reste du texte
        ("aujourd'hui UHF", "aujourd'hui [[ ˈyˈaʃˈɛf ]]"),  # pas d'apostrophe collée au bloc
    ],
)
def test_spell_takes_the_elided_consonant_in_its_block(text, said):
    assert say(text) == said


@pytest.mark.parametrize("word", ["SEAD", "NOTAM", "OK", "BREAK", "STOP", "PAN", "BRA", "ROGER", "CAP"])
def test_default_words_are_said_as_words(word):
    assert say(f"Le {word} arrive") == f"Le {word} arrive"


@pytest.mark.parametrize(
    "text",
    [
        "ATTENTION",  # six majuscules ou plus : un mot écrit en capitales, pas un sigle
        "Missions",
        "MiG",  # minuscules mêlées
        "A",  # une seule lettre
        "Évitez",
    ],
)
def test_not_sigles(text):
    assert say(text) == text


def test_word_lists_are_configurable():
    """`words` force un mot, `spelled` force l'épellation ; sinon le critère décide."""
    custom = RadioSpeech.create(words=["QNH"], spelled=["SAM"])
    assert custom.apply("QNH, SAM, SEAD, UHF", FR) == "QNH, S-A-M, SEAD, U-H-F"


@pytest.mark.parametrize(
    ("text", "said"),
    [("CAS", "CASS"), ("ATIS", "ATISS"), ("SAM", "SAM"), ("NOTAM", "NOTAM")],
)
def test_final_s_of_a_word_is_doubled(text, said):
    """Lu à la française, un S final est muet : « CAS » serait « sa ». Vaut aussi pour la liste `words`."""
    assert say(text) == said


# Corpus de sigles d'aviation militaire et de DCS : sortie de la règle figée (point 7 du lot, 2026-12-07),
# validée à l'écoute par David (WAV 113 à 118) avec 15 corrections. Un mot = dit comme un mot ; des tirets =
# épelé (en phonèmes pour Piper) ; sinon, le lexique.
SIGLES = {
    "SAM": "SAM", "MANPADS": "manpad", "AAA": "triple, A", "SEAD": "SEAD", "DEAD": "DEAD", "CAP": "CAP",
    "CAS": "CASS", "BDA": "B-D-A", "IFF": "I-F-F", "RWR": "R-W-R", "ECM": "E-C-M", "HARM": "[[ ˈaʁmm ]]",
    "JDAM": "jidam", "GBU": "G-B-U", "AGM": "A-G-M", "AIM": "A-I-M", "AMRAAM": "AMRAAM", "ATIS": "ATISS",
    "ILS": "I-L-S", "TACAN": "TACAN", "VOR": "V-O-R", "NDB": "N-D-B", "DME": "D-M-E", "QNH": "Q-N-H",
    "QFE": "Q-F-E", "UHF": "U-H-F", "VHF": "V-H-F", "NOTAM": "NOTAM", "AWACS": "[[ ˈaˈuˈaks ]]",
    "JTAC": "jitac", "FAC": "[[ fˈakk ]]", "IP": "I-P", "CP": "C-P", "RTB": "R-T-B", "BVR": "B-V-R",
    "WVR": "W-V-R", "EWR": "E-W-R", "SA": "S-A", "IR": "I-R", "NVG": "N-V-G", "HUD": "heud", "MFD": "M-F-D",
    "INS": "I-N-S", "GPS": "G-P-S", "RADAR": "RADAR", "LASER": "LASER", "OTAN": "OTAN",
    "ONU": "[[ ˈo ˈɛn ˈy ]]", "VEAF": "V-E-A-F", "ATC": "A-T-C", "SAR": "sizar", "CSAR": "sizar",
    "AGL": "A-G-L", "MSL": "M-S-L", "OK": "OK",
}  # fmt: skip


def test_sigle_corpus():
    assert {s: say(s) for s in SIGLES} == SIGLES


@pytest.mark.parametrize(
    ("sigle", "said"),
    [
        ("STRAP", True),  # début de mot possible : STR
        ("JDAM", False),  # JD ne commence pas un mot
        ("HARM", True),  # RM finit un mot
        ("ECM", False),  # CM ne finit pas un mot
        ("ABCDE", False),  # trois consonnes entre deux voyelles
        ("OK", False),  # deux lettres : épelé, sauf liste `words`
        ("NDB", False),  # pas de voyelle
    ],
)
def test_pronounceable(sigle, said):
    assert radio_speech.pronounceable(sigle) is said


def test_lexicon_replaces_whole_words_before_the_rule():
    custom = RadioSpeech.create(lexicon={"JTAC": "djé-tac", "Ops": "opérations"})
    assert custom.apply("JTAC, Ops, JTACS, Opsx", FR) == "djé-tac, opérations, J-T-A-C-S, Opsx"


def test_lexicon_output_goes_through_the_rule():
    custom = RadioSpeech.create(lexicon={"Tbilissi": "Tbilissi 120.2"})
    assert custom.apply("Tbilissi", FR) == "Tbilissi unité deux zéro décimale deux"


def test_french_punctuation_spacing_is_kept():
    assert say("OK ? Bien : 2 bandits !") == "OK ? Bien : deux bandits !"


def test_english_voice_is_untouched():
    text = "VEAF, contact 251.000, N30°33.345"
    assert rule.apply(text, EN) == text


def test_full_message():
    assert say("Ici VEAF Missions, contactez le JTAC en VHF sur 133.375, cible N30°33.345 E032°45.444.") == (
        "Ici V-E-A-F Missions, contactez le jitac en V-H-F sur unité trois trois décimale trois sept cinq, "
        "cible Nord trois zéro degrés trois trois minutes décimale trois quatre cinq, "
        "Èst zéro trois deux degrés quatre cinq minutes décimale quatre quatre quatre."
    )


S, G, L = 0.25, 0.375, 0.75  # pauses par défaut : symbole, groupe, latitude/longitude


def test_coordinate_segments_three_pause_levels():
    assert rule.segments("Cible en N41°13.105 E041°51.210, au sol.", FR) == [
        "Cible en", G,
        "Nord", G,
        "quatre", S, "unité", S, "degrés", G,
        "unité", S, "trois", S, "minutes", G,
        "décimale", S, "unité", S, "zéro", S, "cinq", L,
        "Èst", G,
        "zéro", S, "quatre", S, "unité", S, "degrés", G,
        "cinq", S, "unité", S, "minutes", G,
        "décimale", S, "deux", S, "unité", S, "zéro", G,
        "au sol.",
    ]  # fmt: skip


def test_coordinate_segments_seconds_are_a_group():
    assert rule.segments("N41°36'12.5\"", FR) == [
        "Nord", G,
        "quatre", S, "unité", S, "degrés", G,
        "trois", S, "six", S, "minutes", G,
        "unité", S, "deux", S, "secondes", G,
        "décimale", S, "cinq",
    ]  # fmt: skip


def test_segments_no_pause_at_ends_and_trailing_punctuation_dropped():
    segs = rule.segments("N30°33 E032°45.", FR)
    assert segs[0] == "Nord" and segs[-1] == "minutes"


def test_text_without_coordinate_is_one_segment():
    assert rule.segments("Ici VEAF sur 251.000", FR) == ["Ici V-E-A-F sur deux cinq unité décimale zéro"]


def test_english_voice_is_one_untouched_segment():
    assert rule.segments("N30°33.345 E032°45.444", EN) == ["N30°33.345 E032°45.444"]


def test_configured_pauses():
    custom = RadioSpeech.create(pauses={Pause.SYMBOL: 0.2, Pause.GROUP: 1, Pause.LAT_LON: 2})
    assert custom.segments("N1°2 E3°4", FR) == [
        "Nord", 1, "unité", 0.2, "degrés", 1, "deux", 0.2, "minutes", 2,
        "Èst", 1, "trois", 0.2, "degrés", 1, "quatre", 0.2, "minutes",
    ]  # fmt: skip


def test_zero_pause_does_not_cut_the_text():
    custom = RadioSpeech.create(pauses={Pause.SYMBOL: 0, Pause.GROUP: 0, Pause.LAT_LON: 0})
    assert custom.segments("A N30°33.3 E032°45.4, B", FR) == [
        "A Nord trois zéro degrés trois trois minutes décimale trois, "
        "Èst zéro trois deux degrés quatre cinq minutes décimale quatre, B"
    ]


def test_zero_symbol_pause_keeps_groups_apart():
    custom = RadioSpeech.create(pauses={Pause.SYMBOL: 0})
    assert custom.segments("N30°33.3", FR) == [
        "Nord",
        G,
        "trois zéro degrés",
        G,
        "trois trois minutes",
        G,
        "décimale trois",
    ]


def test_control_characters_from_input_are_not_pauses():
    assert rule.segments("a\x01b\x02c\x03d", FR) == ["a b c d"]


def test_jtac_is_said_jitac_by_default():
    assert say("Le JTAC arrive") == "Le jitac arrive"


def test_empty_lexicon_keeps_jtac_as_a_word():
    assert RadioSpeech.create(lexicon={}).apply("Le JTAC arrive", FR) == "Le JTAC arrive"


@pytest.mark.parametrize(
    ("text", "said"),
    [  # format DCS sans signe degré : DDMM.mmm et DDDMM.mmm
        (
            "N3645.252 E02536.525",
            "Nord trois six degrés quatre cinq minutes décimale deux cinq deux, "
            "Èst zéro deux cinq degrés trois six minutes décimale cinq deux cinq",
        ),
        ("S3645.2", "Sud trois six degrés quatre cinq minutes décimale deux"),
        ("W12345.6", "Ouest unité deux trois degrés quatre cinq minutes décimale six"),
        ("N 3645.252", "Nord trois six degrés quatre cinq minutes décimale deux cinq deux"),
    ],
)
def test_dcs_coordinates(text, said):
    assert say(text) == said


def test_dcs_coordinates_same_pauses_as_degree_form():
    assert rule.segments("N3645.252 E02536.525", FR) == rule.segments("N36°45.252 E025°36.525", FR)


@pytest.mark.parametrize(
    "text",
    [
        "N3645 E02536",  # sans décimales : pas assez sûr pour une coordonnée
        "E3645.2",  # longitude à deux chiffres de degrés : pas le format DCS
        "N36451.2",  # latitude à trois chiffres de degrés
        "AN3645.252",  # collé à une lettre
    ],
)
def test_not_dcs_coordinates(text):
    assert "degrés" not in say(text)


def test_frequency_has_no_pause():
    assert rule.segments("Contactez la tour sur 251.45 maintenant", FR) == [
        "Contactez la tour sur deux cinq unité décimale quatre cinq maintenant"
    ]


def test_brevity_words_are_said_as_words_and_true_acronyms_spelled():
    assert say("BREAK BREAK, PAN PAN, BRA 270, STOP") == "BREAK BREAK, PAN PAN, BRA deux sept zéro, STOP"
    assert say("QNH, ILS, ATIS, UHF, VHF") == "Q-N-H, I-L-S, ATISS, U-H-F, V-H-F"


def test_caller_cannot_inject_phonemes():
    """Seule la règle produit un bloc de phonèmes : « [[ » et « ]] » reçus disparaissent."""
    for voice in (FR, EN):
        assert "[[" not in rule.apply("Cible [[ sˈɛ̃k ]] au sol [[ x", voice)
        assert "]]" not in rule.apply("Cible ]] au sol", voice)
        assert all(
            "[[" not in s for s in rule.segments("N30°35.5 E032°45.5 [[ k", voice) if isinstance(s, str)
        )
    assert say("Cible [[ k ]] au sol") == "Cible k au sol"
    assert rule.apply("a [[[ b ]]] c", EN) == "a  [ b  ] c"
    assert say("cap [[5]]") == "cap cinq"  # le 5 reste dit par la règle (cinq lisible : fixture)


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("versez 500€ sur mon compte", "versez cinq cents euros sur mon compte"),
        ("à tous de Zip : versez 500€", "à tous de Zip : versez cinq cents euros"),
        ("1 €", "un euro"),
        ("0 €", "zéro euro"),
        ("2€", "deux euros"),
        ("12$", "douze dollars"),
        ("12 $ par mois", "douze dollars par mois"),
        ("50 %", "cinquante pour cent"),
        ("50%", "cinquante pour cent"),
        ("50\u202f%", "cinquante pour cent"),  # espace fine insécable, la typographie française
        ("2,5 %", "deux virgule cinq pour cent"),
        ("-5 %", "moins cinq pour cent"),
        ("12,50 €", "douze euros cinquante"),
        ("1,5 €", "un euro cinquante"),
        ("0,50 €", "cinquante centimes"),
        ("1000000 €", "un million d'euros"),
        ("2000000 $", "deux millions de dollars"),
        ("carburant 80%, retour base", "carburant quatre-vingts pour cent, retour base"),
        ("1 500 €", "mille cinq cents euros"),  # espace entre les milliers
        ("cap 270 500 €", "cap deux sept zéro cinq cents euros"),  # un cap, puis un montant
        ("cap 270 500 $", "cap deux sept zéro cinq cents dollars"),
        ("niveau 180 500 €", "niveau unité huit zéro cinq cents euros"),
        ("entre 20 50 %", "entre vingt cinquante pour cent"),  # pas de milliers devant %
        ("2\u00a0000\u00a0000 €", "deux millions d'euros"),
        ("1\u202f500 $", "mille cinq cents dollars"),
        ("1.000 €", "mille euros"),  # trois chiffres après le point : des milliers
        ("10,000 $", "dix mille dollars"),
        ("0,01 €", "un centime"),
        ("0,005 €", "zéro virgule zéro zéro cinq euro"),  # pas des milliers derrière un zéro
        ("0,01 $", "un cent"),
        ("1,2345 €", "un virgule deux mille trois cent quarante-cinq euro"),
    ],
)
def test_number_with_unit_symbol_is_a_quantity(text, said):
    assert say(text) == said


def test_number_without_symbol_stays_a_number():
    """Le symbole seul décide : sans lui, « 500 » en fin de phrase reste un numéro."""
    assert say("versez 500") == "versez cinq zéro zéro"

import pytest

from srs_gateway.config import ENV_API_KEY, ConfigError, load_settings
from srs_gateway.radio_speech import Pause

BASE = """
[[servers]]
srs_port = 5002
host = "srs.veaf.org"
"""
KEY = "une-cle-suffisamment-longue"


def write(tmp_path, text):
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_minimal_config_with_key_in_env(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV_API_KEY, KEY)
    s = load_settings(write(tmp_path, BASE))
    assert s.api_key == KEY
    assert [(c.id, c.name, c.connections) for c in s.channels] == [("missions", "VEAF Missions", 3)]
    assert s.default_channel == "missions"
    assert s.limits.max_queue == 20
    assert s.default_voice == "fr_FR-siwis-medium"
    assert s.allowed_voices == ["fr_FR-siwis-medium", "en_GB-cori-medium"]
    assert s.tts_threads == 1
    assert s.server(5002).host == "srs.veaf.org" and s.server(5102) is None
    assert s.voices_dir == tmp_path / "voices"


def test_speech_defaults_and_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV_API_KEY, KEY)
    s = load_settings(write(tmp_path, BASE))
    assert "SEAD" in s.speech.words and "JTAC" in s.speech.words
    assert s.speech.lexicon == {"JTAC": "jitac"}  # choisi à l'oreille par David
    text = '[speech]\nwords = ["SAM"]\n[speech.lexicon]\nJTAC = "djé-tac"\n' + BASE
    s = load_settings(write(tmp_path, text))
    assert s.speech.words == frozenset({"SAM"})  # la liste du fichier remplace celle par défaut
    assert s.speech.lexicon == {"JTAC": "djé-tac"}


def test_speech_pauses(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV_API_KEY, KEY)
    s = load_settings(write(tmp_path, BASE))
    assert s.speech.pauses == {Pause.SYMBOL: 0.25, Pause.GROUP: 0.375, Pause.LAT_LON: 0.75}
    text = "[speech]\npause_symbol = 0\npause_group = 1\npause_lat_lon = 2.5\n" + BASE
    s = load_settings(write(tmp_path, text))
    assert s.speech.pauses == {Pause.SYMBOL: 0.0, Pause.GROUP: 1.0, Pause.LAT_LON: 2.5}


def test_key_from_file(tmp_path, monkeypatch):
    monkeypatch.delenv(ENV_API_KEY, raising=False)
    (tmp_path / "cle").write_text(KEY + "\n", encoding="utf-8")
    s = load_settings(write(tmp_path, '[gateway]\napi_key_file = "cle"\n' + BASE))
    assert s.api_key == KEY


@pytest.mark.parametrize(
    ("text", "env_key"),
    [
        (BASE, None),  # pas de clé
        (BASE, "courte"),  # clé trop courte
        ("", KEY),  # aucun serveur
        (BASE + BASE, KEY),  # deux fois le même port
        ('[tts]\nallowed_voices = ["../x"]\n' + BASE, KEY),  # nom de voix dangereux
        ('[gateway]\nlisten_port = "x"\n' + BASE, KEY),
        ("[[servers]]\nsrs_port = 5002\n", KEY),  # hôte manquant
        ("pas du toml [", KEY),
        ('[limits]\nmax_audio_seconds = "abc"\n' + BASE, KEY),
        ("[limits]\nmax_audio_seconds = -1\n" + BASE, KEY),
        ('[[channels]]\nid = "Missions!"\nname = "x"\n' + BASE, KEY),  # identifiant invalide
        ('[[channels]]\nid = "atc"\n' + BASE, KEY),  # nom manquant
        ('[[channels]]\nid = "atc"\nname = "A"\n[[channels]]\nid = "atc"\nname = "B"\n' + BASE, KEY),
        ('[gateway]\ndefault_channel = "web"\n' + BASE, KEY),
        ('[speech]\nwords = "SEAD"\n' + BASE, KEY),  # une liste attendue
        ("[speech]\nwords = [1]\n" + BASE, KEY),
        ("[speech.lexicon]\nJTAC = 3\n" + BASE, KEY),
        ('speech = "x"\n' + BASE, KEY),
        ("[speech]\npause_symbol = -1\n" + BASE, KEY),
        ('[speech]\npause_group = "1"\n' + BASE, KEY),
        ("[speech]\npause_lat_lon = 11\n" + BASE, KEY),
        ("[speech]\npause_lat_lon = true\n" + BASE, KEY),
    ],
)
def test_invalid_config(tmp_path, monkeypatch, text, env_key):
    if env_key:
        monkeypatch.setenv(ENV_API_KEY, env_key)
    else:
        monkeypatch.delenv(ENV_API_KEY, raising=False)
    with pytest.raises(ConfigError):
        load_settings(write(tmp_path, text))


def test_missing_file(tmp_path):
    with pytest.raises(ConfigError):
        load_settings(tmp_path / "absent.toml")


def test_example_config_is_valid(monkeypatch):
    from pathlib import Path

    monkeypatch.setenv(ENV_API_KEY, KEY)
    example = Path(__file__).parent.parent / "config.example.toml"
    s = load_settings(example)
    assert [x.srs_port for x in s.servers] == [5002, 5102, 5202, 5302, 5402, 5502]
    assert [(c.id, c.name, c.connections) for c in s.channels] == [("missions", "VEAF Missions", 3)]
    assert s.limits.max_queue == 20
    assert s.speech.words == frozenset({"SEAD", "JTAC", "NOTAM", "OK", "AWACS"})


def test_example_config_commented_channels_are_valid(tmp_path, monkeypatch):
    from pathlib import Path

    monkeypatch.setenv(ENV_API_KEY, KEY)
    text = (Path(__file__).parent.parent / "config.example.toml").read_text(encoding="utf-8")
    lines = []
    for line in text.splitlines():
        stripped = line.removeprefix("# ")
        if stripped.startswith(("[[channels]]", "id = ", "name = ", "connections = ")):
            line = stripped
        lines.append(line)
    s = load_settings(write(tmp_path, "\n".join(lines)))
    assert [(c.id, c.connections) for c in s.channels] == [("missions", 3), ("atc", 4), ("web", 2)]


def test_channels(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV_API_KEY, KEY)
    text = BASE + (
        '[[channels]]\nid = "missions"\nname = "VEAF Missions"\nconnections = 3\n'
        '[[channels]]\nid = "atc"\nname = "VEAF ATC"\nconnections = 8\n'
    )
    s = load_settings(write(tmp_path, text))
    assert [(c.id, c.connections) for c in s.channels] == [("missions", 3), ("atc", 8)]
    assert s.default_channel == "missions"

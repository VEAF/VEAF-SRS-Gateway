import pytest

from srs_gateway.config import ENV_API_KEY, ConfigError, load_settings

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
    assert s.name == "VEAF Passerelle"
    assert s.default_voice == "en_GB-cori-medium"
    assert s.allowed_voices == ["en_GB-cori-medium", "fr_FR-siwis-medium"]
    assert s.tts_threads == 1
    assert s.server(5002).host == "srs.veaf.org" and s.server(5102) is None
    assert s.voices_dir == tmp_path / "voices"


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
    s = load_settings(Path(__file__).parent.parent / "config.example.toml")
    assert [x.srs_port for x in s.servers] == [5002, 5102, 5202, 5302, 5402, 5502]

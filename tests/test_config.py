import pytest

from srs_gateway.config import ENV_API_KEY, LEGACY_CLIENT, MIN_KEY_LENGTH, ConfigError, load_settings
from srs_gateway.radio_speech import DEFAULT_LEXICON, DEFAULT_SPELLED, DEFAULT_WORDS, Pause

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
    assert [(c.name, c.key) for c in s.clients] == [(LEGACY_CLIENT, KEY)]  # sans [[clients]] : « default »
    assert s.warnings == ()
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
    assert s.speech.lexicon["JTAC"] == "jitac"  # choisi à l'oreille par David
    assert s.speech.lexicon["p'tits"] == "ptits"
    assert "VEAF" in s.speech.spelled
    s = load_settings(write(tmp_path, '[speech]\nspelled = ["SAM"]\n' + BASE))
    assert s.speech.spelled == frozenset({"SAM"})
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
    assert [(c.name, c.key) for c in s.clients] == [("default", KEY)]


CLIENTS = """
[[clients]]
name = "bot"
key_env = "TEST_KEY_BOT"

[[clients]]
name = "site"
key_env = "TEST_KEY_SITE"
"""
BOT_KEY, SITE_KEY = "cle-du-bot-0123456789", "cle-du-site-0123456789"


def test_clients_each_with_its_key(tmp_path, monkeypatch):
    monkeypatch.delenv(ENV_API_KEY, raising=False)
    monkeypatch.setenv("TEST_KEY_BOT", BOT_KEY)
    monkeypatch.setenv("TEST_KEY_SITE", SITE_KEY + "\n")  # espaces autour retirés
    s = load_settings(write(tmp_path, CLIENTS + BASE))
    assert [(c.name, c.key) for c in s.clients] == [("bot", BOT_KEY), ("site", SITE_KEY)]
    assert s.warnings == ()
    assert BOT_KEY not in repr(s)  # une clé ne s'affiche jamais


def test_clients_ignore_the_single_key_with_a_warning(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV_API_KEY, KEY)
    monkeypatch.setenv("TEST_KEY_BOT", BOT_KEY)
    monkeypatch.setenv("TEST_KEY_SITE", SITE_KEY)
    s = load_settings(write(tmp_path, CLIENTS + BASE))
    assert KEY not in [c.key for c in s.clients]
    assert s.warnings == (f"{ENV_API_KEY} est ignorée : la configuration déclare des [[clients]]",)


def test_a_client_can_keep_the_old_key(tmp_path, monkeypatch):
    """Passage aux clés par client : le site garde l'ancienne clé, le bot en reçoit une neuve."""
    monkeypatch.setenv(ENV_API_KEY, KEY)
    monkeypatch.setenv("TEST_KEY_BOT", BOT_KEY)
    text = CLIENTS.replace('"TEST_KEY_SITE"', f'"{ENV_API_KEY}"') + BASE
    s = load_settings(write(tmp_path, text))
    assert [(c.name, c.key) for c in s.clients] == [("bot", BOT_KEY), ("site", KEY)]
    assert s.warnings == ()


@pytest.mark.parametrize(
    ("text", "bot_key", "site_key", "message"),
    [
        (CLIENTS, BOT_KEY, BOT_KEY, "même clé"),
        (CLIENTS, BOT_KEY, None, "TEST_KEY_SITE"),
        (CLIENTS, BOT_KEY, "x" * (MIN_KEY_LENGTH - 1), "trop courte"),
        (CLIENTS.replace('"site"', '"bot"'), BOT_KEY, SITE_KEY, "même nom"),
        (CLIENTS.replace('"site"', '"Site Web"'), BOT_KEY, SITE_KEY, "nom de client invalide"),
        (CLIENTS.replace('"TEST_KEY_SITE"', '"la-cle"'), BOT_KEY, SITE_KEY, "key_env"),
        (
            CLIENTS.replace('key_env = "TEST_KEY_SITE"', 'key = "en-clair-0123456789"'),
            BOT_KEY,
            None,
            "key_env",
        ),
        ('clients = "bot"\n', BOT_KEY, SITE_KEY, "liste"),
        ("clients = []\n", BOT_KEY, SITE_KEY, "liste"),
    ],
)
def test_invalid_clients(tmp_path, monkeypatch, text, bot_key, site_key, message):
    monkeypatch.setenv(ENV_API_KEY, KEY)
    for env, value in (("TEST_KEY_BOT", bot_key), ("TEST_KEY_SITE", site_key)):
        if value is None:
            monkeypatch.delenv(env, raising=False)
        else:
            monkeypatch.setenv(env, value)
    with pytest.raises(ConfigError, match=message):
        load_settings(write(tmp_path, text + BASE))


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
        ('[speech]\nspelled = "VEAF"\n' + BASE, KEY),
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
    assert s.speech.lexicon == DEFAULT_LEXICON  # l'exemple reprend le lexique par défaut en entier
    assert [x.srs_port for x in s.servers] == [5002, 5102, 5202, 5302, 5402, 5502]
    assert [(c.id, c.name, c.connections) for c in s.channels] == [("missions", "VEAF Missions", 3)]
    assert s.limits.max_queue == 20
    assert s.speech.words == frozenset(DEFAULT_WORDS)
    assert s.speech.spelled == frozenset(DEFAULT_SPELLED)
    assert not any(x.record for x in s.servers)  # aucun serveur enregistré par défaut (D1)
    assert s.recording.dir.as_posix().endswith("/data/recordings") and s.recording.retention_days == 30


def test_example_config_commented_channels_are_valid(tmp_path, monkeypatch):
    from pathlib import Path

    monkeypatch.setenv(ENV_API_KEY, KEY)
    text = (Path(__file__).parent.parent / "config.example.toml").read_text(encoding="utf-8")
    lines = []
    for line in text.splitlines():
        stripped = line.removeprefix("# ")
        if stripped.startswith(("[[channels]]", "id = ", 'name = "VEAF', "connections = ")):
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


def test_example_config_commented_clients_are_valid(tmp_path, monkeypatch):
    from pathlib import Path

    monkeypatch.setenv("SRS_GATEWAY_KEY_BOT", "cle-du-bot-0123456789")
    monkeypatch.setenv("SRS_GATEWAY_KEY_SITE", "cle-du-site-0123456789")
    text = (Path(__file__).parent.parent / "config.example.toml").read_text(encoding="utf-8")
    lines = []
    for line in text.splitlines():
        stripped = line.removeprefix("# ")
        if stripped.startswith(("[[clients]]", "name = ", "key_env = ")) and "VEAF" not in stripped:
            line = stripped
        lines.append(line)
    s = load_settings(write(tmp_path, "\n".join(lines)))
    assert [c.name for c in s.clients] == ["bot", "site"]


def test_reception_defaults_and_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV_API_KEY, KEY)
    s = load_settings(write(tmp_path, BASE))
    assert s.servers[0].receive is True
    assert s.reception.name == "VEAF Écoute" and s.reception.close_after_s == 0.3
    assert s.reception.history == 50 and s.reception.subscriber_queue == 50
    text = BASE + 'receive = false\n[reception]\nname = "Écoute"\nclose_after_ms = 500\nhistory = 10\n'
    s = load_settings(write(tmp_path, text))
    assert s.servers[0].receive is False
    assert (s.reception.name, s.reception.close_after_s, s.reception.history) == ("Écoute", 0.5, 10)


@pytest.mark.parametrize(
    "extra",
    [
        'receive = "non"\n',
        "[reception]\nclose_after_ms = 10\n",
        "[reception]\nclose_after_ms = true\n",
        "[reception]\nhistory = 0\n",
        '[reception]\nname = ""\n',
        "[reception]\nsubscriber_queue = -1\n",
    ],
)
def test_reception_invalid(tmp_path, monkeypatch, extra):
    monkeypatch.setenv(ENV_API_KEY, KEY)
    with pytest.raises(ConfigError):
        load_settings(write(tmp_path, BASE + extra))


def test_web_defaults_and_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV_API_KEY, KEY)
    s = load_settings(write(tmp_path, BASE))
    assert s.web.max_session_s == 7200 and s.web.max_sessions == 20 and s.web.max_tx_s == 60
    s = load_settings(write(tmp_path, BASE + "[web]\nmax_session_s = 1800\nmax_sessions = 5\n"))
    assert s.web.max_session_s == 1800 and s.web.max_sessions == 5
    assert s.web.max_tx_frequencies == 4
    s = load_settings(write(tmp_path, BASE + "[web]\nmax_tx_frequencies = 2\n"))
    assert s.web.max_tx_frequencies == 2
    with pytest.raises(ConfigError, match="max_tx_frequencies"):
        load_settings(write(tmp_path, BASE + "[web]\nmax_tx_frequencies = 0\n"))
    with pytest.raises(ConfigError, match="max_session_s"):
        load_settings(write(tmp_path, BASE + "[web]\nmax_session_s = 0\n"))


def test_recording_is_off_by_default(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV_API_KEY, KEY)
    s = load_settings(write(tmp_path, BASE))
    assert s.servers[0].record is False
    assert s.recording.retention_days == 30 and s.recording.dir == tmp_path / "recordings"
    assert s.recording.clients == ()  # « site » n'est pas un client déclaré ici


def test_recording_switched_on_per_server(tmp_path, monkeypatch):
    monkeypatch.setenv("SRS_GATEWAY_KEY_SITE", "cle-du-site-0123456789")
    text = (
        '[[clients]]\nname = "site"\nkey_env = "SRS_GATEWAY_KEY_SITE"\n'
        + BASE
        + "record = true\n"
        + '[[servers]]\nsrs_port = 5102\nhost = "srs.veaf.org"\n'
        + '[recording]\ndir = "/data/recordings"\nretention_days = 7\nmax_mix_s = 600\n'
    )
    s = load_settings(write(tmp_path, text))
    assert [(x.srs_port, x.record) for x in s.servers] == [(5002, True), (5102, False)]
    assert s.recording.dir.as_posix().endswith("/data/recordings") and s.recording.dir.is_absolute()
    assert (s.recording.retention_days, s.recording.max_mix_s, s.recording.clients) == (7, 600, ("site",))


@pytest.mark.parametrize(
    "extra, message",
    [
        ('record = "oui"\n', "record"),
        ("receive = false\nrecord = true\n", "receive"),
        ("[recording]\nretention_days = 0\n", "retention_days"),
        ("[recording]\nretention_days = 1000\n", "retention_days"),
        ('[recording]\ndir = ""\n', "dir"),
        ("[recording]\nmin_free_mb = -1\n", "min_free_mb"),
        ('record = true\n[recording]\nclients = ["inconnu"]\n', "inconnu"),
    ],
)
def test_recording_invalid(tmp_path, monkeypatch, extra, message):
    monkeypatch.setenv(ENV_API_KEY, KEY)
    with pytest.raises(ConfigError, match=message):
        load_settings(write(tmp_path, BASE + extra))

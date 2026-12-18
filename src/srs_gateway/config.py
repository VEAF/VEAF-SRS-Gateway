"""Configuration : un fichier TOML hors git ; les clés d'API dans l'environnement (ou un fichier à part)."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .protocol import MAX_RADIOS
from .radio_speech import DEFAULT_LEXICON, DEFAULT_PAUSES, DEFAULT_SPELLED, DEFAULT_WORDS, Pause, RadioSpeech

ENV_CONFIG = "SRS_GATEWAY_CONFIG"
ENV_API_KEY = "SRS_GATEWAY_API_KEY"
DEFAULT_CONFIG = Path("config.toml")
DEFAULT_VOICE = "fr_FR-siwis-medium"
MIN_KEY_LENGTH = 16
LEGACY_CLIENT = "default"  # nom du client de la clé unique, quand la configuration ne déclare aucun client

_VOICE_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")
_CHANNEL_ID = re.compile(r"^[a-z0-9_-]{1,32}$")
_CLIENT_NAME = _CHANNEL_ID
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class ServerConfig:
    srs_port: int
    host: str
    receive: bool = True  # connexion de réception (mode Gateway) sur ce serveur
    record: bool = False  # enregistrer les voix de ce serveur (VMCT FEAT-RADIO-RECORDING-REPLAY, D1)


@dataclass(frozen=True)
class ReceptionConfig:
    """Section [reception] : la connexion Gateway qui écoute chaque serveur (`receiver.py`)."""

    name: str = "VEAF Écoute"  # nom de la connexion dans la liste des clients SRS
    close_after_s: float = 0.3  # silence qui ferme une transmission
    history: int = 50  # transmissions gardées par serveur (métadonnées seulement, jamais l'audio)
    subscriber_queue: int = 50  # paquets en file par abonné (2 s de voix) ; au-delà, les plus vieux partent


@dataclass(frozen=True)
class RecordingConfig:
    """Section [recording] : où et combien de temps garder les voix des serveurs `record = true`."""

    dir: Path = Path("recordings")
    retention_days: int = 30  # puis effacées (D3)
    clients: tuple[str, ...] = ("site",)  # clients de l'API qui lisent ou effacent les enregistrements
    max_transmission_s: float = 300.0  # au-delà, la suite d'une émission n'est plus gardée (micro bloqué)
    max_mix_s: float = 6 * 3600.0  # durée maximale d'un mixage (`GET /recordings/mix`)
    max_list_s: float = 24 * 3600.0  # durée maximale d'une période listée
    min_free_mb: int = 1024  # en dessous, plus rien n'est écrit


@dataclass(frozen=True)
class WebConfig:
    """Section [web] : le client web (étape c). Chaque utilisateur web est un client virtuel SRS."""

    enabled: bool = True
    ticket_clients: tuple[str, ...] = ("site",)  # clients de l'API qui peuvent demander un ticket
    callsign_prefix: str = "WEB "  # indicatif vu par les pilotes : « WEB Zip »
    max_sessions: int = 20  # utilisateurs web connectés en même temps, tous serveurs confondus
    max_sessions_per_server: int = 10  # clients virtuels par serveur SRS
    max_radios: int = 10  # radios par utilisateur (SRS : 10, plus l'intercom)
    ticket_ttl_s: float = 60.0  # durée de vie d'un ticket non utilisé (usage unique)
    max_tx_s: float = 60.0  # émission continue au-delà de laquelle la passerelle coupe
    max_session_s: float = 7200.0  # durée d'une session ; ensuite, nouveau ticket (droits revérifiés)
    guard_frequencies_mhz: tuple[float, ...] = (243.0, 121.5)  # réservées aux tickets `guard`
    # Fréquences d'une même émission (masque de radios) ; SRS : la radio choisie et 3 radios en simultané
    # (`MaxSimultaneousTransmissions` de l'overlay AWACS)
    max_tx_frequencies: int = 4


@dataclass(frozen=True)
class ChannelConfig:
    """Canal d'émission : un nom SRS et un nombre de connexions, sur chaque serveur SRS."""

    id: str
    name: str
    connections: int = 1


DEFAULT_CHANNEL = ChannelConfig("missions", "VEAF Missions", 3)


@dataclass(frozen=True)
class ApiClient:
    """Un appelant de l'API : son nom (journaux) et sa clé (jamais affichée)."""

    name: str
    key: str = field(repr=False)


@dataclass(frozen=True)
class Limits:
    max_text_chars: int = 1000
    max_file_bytes: int = 10 * 1024 * 1024
    max_frequencies: int = 10
    max_name_chars: int = 64
    max_audio_seconds: float = 180.0
    max_queue: int = 20  # messages en attente ou en cours, par canal et par serveur ; au-delà : 429


@dataclass(frozen=True)
class Settings:
    clients: tuple[ApiClient, ...]
    servers: list[ServerConfig]
    channels: list[ChannelConfig] = field(default_factory=lambda: [DEFAULT_CHANNEL])
    default_channel: str = DEFAULT_CHANNEL.id
    listen_host: str = "0.0.0.0"
    listen_port: int = 8080
    voices_dir: Path = Path("voices")
    cache_dir: Path = Path("cache")
    cache_max_mb: int = 200
    default_voice: str = DEFAULT_VOICE
    allowed_voices: list[str] = field(default_factory=lambda: [DEFAULT_VOICE, "en_GB-cori-medium"])
    tts_threads: int = 1
    opus_library: str | None = None
    limits: Limits = field(default_factory=Limits)
    reception: ReceptionConfig = field(default_factory=ReceptionConfig)
    web: WebConfig = field(default_factory=WebConfig)
    recording: RecordingConfig = field(default_factory=RecordingConfig)
    speech: RadioSpeech = field(default_factory=RadioSpeech.create)
    log_level: str = "INFO"
    warnings: tuple[str, ...] = ()  # à journaliser au démarrage, une fois la journalisation en place

    def server(self, srs_port: int) -> ServerConfig | None:
        return next((s for s in self.servers if s.srs_port == srs_port), None)


def _read_api_key(gateway: dict, base: Path) -> str:
    """Clé unique, sans section [[clients]] : `SRS_GATEWAY_API_KEY`, sinon `gateway.api_key_file`."""
    key = os.environ.get(ENV_API_KEY, "").strip()
    if not key and (key_file := gateway.get("api_key_file")):
        path = Path(key_file)
        if not path.is_absolute():
            path = base / path
        try:
            key = path.read_text(encoding="utf-8").strip()
        except OSError as e:
            raise ConfigError(f"fichier de clé illisible : {path}") from e
    if not key:
        raise ConfigError(f"clé d'API absente : variable {ENV_API_KEY} ou gateway.api_key_file")
    if len(key) < MIN_KEY_LENGTH:
        raise ConfigError(f"clé d'API trop courte (au moins {MIN_KEY_LENGTH} caractères)")
    return key


def _clients(raw, gateway: dict, base: Path) -> tuple[tuple[ApiClient, ...], tuple[str, ...]]:
    """Section [[clients]] : un nom et la variable d'environnement de sa clé (`key_env`).

    Sans section : la clé unique (`SRS_GATEWAY_API_KEY` ou `api_key_file`), sous le nom `default`.
    Rend aussi les avertissements à journaliser au démarrage.
    """
    if raw is None:
        return (ApiClient(LEGACY_CLIENT, _read_api_key(gateway, base)),), ()
    if not isinstance(raw, list) or not raw:
        raise ConfigError("[[clients]] doit être une liste de blocs, au moins un")
    clients, used_envs = [], set()
    for c in raw:
        if not isinstance(c, dict):
            raise ConfigError("[[clients]] doit être une liste de blocs")
        name, key_env = c.get("name"), c.get("key_env")
        if not isinstance(name, str) or not _CLIENT_NAME.match(name):
            raise ConfigError(f"nom de client invalide : {name!r} (minuscules, chiffres, - et _)")
        if not isinstance(key_env, str) or not _ENV_NAME.match(key_env):
            raise ConfigError(f"client {name} : key_env doit être un nom de variable d'environnement")
        key = os.environ.get(key_env, "").strip()
        if not key:
            raise ConfigError(f"client {name} : clé absente (variable {key_env})")
        if len(key) < MIN_KEY_LENGTH:
            raise ConfigError(f"client {name} : clé trop courte (au moins {MIN_KEY_LENGTH} caractères)")
        clients.append(ApiClient(name, key))
        used_envs.add(key_env)
    if len({c.name for c in clients}) != len(clients):
        raise ConfigError("deux clients ont le même nom")
    if len({c.key for c in clients}) != len(clients):
        raise ConfigError("deux clients ont la même clé : chaque client a sa propre clé")
    warnings = []
    if os.environ.get(ENV_API_KEY, "").strip() and ENV_API_KEY not in used_envs:
        warnings.append(f"{ENV_API_KEY} est ignorée : la configuration déclare des [[clients]]")
    if gateway.get("api_key_file"):
        warnings.append("gateway.api_key_file est ignoré : la configuration déclare des [[clients]]")
    return tuple(clients), tuple(warnings)


def _positive_int(value, what: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ConfigError(f"{what} doit être un entier positif")
    return value


def _positive_number(value, what: str) -> float:
    if not isinstance(value, int | float) or isinstance(value, bool) or not 0 < value < float("inf"):
        raise ConfigError(f"{what} doit être un nombre positif")
    return float(value)


def _non_negative_int(value, what: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ConfigError(f"{what} doit être un entier positif ou nul")
    return value


# Clés de [speech] pour les silences d'une coordonnée, en secondes.
PAUSE_KEYS = {"pause_symbol": Pause.SYMBOL, "pause_group": Pause.GROUP, "pause_lat_lon": Pause.LAT_LON}
MAX_PAUSE_S = 10.0


def _speech(raw: dict) -> RadioSpeech:
    """Section [speech] : sigles toujours dits comme un mot (`words`) ou toujours épelés (`spelled`),
    remplacements (`[speech.lexicon]`),
    silences d'une coordonnée (`pause_symbol`, `pause_group`, `pause_lat_lon`)."""
    if not isinstance(raw, dict):
        raise ConfigError("[speech] doit être une section")
    words = raw.get("words", list(DEFAULT_WORDS))
    if not isinstance(words, list) or not all(isinstance(w, str) and w.strip() for w in words):
        raise ConfigError("speech.words doit être une liste de mots")
    spelled = raw.get("spelled", list(DEFAULT_SPELLED))
    if not isinstance(spelled, list) or not all(isinstance(w, str) and w.strip() for w in spelled):
        raise ConfigError("speech.spelled doit être une liste de mots")
    lexicon = raw.get("lexicon", DEFAULT_LEXICON)
    if not isinstance(lexicon, dict) or not all(
        isinstance(k, str) and k.strip() and isinstance(v, str) for k, v in lexicon.items()
    ):
        raise ConfigError("speech.lexicon doit associer un mot à un texte")
    pauses = {}
    for key, pause in PAUSE_KEYS.items():
        value = raw.get(key, DEFAULT_PAUSES[pause])
        if not isinstance(value, int | float) or isinstance(value, bool) or not 0 <= value <= MAX_PAUSE_S:
            raise ConfigError(f"speech.{key} doit être un nombre de secondes entre 0 et {MAX_PAUSE_S:g}")
        pauses[pause] = float(value)
    return RadioSpeech.create(
        [w.strip() for w in words],
        {k.strip(): v for k, v in lexicon.items()},
        pauses,
        [w.strip() for w in spelled],
    )


MAX_CLOSE_AFTER_MS = 5000


def _reception(raw) -> ReceptionConfig:
    if not isinstance(raw, dict):
        raise ConfigError("[reception] doit être une section")
    d = ReceptionConfig()
    name = raw.get("name", d.name)
    if not isinstance(name, str) or not name.strip() or len(name) > 60:
        raise ConfigError("reception.name : nom manquant ou trop long (60 caractères au plus)")
    close_ms = raw.get("close_after_ms", d.close_after_s * 1000)
    if (
        not isinstance(close_ms, int | float)
        or isinstance(close_ms, bool)
        or not 40 <= close_ms <= MAX_CLOSE_AFTER_MS
    ):
        raise ConfigError(f"reception.close_after_ms doit être entre 40 et {MAX_CLOSE_AFTER_MS}")
    return ReceptionConfig(
        name=name.strip(),
        close_after_s=float(close_ms) / 1000,
        history=_positive_int(raw.get("history", d.history), "reception.history"),
        subscriber_queue=_positive_int(
            raw.get("subscriber_queue", d.subscriber_queue), "reception.subscriber_queue"
        ),
    )


MAX_RETENTION_DAYS = 365


def _recording(raw, client_names: set[str], base: Path, used: bool) -> RecordingConfig:
    if not isinstance(raw, dict):
        raise ConfigError("[recording] doit être une section")
    d = RecordingConfig()
    directory = raw.get("dir", str(d.dir))
    if not isinstance(directory, str) or not directory.strip():
        raise ConfigError("recording.dir doit être un chemin")
    path = Path(directory)
    retention = _positive_int(raw.get("retention_days", d.retention_days), "recording.retention_days")
    if retention > MAX_RETENTION_DAYS:
        raise ConfigError(f"recording.retention_days : {MAX_RETENTION_DAYS} au plus")
    clients = raw.get("clients", list(d.clients))
    if not isinstance(clients, list) or not all(isinstance(c, str) for c in clients):
        raise ConfigError("recording.clients doit être une liste de noms de clients")
    unknown = sorted(set(clients) - client_names)
    if used and unknown and clients != list(d.clients):
        raise ConfigError(f"recording.clients : client(s) inconnu(s) : {', '.join(unknown)}")
    return RecordingConfig(
        dir=path if path.is_absolute() else base / path,
        retention_days=retention,
        clients=tuple(c for c in clients if c in client_names),
        max_transmission_s=_positive_number(
            raw.get("max_transmission_s", d.max_transmission_s), "recording.max_transmission_s"
        ),
        max_mix_s=_positive_number(raw.get("max_mix_s", d.max_mix_s), "recording.max_mix_s"),
        max_list_s=_positive_number(raw.get("max_list_s", d.max_list_s), "recording.max_list_s"),
        min_free_mb=_non_negative_int(raw.get("min_free_mb", d.min_free_mb), "recording.min_free_mb"),
    )


def _web(raw, client_names: set[str], max_name_chars: int) -> WebConfig:
    if not isinstance(raw, dict):
        raise ConfigError("[web] doit être une section")
    d = WebConfig()
    enabled = raw.get("enabled", d.enabled)
    if not isinstance(enabled, bool):
        raise ConfigError("web.enabled doit valoir true ou false")
    clients = raw.get("ticket_clients", list(d.ticket_clients))
    if not isinstance(clients, list) or not all(isinstance(c, str) for c in clients):
        raise ConfigError("web.ticket_clients doit être une liste de noms de clients")
    unknown = sorted(set(clients) - client_names)
    if enabled and unknown and clients != list(d.ticket_clients):
        raise ConfigError(f"web.ticket_clients : client(s) inconnu(s) : {', '.join(unknown)}")
    prefix = raw.get("callsign_prefix", d.callsign_prefix)
    if not isinstance(prefix, str) or len(prefix) > 16 or _CONTROL_CHARS.search(prefix):
        raise ConfigError("web.callsign_prefix : 16 caractères au plus, sans caractère de contrôle")
    if len(prefix) >= max_name_chars:
        raise ConfigError("web.callsign_prefix plus long que limits.max_name_chars")
    max_radios = _positive_int(raw.get("max_radios", d.max_radios), "web.max_radios")
    if max_radios > MAX_RADIOS - 1:
        raise ConfigError(f"web.max_radios : {MAX_RADIOS - 1} au plus (radios SRS hors intercom)")
    guard = raw.get("guard_frequencies_mhz", list(d.guard_frequencies_mhz))
    if not isinstance(guard, list) or not all(
        isinstance(f, int | float) and not isinstance(f, bool) and 0 < f < 10000 for f in guard
    ):
        raise ConfigError("web.guard_frequencies_mhz doit être une liste de fréquences en MHz")
    return WebConfig(
        enabled=enabled,
        ticket_clients=tuple(c for c in clients if c in client_names),
        callsign_prefix=prefix,
        max_sessions=_positive_int(raw.get("max_sessions", d.max_sessions), "web.max_sessions"),
        max_sessions_per_server=_positive_int(
            raw.get("max_sessions_per_server", d.max_sessions_per_server), "web.max_sessions_per_server"
        ),
        max_radios=max_radios,
        ticket_ttl_s=_positive_number(raw.get("ticket_ttl_s", d.ticket_ttl_s), "web.ticket_ttl_s"),
        max_tx_s=_positive_number(raw.get("max_tx_s", d.max_tx_s), "web.max_tx_s"),
        max_session_s=_positive_number(raw.get("max_session_s", d.max_session_s), "web.max_session_s"),
        guard_frequencies_mhz=tuple(float(f) for f in guard),
        max_tx_frequencies=_positive_int(
            raw.get("max_tx_frequencies", d.max_tx_frequencies), "web.max_tx_frequencies"
        ),
    )


def load_settings(path: Path | None = None) -> Settings:
    """Lit la configuration. Chemin : argument, sinon `SRS_GATEWAY_CONFIG`, sinon `./config.toml`."""
    path = path or Path(os.environ.get(ENV_CONFIG) or DEFAULT_CONFIG)
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as e:
        raise ConfigError(f"fichier de configuration absent : {path}") from e
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path} : {e}") from e
    base = path.parent
    gateway = raw.get("gateway", {})
    tts = raw.get("tts", {})
    limits_raw = raw.get("limits", {})

    servers = []
    for s in raw.get("servers", []):
        port = _positive_int(s.get("srs_port"), "servers.srs_port")
        host = s.get("host")
        if not isinstance(host, str) or not host:
            raise ConfigError(f"servers : hôte manquant pour le port {port}")
        receive = s.get("receive", True)
        if not isinstance(receive, bool):
            raise ConfigError(f"servers : receive doit valoir true ou false (port {port})")
        record = s.get("record", False)
        if not isinstance(record, bool):
            raise ConfigError(f"servers : record doit valoir true ou false (port {port})")
        if record and not receive:
            raise ConfigError(f"servers : record = true demande la réception (receive = true, port {port})")
        servers.append(ServerConfig(srs_port=port, host=host, receive=receive, record=record))
    if not servers:
        raise ConfigError("aucun serveur SRS dans [[servers]]")
    if len({s.srs_port for s in servers}) != len(servers):
        raise ConfigError("deux serveurs SRS ont le même srs_port")

    def rel(value: str | None, default: Path) -> Path:
        p = Path(value) if value else default
        return p if p.is_absolute() else base / p

    allowed = list(tts.get("allowed_voices", [DEFAULT_VOICE, "en_GB-cori-medium"]))
    default_voice = tts.get("default_voice", DEFAULT_VOICE)
    for v in [*allowed, default_voice]:
        if not isinstance(v, str) or not _VOICE_NAME.match(v):
            raise ConfigError(f"nom de voix invalide : {v!r}")
    if default_voice not in allowed:
        allowed.insert(0, default_voice)

    limits = Limits(
        max_text_chars=_positive_int(
            limits_raw.get("max_text_chars", Limits.max_text_chars), "max_text_chars"
        ),
        max_file_bytes=_positive_int(
            limits_raw.get("max_file_bytes", Limits.max_file_bytes), "max_file_bytes"
        ),
        max_frequencies=_positive_int(
            limits_raw.get("max_frequencies", Limits.max_frequencies), "max_frequencies"
        ),
        max_name_chars=_positive_int(
            limits_raw.get("max_name_chars", Limits.max_name_chars), "max_name_chars"
        ),
        max_audio_seconds=_positive_number(
            limits_raw.get("max_audio_seconds", Limits.max_audio_seconds), "max_audio_seconds"
        ),
        max_queue=_positive_int(limits_raw.get("max_queue", Limits.max_queue), "max_queue"),
    )

    channels = []
    for c in raw.get("channels", []):
        cid, cname = c.get("id"), c.get("name")
        if not isinstance(cid, str) or not _CHANNEL_ID.match(cid):
            raise ConfigError(f"identifiant de canal invalide : {cid!r}")
        if not isinstance(cname, str) or not cname.strip() or len(cname) > 60:
            raise ConfigError(f"canal {cid} : nom SRS manquant ou trop long")
        connections = _positive_int(c.get("connections", 1), f"channels.{cid}.connections")
        channels.append(ChannelConfig(cid, cname.strip(), connections))
    if not channels:
        channels = [DEFAULT_CHANNEL]
    if len({c.id for c in channels}) != len(channels):
        raise ConfigError("deux canaux ont le même identifiant")
    default_channel = gateway.get("default_channel") or (
        DEFAULT_CHANNEL.id if any(c.id == DEFAULT_CHANNEL.id for c in channels) else channels[0].id
    )
    if default_channel not in {c.id for c in channels}:
        raise ConfigError(f"canal par défaut inconnu : {default_channel}")

    clients, warnings = _clients(raw.get("clients"), gateway, base)
    reception = _reception(raw.get("reception", {}))
    web = _web(raw.get("web", {}), {c.name for c in clients}, limits.max_name_chars)
    recording = _recording(
        raw.get("recording", {}), {c.name for c in clients}, base, any(s.record for s in servers)
    )
    return Settings(
        clients=clients,
        warnings=warnings,
        servers=servers,
        channels=channels,
        default_channel=default_channel,
        listen_host=str(gateway.get("listen_host", "0.0.0.0")),
        listen_port=_positive_int(gateway.get("listen_port", 8080), "listen_port"),
        voices_dir=rel(tts.get("voices_dir"), Path("voices")),
        cache_dir=rel(tts.get("cache_dir"), Path("cache")),
        cache_max_mb=_non_negative_int(tts.get("cache_max_mb", 200), "tts.cache_max_mb"),
        default_voice=default_voice,
        allowed_voices=allowed,
        tts_threads=_positive_int(tts.get("threads", 1), "tts.threads"),
        opus_library=raw.get("opus", {}).get("library") or None,
        limits=limits,
        reception=reception,
        web=web,
        recording=recording,
        speech=_speech(raw.get("speech", {})),
        log_level=str(gateway.get("log_level", "INFO")).upper(),
    )

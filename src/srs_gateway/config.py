"""Configuration : un fichier TOML hors git, et la clé d'API dans l'environnement ou un fichier à part."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

ENV_CONFIG = "SRS_GATEWAY_CONFIG"
ENV_API_KEY = "SRS_GATEWAY_API_KEY"
DEFAULT_CONFIG = Path("config.toml")
DEFAULT_VOICE = "en_GB-cori-medium"
MIN_KEY_LENGTH = 16

_VOICE_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class ServerConfig:
    srs_port: int
    host: str


@dataclass(frozen=True)
class Limits:
    max_text_chars: int = 1000
    max_file_bytes: int = 10 * 1024 * 1024
    max_frequencies: int = 10
    max_name_chars: int = 64
    max_audio_seconds: float = 180.0


@dataclass(frozen=True)
class Settings:
    api_key: str
    servers: list[ServerConfig]
    name: str = "VEAF Passerelle"
    listen_host: str = "0.0.0.0"
    listen_port: int = 8080
    voices_dir: Path = Path("voices")
    cache_dir: Path = Path("cache")
    cache_max_mb: int = 200
    default_voice: str = DEFAULT_VOICE
    allowed_voices: list[str] = field(default_factory=lambda: [DEFAULT_VOICE, "fr_FR-siwis-medium"])
    tts_threads: int = 1
    opus_library: str | None = None
    limits: Limits = field(default_factory=Limits)
    log_level: str = "INFO"

    def server(self, srs_port: int) -> ServerConfig | None:
        return next((s for s in self.servers if s.srs_port == srs_port), None)


def _read_api_key(gateway: dict, base: Path) -> str:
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


def _positive_int(value, what: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ConfigError(f"{what} doit être un entier positif")
    return value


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
        servers.append(ServerConfig(srs_port=port, host=host))
    if not servers:
        raise ConfigError("aucun serveur SRS dans [[servers]]")
    if len({s.srs_port for s in servers}) != len(servers):
        raise ConfigError("deux serveurs SRS ont le même srs_port")

    def rel(value: str | None, default: Path) -> Path:
        p = Path(value) if value else default
        return p if p.is_absolute() else base / p

    allowed = list(tts.get("allowed_voices", [DEFAULT_VOICE, "fr_FR-siwis-medium"]))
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
        max_audio_seconds=float(limits_raw.get("max_audio_seconds", Limits.max_audio_seconds)),
    )

    return Settings(
        api_key=_read_api_key(gateway, base),
        servers=servers,
        name=str(gateway.get("name", "VEAF Passerelle")),
        listen_host=str(gateway.get("listen_host", "0.0.0.0")),
        listen_port=_positive_int(gateway.get("listen_port", 8080), "listen_port"),
        voices_dir=rel(tts.get("voices_dir"), Path("voices")),
        cache_dir=rel(tts.get("cache_dir"), Path("cache")),
        cache_max_mb=int(tts.get("cache_max_mb", 200)),
        default_voice=default_voice,
        allowed_voices=allowed,
        tts_threads=_positive_int(tts.get("threads", 1), "tts.threads"),
        opus_library=raw.get("opus", {}).get("library") or None,
        limits=limits,
        log_level=str(gateway.get("log_level", "INFO")).upper(),
    )

"""Point d'entrée : `python -m srs_gateway [--config chemin]`."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

import uvicorn

from .api import create_app
from .config import ConfigError, load_settings
from .gateway import Gateway
from .opus import OpusError, load_library
from .tts import PcmCache, TtsEngine, VoiceError
from .web import uvicorn_log_config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="srs-gateway", description="Passerelle SRS VEAF")
    parser.add_argument(
        "--config", type=Path, help="fichier TOML (défaut : $SRS_GATEWAY_CONFIG ou ./config.toml)"
    )
    args = parser.parse_args(argv)
    try:
        settings = load_settings(args.config)
    except ConfigError as e:
        print(f"Configuration : {e}", file=sys.stderr)
        return 2
    logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s : %(message)s")
    log = logging.getLogger("srs_gateway")
    for warning in settings.warnings:
        log.warning("Configuration : %s", warning)
    log.info("Clients de l'API : %s", ", ".join(c.name for c in settings.clients))
    try:
        opus_lib = load_library(settings.opus_library)
        cache = PcmCache(settings.cache_dir, settings.cache_max_mb * 1024 * 1024)
        tts = TtsEngine(
            settings.voices_dir,
            settings.allowed_voices,
            settings.default_voice,
            settings.tts_threads,
            cache,
            settings.speech,
            settings.limits.max_audio_seconds,
        )
    except (OpusError, VoiceError, OSError) as e:
        log.error("Démarrage impossible : %s", e)
        return 2
    app = create_app(Gateway(settings, tts, opus_lib))
    uvicorn.run(
        app,
        host=settings.listen_host,
        port=settings.listen_port,
        log_level=settings.log_level.lower(),
        proxy_headers=True,
        ws="websockets-sansio",  # client web (étape c)
        log_config=uvicorn_log_config(),  # le ticket du client web ne va pas dans les journaux
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

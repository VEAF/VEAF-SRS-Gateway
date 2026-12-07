"""Assemblage : une connexion SRS et une file d'émission par serveur configuré."""

from __future__ import annotations

import asyncio
import ctypes
import logging
from dataclasses import dataclass
from typing import Protocol

import numpy as np

from .config import Settings
from .srs_client import SrsConnection, Timing
from .transmitter import Transmitter

log = logging.getLogger(__name__)


class Speaker(Protocol):
    """Ce que la passerelle attend du moteur TTS (le vrai : `tts.TtsEngine`)."""

    def resolve(self, voice: str | None) -> str: ...

    async def synthesize(self, text: str, voice: str) -> np.ndarray: ...

    def close(self) -> None: ...


@dataclass
class ServerLink:
    srs_port: int
    conn: SrsConnection
    transmitter: Transmitter


class Gateway:
    def __init__(
        self,
        settings: Settings,
        tts: Speaker,
        opus_lib: ctypes.CDLL,
        timing: Timing | None = None,
        settle_s: float = 0.3,
    ):
        self.settings = settings
        self.tts = tts
        self.links: dict[int, ServerLink] = {}
        for s in settings.servers:
            conn = SrsConnection(s.host, s.srs_port, settings.name, timing)
            self.links[s.srs_port] = ServerLink(s.srs_port, conn, Transmitter(conn, opus_lib, settle_s))

    async def start(self) -> None:
        for link in self.links.values():
            link.conn.start()
            link.transmitter.start()
        log.info("Passerelle « %s » : %d serveur(s) SRS", self.settings.name, len(self.links))

    async def close(self) -> None:
        await asyncio.gather(*(link.transmitter.close() for link in self.links.values()))
        await asyncio.gather(*(link.conn.close() for link in self.links.values()))
        self.tts.close()

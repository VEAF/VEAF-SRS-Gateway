"""Assemblage : pour chaque serveur SRS, les connexions de chaque canal et leur file d'émission."""

from __future__ import annotations

import asyncio
import ctypes
import logging
from dataclasses import dataclass
from typing import Protocol

import numpy as np

from .config import Settings
from .receiver import ServerReceiver
from .recording import Recorder
from .srs_client import SrsConnection, Timing
from .transmitter import ServerTransmitter
from .web import WebHub

log = logging.getLogger(__name__)


class Speaker(Protocol):
    """Ce que la passerelle attend du moteur TTS (le vrai : `tts.TtsEngine`)."""

    def resolve(self, voice: str | None) -> str: ...

    async def synthesize(self, text: str, voice: str) -> np.ndarray: ...

    def close(self) -> None: ...


@dataclass
class ServerLink:
    srs_port: int
    channels: dict[str, list[SrsConnection]]
    transmitter: ServerTransmitter
    receiver: ServerReceiver | None = None  # None : réception coupée sur ce serveur (`receive = false`)

    @property
    def connections(self) -> list[SrsConnection]:
        return [c for conns in self.channels.values() for c in conns]

    @property
    def connected(self) -> bool:
        """Utilisable : chaque canal a au moins une connexion prête."""
        return all(any(c.connected for c in conns) for conns in self.channels.values())

    @property
    def server_version(self) -> str | None:
        return next((c.server_version for c in self.connections if c.server_version), None)


def connection_names(name: str, count: int) -> list[str]:
    """« VEAF Missions » seul, ou « VEAF Missions 1 », « VEAF Missions 2 »… s'il y a plusieurs connexions."""
    return [name] if count == 1 else [f"{name} {i}" for i in range(1, count + 1)]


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
        recorded = [s.srs_port for s in settings.servers if s.record]
        rec = settings.recording
        # Aucun serveur `record = true` : pas d'enregistreur, rien n'est écrit (D1)
        self.recorder: Recorder | None = (
            Recorder(
                rec.dir,
                recorded,
                opus_lib,
                retention_days=rec.retention_days,
                max_transmission_s=rec.max_transmission_s,
                min_free_mb=rec.min_free_mb,
            )
            if recorded
            else None
        )
        for s in settings.servers:
            channels = {
                ch.id: [
                    SrsConnection(s.host, s.srs_port, n, timing)
                    for n in connection_names(ch.name, ch.connections)
                ]
                for ch in settings.channels
            }
            tx = ServerTransmitter(
                f"{s.host}:{s.srs_port}", channels, opus_lib, settle_s, settings.limits.max_queue
            )
            link = ServerLink(s.srs_port, channels, tx)
            if s.receive:
                rx = settings.reception
                link.receiver = ServerReceiver(
                    s.srs_port,
                    s.host,
                    rx.name,
                    own_guids=(c.guid for c in link.connections),
                    close_after_s=rx.close_after_s,
                    history_size=rx.history,
                    queue_size=rx.subscriber_queue,
                    timing=timing,
                    recorder=self.recorder if s.record else None,
                )
            self.links[s.srs_port] = link
        self.web = WebHub(
            settings.web,
            {port: link.receiver for port, link in self.links.items()},
            settings.limits.max_name_chars,
        )

    async def start(self) -> None:
        if self.recorder is not None:
            await asyncio.to_thread(self.recorder.start)
        for link in self.links.values():
            for conn in link.connections:
                conn.start()
            link.transmitter.start()
            if link.receiver is not None:
                link.receiver.start()
        log.info(
            "Passerelle : %d serveur(s) SRS, canaux %s, réception sur %s",
            len(self.links),
            ", ".join(f"{c.id} ({c.connections})" for c in self.settings.channels),
            ", ".join(str(p) for p, link in self.links.items() if link.receiver) or "aucun",
        )

    async def close(self) -> None:
        await self.web.close()
        await asyncio.gather(*(link.transmitter.close() for link in self.links.values()))
        await asyncio.gather(*(c.close() for link in self.links.values() for c in link.connections))
        await asyncio.gather(*(link.receiver.close() for link in self.links.values() if link.receiver))
        if self.recorder is not None:
            await asyncio.to_thread(self.recorder.close)  # écrit les émissions en cours
        self.tts.close()

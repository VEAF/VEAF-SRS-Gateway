"""File d'émission d'un serveur SRS : un message à la fois, trames de 40 ms calées sur l'horloge.

Pourquoi une seule file par serveur, et pas une par fréquence : la passerelle a un seul GUID par serveur,
et un récepteur SRS a un seul décodeur Opus et un seul tampon de gigue par GUID émetteur
(`DCS-SR-Client/Audio/Managers/AudioManager.cs`, `_clientsBufferedAudio[OriginalClientGuid]`), qui range
les trames par numéro de paquet (`JitterBufferProviderInterface.AddSamples`). Deux émissions simultanées
sur deux fréquences mêleraient l'état Opus chez un pilote réglé sur les deux, et feraient des trous de
numéros chez un pilote réglé sur une seule. Les messages d'un même serveur passent donc l'un après l'autre,
ce qui garantit a fortiori que deux messages ne se chevauchent jamais sur une fréquence.
"""

from __future__ import annotations

import asyncio
import ctypes
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import numpy as np

from .opus import encode_pcm
from .protocol import FRAME_MS, Modulation, Position, mhz_to_hz
from .srs_client import NotConnected, SrsConnection

log = logging.getLogger(__name__)

_MAX_LATE_S = 0.2  # retard toléré avant de recaler l'horloge (le tampon de gigue SRS fait 400 ms)


@dataclass
class Message:
    """Un message à émettre. `audio` rend le PCM 16 kHz (synthèse ou fichier déjà décodé)."""

    frequencies_mhz: list[float]
    modulations: list[Modulation]
    coalition: int
    name: str
    position: Position | None
    audio: Callable[[], Awaitable[np.ndarray]]
    label: str = ""
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])


class Transmitter:
    """Émet les messages d'un serveur SRS dans l'ordre d'arrivée."""

    def __init__(self, conn: SrsConnection, opus_lib: ctypes.CDLL, settle_s: float = 0.3):
        self.conn = conn
        self.opus_lib = opus_lib
        self.settle_s = settle_s  # laisse le RADIO_UPDATE atteindre les pilotes avant la voix
        self._queue: asyncio.Queue[tuple[Message, asyncio.Task]] = asyncio.Queue()
        self._pending = 0  # messages en file + celui en cours
        self._task: asyncio.Task | None = None
        self.sent_frames = 0

    @property
    def pending(self) -> int:
        return self._pending

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._worker(), name=f"tx-{self.conn.label}")

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        while not self._queue.empty():
            _, prep = self._queue.get_nowait()
            prep.cancel()

    def submit(self, message: Message) -> int:
        """Met le message en file et rend le nombre de messages devant lui.

        L'audio est préparé tout de suite (la synthèse avance pendant que le message précédent passe).
        """
        ahead = self._pending
        prep = asyncio.create_task(message.audio(), name=f"prep-{message.id}")
        self._pending += 1
        self._queue.put_nowait((message, prep))
        return ahead

    async def _worker(self) -> None:
        while True:
            message, prep = await self._queue.get()
            try:
                await self._transmit(message, prep)
            except asyncio.CancelledError:
                prep.cancel()
                raise
            except NotConnected as e:
                log.warning("Message %s abandonné : %s", message.id, e)
            except Exception:
                log.exception("Message %s abandonné sur erreur", message.id)
            finally:
                self._pending -= 1
                if self.conn.connected:
                    try:
                        await self.conn.reset_state()
                    except (OSError, NotConnected) as e:
                        log.debug("Retour au repos impossible : %s", e)

    async def _transmit(self, message: Message, prep: asyncio.Task) -> None:
        pcm = await prep
        if not len(pcm):
            log.warning("Message %s vide, rien à émettre", message.id)
            return
        frames = encode_pcm(self.opus_lib, pcm)
        if not self.conn.connected:
            raise NotConnected(f"{self.conn.label} : pas connecté")
        freqs_hz = [mhz_to_hz(f) for f in message.frequencies_mhz]
        mods = [int(m) for m in message.modulations]
        await self.conn.set_state(
            message.name, message.coalition, freqs_hz[0], message.modulations[0], message.position
        )
        await asyncio.sleep(self.settle_s)
        log.info(
            "Émission %s sur %s (%s) : %d trames, %.1f s, « %s »",
            message.id,
            self.conn.label,
            ", ".join(f"{f:g}" for f in message.frequencies_mhz),
            len(frames),
            len(frames) * FRAME_MS / 1000,
            message.label,
        )
        loop = asyncio.get_running_loop()
        start = loop.time()
        period = FRAME_MS / 1000
        for i, frame in enumerate(frames):
            # Calé sur l'horloge : un retard ponctuel ne s'accumule pas.
            delay = start + i * period - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
            elif delay < -_MAX_LATE_S:
                # Boucle bloquée longtemps : on repart de maintenant plutôt que d'envoyer une rafale.
                start = loop.time() - i * period
            self.conn.send_voice(frame, freqs_hz, mods)
            self.sent_frames += 1

"""Émission vers un serveur SRS : canaux de connexions, file commune par fréquence, trames de 40 ms.

Règles (docs/API.md, « File d'émission ») :

1. Une connexion SRS (un GUID) n'émet qu'un message à la fois. Un récepteur SRS a un seul décodeur Opus et
   un seul tampon de gigue par GUID émetteur (`DCS-SR-Client/Audio/Managers/AudioManager.cs`,
   `_clientsBufferedAudio[OriginalClientGuid]`), rangé par numéro de paquet : deux émissions simultanées
   d'un même GUID mêleraient le son. Pour parler sur plusieurs fréquences à la fois, un canal a donc
   plusieurs connexions.
2. Sur un serveur, une fréquence ne porte qu'une émission de la passerelle à la fois, tous canaux
   confondus. Un message à plusieurs fréquences attend qu'elles soient toutes libres.
3. Ordre d'arrivée par fréquence : un message en attente réserve ses fréquences, aucun message arrivé
   après lui ne le double sur l'une d'elles. Personne ne garde une fréquence en attendant les autres :
   pas d'interblocage, pas de famine.
"""

from __future__ import annotations

import asyncio
import contextlib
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
_RESCAN_S = 1.0  # nouvel examen de la file même sans événement (connexion revenue, par exemple)
DISCONNECTED_GRACE_S = 15.0  # canal sans connexion depuis ce temps : ses messages en attente sont abandonnés


class QueueFull(RuntimeError):
    """La file de ce canal sur ce serveur a atteint sa borne."""


@dataclass
class Message:
    """Un message à émettre. `audio` rend le PCM 16 kHz (synthèse ou fichier déjà décodé)."""

    frequencies_mhz: list[float]
    modulations: list[Modulation]
    coalition: int
    name: str  # pour les journaux : la connexion garde le nom de son canal
    position: Position | None
    audio: Callable[[], Awaitable[np.ndarray]]
    channel: str = "missions"
    label: str = ""
    client: str = "?"  # client de l'API qui a envoyé le message, pour les journaux
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])


@dataclass(eq=False)
class _Job:
    message: Message
    freqs: frozenset[int]  # Hz
    prep: asyncio.Task
    since: float  # entrée en file (horloge de la boucle)


class ServerTransmitter:
    """Ordonnance et émet les messages d'un serveur SRS sur les connexions de ses canaux."""

    def __init__(
        self,
        label: str,
        channels: dict[str, list[SrsConnection]],
        opus_lib: ctypes.CDLL,
        settle_s: float = 0.3,
        max_queue: int = 20,
    ):
        if not channels or any(not conns for conns in channels.values()):
            raise ValueError("chaque canal a au moins une connexion")
        self.label = label
        self.channels = channels
        self.opus_lib = opus_lib
        self.settle_s = settle_s  # laisse le RADIO_UPDATE atteindre les pilotes avant la voix
        self.max_queue = max_queue
        self._waiting: list[_Job] = []
        self._active: dict[_Job, SrsConnection] = {}
        self._busy_conns: set[SrsConnection] = set()
        self._down_since: dict[str, float] = {}  # canal sans connexion prête, depuis
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._runs: set[asyncio.Task] = set()
        self.sent_frames = 0

    # ------------------------------------------------------------------ état

    def pending(self, channel: str | None = None) -> int:
        """Messages en attente ou en cours, pour un canal ou pour tout le serveur."""
        jobs = [*self._waiting, *self._active]
        return sum(1 for j in jobs if channel is None or j.message.channel == channel)

    def connected(self, channel: str) -> bool:
        return any(c.connected for c in self.channels[channel])

    # ------------------------------------------------------------------ cycle de vie

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._dispatcher(), name=f"tx-{self.label}")

    async def close(self) -> None:
        tasks = [t for t in (self._task, *self._runs) if t is not None]
        for t in tasks:
            t.cancel()
        for job in self._waiting:
            job.prep.cancel()
        await asyncio.gather(*tasks, *(j.prep for j in self._waiting), return_exceptions=True)
        self._task = None
        self._waiting.clear()

    # ------------------------------------------------------------------ file

    def submit(self, message: Message) -> int:
        """Met le message en file ; rend le nombre de messages devant lui sur au moins une de ses fréquences.

        L'audio est préparé tout de suite : la synthèse avance pendant que d'autres messages passent.
        Lève `QueueFull` si le canal a déjà `max_queue` messages sur ce serveur, `KeyError` si le canal
        est inconnu.
        """
        if message.channel not in self.channels:
            raise KeyError(message.channel)
        if self.pending(message.channel) >= self.max_queue:
            raise QueueFull(f"file du canal {message.channel} pleine sur {self.label}")
        freqs = frozenset(int(mhz_to_hz(f)) for f in message.frequencies_mhz)
        ahead = sum(1 for j in [*self._active, *self._waiting] if j.freqs & freqs)
        prep = asyncio.create_task(message.audio(), name=f"prep-{message.id}")
        prep.add_done_callback(lambda _t: self._wake.set())
        self._waiting.append(_Job(message, freqs, prep, asyncio.get_running_loop().time()))
        self._wake.set()
        return ahead

    async def _dispatcher(self) -> None:
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), _RESCAN_S)
            self._wake.clear()
            self._dispatch()

    def _dispatch(self) -> None:
        busy = frozenset().union(*(j.freqs for j in self._active))
        reserved: set[int] = set()
        now = asyncio.get_running_loop().time()
        for channel in self.channels:
            if self.connected(channel):
                self._down_since.pop(channel, None)
            else:
                self._down_since.setdefault(channel, now)
        for job in list(self._waiting):
            msg = job.message
            if job.prep.done() and (job.prep.cancelled() or job.prep.exception() is not None):
                self._waiting.remove(job)
                err = "annulée" if job.prep.cancelled() else repr(job.prep.exception())
                log.error("Message %s abandonné : préparation de l'audio en échec (%s)", msg.id, err)
                continue
            down = self._down_since.get(msg.channel)
            if down is not None and now - max(down, job.since) > DISCONNECTED_GRACE_S:
                self._waiting.remove(job)
                job.prep.cancel()
                log.warning(
                    "Message %s abandonné : canal %s non connecté à %s", msg.id, msg.channel, self.label
                )
                continue
            blocked = bool(job.freqs & (busy | reserved)) or not job.prep.done()
            conn = None if blocked else self._free_connection(msg.channel)
            if conn is None:
                reserved |= job.freqs  # personne ne le double sur ses fréquences
                continue
            self._waiting.remove(job)
            self._active[job] = conn
            self._busy_conns.add(conn)
            busy |= job.freqs
            run = asyncio.create_task(self._run(job, conn), name=f"run-{msg.id}")
            self._runs.add(run)
            run.add_done_callback(self._runs.discard)

    def _free_connection(self, channel: str) -> SrsConnection | None:
        return next((c for c in self.channels[channel] if c.connected and c not in self._busy_conns), None)

    # ------------------------------------------------------------------ émission

    async def _run(self, job: _Job, conn: SrsConnection) -> None:
        try:
            await self._transmit(job.message, job.prep.result(), conn)
        except NotConnected as e:
            log.warning("Message %s interrompu : %s", job.message.id, e)
        except Exception:
            log.exception("Message %s interrompu sur erreur", job.message.id)
        finally:
            try:
                if conn.connected:
                    await conn.reset_state()
            except Exception as e:  # jamais au point de garder la fréquence et la connexion occupées
                log.debug("Retour au repos impossible : %s", e)
            finally:
                del self._active[job]
                self._busy_conns.discard(conn)
                self._wake.set()

    async def _transmit(self, message: Message, pcm: np.ndarray, conn: SrsConnection) -> None:
        if not len(pcm):
            log.warning("Message %s vide, rien à émettre", message.id)
            return
        frames = await asyncio.to_thread(encode_pcm, self.opus_lib, pcm)
        freqs_hz = [mhz_to_hz(f) for f in message.frequencies_mhz]
        mods = [int(m) for m in message.modulations]
        await conn.set_state(message.coalition, freqs_hz[0], message.modulations[0], message.position)
        await asyncio.sleep(self.settle_s)
        log.info(
            "Émission %s du client %s par « %s » sur %s (%s), coalition %d, émetteur « %s » : %d trames, "
            "%.1f s, %s",
            message.id, message.client, conn.name, self.label,
            ", ".join(f"{f:g}" for f in message.frequencies_mhz), message.coalition,
            message.name, len(frames), len(frames) * FRAME_MS / 1000, message.label,
        )  # fmt: skip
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
            conn.send_voice(frame, freqs_hz, mods)
            self.sent_frames += 1

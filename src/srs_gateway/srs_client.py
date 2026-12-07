"""Connexion persistante à un serveur SRS : synchro TCP, voix UDP, reconnexion automatique.

Elle se présente comme un client externe (comme l'exe ExternalAudio). Les connexions qui émettent n'ont
pas le drapeau `Gateway` et n'écoutent rien. La connexion de réception (`receiver.py`) l'a : elle reçoit
tout, et transmet les paquets voix et les messages de l'annuaire à ses fonctions de rappel.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from .protocol import (
    CLIENT_UPDATE_INTERVAL_S,
    GUID_LEN,
    UDP_PING_INTERVAL_S,
    UDP_TIMEOUT_S,
    UNIT_ID,
    Modulation,
    MsgType,
    Position,
    ProtocolError,
    VoicePacket,
    client_state,
    decode_message,
    encode_message,
    short_guid,
)

log = logging.getLogger(__name__)


class NotConnected(RuntimeError):
    """Le serveur SRS n'est pas joignable pour l'instant."""


@dataclass(frozen=True)
class Timing:
    """Délais de la connexion ; les tests les raccourcissent."""

    connect_timeout_s: float = 10.0
    tcp_ping_interval_s: float = 30.0
    full_update_interval_s: float = CLIENT_UPDATE_INTERVAL_S - 30.0
    udp_ping_interval_s: float = UDP_PING_INTERVAL_S
    udp_handshake_retry_s: float = 1.0
    sync_retry_s: float = 2.0  # réponse SYNC absente : nouvel envoi
    udp_timeout_s: float = UDP_TIMEOUT_S
    backoff_initial_s: float = 1.0
    backoff_max_s: float = 60.0
    stable_after_s: float = 30.0  # connexion tenue assez longtemps : l'attente repart du début


class _UdpProtocol(asyncio.DatagramProtocol):
    def __init__(self, conn: SrsConnection):
        self.conn = conn

    def datagram_received(self, data: bytes, addr) -> None:
        self.conn._on_datagram(data)

    def error_received(self, exc: Exception) -> None:
        log.debug("[%s] erreur UDP : %s", self.conn.label, exc)


class SrsConnection:
    """Client SRS persistant. `start()` lance la boucle de connexion ; `connected` dit s'il peut émettre."""

    def __init__(
        self,
        host: str,
        port: int,
        name: str,
        timing: Timing | None = None,
        *,
        gateway: bool = False,
        on_voice: Callable[[bytes], None] | None = None,
        on_message: Callable[[dict], None] | None = None,
        on_connected: Callable[[], Awaitable[None]] | None = None,
    ):
        self.host = host
        self.port = port
        self.name = name
        self.timing = timing or Timing()
        self.gateway = gateway
        self._on_voice = on_voice  # paquet voix reçu, brut
        self._on_message = on_message  # message TCP reçu (réponse SYNC comprise), déjà décodé
        # Appelée à chaque connexion réussie (première ou reconnexion), une fois la voix en route : la
        # réception y redéclare ses clients virtuels, que le serveur a oubliés avec la session précédente.
        self._on_connected = on_connected
        self.guid = short_guid()
        self.label = f"{host}:{port}"
        self.server_version: str | None = None
        self.packet_number = 1  # croissant sur toute la vie de la connexion, comme le client SRS
        self._writer: asyncio.StreamWriter | None = None
        self._transport: asyncio.DatagramTransport | None = None
        self._state = self._idle_state()
        self._tcp_ok = False
        self._udp_ready = asyncio.Event()
        self._last_udp_rx = 0.0
        self._task: asyncio.Task | None = None
        self._closing = False
        self._write_lock = asyncio.Lock()

    # ------------------------------------------------------------------ état public

    @property
    def connected(self) -> bool:
        return self._tcp_ok and self._udp_ready.is_set()

    def _idle_state(self) -> dict:
        return client_state(self.guid, self.name, 0, gateway=self.gateway)

    # ------------------------------------------------------------------ cycle de vie

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name=f"srs-{self.label}")

    async def close(self) -> None:
        self._closing = True
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def wait_connected(self, limit_s: float) -> None:
        deadline = time.monotonic() + limit_s
        while not self.connected:
            if time.monotonic() > deadline:
                raise NotConnected(f"{self.label} : pas connecté après {limit_s} s")
            await asyncio.sleep(0.05)

    async def _run(self) -> None:
        delay = self.timing.backoff_initial_s
        while not self._closing:
            started = time.monotonic()
            try:
                await self._session()
                log.warning("[%s] connexion fermée par le serveur", self.label)
            except asyncio.CancelledError:
                raise
            except (OSError, ProtocolError, TimeoutError, NotConnected) as e:
                log.warning("[%s] connexion perdue : %s", self.label, str(e) or type(e).__name__)
            except Exception:
                log.exception("[%s] erreur inattendue dans la connexion", self.label)
            finally:
                self._teardown()
            if time.monotonic() - started > self.timing.stable_after_s:
                delay = self.timing.backoff_initial_s
            wait = delay * random.uniform(0.8, 1.2)
            log.info("[%s] nouvel essai dans %.1f s", self.label, wait)
            await asyncio.sleep(wait)
            delay = min(delay * 2, self.timing.backoff_max_s)

    def _teardown(self) -> None:
        self._tcp_ok = False
        self._udp_ready.clear()
        if self._writer is not None:
            self._writer.close()
            self._writer = None
        if self._transport is not None:
            self._transport.close()
            self._transport = None

    async def _session(self) -> None:
        t = self.timing
        reader, self._writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port, limit=8 * 1024 * 1024), t.connect_timeout_s
        )
        log.debug("[%s] TCP ouvert", self.label)
        self._state = self._idle_state()
        await self._send(MsgType.SYNC, self._state)
        # Attendre la réponse SYNC du serveur avant la mise en route UDP.
        # SRS 2.4.1.0 perd parfois cette réponse quand plusieurs clients se présentent au même instant
        # (`ServerSettingsStore.ToDictionary()` lève « Collection was modified » dans
        # `HandleRadioClientsSync`, avant l'envoi) : on renvoie alors le SYNC, que le serveur accepte.
        deadline = time.monotonic() + t.connect_timeout_s
        resend_at = time.monotonic() + t.sync_retry_s
        while True:
            now = time.monotonic()
            if now >= deadline:
                raise NotConnected("pas de réponse SYNC du serveur")
            if now >= resend_at:
                log.debug("[%s] pas de réponse SYNC, nouvel envoi", self.label)
                await self._send(MsgType.SYNC, self._state)
                resend_at = now + t.sync_retry_s
            try:
                line = await asyncio.wait_for(reader.readline(), min(deadline, resend_at) - now)
            except TimeoutError:
                continue
            if not line:
                raise NotConnected("fermé avant la réponse SYNC")
            msg = decode_message(line)
            if msg["MsgType"] == MsgType.VERSION_MISMATCH:
                raise NotConnected(f"version refusée par le serveur ({msg.get('Version')})")
            if msg["MsgType"] == MsgType.SYNC:
                self.server_version = msg.get("Version")
                log.debug("[%s] réponse SYNC reçue", self.label)
                self._dispatch_message(msg)
                break
        self._tcp_ok = True
        loop = asyncio.get_running_loop()
        self._transport, _ = await loop.create_datagram_endpoint(
            lambda: _UdpProtocol(self), remote_addr=(self.host, self.port)
        )
        tasks = [
            asyncio.create_task(self._read_loop(reader)),
            asyncio.create_task(self._tcp_keepalive()),
            asyncio.create_task(self._udp_keepalive()),
        ]
        try:
            await asyncio.wait_for(self._udp_ready.wait(), t.connect_timeout_s)
            log.info("[%s] connecté, serveur SRS %s, nom « %s »", self.label, self.server_version, self.name)
            if self._on_connected is not None:
                try:
                    await self._on_connected()
                except (OSError, NotConnected):
                    raise
                except Exception:  # un rappel fautif ne coupe pas la connexion
                    log.exception("[%s] rappel de connexion en échec", self.label)
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()  # remonte l'erreur qui a fini la session
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    # ------------------------------------------------------------------ TCP

    async def send_message(self, msg_type: MsgType, client: dict | None = None) -> None:
        """Envoie un message TCP (clients virtuels de la réception). Lève `NotConnected` sans connexion."""
        await self._send(msg_type, client)

    async def _send(self, msg_type: MsgType, client: dict | None = None) -> None:
        async with self._write_lock:
            writer = self._writer  # relu sous le verrou : la connexion a pu tomber pendant l'attente
            if writer is None or writer.is_closing():
                raise NotConnected(f"{self.label} : pas de connexion TCP")
            writer.write(encode_message(msg_type, client))
            await writer.drain()

    async def _read_loop(self, reader: asyncio.StreamReader) -> None:
        while line := await reader.readline():
            try:
                msg = decode_message(line)
            except ProtocolError as e:
                log.debug("[%s] %s", self.label, e)
                continue
            if msg["MsgType"] == MsgType.VERSION_MISMATCH:
                raise NotConnected(f"version refusée par le serveur ({msg.get('Version')})")
            self._dispatch_message(msg)

    def _dispatch_message(self, msg: dict) -> None:
        """Les connexions qui émettent n'ont pas de rappel : l'annuaire ne les concerne pas."""
        if self._on_message is None:
            return
        try:
            self._on_message(msg)
        except Exception:  # un rappel fautif ne coupe pas la connexion
            log.exception("[%s] message TCP non traité", self.label)

    async def _tcp_keepalive(self) -> None:
        last_full = time.monotonic()
        while True:
            await asyncio.sleep(self.timing.tcp_ping_interval_s)
            if time.monotonic() - last_full >= self.timing.full_update_interval_s:
                await self._send(MsgType.RADIO_UPDATE, self._state)
                last_full = time.monotonic()
            else:
                await self._send(MsgType.PING)

    async def set_state(
        self,
        coalition: int,
        freq_hz: float | None = None,
        modulation: Modulation = Modulation.AM,
        position: Position | None = None,
    ) -> None:
        """Annonce coalition, position et radio d'émission. Le nom reste celui de la connexion (son canal)."""
        self._state = client_state(
            self.guid, self.name, coalition, freq_hz, modulation, position, gateway=self.gateway
        )
        await self._send(MsgType.RADIO_UPDATE, self._state)

    async def reset_state(self) -> None:
        """Revient à l'état de repos : coalition 0, sans position, radios coupées."""
        self._state = self._idle_state()
        await self._send(MsgType.RADIO_UPDATE, self._state)

    # ------------------------------------------------------------------ UDP

    def _on_datagram(self, data: bytes) -> None:
        if len(data) == GUID_LEN and data == self.guid.encode("ascii"):
            self._last_udp_rx = time.monotonic()
            if not self._udp_ready.is_set():
                log.debug("[%s] mise en route UDP faite", self.label)
                self._udp_ready.set()
            return
        # Les connexions qui émettent n'ont pas de rappel : ce qu'elles reçoivent (fréquence de test,
        # fréquences « lobby ») est ignoré.
        if self._on_voice is not None and len(data) > GUID_LEN:
            try:
                self._on_voice(data)
            except Exception:
                log.exception("[%s] paquet voix non traité", self.label)

    def _udp_ping(self) -> None:
        if self._transport is not None:
            self._transport.sendto(self.guid.encode("ascii"))

    async def _udp_keepalive(self) -> None:
        """Ping UDP régulier ; sans réponse pendant `udp_timeout_s`, nouvelle mise en route, puis abandon."""
        t = self.timing
        lost_since: float | None = time.monotonic()
        while True:
            self._udp_ping()
            if self._udp_ready.is_set():
                lost_since = None
                await asyncio.sleep(t.udp_ping_interval_s)
                if time.monotonic() - self._last_udp_rx > t.udp_timeout_s:
                    log.warning(
                        "[%s] plus de réponse UDP depuis %.0f s : nouvelle mise en route",
                        self.label,
                        t.udp_timeout_s,
                    )
                    self._udp_ready.clear()
            else:
                if lost_since is None:
                    lost_since = time.monotonic()
                await asyncio.sleep(t.udp_handshake_retry_s)
                if time.monotonic() - lost_since > t.udp_timeout_s:
                    raise NotConnected("mise en route UDP impossible")

    def send_packet(self, raw: bytes) -> None:
        """Envoie un paquet voix déjà encodé, au nom de qui il veut (client virtuel). `NotConnected` sinon."""
        if not self.connected or self._transport is None:
            raise NotConnected(f"{self.label} : pas connecté")
        self._transport.sendto(raw)

    def send_voice(self, opus_frame: bytes, frequencies_hz: list[float], modulations: list[int]) -> None:
        """Envoie une trame. Lève `NotConnected` si la connexion n'est pas prête."""
        if not self.connected or self._transport is None:
            raise NotConnected(f"{self.label} : pas connecté")
        packet = VoicePacket(
            audio=opus_frame,
            frequencies=tuple(frequencies_hz),
            modulations=tuple(modulations),
            encryptions=(0,) * len(frequencies_hz),
            unit_id=UNIT_ID,
            packet_number=self.packet_number,
            retransmit=0,
            origin_guid=self.guid,
            sender_guid=self.guid,
        )
        self.packet_number += 1
        self._transport.sendto(packet.encode())

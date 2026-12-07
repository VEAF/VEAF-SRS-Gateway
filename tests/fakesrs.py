"""Faux serveur SRS en mémoire : TCP et UDP sur le même port, comme le vrai.

Il répond au SYNC, renvoie le GUID reçu en UDP (mise en route), enregistre tout ce qu'il reçoit.
Des interrupteurs simulent les pannes : couper l'écho UDP, fermer les connexions, refuser la version.
"""

from __future__ import annotations

import asyncio
import json
import socket
import time
from dataclasses import dataclass, field

from srs_gateway.protocol import GUID_LEN, MsgType, VoicePacket


@dataclass
class Received:
    at: float
    packet: VoicePacket


@dataclass
class FakeSrsServer:
    version: str = "2.4.1.0"
    udp_echo: bool = True
    version_mismatch: bool = False
    host: str = "127.0.0.1"
    port: int = 0
    messages: list[dict] = field(default_factory=list)
    voice: list[Received] = field(default_factory=list)
    udp_pings: int = 0
    connections: int = 0
    ignore_syncs: int = 0  # nombre de SYNC laissés sans réponse, comme SRS 2.4.1.0 en concurrence

    def __post_init__(self):
        self._server: asyncio.base_events.Server | None = None
        self._udp: asyncio.DatagramTransport | None = None
        self._writers: list[asyncio.StreamWriter] = []

    async def start(self) -> FakeSrsServer:
        loop = asyncio.get_running_loop()
        for _ in range(20):  # trouver un port libre à la fois en TCP et en UDP
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind((self.host, 0))
            port = sock.getsockname()[1]
            try:
                self._udp, _ = await loop.create_datagram_endpoint(
                    lambda: _Udp(self), local_addr=(self.host, port)
                )
            except OSError:
                sock.close()
                continue
            self.port = port
            self._server = await asyncio.start_server(self._handle, sock=sock)
            return self
        raise RuntimeError("aucun port libre")

    async def stop(self) -> None:
        self.drop_connections()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
        if self._udp is not None:
            self._udp.close()

    def drop_connections(self) -> None:
        for w in self._writers:
            w.close()
        self._writers.clear()

    def of_type(self, msg_type: MsgType) -> list[dict]:
        return [m for m in self.messages if m["MsgType"] == msg_type]

    async def wait_for(self, predicate, limit_s: float = 3.0) -> None:
        deadline = time.monotonic() + limit_s
        while not predicate():
            if time.monotonic() > deadline:
                raise AssertionError("condition non atteinte à temps")
            await asyncio.sleep(0.01)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        self._writers.append(writer)
        try:
            while line := await reader.readline():
                msg = json.loads(line)
                self.messages.append(msg)
                if msg["MsgType"] == MsgType.SYNC:
                    if self.ignore_syncs > 0:
                        self.ignore_syncs -= 1
                        continue
                    if self.version_mismatch:
                        reply = {"MsgType": int(MsgType.VERSION_MISMATCH), "Version": self.version}
                    else:
                        reply = {
                            "MsgType": int(MsgType.SYNC),
                            "Version": self.version,
                            "Clients": [],
                            "ServerSettings": {"COALITION_AUDIO_SECURITY": "False"},
                        }
                    writer.write((json.dumps(reply) + "\n").encode())
                    await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            writer.close()


class _Udp(asyncio.DatagramProtocol):
    def __init__(self, server: FakeSrsServer):
        self.server = server

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data: bytes, addr) -> None:
        if len(data) == GUID_LEN:
            self.server.udp_pings += 1
            if self.server.udp_echo:
                self.transport.sendto(data, addr)
        else:
            self.server.voice.append(Received(time.monotonic(), VoicePacket.decode(data)))

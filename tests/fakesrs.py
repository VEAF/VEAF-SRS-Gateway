"""Faux serveur SRS en mémoire : TCP et UDP sur le même port, comme le vrai.

Il répond au SYNC, renvoie le GUID reçu en UDP (mise en route), enregistre tout ce qu'il reçoit.
Des interrupteurs simulent les pannes : couper l'écho UDP, fermer les connexions, refuser la version.
Comme SRS, il envoie aux clients marqués `Gateway` tous les paquets voix qu'il reçoit des autres ;
`inject_voice` simule un pilote qui parle, `send_tcp` un message de l'annuaire.
"""

from __future__ import annotations

import asyncio
import json
import random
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
    directory: list[dict] = field(default_factory=list)  # `Clients` de la réponse SYNC
    gateway_guids: set[str] = field(default_factory=set)  # clients dont le SYNC porte `Gateway: true`
    udp_addrs: dict[str, tuple] = field(default_factory=dict)  # GUID → adresse UDP (vue au ping)

    def __post_init__(self):
        self._server: asyncio.base_events.Server | None = None
        self._udp: asyncio.DatagramTransport | None = None
        self._writers: list[asyncio.StreamWriter] = []

    async def start(self) -> FakeSrsServer:
        """Écoute sur un port libre à la fois en TCP et en UDP.

        Windows (Hyper-V, WSL) réserve des plages de ports en UDP seulement, par blocs de 100, et donne
        les ports éphémères TCP dans l'ordre : quand ce compteur traverse une plage réservée, tous les
        essais sur « le port TCP suivant » échouent en UDP. Après le premier essai, on tire donc le port
        au hasard dans la plage dynamique.
        """
        loop = asyncio.get_running_loop()
        error: OSError | None = None
        for attempt in range(200):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.bind((self.host, 0 if attempt == 0 else random.randrange(49152, 65536)))
                port = sock.getsockname()[1]
                self._udp, _ = await loop.create_datagram_endpoint(
                    lambda: _Udp(self), local_addr=(self.host, port)
                )
            except OSError as e:
                sock.close()
                error = e
                continue
            self.port = port
            self._server = await asyncio.start_server(self._handle, sock=sock)
            return self
        raise RuntimeError("aucun port libre à la fois en TCP et en UDP") from error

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
                    if msg.get("Client", {}).get("Gateway") is True:
                        self.gateway_guids.add(msg["Client"]["ClientGuid"])
                    if self.ignore_syncs > 0:
                        self.ignore_syncs -= 1
                        continue
                    if self.version_mismatch:
                        reply = {"MsgType": int(MsgType.VERSION_MISMATCH), "Version": self.version}
                    else:
                        reply = {
                            "MsgType": int(MsgType.SYNC),
                            "Version": self.version,
                            "Clients": self.directory,
                            "ServerSettings": {"COALITION_AUDIO_SECURITY": "False"},
                        }
                    writer.write((json.dumps(reply) + "\n").encode())
                    await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            writer.close()

    def send_tcp(self, msg: dict) -> None:
        line = (json.dumps(msg) + "\n").encode()
        for w in self._writers:
            w.write(line)

    def relay(self, raw: bytes, sender_guid: str | None = None) -> int:
        """Envoie un paquet voix aux clients Gateway, sauf à son émetteur ; rend le nombre d'envois."""
        sent = 0
        for guid in self.gateway_guids:
            addr = self.udp_addrs.get(guid)
            if addr is not None and guid != sender_guid:
                self._udp.sendto(raw, addr)
                sent += 1
        return sent

    def inject_voice(self, packet: VoicePacket) -> int:
        """Un pilote parle : le paquet part vers les clients Gateway."""
        return self.relay(packet.encode(), packet.sender_guid)


class _Udp(asyncio.DatagramProtocol):
    def __init__(self, server: FakeSrsServer):
        self.server = server

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data: bytes, addr) -> None:
        if len(data) == GUID_LEN:
            self.server.udp_pings += 1
            self.server.udp_addrs[data.decode("ascii")] = addr
            if self.server.udp_echo:
                self.transport.sendto(data, addr)
        else:
            packet = VoicePacket.decode(data)
            self.server.voice.append(Received(time.monotonic(), packet))
            self.server.relay(data, packet.sender_guid)

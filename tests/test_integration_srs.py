"""Test d'intégration contre un vrai serveur SRS lancé en local.

Sauté sans `SRS_SERVER_EXE` (chemin de `SRS-Server-Commandline.exe` 2.4.1.0, voir spikes/README.md).
Le serveur tourne sur 127.0.0.1, sécurité par coalition activée, et s'arrête à la fin du test.
La synthèse utilise Piper si les voix sont là (`SRS_GATEWAY_VOICES_DIR` ou `./voices`), sinon un son de test.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import socket
import subprocess
import time
from pathlib import Path

import httpx
import numpy as np
import pytest
from conftest import tone

from srs_gateway.api import create_app
from srs_gateway.config import ApiClient, ChannelConfig, ServerConfig, Settings
from srs_gateway.gateway import Gateway
from srs_gateway.opus import Decoder
from srs_gateway.protocol import (
    GUID_LEN,
    Modulation,
    MsgType,
    VoicePacket,
    client_state,
    decode_message,
    encode_message,
    short_guid,
)
from srs_gateway.srs_client import Timing
from srs_gateway.tts import TtsEngine

pytestmark = pytest.mark.integration

SRS_EXE = os.environ.get("SRS_SERVER_EXE")
PORT = int(os.environ.get("SRS_TEST_PORT", "5998"))
KEY = "cle-integration-0123456789"
VOICES_DIR = Path(os.environ.get("SRS_GATEWAY_VOICES_DIR", "voices"))
# Plus lâche que FAST : un vrai serveur qui démarre met plus de 2 s à répondre à quatre connexions.
TIMING = Timing(
    connect_timeout_s=10.0,
    tcp_ping_interval_s=1.0,
    full_update_interval_s=3.0,
    udp_ping_interval_s=1.0,
    udp_timeout_s=5.0,
    backoff_initial_s=0.2,
    backoff_max_s=1.0,
)

if not SRS_EXE or not Path(SRS_EXE).is_file():
    pytest.skip("SRS_SERVER_EXE absent : test d'intégration sauté", allow_module_level=True)


def port_open(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.2)
        return s.connect_ex(("127.0.0.1", port)) == 0


@pytest.fixture(scope="module")
def srs_server(tmp_path_factory):
    if port_open(PORT):
        pytest.skip(f"port {PORT} déjà pris")
    workdir = tmp_path_factory.mktemp("srs")
    # Sans UPnP : le serveur de test ne demande rien au routeur (et démarre sans 10 à 20 s d'attente).
    (workdir / "server.cfg").write_text("[Server Settings]\nUPNP_ENABLED=false\n", encoding="utf-8")
    proc = subprocess.Popen(
        [SRS_EXE, "-p", str(PORT), "--serverBindIP", "127.0.0.1", "--coalitionSecurity", "true",
         "--testFrequencies", "108.0"],
        cwd=workdir, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )  # fmt: skip
    deadline = time.monotonic() + 60
    while not port_open(PORT):
        if proc.poll() is not None or time.monotonic() > deadline:
            proc.kill()
            pytest.fail("le serveur SRS local n'a pas démarré")
        time.sleep(0.2)
    yield PORT
    proc.terminate()  # seulement le serveur SRS de test lancé ci-dessus
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(10)
    if proc.poll() is None:
        proc.kill()


class Receiver(asyncio.DatagramProtocol):
    """Pilote simulé : client SRS normal, réglé sur des fréquences, qui garde ce qu'il entend."""

    def __init__(self, name: str, coalition: int, freqs_mhz: list[float]):
        self.guid = short_guid()
        self.state = client_state(self.guid, name, coalition)
        for i, f in enumerate(freqs_mhz, start=1):
            self.state["RadioInfo"]["radios"][i].update(freq=f * 1e6, modulation=int(Modulation.AM))
        self.packets: list[VoicePacket] = []
        self.directory: dict[str, dict] = {}
        self.names_seen: set[str] = set()
        self.ready = asyncio.Event()

    async def connect(self, port: int) -> None:
        self.reader, self.writer = await asyncio.open_connection("127.0.0.1", port, limit=4 * 1024 * 1024)
        self.writer.write(encode_message(MsgType.SYNC, self.state))
        self._task = asyncio.create_task(self._read())
        loop = asyncio.get_running_loop()
        self.transport, _ = await loop.create_datagram_endpoint(lambda: self, remote_addr=("127.0.0.1", port))
        for _ in range(50):
            self.transport.sendto(self.guid.encode())
            if self.ready.is_set():
                return
            await asyncio.sleep(0.1)
        raise AssertionError("mise en route UDP du récepteur impossible")

    async def _read(self):
        while line := await self.reader.readline():
            msg = decode_message(line)
            for c in [msg.get("Client")] + (msg.get("Clients") or []):
                if c and c.get("ClientGuid"):
                    self.directory.setdefault(c["ClientGuid"], {}).update(c)
                    if c.get("Name"):
                        self.names_seen.add(c["Name"])

    def datagram_received(self, data, addr):
        if len(data) == GUID_LEN:
            self.ready.set()
        else:
            self.packets.append(VoicePacket.decode(data))

    async def close(self):
        self._task.cancel()
        self.writer.close()
        self.transport.close()


class ToneTts:
    def resolve(self, voice):
        return voice or "tone"

    async def synthesize(self, text, voice):
        return tone(1.0 + len(text) / 100, 440)

    def close(self):
        pass


@pytest.fixture
async def stack(srs_server, opus_lib, tmp_path):
    settings = Settings(
        clients=(ApiClient("bot", KEY),),
        servers=[ServerConfig(srs_server, "127.0.0.1")],
        channels=[ChannelConfig("missions", "VEAF Missions", 3), ChannelConfig("atc", "VEAF ATC", 1)],
    )
    if (VOICES_DIR / "en_GB-cori-medium.onnx").is_file():
        tts = TtsEngine(VOICES_DIR, ["en_GB-cori-medium", "fr_FR-siwis-medium"], "en_GB-cori-medium", 1, None)
    else:
        tts = ToneTts()
    gateway = Gateway(settings, tts, opus_lib, timing=TIMING)
    await gateway.start()
    for conn in gateway.links[srs_server].connections:
        await conn.wait_connected(10)
    blue = Receiver("Test bleu", 2, [251.0, 124.0])
    red = Receiver("Test rouge", 1, [251.0])
    await blue.connect(srs_server)
    await red.connect(srs_server)
    app = create_app(gateway)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw") as client:
        yield client, gateway, blue, red, srs_server
    await blue.close()
    await red.close()
    await gateway.close()


async def wait_idle(gateway, port):
    async with asyncio.timeout(60):
        while gateway.links[port].transmitter.pending():
            await asyncio.sleep(0.05)
    await asyncio.sleep(0.5)  # derniers paquets en vol


def contiguous(numbers: list[int]) -> bool:
    return numbers == list(range(numbers[0], numbers[0] + len(numbers)))


def missing(numbers: list[int]) -> list[int]:
    return sorted(set(range(numbers[0], numbers[-1] + 1)) - set(numbers))


H = {"X-API-Key": KEY}


async def test_say_heard_by_same_coalition_only(stack, opus_lib):
    client, gateway, blue, red, port = stack
    r = await client.get("/health", headers=H)
    health = r.json()["servers"][0]
    assert health["connected"] is True and health["srs_version"] == "2.4.1.0"
    assert health["connections_up"] == health["connections_total"] == 4

    body = {"srs_port": port, "frequencies": [251.0], "modulations": ["AM"], "coalition": 2,
            "name": "ATIS Integration",
            "text": "Kobuleti information Alpha, runway two six in use."}  # fmt: skip
    r = await client.post("/say", json=body, headers=H)
    assert r.status_code == 202, r.text
    await wait_idle(gateway, port)

    guids = {c.guid for c in gateway.links[port].connections}
    heard = [p for p in blue.packets if p.sender_guid in guids]
    sent = gateway.links[port].transmitter.sent_frames
    assert sent > 25 and len(heard) == sent, (len(heard), sent)
    assert len({p.sender_guid for p in heard}) == 1
    assert not [p for p in red.packets if p.sender_guid in guids]  # sécurité par coalition
    sender = heard[0].sender_guid
    assert blue.directory[sender]["Name"].startswith("VEAF Missions ")
    assert "ATIS Integration" not in blue.names_seen  # `name` ne renomme pas la connexion
    assert blue.directory[sender]["Coalition"] == 0  # revenu au repos
    numbers = [p.packet_number for p in heard]
    assert contiguous(numbers), missing(numbers)
    dec = Decoder(opus_lib)
    pcm = np.concatenate([dec.decode(p.audio) for p in heard])
    assert np.sqrt(np.mean(pcm.astype(np.float64) ** 2)) > 300


async def test_parallel_frequencies_and_shared_frequency_in_series(stack):
    """251 et 124 partent en même temps ; un message du canal atc sur 251 attend la fin de celui de 251."""
    client, gateway, blue, red, port = stack
    guids = {c.guid for c in gateway.links[port].connections}
    start = len(blue.packets)
    requests = (
        (251.0, "missions", "First message on two five one."),
        (124.0, "missions", "Second message on one two four."),
        (251.0, "atc", "Tower message on two five one."),
    )
    for freq, channel, text in requests:
        body = {"srs_port": port, "frequencies": [freq], "coalition": 2, "text": text, "channel": channel}
        assert (await client.post("/say", json=body, headers=H)).status_code == 202
    await wait_idle(gateway, port)
    heard = [p for p in blue.packets[start:] if p.sender_guid in guids]
    senders = {}
    for p in heard:
        senders.setdefault(p.sender_guid, []).append(p)
    assert len(senders) == 3
    for packets in senders.values():
        assert len({p.frequencies for p in packets}) == 1  # un émetteur, une fréquence
        assert contiguous([p.packet_number for p in packets])
    # Ordre de réception chez le pilote : les deux émissions sur 251 ne se mêlent pas.
    on_251 = [p.sender_guid for p in heard if p.frequencies == (251e6,)]
    first = on_251[0]
    switch = next(i for i, g in enumerate(on_251) if g != first)
    assert set(on_251[:switch]) == {first} and first not in on_251[switch:]
    # Et 124 a parlé pendant le premier message sur 251.
    index_124 = [i for i, p in enumerate(heard) if p.frequencies == (124e6,)]
    index_251_first = [i for i, p in enumerate(heard) if p.sender_guid == first]
    assert index_124[0] < index_251_first[-1]


async def talk(pilot: Receiver, freq_mhz: float, packets: int) -> None:
    """Le pilote parle : des paquets voix toutes les 40 ms, comme un client SRS."""
    for i in range(packets):
        pkt = VoicePacket(b"\xfc\xff\xfe", (freq_mhz * 1e6,), (int(Modulation.AM),), (0,), 1, i, 0,
                          pilot.guid, pilot.guid)  # fmt: skip
        pilot.transport.sendto(pkt.encode())
        await asyncio.sleep(0.04)


async def test_reception_hears_every_coalition_but_not_itself(stack):
    """La connexion Gateway entend bleus et rouges, ignore la passerelle, et n'est qu'un spectateur."""
    client, gateway, blue, red, port = stack
    rx = gateway.links[port].receiver
    await rx.conn.wait_connected(10)
    # Vue d'un pilote : un client de plus, spectateur, sans radio, avec le drapeau Gateway.
    async with asyncio.timeout(5):
        while rx.conn.guid not in blue.directory:
            await asyncio.sleep(0.05)
    seen = blue.directory[rx.conn.guid]
    assert seen["Name"] == "VEAF Écoute" and seen["Coalition"] == 0 and seen.get("Gateway") is True
    sub = rx.subscribe([251e6])
    async with asyncio.timeout(5):
        while blue.guid not in rx.directory or red.guid not in rx.directory:
            await asyncio.sleep(0.05)

    body = {"srs_port": port, "frequencies": [251.0], "coalition": 2, "text": "Gateway message."}
    assert (await client.post("/say", json=body, headers=H)).status_code == 202
    await asyncio.gather(talk(blue, 251.0, 10), talk(red, 124.0, 8))
    await wait_idle(gateway, port)

    r = await client.get("/activity", params={"srs_port": port}, headers=H)
    server = r.json()["servers"][0]
    assert server["connected"] is True and server["active"] == []
    got = {(t["sender"], t["frequency_mhz"], t["coalition"], t["packets"]) for t in server["history"]}
    assert got == {("Test bleu", 251.0, 2, 10), ("Test rouge", 124.0, 1, 8)}
    assert server["stats"]["own"] == gateway.links[port].transmitter.sent_frames > 0
    heard = []
    while (h := sub.get_nowait()) is not None:
        heard.append(h)
    assert [h.packet_number for h in heard] == list(range(10)) and {h.sender_name for h in heard} == {
        "Test bleu"
    }
    sub.close()

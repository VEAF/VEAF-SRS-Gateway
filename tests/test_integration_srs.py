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
from conftest import FAST, tone

from srs_gateway.api import create_app
from srs_gateway.config import ServerConfig, Settings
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
from srs_gateway.tts import TtsEngine

pytestmark = pytest.mark.integration

SRS_EXE = os.environ.get("SRS_SERVER_EXE")
PORT = int(os.environ.get("SRS_TEST_PORT", "5998"))
KEY = "cle-integration-0123456789"
VOICES_DIR = Path(os.environ.get("SRS_GATEWAY_VOICES_DIR", "voices"))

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
    proc = subprocess.Popen(
        [SRS_EXE, "-p", str(PORT), "--serverBindIP", "127.0.0.1", "--coalitionSecurity", "true",
         "--testFrequencies", "108.0"],
        cwd=workdir, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )  # fmt: skip
    deadline = time.monotonic() + 20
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
    settings = Settings(api_key=KEY, servers=[ServerConfig(srs_server, "127.0.0.1")])
    if (VOICES_DIR / "en_GB-cori-medium.onnx").is_file():
        tts = TtsEngine(VOICES_DIR, ["en_GB-cori-medium", "fr_FR-siwis-medium"], "en_GB-cori-medium", 1, None)
    else:
        tts = ToneTts()
    gateway = Gateway(settings, tts, opus_lib, timing=FAST)
    await gateway.start()
    await gateway.links[srs_server].conn.wait_connected(10)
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
        while gateway.links[port].transmitter.pending:
            await asyncio.sleep(0.05)
    await asyncio.sleep(0.5)  # derniers paquets en vol


async def test_say_heard_by_same_coalition_only(stack, opus_lib):
    client, gateway, blue, red, port = stack
    H = {"X-API-Key": KEY}
    r = await client.get("/health", headers=H)
    assert r.json()["servers"] == [{"srs_port": port, "connected": True, "srs_version": "2.4.1.0"}]

    body = {"srs_port": port, "frequencies": [251.0], "modulations": ["AM"], "coalition": 2,
            "name": "ATIS Integration",
            "text": "Kobuleti information Alpha, runway two six in use."}  # fmt: skip
    r = await client.post("/say", json=body, headers=H)
    assert r.status_code == 202, r.text
    await wait_idle(gateway, port)

    gw_guid = gateway.links[port].conn.guid
    heard = [p for p in blue.packets if p.sender_guid == gw_guid]
    sent = gateway.links[port].transmitter.sent_frames
    assert sent > 25 and len(heard) == sent, (len(heard), sent)
    assert not [p for p in red.packets if p.sender_guid == gw_guid]  # sécurité par coalition
    assert "ATIS Integration" in blue.names_seen
    assert blue.directory[gw_guid]["Name"] == "VEAF Passerelle"  # revenu au repos
    numbers = [p.packet_number for p in heard]
    assert numbers == list(range(numbers[0], numbers[0] + len(numbers)))
    dec = Decoder(opus_lib)
    pcm = np.concatenate([dec.decode(p.audio) for p in heard])
    assert np.sqrt(np.mean(pcm.astype(np.float64) ** 2)) > 300


async def test_two_frequencies_do_not_interleave(stack):
    client, gateway, blue, red, port = stack
    H = {"X-API-Key": KEY}
    gw_guid = gateway.links[port].conn.guid
    start = len(blue.packets)
    messages = ((251.0, "First message on two five one."), (124.0, "Second message on one two four."))
    for freq, text in messages:
        body = {"srs_port": port, "frequencies": [freq], "coalition": 2, "text": text}
        assert (await client.post("/say", json=body, headers=H)).status_code == 202
    await wait_idle(gateway, port)
    heard = [p for p in blue.packets[start:] if p.sender_guid == gw_guid]
    freqs = [p.frequencies[0] for p in heard]
    switch = freqs.index(124e6)
    assert set(freqs[:switch]) == {251e6} and set(freqs[switch:]) == {124e6}
    numbers = [p.packet_number for p in heard]
    assert numbers == sorted(numbers) and len(set(numbers)) == len(numbers)

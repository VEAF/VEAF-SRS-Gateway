"""API HTTP selon le contrat (docs/API.md) : clé, validation, codes de retour, mise en file."""

import asyncio
import json
import logging

import httpx
import pytest
from conftest import FAST, tone
from test_audio import make_file

from srs_gateway.api import create_app
from srs_gateway.audio import ffmpeg_path
from srs_gateway.config import ApiClient, ChannelConfig, Limits, ServerConfig, Settings
from srs_gateway.gateway import Gateway
from srs_gateway.protocol import MsgType
from srs_gateway.tts import VoiceError

KEY = "cle-de-test-0123456789"
SITE_KEY = "cle-du-site-9876543210"
VOICES = ["en_GB-cori-medium", "fr_FR-siwis-medium"]


class FakeTts:
    def __init__(self):
        self.calls: list[tuple[str, str]] = []

    def resolve(self, voice):
        name = voice or VOICES[0]
        if name not in VOICES:
            raise VoiceError(f"voix inconnue : {name}")
        return name

    async def synthesize(self, text, voice):
        self.calls.append((text, voice))
        return tone(0.2, 440)

    def close(self):
        pass


@pytest.fixture
async def setup(fake_srs, opus_lib):
    settings = Settings(
        clients=(ApiClient("bot", KEY), ApiClient("site", SITE_KEY)),
        servers=[ServerConfig(fake_srs.port, fake_srs.host), ServerConfig(5999, "127.0.0.1")],
        channels=[ChannelConfig("missions", "VEAF Missions", 2), ChannelConfig("atc", "VEAF ATC", 1)],
        limits=Limits(max_text_chars=200, max_file_bytes=200_000, max_frequencies=3, max_queue=3),
    )
    tts = FakeTts()
    gateway = Gateway(settings, tts, opus_lib, timing=FAST, settle_s=0.01)
    await gateway.start()
    for conn in gateway.links[fake_srs.port].connections:
        await conn.wait_connected(2)
    await gateway.links[fake_srs.port].receiver.conn.wait_connected(2)
    app = create_app(gateway)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw") as client:
        yield client, gateway, tts, fake_srs.port
    await gateway.close()


def say_body(port, **kw):
    body = {"srs_port": port, "frequencies": [251.0, 124.0], "modulations": ["AM", "AM"], "coalition": 2,
            "name": "ATIS Kobuleti", "text": "Information Alpha", "voice": None,
            "position": {"lat": 41.93, "lon": 41.86, "alt": 18}}  # fmt: skip
    body.update(kw)
    return body


H = {"X-API-Key": KEY}


async def test_say_accepted(setup):
    client, gateway, tts, port = setup
    r = await client.post("/say", json=say_body(port), headers=H)
    assert r.status_code == 202, r.text
    data = r.json()
    assert set(data) == {"id", "queued"} and data["queued"] == 0 and data["id"]
    r2 = await client.post("/say", json=say_body(port, text="Deux"), headers=H)
    assert r2.json()["queued"] == 1
    assert r2.json()["id"] != data["id"]


async def test_say_uses_requested_voice(setup):
    client, gateway, tts, port = setup
    r = await client.post("/say", json=say_body(port, voice="fr_FR-siwis-medium"), headers=H)
    assert r.status_code == 202
    link = gateway.links[port]
    async with asyncio.timeout(3):
        while link.transmitter.pending():
            await asyncio.sleep(0.01)
    assert tts.calls == [("Information Alpha", "fr_FR-siwis-medium")]


@pytest.mark.parametrize("headers", [{}, {"X-API-Key": "mauvaise-cle-0000000"}, {"X-API-Key": ""}])
async def test_key_required(setup, headers):
    client, _, _, port = setup
    for method, url, kw in [("POST", "/say", {"json": say_body(port)}), ("GET", "/health", {})]:
        r = await client.request(method, url, headers=headers, **kw)
        assert r.status_code == 401


async def test_each_client_is_named_in_the_logs(setup, caplog):
    """Chaque clé désigne son client : son nom suit le message jusqu'à la ligne « Émission »."""
    client, gateway, _, port = setup
    caplog.set_level(logging.INFO, logger="srs_gateway")
    for key in (KEY, SITE_KEY):
        r = await client.post("/say", json=say_body(port), headers={"X-API-Key": key})
        assert r.status_code == 202, r.text
    link = gateway.links[port]
    async with asyncio.timeout(3):
        while link.transmitter.pending():
            await asyncio.sleep(0.01)
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Émission")]
    assert sorted(line.split()[4] for line in lines) == ["bot", "site"]
    assert all(KEY not in r.getMessage() and SITE_KEY not in r.getMessage() for r in caplog.records)


async def test_refusal_is_logged_without_the_key(setup, caplog):
    client, _, _, port = setup
    bad = "mauvaise-cle-0000000"
    r = await client.post(
        "/say", json=say_body(port), headers={"X-API-Key": bad, "X-Forwarded-For": "203.0.113.7, 10.0.0.1"}
    )
    assert r.status_code == 401
    r = await client.get("/health")
    assert r.status_code == 401
    refusals = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Refus 401")]
    assert refusals == [
        "Refus 401 POST /say depuis 10.0.0.1 (via 127.0.0.1), client inconnu : clé fausse",
        "Refus 401 GET /health depuis 127.0.0.1, client inconnu : pas de clé",
    ]
    assert all(bad not in m for m in refusals)


async def test_key_checked_before_body(setup):
    client, _, _, _ = setup
    r = await client.post("/say", content=b"pas du json", headers={"Content-Type": "application/json"})
    assert r.status_code == 401


@pytest.mark.parametrize(
    "change",
    [
        {"frequencies": []},
        {"frequencies": "251.0"},
        {"frequencies": [-1.0]},
        {"modulations": ["AM", "FM", "AM"]},
        {"modulations": ["SSB"]},
        {"coalition": 3},
        {"position": {"lat": 100, "lon": 0}},
        {"text": "   "},
        {"voice": "../../etc/passwd"},
        {"voice": "de_DE-thorsten-medium"},
        {"srs_port": "abc"},
        {"name": "x" * 65},
        {"frequencies": [251.0, 124.0, 30.0, 40.0], "modulations": ["AM"]},
    ],
)
async def test_say_invalid_is_400(setup, change):
    client, _, _, port = setup
    r = await client.post("/say", json=say_body(port, **change), headers=H)
    assert r.status_code == 400, (change, r.text)
    assert "detail" in r.json()


async def test_say_malformed_json_is_400(setup):
    client, _, _, _ = setup
    r = await client.post("/say", content=b"{", headers={**H, "Content-Type": "application/json"})
    assert r.status_code == 400


async def test_400_does_not_echo_text(setup):
    client, _, _, port = setup
    r = await client.post("/say", json=say_body(port, coalition=9, text="SECRET-F10"), headers=H)
    assert r.status_code == 400 and "SECRET-F10" not in r.text


async def test_single_modulation_applies_to_all(setup):
    client, _, _, port = setup
    r = await client.post("/say", json=say_body(port, modulations=["fm"]), headers=H)
    assert r.status_code == 202


async def test_optional_fields_absent(setup):
    client, _, _, port = setup
    body = {"srs_port": port, "frequencies": [251.0], "text": "Bonjour"}
    r = await client.post("/say", json=body, headers=H)
    assert r.status_code == 202


async def test_text_too_long_is_413(setup):
    client, _, _, port = setup
    r = await client.post("/say", json=say_body(port, text="a" * 201), headers=H)
    assert r.status_code == 413
    r = await client.post("/say", json=say_body(port, text="a" * 100_000), headers=H)
    assert r.status_code == 413


async def test_unknown_port_is_404(setup):
    client, _, _, _ = setup
    r = await client.post("/say", json=say_body(1234), headers=H)
    assert r.status_code == 404


async def test_disconnected_server_is_503(setup):
    client, _, _, _ = setup
    r = await client.post("/say", json=say_body(5999), headers=H)  # configuré, mais rien n'écoute
    assert r.status_code == 503


async def test_health(setup):
    client, _, _, port = setup
    r = await client.get("/health", headers=H)
    assert r.status_code == 200
    servers = {s["srs_port"]: s for s in r.json()["servers"]}
    assert servers[port] == {
        "srs_port": port,
        "connected": True,
        "srs_version": "2.4.1.0",
        "connections_up": 3,
        "connections_total": 3,
        "receiving": True,
        "web_sessions": 0,
    }
    assert servers[5999]["connected"] is False
    assert servers[5999]["receiving"] is False


def meta(port, **kw):
    body = say_body(port, **kw)
    body.pop("text")
    body.pop("voice")
    return json.dumps(body)


needs_ffmpeg = pytest.mark.skipif(ffmpeg_path() is None, reason="ffmpeg absent")


@needs_ffmpeg
async def test_play_accepted(setup):
    client, gateway, _, port = setup
    files = {"file": ("annonce.ogg", make_file("ogg", 0.5), "audio/ogg")}
    r = await client.post("/play", data={"meta": meta(port)}, files=files, headers=H)
    assert r.status_code == 202, r.text
    assert r.json()["queued"] == 0


async def test_play_bad_file_is_400(setup):
    client, _, _, port = setup
    files = {"file": ("x.wav", b"RIFF0000WAVEfmt ", "audio/wav")}
    r = await client.post("/play", data={"meta": meta(port)}, files=files, headers=H)
    assert r.status_code == 400


async def test_play_missing_parts_is_400(setup):
    client, _, _, port = setup
    r = await client.post("/play", data={"meta": meta(port)}, headers=H)
    assert r.status_code == 400
    r = await client.post("/play", files={"file": ("a.ogg", b"OggS", "audio/ogg")}, headers=H)
    assert r.status_code == 400
    r = await client.post(
        "/play", data={"meta": "{"}, files={"file": ("a.ogg", b"OggS", "audio/ogg")}, headers=H
    )
    assert r.status_code == 400


async def test_play_too_big_is_413(setup):
    client, _, _, port = setup
    files = {"file": ("gros.ogg", b"OggS" + bytes(300_000), "audio/ogg")}
    r = await client.post("/play", data={"meta": meta(port)}, files=files, headers=H)
    assert r.status_code == 413


async def test_play_unknown_port_and_disconnected(setup):
    client, _, _, _ = setup
    files = {"file": ("a.ogg", b"OggS" + bytes(100), "audio/ogg")}
    r = await client.post("/play", data={"meta": meta(1234)}, files=files, headers=H)
    assert r.status_code == 404
    r = await client.post("/play", data={"meta": meta(5999)}, files=files, headers=H)
    assert r.status_code == 503


async def test_control_characters_are_cleaned(setup, fake_srs):
    client, gateway, tts, port = setup
    r = await client.post("/say", json=say_body(port, text="ligne 1\nligne 2\x00", name="A\r\nB"), headers=H)
    assert r.status_code == 202
    async with asyncio.timeout(3):
        while gateway.links[port].transmitter.pending():
            await asyncio.sleep(0.01)
    assert tts.calls[-1][0] == "ligne 1 ligne 2"
    names = {m["Client"]["Name"] for m in fake_srs.of_type(MsgType.RADIO_UPDATE)}
    assert names <= {"VEAF Missions 1", "VEAF Missions 2", "VEAF ATC"}  # `name` ne renomme rien


async def test_channel_field(setup):
    client, gateway, _, port = setup
    r = await client.post("/say", json=say_body(port, channel="atc"), headers=H)
    assert r.status_code == 202
    r = await client.post("/say", json=say_body(port, channel="web"), headers=H)
    assert r.status_code == 400 and "canal" in r.text


async def test_queue_full_is_429(setup):
    client, gateway, _, port = setup
    codes = [
        (await client.post("/say", json=say_body(port, channel="atc"), headers=H)).status_code
        for _ in range(4)
    ]
    assert codes == [202, 202, 202, 429]
    r = await client.post("/say", json=say_body(port, channel="atc"), headers=H)
    assert r.status_code == 429 and "detail" in r.json()
    r = await client.post("/say", json=say_body(port), headers=H)  # l'autre canal n'est pas plein
    assert r.status_code == 202


async def test_activity(setup, fake_srs):
    """Une transmission d'un pilote : en cours, puis dans l'historique ; la passerelle n'y figure pas."""
    from srs_gateway.protocol import UNIT_ID, VoicePacket, short_guid

    client, gateway, _, port = setup
    rx = gateway.links[port].receiver
    pilot = short_guid()
    fake_srs.send_tcp({"MsgType": int(MsgType.RADIO_UPDATE), "Client": {"ClientGuid": pilot, "Name": "Zip",
                                                                         "Coalition": 2}})  # fmt: skip
    await fake_srs.wait_for(lambda: pilot in rx.directory)
    r = await client.post("/say", json=say_body(port), headers=H)  # émission de la passerelle : ignorée
    assert r.status_code == 202
    for i in range(3):
        fake_srs.inject_voice(VoicePacket(b"op", (251e6,), (0,), (0,), UNIT_ID, i, 0, pilot, pilot))
    await fake_srs.wait_for(lambda: rx.active() and rx.active()[0].packets == 3)
    r = await client.get("/activity", headers=H)
    assert r.status_code == 200
    servers = {s["srs_port"]: s for s in r.json()["servers"]}
    now = servers[port]
    assert now["reception"] is True and now["connected"] is True
    assert now["busy_frequencies_mhz"] == [251.0]
    [tx] = now["active"]
    assert tx["sender"] == "Zip" and tx["coalition"] == 2 and tx["ended_at"] is None
    assert servers[5999]["connected"] is False and servers[5999]["active"] == []
    await fake_srs.wait_for(lambda: not rx.active(), 2)
    await fake_srs.wait_for(lambda: gateway.links[port].transmitter.pending() == 0, 5)
    r = await client.get("/activity", params={"srs_port": port}, headers=H)
    [only] = r.json()["servers"]
    assert only["active"] == [] and [t["sender"] for t in only["history"]] == ["Zip"]
    assert only["stats"]["own"] > 0  # les trames de /say sont revenues, et ont été ignorées
    assert (await client.get("/activity", params={"srs_port": 1}, headers=H)).status_code == 404
    assert (await client.get("/activity")).status_code == 401


async def test_activity_reception_off(fake_srs, opus_lib):
    settings = Settings(clients=(ApiClient("bot", KEY),), servers=[ServerConfig(fake_srs.port, fake_srs.host,
                                                                                 receive=False)])  # fmt: skip
    gateway = Gateway(settings, FakeTts(), opus_lib, timing=FAST)
    assert gateway.links[fake_srs.port].receiver is None
    app = create_app(gateway)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw") as client:
        r = await client.get("/activity", headers=H)
    assert r.json() == {"servers": [{"srs_port": fake_srs.port, "reception": False}]}


async def test_transponders(setup, fake_srs):
    """Le transpondeur qu'un pilote règle dans SRS, servi avec l'identifiant d'objet DCS de son avion."""
    from srs_gateway.protocol import short_guid

    client, gateway, _, port = setup
    rx = gateway.links[port].receiver
    pilot = short_guid()
    iff = {"control": 1, "mic": -1, "mode1": -1, "mode2": -1, "mode3": 4201, "mode4": False, "status": 2}
    radio_info = {"iff": iff, "radios": [], "unit": "F-16C_50", "unitId": 16777729}
    sent = {"ClientGuid": pilot, "Name": "Zip", "Coalition": 2, "RadioInfo": radio_info}
    fake_srs.send_tcp({"MsgType": int(MsgType.RADIO_UPDATE), "Client": sent})
    await fake_srs.wait_for(lambda: rx.transponders())
    r = await client.get("/transponders", params={"srs_port": port}, headers=H)
    assert r.status_code == 200
    assert r.json() == {
        "srs_port": port,
        "reception": True,
        "connected": True,
        "transponders": [
            {"unit_id": 16777729, "unit": "F-16C_50", "names": ["Zip"], "coalition": 2, "mode1": None,
             "mode2": None, "mode3": "4201", "mode4": False, "ident": True},
        ],
    }  # fmt: skip
    assert (await client.get("/transponders", params={"srs_port": 1}, headers=H)).status_code == 404
    assert (await client.get("/transponders", params={"srs_port": port})).status_code == 401


async def test_transponders_reception_off(fake_srs, opus_lib):
    settings = Settings(clients=(ApiClient("bot", KEY),), servers=[ServerConfig(fake_srs.port, fake_srs.host,
                                                                                 receive=False)])  # fmt: skip
    gateway = Gateway(settings, FakeTts(), opus_lib, timing=FAST)
    app = create_app(gateway)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw") as client:
        r = await client.get("/transponders", params={"srs_port": fake_srs.port}, headers=H)
    assert r.json() == {"srs_port": fake_srs.port, "reception": False, "transponders": []}

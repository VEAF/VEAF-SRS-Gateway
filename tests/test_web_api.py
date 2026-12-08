"""Client web par HTTP (tickets, kick, sessions), puis par un vrai WebSocket servi par uvicorn."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
import uvicorn
import websockets
from conftest import FAST
from test_api import FakeTts

from srs_gateway.api import create_app
from srs_gateway.config import ApiClient, ServerConfig, Settings, WebConfig
from srs_gateway.gateway import Gateway
from srs_gateway.protocol import MsgType, VoicePacket, short_guid
from srs_gateway.web import (
    DOWN_GUARD_HEADER,
    DOWN_HEADER,
    FRAME_VOICE,
    FRAME_VOICE_MULTI,
    UP_HEADER,
    UP_MULTI_HEADER,
    uvicorn_log_config,
)

BOT_KEY = "cle-du-bot-0123456789"
SITE_KEY = "cle-du-site-9876543210"
SITE = {"X-API-Key": SITE_KEY}
PILOT = short_guid()


@pytest.fixture
async def stack(fake_srs, opus_lib):
    fake_srs.directory = [{"ClientGuid": PILOT, "Name": "Zip", "Coalition": 2}]
    settings = Settings(
        clients=(ApiClient("bot", BOT_KEY), ApiClient("site", SITE_KEY)),
        servers=[ServerConfig(fake_srs.port, fake_srs.host), ServerConfig(5999, "127.0.0.1", receive=False)],
        web=WebConfig(max_sessions=2, max_sessions_per_server=1),
    )
    gateway = Gateway(settings, FakeTts(), opus_lib, timing=FAST, settle_s=0.01)
    gateway.web.declare_delay_s = 0.01
    gateway.web.redeclare_min_s = 0.0
    await gateway.start()
    await gateway.links[fake_srs.port].receiver.conn.wait_connected(2)
    app = create_app(gateway)
    config = uvicorn.Config(
        app, host="127.0.0.1", port=0, lifespan="off", log_level="warning", ws="websockets-sansio"
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    async with asyncio.timeout(5):
        while not server.started:
            await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
        yield client, gateway, fake_srs, f"ws://127.0.0.1:{port}"
    server.should_exit = True
    await task
    await gateway.close()


def body(port, **kw):
    return {"user": "42", "nickname": "Zip", "srs_port": port, "transmit": True, **kw}


async def get_ticket(client, port, **kw) -> str:
    r = await client.post("/web/tickets", json=body(port, **kw), headers=SITE)
    assert r.status_code == 201, r.text
    return r.json()["ticket"]


async def open_ws(ws_url: str, token: str | None):
    """Ouvre le WebSocket et envoie le ticket en premier message (jamais dans l'URL)."""
    ws = await websockets.connect(f"{ws_url}/web/ws")
    if token is not None:
        await ws.send(json.dumps({"type": "auth", "ticket": token}))
    return ws


async def recv_json(ws, kind: str) -> dict:
    async with asyncio.timeout(3):
        while True:
            msg = await ws.recv()
            if isinstance(msg, str) and json.loads(msg)["type"] == kind:
                return json.loads(msg)


async def recv_voice(ws) -> tuple[int, int, int, bytes]:
    async with asyncio.timeout(3):
        while True:
            msg = await ws.recv()
            if isinstance(msg, bytes):
                kind, mask, speaker, number = DOWN_HEADER.unpack_from(msg)
                assert kind == FRAME_VOICE
                return mask, speaker, number, msg[DOWN_HEADER.size :]


async def recv_frame(ws) -> bytes:
    async with asyncio.timeout(3):
        while True:
            msg = await ws.recv()
            if isinstance(msg, bytes):
                return msg


# --------------------------------------------------------------------------- HTTP


async def test_ticket_issued_to_site_only(stack):
    client, _, srs, _ = stack
    r = await client.post("/web/tickets", json=body(srs.port), headers=SITE)
    assert r.status_code == 201
    data = r.json()
    assert set(data) == {"ticket", "expires_in", "callsign"}
    assert data["callsign"] == "WEB Zip" and data["expires_in"] == 60 and len(data["ticket"]) >= 40
    r = await client.post("/web/tickets", json=body(srs.port), headers={"X-API-Key": BOT_KEY})
    assert r.status_code == 403
    r = await client.post("/web/tickets", json=body(srs.port))
    assert r.status_code == 401


@pytest.mark.parametrize(
    ("change", "status"),
    [
        ({"srs_port": 1234}, 404),
        ({"srs_port": 5999}, 503),
        ({"user": ""}, 400),
        ({"user": "a b"}, 400),
        ({"nickname": "   "}, 400),
        ({"tx_per_minute": -1}, 400),
    ],
)
async def test_ticket_refusals(stack, change, status):
    client, _, srs, _ = stack
    r = await client.post("/web/tickets", json={**body(srs.port), **change}, headers=SITE)
    assert r.status_code == status, r.text


async def test_kick_and_sessions_need_the_site(stack):
    client, _, srs, _ = stack
    r = await client.post("/web/kick", json={"user": "42"}, headers={"X-API-Key": BOT_KEY})
    assert r.status_code == 403
    r = await client.post("/web/kick", json={"user": "42"}, headers=SITE)
    assert r.json() == {"closed": 0}
    r = await client.get("/web/sessions", headers={"X-API-Key": BOT_KEY})
    assert r.status_code == 403
    r = await client.get("/web/sessions", headers=SITE)
    assert r.json() == {"sessions": [], "max_sessions": 2, "max_sessions_per_server": 1}


# --------------------------------------------------------------------------- WebSocket


async def test_websocket_end_to_end(stack):
    client, gateway, srs, ws_url = stack
    token = await get_ticket(client, srs.port)
    async with await open_ws(ws_url, token) as ws:
        hello = await recv_json(ws, "hello")
        assert hello["callsign"] == "WEB Zip" and hello["connected"] is True and hello["max_radios"] == 10
        assert hello["max_session_s"] == 7200
        await ws.send(json.dumps({"type": "tune", "coalition": 2, "radios": [{"freq_mhz": 251.0}]}))
        tuned = [{"freq_mhz": 251.0, "modulation": "AM", "guard_mhz": None}]
        assert (await recv_json(ws, "tuned"))["radios"] == tuned

        # Descente : un pilote parle sur 251.
        srs.inject_voice(VoicePacket(b"\x0bpilote", (251e6,), (0,), (0,), 1, 77, 0, PILOT, PILOT))
        assert (await recv_json(ws, "speaker"))["name"] == "Zip"
        assert await recv_voice(ws) == (1, 1, 77, b"\x0bpilote")

        # Montée : une trame du navigateur part au nom du client virtuel.
        await ws.send(UP_HEADER.pack(FRAME_VOICE, 0) + b"\x0bweb")
        await srs.wait_for(lambda: srs.voice)
        sent = srs.voice[0].packet
        assert sent.audio == b"\x0bweb" and sent.frequencies == (251e6,)
        session = gateway.web.sessions["42"]
        assert sent.origin_guid == session.guid

        r = await client.get("/web/sessions", headers=SITE)
        (info,) = r.json()["sessions"]
        assert info["callsign"] == "WEB Zip" and info["radios"] == tuned
        assert info["stats"]["down_packets"] == 1 and info["stats"]["up_packets"] == 1
        assert "ticket" not in json.dumps(info)

        # Le site coupe l'utilisateur (ban) : fermeture 4410.
        r = await client.post("/web/kick", json={"user": "42"}, headers=SITE)
        assert r.json() == {"closed": 1}
        with pytest.raises(websockets.ConnectionClosed) as e:
            async with asyncio.timeout(3):
                while True:
                    await ws.recv()
        assert e.value.rcvd.code == 4410
    await srs.wait_for(lambda: srs.of_type(MsgType.GATEWAY_CLIENT_DISCONNECT))
    assert gateway.web.count() == 0


async def test_websocket_bad_ticket_and_reuse(stack):
    client, gateway, srs, ws_url = stack
    gateway.web.auth_timeout_s = 0.3
    token = await get_ticket(client, srs.port)
    first_messages = (
        None,  # rien dans le délai
        "faux",  # pas du JSON
        json.dumps({"type": "tune", "radios": []}),  # pas l'authentification
        json.dumps({"type": "auth", "ticket": "faux"}),  # ticket inconnu
    )
    for first in first_messages:
        async with websockets.connect(f"{ws_url}/web/ws?ticket={token}") as ws:  # l'URL ne compte plus
            if first is not None:
                await ws.send(first)
            assert "ticket" in (await recv_json(ws, "error"))["message"]
            with pytest.raises(websockets.ConnectionClosed) as e:
                await ws.recv()
            assert e.value.rcvd.code == 4401
    async with await open_ws(ws_url, token) as ws:
        await recv_json(ws, "hello")
        async with await open_ws(ws_url, token) as again:
            with pytest.raises(websockets.ConnectionClosed) as e:
                async with asyncio.timeout(3):
                    while True:
                        await again.recv()
            assert e.value.rcvd.code == 4401  # usage unique


async def test_websocket_closes_on_garbage_and_frees_the_place(stack):
    client, gateway, srs, ws_url = stack
    token = await get_ticket(client, srs.port)
    async with await open_ws(ws_url, token) as ws:
        await recv_json(ws, "hello")
        await ws.send(b"\x09")
        with pytest.raises(websockets.ConnectionClosed) as e:
            async with asyncio.timeout(3):
                while True:
                    await ws.recv()
        assert e.value.rcvd.code == 4400
    async with asyncio.timeout(3):
        while gateway.web.count():
            await asyncio.sleep(0.01)
    # Le navigateur qui part sans prévenir libère aussi sa place.
    token = await get_ticket(client, srs.port)
    ws = await open_ws(ws_url, token)
    await recv_json(ws, "hello")
    assert gateway.web.count() == 1
    ws.transport.abort()
    async with asyncio.timeout(3):
        while gateway.web.count():
            await asyncio.sleep(0.01)
    assert gateway.links[srs.port].receiver.virtual_clients == 0


async def test_ticket_not_in_uvicorn_logs(stack, capsys):
    """Un uvicorn lancé comme `__main__` (journaux en INFO) n'écrit jamais le ticket ; un ancien client qui le
    mettrait encore dans l'URL est masqué par le filtre."""
    client, gateway, srs, _ = stack
    config = uvicorn.Config(
        create_app(gateway), host="127.0.0.1", port=0, lifespan="off", log_level="info",
        ws="websockets-sansio", log_config=uvicorn_log_config(),
    )  # fmt: skip
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    async with asyncio.timeout(5):
        while not server.started:
            await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    token = await get_ticket(client, srs.port)
    async with await open_ws(f"ws://127.0.0.1:{port}", token) as ws:
        await recv_json(ws, "hello")
    async with websockets.connect(f"ws://127.0.0.1:{port}/web/ws?ticket=ancien-client") as ws:
        await ws.send(json.dumps({"type": "auth", "ticket": "faux"}))
        await recv_json(ws, "error")
    server.should_exit = True
    await task
    err = capsys.readouterr().err
    assert '"WebSocket /web/ws" [accepted]' in err and "/web/ws?ticket=***" in err
    assert token not in err and "ancien-client" not in err


async def test_websocket_guard_watch_and_multi_transmission(stack):
    """Veille de garde et émission sur plusieurs radios, par le vrai WebSocket et le vrai UDP."""
    client, gateway, srs, ws_url = stack
    token = await get_ticket(client, srs.port)
    async with await open_ws(ws_url, token) as ws:
        hello = await recv_json(ws, "hello")
        assert hello["protocol"] == 2 and hello["max_tx_frequencies"] == 4
        radios = [{"freq_mhz": 251.0, "guard_mhz": 243.0}, {"freq_mhz": 30.0, "modulation": "FM"}]
        await ws.send(json.dumps({"type": "tune", "coalition": 2, "radios": radios}))
        assert (await recv_json(ws, "tuned"))["radios"][0]["guard_mhz"] == 243.0

        # Un pilote appelle sur la garde : la radio 1 l'entend sur sa veille (trame de type 2).
        srs.inject_voice(VoicePacket(b"\x0bmayday", (243e6,), (0,), (0,), 1, 5, 0, PILOT, PILOT))
        frame = await recv_frame(ws)
        kind, mask, guard, _, number = DOWN_GUARD_HEADER.unpack_from(frame)
        assert (kind, mask, guard, number) == (FRAME_VOICE_MULTI, 0b01, 0b01, 5)
        assert frame[DOWN_GUARD_HEADER.size :] == b"\x0bmayday"

        # Les deux radios à la fois : un seul paquet SRS, deux segments.
        await ws.send(UP_MULTI_HEADER.pack(FRAME_VOICE_MULTI, 0b11, 0) + b"\x0bweb")
        await srs.wait_for(lambda: srs.voice)
        sent = srs.voice[0].packet
        assert sent.frequencies == (251e6, 30e6) and sent.modulations == (0, 1)

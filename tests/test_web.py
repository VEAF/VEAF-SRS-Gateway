"""Client web (étape c) : tickets, sessions, clients virtuels, relais descendant et montant.

Contre le faux serveur SRS de `fakesrs.py` : il relaie aux clients Gateway tout paquet voix qu'il reçoit,
sauf à son émetteur ; la connexion d'écoute de la passerelle entend donc aussi les clients virtuels.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from conftest import FAST

from srs_gateway.config import WebConfig
from srs_gateway.protocol import Modulation, MsgType, VoicePacket, short_guid
from srs_gateway.receiver import ServerReceiver
from srs_gateway.web import (
    CLOSE_KICKED,
    CLOSE_REPLACED,
    DOWN_GUARD_HEADER,
    DOWN_HEADER,
    FRAME_VOICE,
    FRAME_VOICE_MULTI,
    PILOTS_MIN_INTERVAL_S,
    UP_HEADER,
    UP_MULTI_HEADER,
    TicketFilter,
    TicketStore,
    WebError,
    WebHub,
    read_ticket,
    run_session,
)

PILOT = short_guid()
F251 = 251_000_000.0
F243 = 243_000_000.0


class FakeSocket:
    def __init__(self):
        self.texts: list[dict] = []
        self.frames: list[bytes] = []
        self.closed: tuple[int, str | None] | None = None

    async def send_text(self, data: str) -> None:
        self.texts.append(json.loads(data))

    async def send_bytes(self, data: bytes) -> None:
        self.frames.append(data)

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        self.closed = (code, reason)

    def of(self, kind: str) -> list[dict]:
        return [t for t in self.texts if t["type"] == kind]

    def voice(self) -> list[tuple[int, int, int, bytes]]:
        out = []
        for f in self.frames:
            kind, mask, speaker, number = DOWN_HEADER.unpack_from(f)
            assert kind == FRAME_VOICE
            out.append((mask, speaker, number, f[DOWN_HEADER.size :]))
        return out

    def voice_guard(self) -> list[tuple[int, int, int]]:
        """(type, masque, masque garde) de chaque trame, types 1 et 2."""
        out = []
        for f in self.frames:
            if f[0] == FRAME_VOICE_MULTI:
                _, mask, guard, _, _ = DOWN_GUARD_HEADER.unpack_from(f)
                out.append((2, mask, guard))
            else:
                out.append((1, DOWN_HEADER.unpack_from(f)[1], 0))
        return out


@pytest.fixture
async def hub(fake_srs):
    fake_srs.directory = [{"ClientGuid": PILOT, "Name": "Zip", "Coalition": 2}]
    rx = ServerReceiver(fake_srs.port, fake_srs.host, "VEAF Écoute", timing=FAST)
    rx.start()
    await rx.conn.wait_connected(2)
    h = WebHub(WebConfig(max_sessions=3, max_sessions_per_server=2), {fake_srs.port: rx, 5999: None})
    h.declare_delay_s = 0.01
    h.redeclare_min_s = 0.0
    yield h, rx, fake_srs
    await h.close()
    await rx.close()


def ticket(h: WebHub, port: int, user="42", nickname="Zip", transmit=True, guard=False, tx_per_minute=0):
    token, _ = h.issue_ticket(
        user=user, nickname=nickname, srs_port=port, transmit=transmit, guard=guard,
        tx_per_minute=tx_per_minute, client="site",
    )  # fmt: skip
    return token


async def open_session(h, port, radios=((251.0, "AM"),), **kw):
    """`radios` : (MHz, modulation) ou (MHz, modulation, veille de garde en MHz)."""
    sock = FakeSocket()
    session = await h.open(ticket(h, port, **kw), sock)
    if radios is not None:
        tuned = [
            {"freq_mhz": r[0], "modulation": r[1], **({"guard_mhz": r[2]} if len(r) > 2 else {})}
            for r in radios
        ]
        await session.on_text(json.dumps({"type": "tune", "radios": tuned}))
    return session, sock


def pilot_packet(number=1, freqs=((F251, 0, 0),), origin=PILOT, sender=None, audio=b"\x0bopus"):
    return VoicePacket(
        audio, tuple(f for f, _, _ in freqs), tuple(m for _, m, _ in freqs), tuple(e for _, _, e in freqs),
        4242, number, 0, origin, sender or origin,
    )  # fmt: skip


async def until(predicate, limit=2.0):
    async with asyncio.timeout(limit):
        while not predicate():
            await asyncio.sleep(0.01)


async def pump_once(session):
    """Fait passer ce qui est en file vers le navigateur."""
    while (heard := session.subscription.get_nowait()) is not None:
        await session.relay(heard)


# --------------------------------------------------------------------------- tickets


def test_ticket_single_use_and_expiry():
    now = [100.0]
    store = TicketStore(60, clock=lambda: now[0])
    token, _ = store.issue(user="1", nickname="A", srs_port=1, transmit=False, guard=False, tx_per_minute=0,
                           client="site")  # fmt: skip
    assert store.consume(token).user == "1"
    assert store.consume(token) is None  # usage unique
    token, _ = store.issue(user="1", nickname="A", srs_port=1, transmit=False, guard=False, tx_per_minute=0,
                           client="site")  # fmt: skip
    now[0] += 61
    assert store.consume(token) is None  # périmé
    assert store.consume(None) is None and store.consume("") is None


def test_ticket_store_is_bounded():
    store = TicketStore(60, max_pending=3)
    tokens = [
        store.issue(user=str(i), nickname="A", srs_port=1, transmit=False, guard=False, tx_per_minute=0,
                    client="site")[0]
        for i in range(5)
    ]  # fmt: skip
    assert len(store) == 3
    assert store.consume(tokens[0]) is None and store.consume(tokens[4]) is not None


async def test_ticket_refusals(hub):
    h, _, srs = hub
    with pytest.raises(WebError) as e:
        ticket(h, 1234)
    assert e.value.status == 404
    with pytest.raises(WebError) as e:
        ticket(h, 5999)  # réception coupée sur ce serveur
    assert e.value.status == 503
    with pytest.raises(WebError) as e:
        ticket(h, srs.port, user="pas d'espace")
    assert e.value.status == 400
    with pytest.raises(WebError) as e:
        ticket(h, srs.port, nickname=" \x00 ")
    assert e.value.status == 400


async def test_nickname_cleaned_and_bounded(hub):
    h, _, srs = hub
    _, t = h.issue_ticket(user="1", nickname="Zip\nevil" + "x" * 100, srs_port=srs.port, transmit=False,
                          guard=False, tx_per_minute=0, client="site")  # fmt: skip
    assert "\n" not in t.nickname and len("WEB " + t.nickname) == 64


async def test_capacity_per_server_and_total(hub):
    h, _, srs = hub
    await open_session(h, srs.port, user="1")
    await open_session(h, srs.port, user="2")
    with pytest.raises(WebError) as e:
        ticket(h, srs.port, user="3")
    assert e.value.status == 429
    ticket(h, srs.port, user="2")  # remplacer sa propre session ne compte pas


async def test_bad_ticket_refused(hub):
    h, _, _ = hub
    with pytest.raises(WebError) as e:
        await h.open("faux", FakeSocket())
    assert e.value.status == 401 and e.value.close_code == 4401


# --------------------------------------------------------------------------- client virtuel


async def test_virtual_client_declared_then_redeclared_with_radios(hub):
    h, rx, srs = hub
    session, sock = await open_session(h, srs.port, radios=None)
    hello = sock.of("hello")[0]
    assert hello["callsign"] == "WEB Zip" and hello["transmit"] is True and hello["connected"] is True
    await srs.wait_for(lambda: srs.of_type(MsgType.GATEWAY_CLIENT_FULL_UPDATE))
    full = srs.of_type(MsgType.GATEWAY_CLIENT_FULL_UPDATE)
    assert len(full) == 1
    client = full[0]["Client"]
    assert client["ClientGuid"] == session.guid and client["Name"] == "WEB Zip"
    assert client["GatewayClient"] is True and client["Coalition"] == 0
    assert all(r["modulation"] == int(Modulation.DISABLED) for r in client["RadioInfo"]["radios"])

    await session.on_text(json.dumps({"type": "tune", "coalition": 2, "radios": [
        {"freq_mhz": 251.0, "modulation": "AM"}, {"freq_mhz": 30.0, "modulation": "fm"}]}))  # fmt: skip
    assert sock.of("tuned")[-1]["radios"] == [
        {"freq_mhz": 251.0, "modulation": "AM", "guard_mhz": None},
        {"freq_mhz": 30.0, "modulation": "FM", "guard_mhz": None}]  # fmt: skip
    await srs.wait_for(lambda: len(srs.of_type(MsgType.GATEWAY_CLIENT_FULL_UPDATE)) == 2)
    # SRS ne met pas à jour les radios d'un client virtuel connu : retrait, puis nouvelle déclaration.
    gone = srs.of_type(MsgType.GATEWAY_CLIENT_DISCONNECT)
    assert [m["Client"]["ClientGuid"] for m in gone] == [session.guid]
    assert "RadioInfo" not in gone[0]["Client"]
    client = srs.of_type(MsgType.GATEWAY_CLIENT_FULL_UPDATE)[-1]["Client"]
    radios = client["RadioInfo"]["radios"]
    assert client["Coalition"] == 2
    assert (radios[1]["freq"], radios[1]["modulation"]) == (F251, 0)
    assert (radios[2]["freq"], radios[2]["modulation"]) == (30e6, 1)
    assert radios[1]["secFreq"] == radios[2]["secFreq"] == 1.0  # pas de veille de garde
    assert radios[3]["modulation"] == int(Modulation.DISABLED)


async def test_tune_validation(hub):
    h, _, srs = hub
    session, sock = await open_session(h, srs.port)
    for bad in (
        {"type": "tune", "radios": [{"freq_mhz": 0}]},
        {"type": "tune", "radios": [{"freq_mhz": 251, "modulation": "SATCOM"}]},
        {"type": "tune", "radios": [{"freq_mhz": 251}] * 11},
        {"type": "tune", "radios": [], "coalition": 3},
        {"type": "tune"},
        {"type": "inconnu"},
    ):
        await session.on_text(json.dumps(bad))
    assert len(sock.of("error")) == 6
    assert [r.freq_hz for r in session.radios] == [F251]  # rien n'a changé
    with pytest.raises(WebError):
        await session.on_text("{pas du json")


async def test_virtual_clients_redeclared_after_reconnection(hub):
    h, rx, srs = hub
    session, _ = await open_session(h, srs.port)
    await srs.wait_for(lambda: len(srs.of_type(MsgType.GATEWAY_CLIENT_FULL_UPDATE)) == 2)
    srs.drop_connections()
    await srs.wait_for(lambda: len(srs.of_type(MsgType.GATEWAY_CLIENT_FULL_UPDATE)) == 3, 5)
    client = srs.of_type(MsgType.GATEWAY_CLIENT_FULL_UPDATE)[-1]["Client"]
    assert client["ClientGuid"] == session.guid and client["RadioInfo"]["radios"][1]["freq"] == F251


async def test_close_removes_virtual_client(hub):
    h, rx, srs = hub
    session, sock = await open_session(h, srs.port)
    assert h.count(srs.port) == 1 and rx.virtual_clients == 1
    assert await h.kick("42") == 1
    assert sock.closed[0] == CLOSE_KICKED
    assert h.count() == 0 and rx.virtual_clients == 0 and rx.subscriptions == 0
    await srs.wait_for(lambda: srs.of_type(MsgType.GATEWAY_CLIENT_DISCONNECT))
    assert await h.kick("42") == 0


async def test_second_session_replaces_first(hub):
    h, rx, srs = hub
    first, sock1 = await open_session(h, srs.port)
    second, sock2 = await open_session(h, srs.port)
    assert sock1.closed[0] == CLOSE_REPLACED and sock2.closed is None
    assert h.sessions == {"42": second} and rx.virtual_clients == 1


# --------------------------------------------------------------------------- descente


async def test_downlink_relays_tuned_frequencies_only(hub):
    h, rx, srs = hub
    session, sock = await open_session(h, srs.port, radios=((124.0, "AM"), (251.0, "AM")))
    srs.inject_voice(pilot_packet(1))  # 251 AM : radio 2 (bit 1)
    srs.inject_voice(pilot_packet(2, freqs=((F251, 1, 0),)))  # 251 FM : modulation différente
    srs.inject_voice(pilot_packet(3, freqs=((F251, 0, 5),)))  # chiffré
    srs.inject_voice(pilot_packet(4, freqs=((30e6, 0, 0),)))  # pas réglée
    srs.inject_voice(pilot_packet(5, freqs=((124e6, 0, 0), (F251, 0, 0))))  # les deux radios
    await until(lambda: rx.stats.packets >= 5)
    await pump_once(session)
    assert [(m, n, opus) for m, _, n, opus in sock.voice()] == [
        (0b10, 1, b"\x0bopus"), (0b11, 5, b"\x0bopus")]  # fmt: skip
    speaker = sock.of("speaker")
    assert speaker == [{"type": "speaker", "id": 1, "name": "Zip", "coalition": 2}]
    assert session.stats.down_packets == 2


async def test_downlink_dedups_relays_and_skips_own_voice(hub):
    h, rx, srs = hub
    session, sock = await open_session(h, srs.port)
    relay = short_guid()
    srs.inject_voice(pilot_packet(7))
    srs.inject_voice(pilot_packet(7, sender=relay))  # même paquet, retransmis par un relais
    srs.inject_voice(pilot_packet(8, origin=session.guid))  # sa propre voix revenue du serveur
    await until(lambda: rx.stats.packets >= 3)
    await pump_once(session)
    assert [n for _, _, n, _ in sock.voice()] == [7]


async def test_downlink_includes_gateway_tts(hub):
    """Un utilisateur web entend les messages TTS de la passerelle, comme un pilote."""
    h, rx, srs = hub
    tts_guid = short_guid()
    rx.own_guids.add(tts_guid)
    session, sock = await open_session(h, srs.port)
    srs.inject_voice(pilot_packet(1, origin=tts_guid))
    await until(lambda: rx.stats.packets >= 1)
    await pump_once(session)
    assert len(sock.voice()) == 1


async def test_speaker_names_updated(hub):
    h, rx, srs = hub
    session, sock = await open_session(h, srs.port)
    stranger = short_guid()
    srs.inject_voice(pilot_packet(1, origin=stranger))
    await until(lambda: rx.stats.packets >= 1)
    rx._on_message({"MsgType": int(MsgType.UPDATE), "Client": {"ClientGuid": stranger, "Name": "Mitch",
                                                                "Coalition": 1}})  # fmt: skip
    srs.inject_voice(pilot_packet(2, origin=stranger))
    await until(lambda: rx.stats.packets >= 2)
    await pump_once(session)
    assert [(s["id"], s["name"]) for s in sock.of("speaker")] == [(1, None), (1, "Mitch")]


# --------------------------------------------------------------------------- montée


def up(radio: int, opus: bytes = b"\x0bvoix") -> bytes:
    return UP_HEADER.pack(FRAME_VOICE, radio) + opus


async def test_uplink_sent_as_virtual_client(hub):
    h, rx, srs = hub
    session, sock = await open_session(h, srs.port, radios=((124.0, "AM"), (251.0, "FM")))
    for _ in range(3):
        await session.on_bytes(up(1))
    await srs.wait_for(lambda: len(srs.voice) == 3)
    p = srs.voice[0].packet
    assert p.origin_guid == p.sender_guid == session.guid
    assert p.frequencies == (F251,) and p.modulations == (int(Modulation.FM),) and p.encryptions == (0,)
    assert p.audio == b"\x0bvoix"
    assert [r.packet.packet_number for r in srs.voice] == [1, 2, 3]
    assert session.stats.transmissions == 1 and session.as_dict()["transmitting"] is True


async def test_uplink_refusals(hub):
    h, rx, srs = hub
    listener, sock = await open_session(h, srs.port, transmit=False)
    await listener.on_bytes(up(0))
    assert sock.of("tx_denied")[-1]["reason"] == "no_right"

    talker, sock = await open_session(h, srs.port, user="7", radios=((243.0, "AM"),))
    await talker.on_bytes(up(0))
    assert sock.of("tx_denied")[-1]["reason"] == "guard"
    await talker.on_bytes(up(0))  # même émission : refusée une seule fois
    assert len(sock.of("tx_denied")) == 1
    talker._tx.last -= 1  # alternat relâché
    await talker.on_bytes(up(3))
    assert sock.of("tx_denied")[-1]["reason"] == "not_tuned"
    with pytest.raises(WebError):
        await talker.on_bytes(b"\x01")
    with pytest.raises(WebError):
        await talker.on_bytes(b"\x03\x00opus")  # type inconnu
    with pytest.raises(WebError):
        await talker.on_bytes(UP_MULTI_HEADER.pack(FRAME_VOICE_MULTI, 1, 0))  # sans Opus
    await asyncio.sleep(0.1)
    assert srs.voice == []


async def test_guard_allowed_with_right(hub):
    h, rx, srs = hub
    admin, sock = await open_session(h, srs.port, guard=True, radios=((243.0, "AM"),))
    await admin.on_bytes(up(0))
    await srs.wait_for(lambda: len(srs.voice) == 1)
    assert sock.of("tx_denied") == []


async def test_uplink_rate_limit_counts_transmissions(hub):
    h, rx, srs = hub
    session, sock = await open_session(h, srs.port, tx_per_minute=2)
    for _ in range(3):
        await session.on_bytes(up(0))
        await session.on_bytes(up(0))
        session._tx.last -= 1  # alternat relâché
    assert [d["reason"] for d in sock.of("tx_denied")] == ["rate"]
    await srs.wait_for(lambda: len(srs.voice) == 4)


async def test_uplink_cut_after_max_duration(hub):
    h, rx, srs = hub
    session, sock = await open_session(h, srs.port)
    await session.on_bytes(up(0))
    session._tx.started -= h.config.max_tx_s + 1
    await session.on_bytes(up(0))
    assert sock.of("tx_denied")[-1]["reason"] == "too_long"
    await session.on_bytes(up(0))
    await srs.wait_for(lambda: len(srs.voice) == 1)
    await asyncio.sleep(0.05)
    assert len(srs.voice) == 1


async def test_uplink_flood_is_paced(hub):
    """Un navigateur ne peut pas envoyer plus de 25 trames par seconde (plus une petite avance)."""
    h, rx, srs = hub
    session, _ = await open_session(h, srs.port)
    for _ in range(200):
        await session.on_bytes(up(0))
    assert session.stats.up_packets <= 12 and session.stats.up_dropped >= 188


async def test_transmitting_radio_hears_nothing_and_other_web_user_hears(hub):
    h, rx, srs = hub
    alice, sock_a = await open_session(h, srs.port, user="1", nickname="Alice")
    bob, sock_b = await open_session(h, srs.port, user="2", nickname="Bob")
    alice_dir = {"ClientGuid": alice.guid, "Name": "WEB Alice", "Coalition": 0}
    rx._on_message({"MsgType": int(MsgType.RADIO_UPDATE), "Client": alice_dir})
    await alice.on_bytes(up(0))
    srs.inject_voice(pilot_packet(1))  # un pilote parle pendant qu'Alice émet
    await until(lambda: rx.stats.packets >= 2)
    await pump_once(alice)
    await pump_once(bob)
    assert sock_a.voice() == []  # sa radio émet : elle n'entend ni le pilote ni elle-même
    names = {s["id"]: s["name"] for s in sock_b.of("speaker")}
    assert sorted(names.values()) == ["WEB Alice", "Zip"]
    assert len(sock_b.voice()) == 2
    # Alice est une transmission comme une autre pour /activity et `busy`.
    assert rx.busy(F251)
    assert {t.sender_name for t in rx.active()} == {"WEB Alice", "Zip"}


async def test_retune_during_transmission_does_not_move_it(hub):
    """Régler la garde pendant une émission autorisée ne la fait pas passer sur la garde."""
    h, rx, srs = hub
    session, sock = await open_session(h, srs.port)
    await session.on_bytes(up(0))
    await session.on_text(json.dumps({"type": "tune", "radios": [{"freq_mhz": 243.0}]}))
    await session.on_bytes(up(0))
    assert sock.of("tx_denied")[-1]["reason"] == "guard"
    await srs.wait_for(lambda: len(srs.voice) == 1)
    await asyncio.sleep(0.05)
    assert [r.packet.frequencies for r in srs.voice] == [(F251,)]


async def test_coalition_security_followed(hub):
    """Si le serveur a la sécurité par coalition, l'utilisateur n'entend que sa coalition (et le lobby)."""
    h, rx, srs = hub
    rx._on_message({"MsgType": int(MsgType.SERVER_SETTINGS), "ServerSettings": {
        "COALITION_AUDIO_SECURITY": "True", "GLOBAL_LOBBY_FREQUENCIES": "248.22,30.0"}})  # fmt: skip
    assert rx.coalition_security and rx.lobby_frequencies_hz == (248.22e6, 30e6)
    session, sock = await open_session(h, srs.port, radios=((251.0, "AM"), (30.0, "AM")))
    srs.inject_voice(pilot_packet(1))  # Zip est bleu, l'utilisateur spectateur : rien
    srs.inject_voice(pilot_packet(2, freqs=((30e6, 0, 0),)))  # lobby : entendu
    await until(lambda: rx.stats.packets >= 2)
    await pump_once(session)
    assert [n for _, _, n, _ in sock.voice()] == [2]
    await session.on_text(json.dumps({"type": "tune", "coalition": 2, "radios": [{"freq_mhz": 251.0}]}))
    srs.inject_voice(pilot_packet(3))
    await until(lambda: rx.stats.packets >= 3)
    await pump_once(session)
    assert [n for _, _, n, _ in sock.voice()] == [2, 3]


async def test_kick_revokes_pending_tickets(hub):
    h, _, srs = hub
    token = ticket(h, srs.port)
    assert await h.kick("42") == 0
    with pytest.raises(WebError):
        await h.open(token, FakeSocket())


async def test_redeclarations_grouped_and_spaced(hub):
    """Le premier réglage part aussitôt ; ensuite, au plus une redéclaration par `redeclare_min_s`."""
    h, _, srs = hub
    h.redeclare_min_s = 0.6
    session, _ = await open_session(h, srs.port, radios=None)
    await srs.wait_for(lambda: srs.of_type(MsgType.GATEWAY_CLIENT_FULL_UPDATE))

    def full():
        return srs.of_type(MsgType.GATEWAY_CLIENT_FULL_UPDATE)

    # Premier réglage : les pilotes voient les fréquences sans attendre (connexion, reconnexion 4408).
    await session.on_text(json.dumps({"type": "tune", "radios": [{"freq_mhz": 251.0}]}))
    await srs.wait_for(lambda: len(full()) == 2, limit_s=0.3)
    for freq in (124.0, 30.0):
        await session.on_text(json.dumps({"type": "tune", "radios": [{"freq_mhz": freq}]}))
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.2)
    assert len(full()) == 2  # pas avant 0,6 s après la précédente
    await srs.wait_for(lambda: len(full()) == 3, limit_s=1.0)
    await asyncio.sleep(0.8)
    assert len(full()) == 3 and len(srs.of_type(MsgType.GATEWAY_CLIENT_DISCONNECT)) == 2
    assert full()[-1]["Client"]["RadioInfo"]["radios"][1]["freq"] == 30e6  # le dernier réglage


class GoneSocket(FakeSocket):
    """Navigateur fermé brutalement : tout envoi lève l'exception de Starlette."""

    async def send_bytes(self, data: bytes) -> None:
        from starlette.websockets import WebSocketDisconnect

        raise WebSocketDisconnect(1006)


async def test_browser_gone_while_sending_ends_quietly(hub, caplog):
    h, rx, srs = hub
    sock = GoneSocket()
    session = await h.open(ticket(h, srs.port), sock)
    await session.on_text(json.dumps({"type": "tune", "radios": [{"freq_mhz": 251.0}]}))
    never = asyncio.Event()

    async def receive() -> dict:
        await never.wait()
        return {"type": "websocket.disconnect"}

    srs.inject_voice(pilot_packet(1))
    with caplog.at_level("DEBUG"):
        async with asyncio.timeout(3):
            await run_session(h, session, receive)  # ne lève rien
    assert h.count() == 0 and rx.virtual_clients == 0
    assert not [r for r in caplog.records if r.levelno >= 30]


def test_ticket_masked_in_uvicorn_logs():
    import logging

    record = logging.LogRecord(
        "uvicorn.error", logging.INFO, __file__, 1, '%s - "WebSocket %s" [accepted]',
        ("127.0.0.1:5000", "/web/ws?ticket=abcDEF_123-xyz&x=1"), None,
    )  # fmt: skip
    assert TicketFilter().filter(record) is True
    assert record.getMessage() == '127.0.0.1:5000 - "WebSocket /web/ws?ticket=***&x=1" [accepted]'


def test_ticket_masked_in_uvicorn_access_log():
    """Requête HTTP sans upgrade : le formateur de `uvicorn.access` déballe les arguments (un tuple)."""
    import logging

    from uvicorn.logging import AccessFormatter

    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:5000", "GET", "/web/ws?ticket=abcDEF_123-xyz", "1.1", 404), None,
    )  # fmt: skip
    assert TicketFilter().filter(record) is True
    formatter = AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s', use_colors=False)
    line = formatter.format(record)
    assert line == '127.0.0.1:5000 - "GET /web/ws?ticket=*** HTTP/1.1" 404 Not Found'


async def test_session_expires_after_max_session_s(fake_srs):
    """Au-delà de `max_session_s`, la passerelle ferme (4408) : le navigateur redemande un ticket au site."""
    fake_srs.directory = []
    rx = ServerReceiver(fake_srs.port, fake_srs.host, "VEAF Écoute", timing=FAST)
    rx.start()
    await rx.conn.wait_connected(2)
    h = WebHub(WebConfig(max_session_s=0.2), {fake_srs.port: rx})
    try:
        session, sock = await open_session(h, fake_srs.port)
        assert sock.of("hello")[0]["max_session_s"] == 0.2
        never = asyncio.Event()

        async def receive() -> dict:
            await never.wait()
            return {"type": "websocket.disconnect"}

        async with asyncio.timeout(3):
            await run_session(h, session, receive)
        assert sock.closed is not None and sock.closed[0] == 4408
        assert "expirée" in sock.of("error")[-1]["message"]
        assert h.count() == 0
    finally:
        await h.close()
        await rx.close()


async def test_read_ticket_first_message():
    async def say(msg):
        async def receive():
            return msg

        return receive

    good = await say({"type": "websocket.receive", "text": json.dumps({"type": "auth", "ticket": "abc"})})
    assert await read_ticket(good, 1) == "abc"
    for msg in (
        {"type": "websocket.receive", "bytes": b"x"},
        {"type": "websocket.receive", "text": "[]"},
        {"type": "websocket.receive", "text": json.dumps({"type": "auth", "ticket": ""})},
        {"type": "websocket.disconnect"},
    ):
        with pytest.raises(WebError) as e:
            await read_ticket(await say(msg), 1)
        assert e.value.close_code == 4401

    async def silent():
        await asyncio.sleep(10)

    with pytest.raises(WebError):
        await read_ticket(silent, 0.05)


async def test_expired_session_closes_even_while_frames_keep_coming(fake_srs):
    """Des trames sans fin ne prolongent pas une session expirée : attente bornée, puis 4408."""
    fake_srs.directory = []
    rx = ServerReceiver(fake_srs.port, fake_srs.host, "VEAF Écoute", timing=FAST)
    rx.start()
    await rx.conn.wait_connected(2)
    h = WebHub(WebConfig(max_session_s=0.1, max_tx_s=0.3), {fake_srs.port: rx})
    try:
        session, sock = await open_session(h, fake_srs.port)
        never = asyncio.Event()

        async def receive() -> dict:
            await never.wait()
            return {"type": "websocket.disconnect"}

        async def talk_forever():
            while True:
                await session.on_bytes(UP_HEADER.pack(FRAME_VOICE, 0) + b"web")
                await asyncio.sleep(0.04)

        talker = asyncio.create_task(talk_forever())
        try:
            async with asyncio.timeout(3):
                await run_session(h, session, receive)
        finally:
            talker.cancel()
        assert sock.closed is not None and sock.closed[0] == 4408
        assert session.expired
        assert session._check_tx(1, 0, 10, 0.0)[0] == "expired"
    finally:
        await h.close()
        await rx.close()


async def test_expired_session_does_not_wait_for_a_denied_transmission(fake_srs):
    """À l'échéance, une émission refusée en cours (radio non réglée) n'est pas attendue."""
    fake_srs.directory = []
    rx = ServerReceiver(fake_srs.port, fake_srs.host, "VEAF Écoute", timing=FAST)
    rx.start()
    await rx.conn.wait_connected(2)
    h = WebHub(WebConfig(max_session_s=0.3, max_tx_s=60), {fake_srs.port: rx})
    try:
        session, sock = await open_session(h, fake_srs.port)
        never = asyncio.Event()

        async def receive() -> dict:
            await never.wait()
            return {"type": "websocket.disconnect"}

        async def talk_on_untuned_radio():
            while True:
                await session.on_bytes(UP_HEADER.pack(FRAME_VOICE, 5) + b"web")
                await asyncio.sleep(0.04)

        talker = asyncio.create_task(talk_on_untuned_radio())
        try:
            async with asyncio.timeout(2):  # bien avant max_tx_s
                await run_session(h, session, receive)
        finally:
            talker.cancel()
        assert sock.closed is not None and sock.closed[0] == 4408
        assert sock.of("tx_denied")[-1]["reason"] == "not_tuned"
    finally:
        await h.close()
        await rx.close()


# --------------------------------------------------------------------------- garde, émission multiple


def up_multi(main: int, guard: int = 0, opus: bytes = b"\x0bvoix") -> bytes:
    return UP_MULTI_HEADER.pack(FRAME_VOICE_MULTI, main, guard) + opus


async def test_guard_watch_declared_and_heard_in_red(hub):
    """Veille de garde (`secFreq` de SRS) : déclarée aux pilotes, écoutée, signalée par une trame type 2."""
    h, rx, srs = hub
    session, sock = await open_session(h, srs.port, radios=((251.0, "AM", 243.0), (124.0, "AM")))
    assert sock.of("tuned")[-1]["radios"][0]["guard_mhz"] == 243.0
    await srs.wait_for(lambda: len(srs.of_type(MsgType.GATEWAY_CLIENT_FULL_UPDATE)) == 2)
    radios = srs.of_type(MsgType.GATEWAY_CLIENT_FULL_UPDATE)[-1]["Client"]["RadioInfo"]["radios"]
    assert radios[1]["secFreq"] == F243 and radios[2]["secFreq"] == 1.0
    srs.inject_voice(pilot_packet(1, freqs=((F243, 0, 0),)))  # garde : radio 1 sur sa veille
    srs.inject_voice(pilot_packet(2))  # 251 : radio 1 sur sa fréquence, trame de type 1
    srs.inject_voice(pilot_packet(3, freqs=((F243, 1, 0),)))  # garde en FM : SRS ne regarde pas la modulation
    srs.inject_voice(pilot_packet(4, freqs=((F243, 0, 0), (F251, 0, 0))))  # les deux : la fréquence d'abord
    await until(lambda: rx.stats.packets >= 4)
    await pump_once(session)
    assert sock.voice_guard() == [(2, 0b1, 0b1), (1, 0b1, 0), (2, 0b1, 0b1), (1, 0b1, 0)]


async def test_guard_call_heard_on_one_radio_only(hub):
    """Comme SRS : une radio par segment. Trois radios en veille de 243.0 : l'appel est joué une fois."""
    h, rx, srs = hub
    radios = ((251.0, "AM", 243.0), (124.0, "AM", 243.0), (225.0, "AM", 243.0))
    session, sock = await open_session(h, srs.port, radios=radios)
    srs.inject_voice(pilot_packet(1, freqs=((F243, 0, 0),)))
    await until(lambda: rx.stats.packets >= 1)
    await pump_once(session)
    assert sock.voice_guard() == [(2, 0b1, 0b1)]


async def test_guard_call_with_a_radio_tuned_on_the_guard(hub):
    """Une radio réglée sur 243.0 à côté de radios en veille : la première par index l'emporte, comme SRS
    (`CanHearTransmission` regarde chaque radio dans l'ordre, sa fréquence puis sa garde)."""
    h, rx, srs = hub
    session, sock = await open_session(h, srs.port, radios=((243.0, "AM"), (251.0, "AM", 243.0)))
    srs.inject_voice(pilot_packet(1, freqs=((F243, 0, 0),)))
    await until(lambda: rx.stats.packets >= 1)
    await pump_once(session)
    assert sock.voice_guard() == [(1, 0b1, 0)]  # radio 1, sur sa fréquence : trame de type 1
    session2, sock2 = await open_session(
        h, srs.port, radios=((251.0, "AM", 243.0), (243.0, "AM")), user="autre", nickname="Autre"
    )
    srs.inject_voice(pilot_packet(2, freqs=((F243, 0, 0),)))
    await until(lambda: rx.stats.packets >= 2)
    await pump_once(session2)
    assert sock2.voice_guard() == [(2, 0b1, 0b1)]  # radio 1, sur sa veille, avant la radio 2


async def test_tune_guard_validation(hub):
    h, rx, srs = hub
    session, sock = await open_session(h, srs.port, radios=((251.0, "AM", 251.0),))
    assert "guard_mhz" in sock.of("error")[-1]["message"]
    assert sock.of("tuned") == []
    await session.on_text(
        json.dumps({"type": "tune", "radios": [{"freq_mhz": 30.0, "modulation": "FM", "guard_mhz": 243.0}]})
    )
    assert "AM" in sock.of("error")[-1]["message"]
    assert sock.of("tuned") == []
    await session.on_text(json.dumps({"type": "tune", "radios": [{"freq_mhz": 124.0, "guard_mhz": 121.5}]}))
    assert sock.of("tuned")[-1]["radios"][0]["guard_mhz"] == 121.5
    assert session.subscription.matches(121.5e6) and session.subscription.matches(124e6)


async def test_uplink_multi_one_packet_several_segments(hub):
    """Une émission sur plusieurs radios : un seul paquet SRS, un segment par fréquence, comme SRS."""
    h, rx, srs = hub
    session, sock = await open_session(
        h, srs.port, radios=((251.0, "AM"), (30.0, "FM"), (251.0, "AM"), (124.0, "AM"))
    )
    for _ in range(2):
        await session.on_bytes(up_multi(0b0111))  # radios 1 à 3 : 251 AM en double
    await srs.wait_for(lambda: len(srs.voice) == 2)
    p = srs.voice[0].packet
    assert p.frequencies == (F251, 30e6) and p.modulations == (0, 1) and p.encryptions == (0, 0)
    assert session.stats.transmissions == 1
    # Les radios qui émettent n'entendent rien ; la quatrième, si.
    srs.inject_voice(pilot_packet(9, freqs=((F251, 0, 0), (30e6, 1, 0), (124e6, 0, 0))))
    await until(lambda: rx.stats.packets >= 3)
    await pump_once(session)
    assert [m for m, _, n, _ in sock.voice() if n == 9] == [0b1000]
    # Changer de radios ouvre une nouvelle émission
    await session.on_bytes(up_multi(0b0001))
    assert session.stats.transmissions == 2


async def test_uplink_multi_checked_and_frozen(hub):
    h, rx, srs = hub
    h.config = WebConfig(max_sessions=3, max_sessions_per_server=2, max_tx_frequencies=2)
    radios = ((251.0, "AM"), (30.0, "FM"), (124.0, "AM", 121.5))
    session, sock = await open_session(h, srs.port, radios=radios)
    assert sock.texts[0]["max_tx_frequencies"] == 2 and sock.texts[0]["protocol"] == 3
    await session.on_bytes(up_multi(0b0111))
    assert sock.of("tx_denied")[-1] == {"type": "tx_denied", "radio": 0, "reason": "too_many"}
    session._tx.last -= 1
    await session.on_bytes(up_multi(0b0011, guard=0b0100))  # garde sans le droit : tout est refusé
    assert sock.of("tx_denied")[-1] == {"type": "tx_denied", "radio": 2, "reason": "guard"}
    session._tx.last -= 1
    await session.on_bytes(up_multi(0, guard=0b0001))  # garde demandée sur une radio sans veille
    assert sock.of("tx_denied")[-1] == {"type": "tx_denied", "radio": 0, "reason": "not_tuned"}
    session._tx.last -= 1
    await session.on_bytes(up_multi(0b1000))  # radio absente
    assert sock.of("tx_denied")[-1] == {"type": "tx_denied", "radio": 3, "reason": "not_tuned"}
    session._tx.last -= 1
    await session.on_bytes(up_multi(0b0011))
    await session.on_text(json.dumps({"type": "tune", "radios": [{"freq_mhz": 243.0}, {"freq_mhz": 121.5}]}))
    await session.on_bytes(up_multi(0b0011))  # le réglage a fini l'émission ; la suivante est contrôlée
    assert sock.of("tx_denied")[-1]["reason"] == "guard"
    await srs.wait_for(lambda: len(srs.voice) == 1)
    await asyncio.sleep(0.05)
    assert [r.packet.frequencies for r in srs.voice] == [(F251, 30e6)]


async def test_uplink_on_guard_with_right(hub):
    """Un ticket `guard` émet sur la garde depuis une radio qui la veille, avec sa fréquence s'il le veut."""
    h, rx, srs = hub
    admin, sock = await open_session(h, srs.port, guard=True, radios=((251.0, "AM", 243.0),))
    await admin.on_bytes(up_multi(0b1, guard=0b1))
    await srs.wait_for(lambda: len(srs.voice) == 1)
    assert sock.of("tx_denied") == []
    assert srs.voice[0].packet.frequencies == (F251, F243)


# --------------------------------------------------------------------------- pilotes suivables


def pilot_state(guid, freq=251e6, sec=243e6, name="Zip", coalition=2):
    radios = [{"freq": 1.0, "modulation": 3, "secFreq": 1.0, "enc": False} for _ in range(11)]
    radios[1] = {"freq": freq, "modulation": 0, "secFreq": sec, "enc": False, "Name": ""}
    return {"ClientGuid": guid, "Name": name, "Coalition": coalition,
            "RadioInfo": {"radios": radios, "unit": "F-16C_50", "unitId": 16777729}}  # fmt: skip


async def test_pilots_sent_after_hello_then_on_change(hub):
    h, rx, srs = hub
    rx._on_message({"MsgType": int(MsgType.RADIO_UPDATE), "Client": pilot_state(PILOT)})
    session, sock = await open_session(h, srs.port, radios=None)
    assert [t["type"] for t in sock.texts[:2]] == ["hello", "pilots"]
    (pilot,) = sock.of("pilots")[0]["pilots"]
    assert pilot["id"] == PILOT and pilot["radios"][0]["freq_mhz"] == 251.0
    # Rien de neuf : rien n'est renvoyé
    await session.send_pilots()
    assert len(sock.of("pilots")) == 1
    # Le pilote change de fréquence : la boucle de descente envoie la nouvelle liste
    rx._on_message({"MsgType": int(MsgType.RADIO_UPDATE), "Client": pilot_state(PILOT, freq=282.2e6)})
    session._pilots_sent_at -= PILOTS_MIN_INTERVAL_S  # la fenêtre d'envoi est passée
    pump = asyncio.create_task(session.pump())
    try:
        await until(lambda: len(sock.of("pilots")) == 2)
    finally:
        pump.cancel()
    assert sock.of("pilots")[1]["pilots"][0]["radios"][0]["freq_mhz"] == 282.2


async def test_web_users_never_listed_as_pilots(hub):
    """Le client virtuel d'un autre utilisateur web, rediffusé par le serveur, n'est pas un pilote."""
    h, rx, srs = hub
    other, _ = await open_session(h, srs.port, user="7", nickname="Mitch")
    rx._on_message({"MsgType": int(MsgType.RADIO_UPDATE), "Client": other.state()})
    _, sock = await open_session(h, srs.port, radios=None)
    assert sock.of("pilots")[0]["pilots"] == []


async def test_pilots_sent_at_most_once_a_second_last_state_kept(hub):
    """Une molette tournée : plusieurs RADIO_UPDATE dans la seconde, une seule liste, puis le dernier état."""
    h, rx, srs = hub
    now = [100.0]
    session, sock = await open_session(h, srs.port, radios=None)
    session._clock = lambda: now[0]
    session._pilots_sent_at = now[0]
    for freq in (251.1e6, 251.2e6, 251.3e6):
        rx._on_message({"MsgType": int(MsgType.RADIO_UPDATE), "Client": pilot_state(PILOT, freq=freq)})
        await session.send_pilots()
        now[0] += 0.2
    assert len(sock.of("pilots")) == 1  # celle du hello
    now[0] += 0.5
    await session.send_pilots()
    assert len(sock.of("pilots")) == 2
    assert sock.of("pilots")[1]["pilots"][0]["radios"][0]["freq_mhz"] == 251.3


async def test_pilots_guard_kept_only_when_a_tune_accepts_it(hub):
    """La liste envoyée se reprend telle quelle : une veille hors des gardes configurées est retirée."""
    h, rx, srs = hub
    rx._on_message({"MsgType": int(MsgType.RADIO_UPDATE), "Client": pilot_state(PILOT, sec=251e6)})
    session, sock = await open_session(h, srs.port, radios=None)
    (pilot,) = sock.of("pilots")[0]["pilots"]
    assert pilot["radios"][0]["guard_mhz"] is None
    keys = ("freq_mhz", "modulation", "guard_mhz")
    tune = {"type": "tune", "coalition": 2, "radios": [{k: r[k] for k in keys} for r in pilot["radios"]]}
    await session.on_text(json.dumps(tune))
    assert sock.of("error") == [] and sock.of("tuned")

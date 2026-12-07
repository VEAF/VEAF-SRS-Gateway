"""Réception en mode Gateway : décodage, annuaire, assemblage, fermeture sur silence, abonnements."""

import asyncio
import struct

import pytest
from conftest import FAST

from srs_gateway.protocol import UNIT_ID, Modulation, MsgType, VoicePacket, short_guid
from srs_gateway.receiver import ServerReceiver, SubscriptionClosed

PILOT = short_guid()
WINGMAN = short_guid()
OURS = short_guid()
F251 = 251_000_000.0
F124 = 124_000_000.0


def srs_bytes(audio, freqs, unit_id, number, hops, origin, sender) -> bytes:
    """Paquet voix écrit octet par octet selon `Common/Models/UDPVoicePacket.cs` (EncodePacket),
    sans passer par notre encodeur."""
    freq_part = b"".join(struct.pack("<d", f) + bytes([m, e]) for f, m, e in freqs)
    fixed = struct.pack("<I", unit_id) + struct.pack("<Q", number) + bytes([hops])
    fixed += origin.encode("ascii") + sender.encode("ascii")
    total = 6 + len(audio) + len(freq_part) + len(fixed)
    return struct.pack("<HHH", total, len(audio), len(freq_part)) + audio + freq_part + fixed


def packet(origin=PILOT, freqs=((F251, 0, 0),), number=1, sender=None, audio=b"\x01opus") -> bytes:
    return srs_bytes(audio, freqs, 4242, number, 0, origin, sender or origin)


@pytest.fixture
def rx():
    r = ServerReceiver(5002, "127.0.0.1", "VEAF Écoute", own_guids=[OURS], close_after_s=0.3, history_size=3)
    r._on_message(
        {
            "MsgType": int(MsgType.SYNC),
            "Clients": [
                {"ClientGuid": PILOT, "Name": "Zip", "Coalition": 2},
                {"ClientGuid": WINGMAN, "Name": "Mitch", "Coalition": 1},
            ],
        }
    )
    return r


def feed(r: ServerReceiver, raw: bytes, t: float) -> None:
    r.ingest(raw, t, 1_000_000 + t)


# --------------------------------------------------------------------------- décodage


def test_decode_packet_in_srs_layout():
    """Deux fréquences, chiffrement sur la seconde, retransmis une fois par un relais."""
    raw = srs_bytes(b"\xaa" * 81, [(F251, 0, 0), (30_000_000.0, 1, 7)], 123, 2**40 + 5, 1, PILOT, WINGMAN)
    p = VoicePacket.decode(raw)
    assert p.audio == b"\xaa" * 81
    assert p.frequencies == (F251, 30_000_000.0)
    assert p.modulations == (Modulation.AM, Modulation.FM)
    assert p.encryptions == (0, 7)
    assert p.unit_id == 123 and p.packet_number == 2**40 + 5 and p.retransmit == 1
    assert p.origin_guid == PILOT and p.sender_guid == WINGMAN
    assert p.encode() == raw  # notre encodeur écrit les mêmes octets


def test_invalid_packet_counted(rx):
    feed(rx, b"\x00" * 80, 0.0)
    assert rx.stats.invalid == 1 and not rx.active()


# --------------------------------------------------------------------------- annuaire


def test_directory_follows_updates_and_disconnects(rx):
    assert rx.directory[PILOT].name == "Zip"
    rx._on_message(
        {"MsgType": int(MsgType.UPDATE), "Client": {"ClientGuid": PILOT, "Name": "Zip 1", "Coalition": 2}}
    )
    rx._on_message({"MsgType": int(MsgType.RADIO_UPDATE), "Client": {"ClientGuid": "x" * 22, "Name": "Bob"}})
    rx._on_message({"MsgType": int(MsgType.CLIENT_DISCONNECT), "Client": {"ClientGuid": WINGMAN}})
    assert rx.directory[PILOT].name == "Zip 1"
    assert rx.directory["x" * 22].coalition == 0
    assert WINGMAN not in rx.directory


# --------------------------------------------------------------------------- assemblage


def test_packets_assemble_into_one_transmission(rx):
    for i in range(10):
        feed(rx, packet(number=i), i * 0.04)
    [tx] = rx.active()
    assert tx.packets == 10 and tx.sender_name == "Zip" and tx.coalition == 2
    assert rx.busy(F251) and rx.busy(F251 + 400) and not rx.busy(F251 + 600)
    d = tx.as_dict()
    assert d["frequency_mhz"] == 251.0 and d["modulation"] == "AM" and d["ended_at"] is None
    assert not d["encrypted"]


def test_closes_after_silence_and_keeps_metadata_only(rx):
    for i in range(5):
        feed(rx, packet(number=i), i * 0.04)
    rx.sweep(0.16 + 0.29)
    assert rx.active()
    rx.sweep(0.16 + 0.31)
    assert not rx.active() and not rx.busy(F251)
    [tx] = rx.history
    d = tx.as_dict()
    assert d["packets"] == 5 and d["sender"] == "Zip"
    assert d["duration_s"] == pytest.approx(0.2)  # 4 intervalles de 40 ms + le dernier paquet
    assert set(d) == {
        "id", "frequency_mhz", "modulation", "encrypted", "sender", "coalition",
        "started_at", "ended_at", "duration_s", "packets",
    }  # fmt: skip


def test_silence_splits_even_without_sweep(rx):
    feed(rx, packet(number=1), 0.0)
    feed(rx, packet(number=2), 0.5)
    assert len(rx.history) == 1 and rx.active()[0].packets == 1


def test_one_transmission_per_sender_and_frequency(rx):
    feed(rx, packet(freqs=((F251, 0, 0), (F124, 0, 0))), 0.0)
    feed(rx, packet(origin=WINGMAN, freqs=((F251, 0, 0),)), 0.01)
    keys = {(t.sender_name, t.frequency_hz) for t in rx.active()}
    assert keys == {("Zip", F251), ("Zip", F124), ("Mitch", F251)}


def test_history_is_bounded(rx):
    for i in range(5):
        feed(rx, packet(number=i), i * 1.0)
    rx.sweep(10.0)
    assert [t.id for t in rx.history] == [3, 4, 5]


def test_unknown_sender_named_when_directory_arrives(rx):
    stranger = short_guid()
    feed(rx, packet(origin=stranger), 0.0)
    assert rx.active()[0].sender_name is None
    rx._on_message({"MsgType": int(MsgType.RADIO_UPDATE), "Client": {"ClientGuid": stranger, "Name": "Late"}})
    feed(rx, packet(origin=stranger, number=2), 0.04)
    assert rx.active()[0].sender_name == "Late"


def test_intercom_and_empty_packets_skipped(rx):
    feed(rx, packet(freqs=((100.0, int(Modulation.INTERCOM), 0),)), 0.0)
    feed(rx, packet(audio=b""), 0.0)
    feed(rx, packet(freqs=((0.0, 0, 0),)), 0.0)
    assert not rx.active() and rx.stats.skipped == 3


def test_own_emissions_ignored(rx):
    feed(rx, packet(origin=OURS), 0.0)
    feed(rx, packet(origin=PILOT, sender=OURS), 0.0)  # retransmis par une connexion de la passerelle
    feed(rx, packet(origin=rx.conn.guid), 0.0)
    assert not rx.active() and rx.stats.own == 3
    assert not rx.busy(F251)


def test_encrypted_transmission_flagged(rx):
    feed(rx, packet(freqs=((F251, 0, 3),)), 0.0)
    assert rx.active()[0].as_dict()["encrypted"] is True


# --------------------------------------------------------------------------- abonnements


async def test_subscriber_gets_raw_opus_of_its_frequencies(rx):
    sub = rx.subscribe([F251 + 200])
    feed(rx, packet(freqs=((F124, 0, 0),)), 0.0)
    feed(rx, packet(freqs=((F124, 0, 0), (F251, 0, 0)), number=7, audio=b"OPUS"), 0.04)
    heard = await asyncio.wait_for(sub.get(), 1)
    assert heard.opus == b"OPUS" and heard.packet_number == 7
    assert heard.frequencies_hz == (F251,) and heard.sender_name == "Zip" and heard.srs_port == 5002
    assert sub.get_nowait() is None


async def test_subscriber_waits_then_wakes(rx):
    sub = rx.subscribe([F251])
    waiter = asyncio.create_task(sub.get())
    await asyncio.sleep(0.01)
    assert not waiter.done()
    feed(rx, packet(), 0.0)
    assert (await asyncio.wait_for(waiter, 1)).origin_guid == PILOT


async def test_bounded_queue_drops_oldest(rx):
    sub = rx.subscribe([F251], maxsize=4)
    for i in range(10):
        feed(rx, packet(number=i), i * 0.04)
    assert sub.dropped == 6 and len(sub) == 4
    assert [(await sub.get()).packet_number for _ in range(4)] == [6, 7, 8, 9]


async def test_own_packets_only_on_request(rx):
    plain = rx.subscribe([F251])
    with_own = rx.subscribe([F251], include_own=True)
    feed(rx, packet(origin=OURS), 0.0)
    assert plain.get_nowait() is None
    heard = with_own.get_nowait()
    assert heard is not None and heard.own


async def test_close_and_retune(rx):
    sub = rx.subscribe([F124])
    feed(rx, packet(), 0.0)
    assert sub.get_nowait() is None
    sub.set_frequencies([F251])
    feed(rx, packet(number=2), 0.04)
    assert sub.get_nowait().packet_number == 2
    waiter = asyncio.create_task(sub.get())
    await asyncio.sleep(0)
    sub.close()
    with pytest.raises(SubscriptionClosed):
        await asyncio.wait_for(waiter, 1)
    assert rx.subscriptions == 0
    feed(rx, packet(number=3), 0.08)
    assert len(sub) == 0


# --------------------------------------------------------------------------- contre le faux serveur


async def test_gateway_connection_against_fake_server(fake_srs):
    fake_srs.directory = [{"ClientGuid": PILOT, "Name": "Zip", "Coalition": 2}]
    r = ServerReceiver(fake_srs.port, fake_srs.host, "VEAF Écoute", own_guids=[OURS], timing=FAST)
    sub = r.subscribe([F251])
    r.start()
    try:
        await r.conn.wait_connected(2)
        sync = fake_srs.of_type(MsgType.SYNC)[0]["Client"]
        assert sync["Gateway"] is True and sync["Name"] == "VEAF Écoute" and sync["Coalition"] == 0
        assert all(radio["modulation"] == int(Modulation.DISABLED) for radio in sync["RadioInfo"]["radios"])
        await fake_srs.wait_for(lambda: r.conn.guid in fake_srs.udp_addrs)
        for i in range(3):
            fake_srs.inject_voice(VoicePacket(b"op", (F251,), (0,), (0,), UNIT_ID, i, 0, PILOT, PILOT))
        fake_srs.inject_voice(VoicePacket(b"op", (F251,), (0,), (0,), UNIT_ID, 9, 0, OURS, OURS))
        heard = [await asyncio.wait_for(sub.get(), 2) for _ in range(3)]
        assert [h.packet_number for h in heard] == [0, 1, 2]
        assert r.active()[0].sender_name == "Zip" and r.active()[0].packets == 3
        await fake_srs.wait_for(lambda: r.stats.own == 1)
        await fake_srs.wait_for(lambda: not r.active() and len(r.history) == 1, 2)  # balayage réel
        # Reconnexion toute seule, comme les connexions qui émettent.
        fake_srs.drop_connections()
        await fake_srs.wait_for(lambda: fake_srs.connections >= 2)
        await r.conn.wait_connected(2)
    finally:
        await r.close()
    assert sub.closed


async def test_async_with_closes_even_when_cancelled(rx):
    got = []

    async def consumer():
        async with rx.subscribe([F251]) as sub:
            async for heard in sub:
                got.append(heard.packet_number)

    task = asyncio.create_task(consumer())
    await asyncio.sleep(0)
    feed(rx, packet(number=4), 0.0)
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert got == [4] and rx.subscriptions == 0


async def test_async_for_ends_when_closed(rx):
    sub = rx.subscribe([F251])
    feed(rx, packet(number=1), 0.0)
    seen = []

    async def consume():
        async for heard in sub:
            seen.append(heard.packet_number)
            sub.close()

    await asyncio.wait_for(consume(), 1)
    assert seen == [1]

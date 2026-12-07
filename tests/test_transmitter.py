"""File d'émission contre le faux serveur SRS : canaux, fréquences en série, parallélisme, cadence."""

import asyncio

import numpy as np
import pytest
from conftest import FAST, tone

from srs_gateway import transmitter as tx_module
from srs_gateway.gateway import connection_names
from srs_gateway.protocol import Modulation, MsgType, Position
from srs_gateway.srs_client import SrsConnection
from srs_gateway.transmitter import Message, QueueFull, ServerTransmitter


def message(seconds: float, freqs=(251.0,), channel="missions", name="Test", coalition=2, position=None):
    pcm = tone(seconds, 440)

    async def audio():
        return pcm

    return Message(
        frequencies_mhz=list(freqs),
        modulations=[Modulation.AM] * len(freqs),
        coalition=coalition,
        name=name,
        position=position,
        audio=audio,
        channel=channel,
    )


@pytest.fixture
async def tx(fake_srs, opus_lib):
    channels = {
        "missions": [
            SrsConnection(fake_srs.host, fake_srs.port, n, FAST) for n in connection_names("VEAF Missions", 3)
        ],
        "atc": [SrsConnection(fake_srs.host, fake_srs.port, "VEAF ATC", FAST)],
    }
    conns = [c for cs in channels.values() for c in cs]
    for c in conns:
        c.start()
    for c in conns:
        await c.wait_connected(2)
    t = ServerTransmitter("fake", channels, opus_lib, settle_s=0.15, max_queue=5)
    t.start()
    yield t
    await t.close()
    for c in conns:
        await c.close()


async def wait_idle(t: ServerTransmitter, limit_s: float = 8.0):
    async with asyncio.timeout(limit_s):
        while t.pending():
            await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)


def spans(fake_srs) -> dict[str, tuple[float, float, set[float], list[int]]]:
    """Par émetteur : (premier paquet, dernier paquet, fréquences, numéros)."""
    out: dict = {}
    for r in fake_srs.voice:
        first, last, freqs, numbers = out.get(r.packet.sender_guid, (r.at, r.at, set(), []))
        freqs |= set(r.packet.frequencies)
        numbers.append(r.packet.packet_number)
        out[r.packet.sender_guid] = (min(first, r.at), max(last, r.at), freqs, numbers)
    return out


def by_message(fake_srs) -> list[tuple[float, float, tuple[float, ...], str]]:
    """Découpe le flux en émissions : suite de paquets d'un même émetteur aux mêmes fréquences."""
    runs: list[list] = []
    current: dict[str, list] = {}
    for r in fake_srs.voice:
        key = r.packet.sender_guid
        run = current.get(key)
        if (
            run is None or run[2] != r.packet.frequencies or r.at - run[1] > 0.1
        ):  # trames à 40 ms, pause de 150 ms entre deux messages
            run = [r.at, r.at, r.packet.frequencies, key]
            current[key] = run
            runs.append(run)
        run[1] = r.at
    return [tuple(r) for r in sorted(runs)]


def overlap(a, b) -> bool:
    return a[0] < b[1] and b[0] < a[1]


def test_connection_names():
    assert connection_names("VEAF ATC", 1) == ["VEAF ATC"]
    assert connection_names("VEAF Missions", 3) == ["VEAF Missions 1", "VEAF Missions 2", "VEAF Missions 3"]
    assert len(connection_names("VEAF ATC", 6)) == 6


async def test_frames_paced_every_40ms(tx, fake_srs):
    tx.submit(message(1.0))
    await wait_idle(tx)
    times = [r.at for r in fake_srs.voice]
    assert len(times) == 25
    gaps = np.diff(times) * 1000
    assert abs(float(np.mean(gaps)) - 40) < 2
    # Calé sur l'horloge : pas de dérive cumulée sur la durée totale.
    assert abs((times[-1] - times[0]) - 24 * 0.040) < 0.03


async def test_announce_keeps_channel_name_then_idle(tx, fake_srs):
    pos = Position(41.93, 41.86, 18)
    tx.submit(message(0.2, freqs=(251.0, 124.0), name="ATIS Kobuleti", coalition=2, position=pos))
    await wait_idle(tx)
    updates = [m["Client"] for m in fake_srs.of_type(MsgType.RADIO_UPDATE)]
    announce = next(c for c in updates if c["Coalition"] == 2)
    assert announce["Name"].startswith("VEAF Missions ")  # `name` ne renomme pas la connexion
    assert all(c["Name"] != "ATIS Kobuleti" for c in updates)
    assert announce["LatLngPosition"] == {"lat": 41.93, "lng": 41.86, "alt": 18}
    assert announce["RadioInfo"]["radios"][1]["freq"] == 251e6
    p = fake_srs.voice[0].packet
    assert p.frequencies == (251e6, 124e6)
    assert p.modulations == (Modulation.AM, Modulation.AM)
    last = [c for c in updates if c["ClientGuid"] == announce["ClientGuid"]][-1]
    assert last["Coalition"] == 0 and last["LatLngPosition"] == {"lat": 0.0, "lng": 0.0, "alt": 0.0}


async def test_different_frequencies_in_parallel(tx, fake_srs):
    for f in (251.0, 124.0, 30.0):
        assert tx.submit(message(0.6, freqs=(f,))) == 0
    await wait_idle(tx)
    runs = by_message(fake_srs)
    assert len(runs) == 3
    assert len({r[3] for r in runs}) == 3  # trois connexions du canal
    assert overlap(runs[0], runs[1]) and overlap(runs[1], runs[2])
    for _first, _last, _freqs, numbers in spans(fake_srs).values():
        assert numbers == list(range(numbers[0], numbers[0] + len(numbers)))  # sans trou par émetteur


async def test_same_frequency_in_series(tx, fake_srs):
    assert tx.submit(message(0.4)) == 0
    assert tx.submit(message(0.4)) == 1
    assert tx.submit(message(0.4)) == 2
    await wait_idle(tx)
    runs = by_message(fake_srs)
    assert len(runs) == 3
    assert not overlap(runs[0], runs[1]) and not overlap(runs[1], runs[2])


async def test_two_channels_same_frequency_do_not_overlap(tx, fake_srs):
    assert tx.submit(message(0.5, channel="missions")) == 0
    assert tx.submit(message(0.5, channel="atc")) == 1
    await wait_idle(tx)
    runs = by_message(fake_srs)
    assert len(runs) == 2 and runs[0][3] != runs[1][3]  # deux GUID
    assert not overlap(runs[0], runs[1])


async def test_multi_frequency_waits_and_keeps_arrival_order(tx, fake_srs):
    """A (251), puis B (251+124), puis C (124) : C ne double pas B sur 124, même si 124 est libre."""
    assert tx.submit(message(0.4, freqs=(251.0,))) == 0
    assert tx.submit(message(0.4, freqs=(251.0, 124.0))) == 1
    assert tx.submit(message(0.4, freqs=(124.0,))) == 1
    await wait_idle(tx)
    runs = by_message(fake_srs)
    assert [r[2] for r in runs] == [(251e6,), (251e6, 124e6), (124e6,)]
    assert not overlap(runs[0], runs[1]) and not overlap(runs[1], runs[2])


async def test_pool_size_limits_parallelism(tx, fake_srs):
    """Le canal atc a une connexion : deux fréquences différentes passent l'une après l'autre."""
    tx.submit(message(0.4, freqs=(251.0,), channel="atc"))
    tx.submit(message(0.4, freqs=(124.0,), channel="atc"))
    await wait_idle(tx)
    runs = by_message(fake_srs)
    assert len(runs) == 2 and runs[0][3] == runs[1][3]
    assert not overlap(runs[0], runs[1])
    numbers = spans(fake_srs)[runs[0][3]][3]
    assert numbers == list(range(numbers[0], numbers[0] + 20))  # numérotation continue sur la connexion


async def test_queue_bound_per_channel(tx):
    for _ in range(5):
        tx.submit(message(0.2, channel="atc"))
    with pytest.raises(QueueFull):
        tx.submit(message(0.2, channel="atc"))
    assert tx.submit(message(0.2, freqs=(124.0,), channel="missions")) == 0  # l'autre canal reste libre
    with pytest.raises(KeyError):
        tx.submit(message(0.2, channel="web"))
    await wait_idle(tx)


async def test_failed_preparation_does_not_block_queue(tx, fake_srs):
    async def broken():
        raise RuntimeError("synthèse en échec")

    bad = message(0.1)
    bad.audio = broken
    tx.submit(bad)
    tx.submit(message(0.2))
    await wait_idle(tx)
    assert len(fake_srs.voice) == 5


async def test_message_dropped_when_channel_stays_disconnected(tx, fake_srs, monkeypatch):
    monkeypatch.setattr(tx_module, "DISCONNECTED_GRACE_S", 0.3)
    fake_srs.udp_echo = False
    fake_srs.drop_connections()
    await fake_srs.wait_for(lambda: not tx.connected("atc"))
    tx.submit(message(0.2, channel="atc"))
    await wait_idle(tx, 3)
    assert fake_srs.voice == []


async def test_brief_outage_does_not_drop_long_waiting_message(tx, fake_srs, monkeypatch):
    """Le délai de grâce part de la coupure, pas de la mise en file."""
    monkeypatch.setattr(tx_module, "DISCONNECTED_GRACE_S", 0.3)
    tx.submit(message(1.5, channel="atc"))
    tx.submit(message(0.2, channel="atc"))
    await asyncio.sleep(0.8)  # le second attend depuis plus que le délai de grâce
    before = len(fake_srs.voice)
    fake_srs.drop_connections()  # coupure brève : reconnexion en quelques dizaines de ms
    await wait_idle(tx, 5)
    assert len(fake_srs.voice) - before >= 5  # le second message est bien parti

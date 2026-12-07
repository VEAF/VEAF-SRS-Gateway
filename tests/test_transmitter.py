"""File d'émission contre le faux serveur SRS : ordre, cadence, numéros, annonce de l'émetteur."""

import asyncio

import numpy as np
import pytest
from conftest import FAST, tone

from srs_gateway.protocol import Modulation, MsgType, Position
from srs_gateway.srs_client import SrsConnection
from srs_gateway.transmitter import Message, Transmitter


def message(seconds: float, freqs=(251.0,), name="Test", coalition=2, position=None, freq_tone=440.0):
    pcm = tone(seconds, freq_tone)

    async def audio():
        return pcm

    return Message(
        frequencies_mhz=list(freqs),
        modulations=[Modulation.AM] * len(freqs),
        coalition=coalition,
        name=name,
        position=position,
        audio=audio,
    )


@pytest.fixture
async def tx(fake_srs, opus_lib):
    conn = SrsConnection(fake_srs.host, fake_srs.port, "VEAF Passerelle", FAST)
    conn.start()
    await conn.wait_connected(2)
    t = Transmitter(conn, opus_lib, settle_s=0.05)
    t.start()
    yield t
    await t.close()
    await conn.close()


async def wait_idle(t: Transmitter, limit_s: float = 5.0):
    async with asyncio.timeout(limit_s):
        while t.pending:
            await asyncio.sleep(0.01)


async def test_frames_paced_every_40ms(tx, fake_srs):
    tx.submit(message(1.0))
    await wait_idle(tx)
    times = [r.at for r in fake_srs.voice]
    assert len(times) == 25
    gaps = np.diff(times) * 1000
    assert abs(float(np.mean(gaps)) - 40) < 2
    # Calé sur l'horloge : pas de dérive cumulée sur la durée totale.
    assert abs((times[-1] - times[0]) - 24 * 0.040) < 0.03


async def test_announce_then_voice_then_idle(tx, fake_srs):
    pos = Position(41.93, 41.86, 18)
    tx.submit(message(0.2, freqs=(251.0, 124.0), name="ATIS Kobuleti", coalition=2, position=pos))
    await wait_idle(tx)
    await fake_srs.wait_for(
        lambda: fake_srs.of_type(MsgType.RADIO_UPDATE)[-1]["Client"]["Name"] == "VEAF Passerelle"
    )
    updates = [m["Client"] for m in fake_srs.of_type(MsgType.RADIO_UPDATE)]
    announce = next(c for c in updates if c["Name"] == "ATIS Kobuleti")
    assert announce["Coalition"] == 2
    assert announce["LatLngPosition"] == {"lat": 41.93, "lng": 41.86, "alt": 18}
    assert announce["RadioInfo"]["radios"][1]["freq"] == 251e6
    p = fake_srs.voice[0].packet
    assert p.frequencies == (251e6, 124e6)
    assert p.modulations == (Modulation.AM, Modulation.AM)
    assert updates[-1]["Coalition"] == 0  # retour au repos


async def test_messages_never_overlap_and_numbers_are_contiguous(tx, fake_srs):
    """Deux messages, même sur deux fréquences différentes, passent l'un après l'autre."""
    q1 = tx.submit(message(0.4, freqs=(251.0,)))
    q2 = tx.submit(message(0.4, freqs=(124.0,)))
    q3 = tx.submit(message(0.4, freqs=(251.0,)))
    assert (q1, q2, q3) == (0, 1, 2)
    await wait_idle(tx)
    packets = [r.packet for r in fake_srs.voice]
    assert len(packets) == 30
    freqs = [p.frequencies[0] for p in packets]
    assert freqs == [251e6] * 10 + [124e6] * 10 + [251e6] * 10  # aucun entrelacement
    numbers = [p.packet_number for p in packets]
    assert numbers == list(range(numbers[0], numbers[0] + 30))  # croissants, sans trou


async def test_queue_count_and_pending(tx):
    assert tx.submit(message(0.3)) == 0
    assert tx.submit(message(0.3)) == 1
    assert tx.pending == 2
    await wait_idle(tx)
    assert tx.submit(message(0.1)) == 0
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


async def test_message_dropped_when_disconnected(tx, fake_srs):
    fake_srs.udp_echo = False
    fake_srs.drop_connections()
    await fake_srs.wait_for(lambda: not tx.conn.connected)
    tx.submit(message(0.2))
    await wait_idle(tx)
    assert fake_srs.voice == []

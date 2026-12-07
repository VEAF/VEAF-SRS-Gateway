"""Échanges TCP et UDP contre le faux serveur SRS : connexion, maintien, reconnexion."""

import asyncio

import pytest
from conftest import FAST

from srs_gateway.protocol import GUID_LEN, SRS_VERSION, Modulation, MsgType, Position
from srs_gateway.srs_client import NotConnected, SrsConnection


@pytest.fixture
async def conn(fake_srs):
    c = SrsConnection(fake_srs.host, fake_srs.port, "VEAF Passerelle", FAST)
    c.start()
    yield c
    await c.close()


async def test_connect_sync_and_udp_handshake(conn, fake_srs):
    await conn.wait_connected(2)
    assert conn.connected
    assert conn.server_version == "2.4.1.0"
    sync = fake_srs.of_type(MsgType.SYNC)[0]
    assert sync["Version"] == SRS_VERSION
    client = sync["Client"]
    assert client["ClientGuid"] == conn.guid and len(conn.guid) == GUID_LEN
    assert client["Name"] == "VEAF Passerelle"
    assert client["Coalition"] == 0
    assert "Gateway" not in client
    assert fake_srs.udp_pings >= 1


async def test_keepalive_ping_and_periodic_full_update(conn, fake_srs):
    await conn.wait_connected(2)
    await fake_srs.wait_for(lambda: len(fake_srs.of_type(MsgType.PING)) >= 1)
    await fake_srs.wait_for(lambda: len(fake_srs.of_type(MsgType.RADIO_UPDATE)) >= 1)
    pings = fake_srs.udp_pings
    await fake_srs.wait_for(lambda: fake_srs.udp_pings > pings)  # ping UDP régulier


async def test_reconnects_after_server_drop(conn, fake_srs):
    await conn.wait_connected(2)
    fake_srs.drop_connections()
    await fake_srs.wait_for(lambda: not conn.connected)
    await fake_srs.wait_for(lambda: fake_srs.connections >= 2)
    await conn.wait_connected(2)
    assert len(fake_srs.of_type(MsgType.SYNC)) >= 2


async def test_udp_short_outage_redoes_handshake_only(conn, fake_srs):
    """Écho UDP coupé brièvement : nouvelle mise en route UDP, la connexion TCP reste."""
    await conn.wait_connected(2)
    fake_srs.udp_echo = False
    await fake_srs.wait_for(lambda: not conn.connected, 3)
    fake_srs.udp_echo = True
    await conn.wait_connected(3)
    assert fake_srs.connections == 1


async def test_udp_long_outage_reconnects(conn, fake_srs):
    """Écho UDP coupé plus longtemps que le délai : la connexion entière est refaite."""
    await conn.wait_connected(2)
    fake_srs.udp_echo = False
    await fake_srs.wait_for(lambda: fake_srs.connections >= 2, 5)
    fake_srs.udp_echo = True
    await conn.wait_connected(3)


async def test_backoff_while_server_down():
    """Serveur absent : des essais espacés, sans exception qui remonte."""
    from fakesrs import FakeSrsServer

    server = await FakeSrsServer().start()
    port = server.port
    await server.stop()
    c = SrsConnection("127.0.0.1", port, "x", FAST)
    c.start()
    await asyncio.sleep(0.5)
    assert not c.connected
    with pytest.raises(NotConnected):
        await c.wait_connected(0.1)
    await c.close()


async def test_lost_sync_reply_is_resent(fake_srs):
    """SRS 2.4.1.0 perd parfois la réponse SYNC (connexions simultanées) : le SYNC repart, même connexion."""
    fake_srs.ignore_syncs = 2
    c = SrsConnection(fake_srs.host, fake_srs.port, "x", FAST)
    c.start()
    await c.wait_connected(2)
    assert len(fake_srs.of_type(MsgType.SYNC)) == 3
    assert fake_srs.connections == 1
    await c.close()


async def test_version_mismatch_is_not_connected():
    from fakesrs import FakeSrsServer

    server = await FakeSrsServer(version_mismatch=True).start()
    c = SrsConnection(server.host, server.port, "x", FAST)
    c.start()
    await server.wait_for(lambda: server.connections >= 2)  # refusé, puis nouvel essai
    assert not c.connected
    await c.close()
    await server.stop()


async def test_set_state_and_reset(conn, fake_srs):
    await conn.wait_connected(2)
    await conn.set_state(2, 251e6, Modulation.FM, Position(41.9, 41.8, 18))
    await fake_srs.wait_for(lambda: any(m["Client"]["Coalition"] == 2 for m in fake_srs.of_type(3)))
    update = next(m for m in fake_srs.of_type(MsgType.RADIO_UPDATE) if m["Client"]["Coalition"] == 2)
    client = update["Client"]
    assert client["Name"] == "VEAF Passerelle"  # le nom reste celui de la connexion
    assert client["LatLngPosition"] == {"lat": 41.9, "lng": 41.8, "alt": 18}
    assert client["RadioInfo"]["radios"][1]["freq"] == 251e6
    assert client["RadioInfo"]["radios"][1]["modulation"] == Modulation.FM
    await conn.reset_state()
    await fake_srs.wait_for(lambda: fake_srs.of_type(MsgType.RADIO_UPDATE)[-1]["Client"]["Coalition"] == 0)
    last = fake_srs.of_type(MsgType.RADIO_UPDATE)[-1]["Client"]
    assert all(r["modulation"] == Modulation.DISABLED for r in last["RadioInfo"]["radios"])


async def test_send_voice_requires_connection(fake_srs):
    c = SrsConnection(fake_srs.host, fake_srs.port, "x", FAST)
    with pytest.raises(NotConnected):
        c.send_voice(b"\x01", [251e6], [0])


async def test_send_voice_numbers_increase(conn, fake_srs):
    await conn.wait_connected(2)
    for _ in range(5):
        conn.send_voice(b"\x01\x02", [251e6, 124e6], [0, 1])
    await fake_srs.wait_for(lambda: len(fake_srs.voice) == 5)
    numbers = [r.packet.packet_number for r in fake_srs.voice]
    assert numbers == sorted(numbers) and len(set(numbers)) == 5
    p = fake_srs.voice[0].packet
    assert p.frequencies == (251e6, 124e6) and p.modulations == (0, 1)
    assert p.sender_guid == conn.guid == p.origin_guid

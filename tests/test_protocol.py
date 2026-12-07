import json
import re

import pytest

from srs_gateway.protocol import (
    GUID_LEN,
    MAX_RADIOS,
    SRS_VERSION,
    Modulation,
    MsgType,
    Position,
    ProtocolError,
    VoicePacket,
    client_state,
    decode_message,
    encode_message,
    mhz_to_hz,
    short_guid,
)

ORIGIN = "A" * GUID_LEN
SENDER = "B" * GUID_LEN

# Paquet de référence, écrit champ par champ d'après Common/Models/UDPVoicePacket.cs (little-endian) :
REFERENCE = (
    bytes.fromhex(
        "5600"  # longueur totale : 6 + 3 + 20 + 13 + 44 = 86
        "0300"  # longueur de l'audio
        "1400"  # longueur du bloc fréquences : 2 × 10
        "010203"  # audio Opus
        "00000080e9ebad41"
        "00"
        "00"  # 251 MHz en double, AM, pas de chiffrement
        "000000005c909d41"
        "01"
        "00"  # 124 MHz, FM, pas de chiffrement
        "a0860100"  # UnitId 100000
        "0700000000000000"  # numéro de paquet 7
        "00"  # retransmissions
    )
    + ORIGIN.encode()
    + SENDER.encode()
)


def reference_packet() -> VoicePacket:
    return VoicePacket(
        audio=b"\x01\x02\x03",
        frequencies=(251e6, 124e6),
        modulations=(Modulation.AM, Modulation.FM),
        encryptions=(0, 0),
        unit_id=100000,
        packet_number=7,
        retransmit=0,
        origin_guid=ORIGIN,
        sender_guid=SENDER,
    )


def test_encode_matches_reference_bytes():
    assert reference_packet().encode() == REFERENCE


def test_decode_reference_bytes():
    p = VoicePacket.decode(REFERENCE)
    assert p == reference_packet()


@pytest.mark.parametrize(
    "raw",
    [
        REFERENCE[:-1],  # tronqué
        REFERENCE + b"x",  # trop long
        b"\x00" * 10,
        REFERENCE[:2] + b"\xff\x00" + REFERENCE[4:],  # longueur audio fausse
    ],
)
def test_decode_rejects_malformed(raw):
    with pytest.raises(ProtocolError):
        VoicePacket.decode(raw)


def test_encode_rejects_inconsistent_lengths():
    p = reference_packet()
    bad = VoicePacket(p.audio, p.frequencies, (0,), p.encryptions, 1, 1, 0, ORIGIN, SENDER)
    with pytest.raises(ProtocolError):
        bad.encode()
    with pytest.raises(ProtocolError):
        VoicePacket(p.audio, (1.0,), (0,), (0,), 1, 1, 0, "court", SENDER).encode()


def test_short_guid():
    g = short_guid()
    assert len(g) == GUID_LEN
    assert re.fullmatch(r"[A-Za-z0-9_-]{22}", g)
    assert short_guid() != g


def test_mhz_to_hz_rounds_to_hz():
    assert mhz_to_hz(251.0) == 251_000_000.0
    assert mhz_to_hz(127.5) == 127_500_000.0
    assert mhz_to_hz(30.025) == 30_025_000.0


def test_encode_message_is_one_json_line_with_version():
    raw = encode_message(MsgType.PING)
    assert raw.endswith(b"\n") and raw.count(b"\n") == 1
    assert json.loads(raw) == {"MsgType": 1, "Version": SRS_VERSION}


def test_client_state_like_external_audio():
    state = client_state("G" * 22, "ATIS Kobuléti", 2, 251e6, Modulation.AM, Position(41.9, 41.8, 18))
    assert state["Name"] == "ATIS Kobuléti" and state["Coalition"] == 2
    assert "Gateway" not in state  # pas de mode Gateway à l'étape (a)
    radios = state["RadioInfo"]["radios"]
    assert len(radios) == MAX_RADIOS
    assert radios[1]["freq"] == 251e6 and radios[1]["modulation"] == Modulation.AM
    assert all(r["modulation"] == Modulation.DISABLED for i, r in enumerate(radios) if i != 1)
    assert state["LatLngPosition"] == {"lat": 41.9, "lng": 41.8, "alt": 18}
    # UTF-8 tel quel dans la ligne JSON
    assert "Kobuléti".encode() in encode_message(MsgType.RADIO_UPDATE, state)


def test_idle_state_has_no_radio():
    radios = client_state("G" * 22, "VEAF Passerelle", 0)["RadioInfo"]["radios"]
    assert all(r["modulation"] == Modulation.DISABLED for r in radios)


@pytest.mark.parametrize("line", [b"pas du json\n", b"[1,2]\n", b'{"Version":"x"}\n', b"\xff\xfe\n"])
def test_decode_message_rejects(line):
    with pytest.raises(ProtocolError):
        decode_message(line)

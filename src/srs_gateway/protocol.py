"""Protocole SRS 2.4.1.0 : messages TCP (JSON ligne par ligne) et paquets voix UDP.

Références dans le dépôt `ciribob/DCS-SimpleRadioStandalone` :
`Common/Models/NetworkMessage.cs`, `Common/Models/UDPVoicePacket.cs`, `Common/Models/ShortGuid.cs`,
`Common/Network/Client/TCPClientHandler.cs`, `Common/Network/Client/UDPVoiceHandler.cs`.
Détail dans `docs/ETUDE.md`, §1.
"""

from __future__ import annotations

import base64
import json
import math
import struct
import uuid
from dataclasses import dataclass
from enum import IntEnum

SRS_VERSION = "2.4.1.0"
"""Version annoncée au serveur. Le serveur refuse un client plus ancien que 1.9.0.0, jamais un plus récent."""

SAMPLE_RATE = 16000
FRAME_MS = 40
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000  # 640
GUID_LEN = 22
MAX_RADIOS = 11  # la radio 0 est l'intercom
UNIT_ID = 100000  # identifiant d'unité des clients externes (valeur de l'exe ExternalAudio)

UDP_PING_INTERVAL_S = 15.0
"""Le client SRS renvoie son GUID toutes les 15 s (`UDPVoiceHandler`)."""
UDP_TIMEOUT_S = 42.0
"""Sans réponse UDP pendant 42 s, le client SRS refait la mise en route."""
CLIENT_UPDATE_INTERVAL_S = 180.0
"""Un client doit envoyer au moins un message toutes les 180 s (`Constants.CLIENT_UPDATE_INTERVAL_LIMIT`)."""


class MsgType(IntEnum):
    UPDATE = 0
    PING = 1
    SYNC = 2
    RADIO_UPDATE = 3
    SERVER_SETTINGS = 4
    CLIENT_DISCONNECT = 5
    VERSION_MISMATCH = 6
    EXTERNAL_AWACS_MODE_PASSWORD = 7
    EXTERNAL_AWACS_MODE_DISCONNECT = 8
    GATEWAY_CLIENT_FULL_UPDATE = 9
    GATEWAY_CLIENT_METADATA_UPDATE = 10
    GATEWAY_CLIENT_DISCONNECT = 11


class Modulation(IntEnum):
    AM = 0
    FM = 1
    INTERCOM = 2
    DISABLED = 3
    HAVEQUICK = 4
    SATCOM = 5
    MIDS = 6
    SINCGARS = 7


FREQ_TOLERANCE_HZ = 500.0
"""Deux fréquences à moins de 500 Hz sont la même pour SRS (`RadioBase.FreqCloseEnough`)."""


def freq_close_enough(a_hz: float, b_hz: float) -> bool:
    return abs(a_hz - b_hz) < FREQ_TOLERANCE_HZ


class ProtocolError(ValueError):
    """Données reçues qui ne respectent pas le format SRS."""


def short_guid() -> str:
    """ShortGuid SRS : base64 url-safe d'un GUID, sans le `==` final, 22 caractères ASCII."""
    return base64.urlsafe_b64encode(uuid.uuid4().bytes).decode("ascii")[:GUID_LEN]


def mhz_to_hz(mhz: float) -> float:
    """SRS transporte les fréquences en Hz ; on arrondit au Hz pour éviter 251.0e6 + 3e-8."""
    return float(round(mhz * 1_000_000))


# --------------------------------------------------------------------------- TCP


@dataclass(frozen=True)
class Position:
    lat: float = 0.0
    lon: float = 0.0
    alt: float = 0.0


def _radio(freq_hz: float | None, modulation: Modulation = Modulation.AM) -> dict:
    if freq_hz is None:
        return {
            "enc": False,
            "encKey": 0,
            "freq": 1.0,
            "modulation": int(Modulation.DISABLED),
            "secFreq": 1.0,
            "retransmit": False,
        }
    return {
        "enc": False,
        "encKey": 0,
        "freq": freq_hz,
        "modulation": int(modulation),
        "secFreq": 1.0,
        "retransmit": False,
    }


def client_state(
    guid: str,
    name: str,
    coalition: int,
    freq_hz: float | None = None,
    modulation: Modulation = Modulation.AM,
    position: Position | None = None,
    gateway: bool = False,
) -> dict:
    """État `SRClientBase` d'un client externe, comme l'exe ExternalAudio le construit.

    La radio 1 est réglée sur la fréquence d'émission (ExternalAudio fait de même avec la première
    fréquence) ; sans fréquence, toutes les radios sont coupées : la passerelle n'écoute rien.
    Une position nulle (0, 0) est considérée invalide par les clients : le message est entendu sans
    limite de portée.

    `gateway` : drapeau `Gateway` de SRS (2.3.2.0 et plus) ; le serveur envoie alors à ce client toutes
    les transmissions, toutes fréquences et coalitions (`UDPVoiceRouter.GenerateOutgoingPacket`). Le
    serveur garde le client tel qu'il l'a reçu au premier message (`ServerSync.HandleConnectedClient`) :
    le drapeau doit donc être dans le SYNC, une mise à jour ultérieure ne le change pas.
    """
    radios = [_radio(None) for _ in range(MAX_RADIOS)]
    if freq_hz is not None:
        radios[1] = _radio(freq_hz, modulation)
    pos = position or Position()
    state = {
        "ClientGuid": guid,
        "Name": name,
        "Coalition": coalition,
        "AllowRecord": False,
        "Seat": 0,
        "LatLngPosition": {"lat": pos.lat, "lng": pos.lon, "alt": pos.alt},
        "RadioInfo": {
            "radios": radios,
            "unit": "EXTERNAL",
            "unitId": UNIT_ID,
            "ambient": {"vol": 1.0, "abType": ""},
        },
    }
    if gateway:
        state["Gateway"] = True
    return state


def encode_message(msg_type: MsgType, client: dict | None = None) -> bytes:
    """Un `NetworkMessage` JSON suivi de `\\n`, avec la version du protocole."""
    msg: dict = {"MsgType": int(msg_type), "Version": SRS_VERSION}
    if client is not None:
        msg["Client"] = client
    return (json.dumps(msg, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def decode_message(line: bytes) -> dict:
    try:
        msg = json.loads(line)
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ProtocolError(f"ligne TCP illisible : {e}") from e
    if not isinstance(msg, dict) or not isinstance(msg.get("MsgType"), int):
        raise ProtocolError("message TCP sans MsgType")
    return msg


# --------------------------------------------------------------------------- UDP

_HEADER = struct.Struct("<HHH")
_FREQ = struct.Struct("<dBB")
_FIXED = struct.Struct("<IQB")
_FIXED_LEN = _FIXED.size + 2 * GUID_LEN


@dataclass(frozen=True)
class VoicePacket:
    audio: bytes
    frequencies: tuple[float, ...]  # Hz
    modulations: tuple[int, ...]
    encryptions: tuple[int, ...]
    unit_id: int
    packet_number: int
    retransmit: int
    origin_guid: str
    sender_guid: str

    def encode(self) -> bytes:
        n = len(self.frequencies)
        if not n or len(self.modulations) != n or len(self.encryptions) != n:
            raise ProtocolError("fréquences, modulations et chiffrements doivent avoir la même longueur")
        if len(self.origin_guid) != GUID_LEN or len(self.sender_guid) != GUID_LEN:
            raise ProtocolError("un GUID SRS fait 22 caractères")
        freq_part = b"".join(
            _FREQ.pack(f, m, e)
            for f, m, e in zip(self.frequencies, self.modulations, self.encryptions, strict=True)
        )
        fixed = (
            _FIXED.pack(self.unit_id, self.packet_number, self.retransmit)
            + self.origin_guid.encode("ascii")
            + self.sender_guid.encode("ascii")
        )
        total = _HEADER.size + len(self.audio) + len(freq_part) + len(fixed)
        if total > 0xFFFF:
            raise ProtocolError("paquet voix trop long")
        return _HEADER.pack(total, len(self.audio), len(freq_part)) + self.audio + freq_part + fixed

    @classmethod
    def decode(cls, raw: bytes) -> VoicePacket:
        if len(raw) < _HEADER.size + _FIXED_LEN:
            raise ProtocolError("paquet voix trop court")
        total, audio_len, freq_len = _HEADER.unpack_from(raw, 0)
        if (
            total != len(raw)
            or freq_len % _FREQ.size
            or _HEADER.size + audio_len + freq_len + _FIXED_LEN != total
        ):
            raise ProtocolError("longueurs du paquet voix incohérentes")
        off = _HEADER.size
        audio = raw[off : off + audio_len]
        off += audio_len
        freqs, mods, encs = [], [], []
        for _ in range(freq_len // _FREQ.size):
            f, m, e = _FREQ.unpack_from(raw, off)
            if not math.isfinite(f):
                raise ProtocolError("fréquence non finie")
            freqs.append(f)
            mods.append(m)
            encs.append(e)
            off += _FREQ.size
        unit_id, number, retransmit = _FIXED.unpack_from(raw, off)
        off += _FIXED.size
        try:
            origin = raw[off : off + GUID_LEN].decode("ascii")
            sender = raw[off + GUID_LEN : off + 2 * GUID_LEN].decode("ascii")
        except UnicodeDecodeError as e:
            raise ProtocolError("GUID non ASCII") from e
        return cls(audio, tuple(freqs), tuple(mods), tuple(encs), unit_id, number, retransmit, origin, sender)

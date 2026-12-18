"""Ogg Opus (RFC 7845) : les trames Opus d'un enregistrement, dans un fichier que tout navigateur lit.

Les trames ne sont pas réencodées : chacune devient un paquet Ogg. Une page porte au plus 50 trames (2 s),
pour qu'un lecteur puisse commencer à jouer avant la fin du téléchargement.
"""

from __future__ import annotations

import struct
from collections.abc import Iterable, Iterator

from .protocol import FRAME_MS

OGG_RATE = 48_000  # les positions Ogg Opus se comptent toujours à 48 kHz (RFC 7845, §4)
FRAME_GRANULE = OGG_RATE * FRAME_MS // 1000  # 1920 pour une trame de 40 ms
PACKETS_PER_PAGE = 50
MAX_PACKET = 4000  # une trame plus grosse n'est pas de l'Opus (même borne que l'encodeur, `opus.py`)
SERIAL = 0x56454146  # « VEAF » : un seul flux par fichier, le numéro n'a pas d'autre rôle


def _crc_table() -> list[int]:
    table = []
    for i in range(256):
        r = i << 24
        for _ in range(8):
            r = ((r << 1) ^ 0x04C11DB7) if r & 0x80000000 else (r << 1)
        table.append(r & 0xFFFFFFFF)
    return table


_CRC = _crc_table()


def ogg_crc(data: bytes) -> int:
    """CRC 32 de l'Ogg : polynôme 0x04C11DB7, sans réflexion, départ à 0 (RFC 3533, §6)."""
    crc = 0
    for b in data:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ _CRC[((crc >> 24) & 0xFF) ^ b]
    return crc


def _page(packets: list[bytes], granule: int, sequence: int, flags: int) -> bytes:
    lacing = bytearray()
    for p in packets:
        lacing += b"\xff" * (len(p) // 255) + bytes([len(p) % 255])
    if len(lacing) > 255:
        raise ValueError("trop de segments pour une page Ogg")
    header = struct.pack("<4sBBqIIIB", b"OggS", 0, flags, granule, SERIAL, sequence, 0, len(lacing))
    page = bytearray(header + lacing + b"".join(packets))
    struct.pack_into("<I", page, 22, ogg_crc(bytes(page)))
    return bytes(page)


def opus_head(pre_skip: int = 0, input_rate: int = 16_000) -> bytes:
    """En-tête OpusHead : mono, gain nul, famille de canaux 0."""
    return struct.pack("<8sBBHIhB", b"OpusHead", 1, 1, pre_skip, input_rate, 0, 0)


def opus_tags(vendor: str = "VEAF SRS Gateway") -> bytes:
    v = vendor.encode()
    return b"OpusTags" + struct.pack("<I", len(v)) + v + struct.pack("<I", 0)


def ogg_opus(frames: Iterable[bytes], pre_skip: int = 0) -> Iterator[bytes]:
    """Les pages d'un fichier Ogg Opus, une à une : en-têtes, puis les trames de 40 ms dans l'ordre.

    Un générateur : la réponse HTTP part page par page, sans tout tenir en mémoire.
    """
    yield _page([opus_head(pre_skip)], 0, 0, 0x02)  # début de flux
    yield _page([opus_tags()], 0, 1, 0)
    sequence, granule, batch, segments = 2, 0, [], 0
    for frame in frames:
        if len(frame) > MAX_PACKET:
            raise ValueError(f"trame Opus de {len(frame)} octets (au plus {MAX_PACKET})")
        need = len(frame) // 255 + 1
        if batch and (len(batch) == PACKETS_PER_PAGE or segments + need > 255):
            yield _page(batch, granule, sequence, 0)
            sequence, batch, segments = sequence + 1, [], 0
        batch.append(frame)
        segments += need
        granule += FRAME_GRANULE
    # La dernière page porte la fin de flux, même vide (un fichier sans audio reste lisible).
    yield _page(batch, granule, sequence, 0x04)

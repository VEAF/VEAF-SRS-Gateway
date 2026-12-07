"""libopus par ctypes : la bibliothèque du système (`libopus0` sous Debian), ou un chemin configuré.

SRS encode en 16 kHz mono, trames de 40 ms, mode VoIP, débit par défaut de libopus
(`DCS-SR-ExternalAudio/Audio/AudioGenerator.cs`).
"""

from __future__ import annotations

import ctypes
import ctypes.util
import sys

import numpy as np

from .protocol import FRAME_SAMPLES, SAMPLE_RATE

OPUS_APPLICATION_VOIP = 2048
_MAX_PACKET = 4000


class OpusError(RuntimeError):
    pass


def load_library(path: str | None = None) -> ctypes.CDLL:
    """Charge libopus : `path` s'il est donné, sinon la bibliothèque trouvée par le système."""
    if not path:
        path = ctypes.util.find_library("opus") or ("opus.dll" if sys.platform == "win32" else "libopus.so.0")
    try:
        lib = ctypes.CDLL(path)
    except OSError as e:
        raise OpusError(f"libopus introuvable ({path}) : installer libopus0 ou régler opus.library") from e
    lib.opus_encoder_create.restype = ctypes.c_void_p
    lib.opus_encoder_create.argtypes = [
        ctypes.c_int32,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_int),
    ]
    lib.opus_encoder_destroy.restype = None
    lib.opus_encoder_destroy.argtypes = [ctypes.c_void_p]
    lib.opus_encode.restype = ctypes.c_int32
    lib.opus_encode.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_int16),
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int32,
    ]
    lib.opus_decoder_create.restype = ctypes.c_void_p
    lib.opus_decoder_create.argtypes = [ctypes.c_int32, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
    lib.opus_decoder_destroy.restype = None
    lib.opus_decoder_destroy.argtypes = [ctypes.c_void_p]
    lib.opus_decode.restype = ctypes.c_int
    lib.opus_decode.argtypes = [
        ctypes.c_void_p,
        ctypes.c_char_p,
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_int16),
        ctypes.c_int,
        ctypes.c_int,
    ]
    return lib


class Encoder:
    """Encodeur Opus 16 kHz mono VoIP. Un encodeur par émission : l'état Opus repart de zéro."""

    def __init__(self, lib: ctypes.CDLL):
        self._lib = lib
        err = ctypes.c_int()
        self._handle = lib.opus_encoder_create(SAMPLE_RATE, 1, OPUS_APPLICATION_VOIP, ctypes.byref(err))
        if err.value != 0 or not self._handle:
            raise OpusError(f"opus_encoder_create : erreur {err.value}")
        self._out = ctypes.create_string_buffer(_MAX_PACKET)

    def encode(self, frame: np.ndarray) -> bytes:
        if frame.shape != (FRAME_SAMPLES,):
            raise ValueError(f"une trame fait {FRAME_SAMPLES} échantillons")
        pcm = np.ascontiguousarray(frame, dtype=np.int16)
        n = self._lib.opus_encode(
            self._handle,
            pcm.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)),
            FRAME_SAMPLES,
            self._out,
            _MAX_PACKET,
        )
        if n <= 0:
            raise OpusError(f"opus_encode : erreur {n}")
        return self._out.raw[:n]

    def close(self) -> None:
        if self._handle:
            self._lib.opus_encoder_destroy(self._handle)
            self._handle = None

    def __del__(self):
        self.close()


class Decoder:
    """Décodeur Opus 16 kHz mono : sert aux tests et au contrôle d'un écho."""

    def __init__(self, lib: ctypes.CDLL):
        self._lib = lib
        err = ctypes.c_int()
        self._handle = lib.opus_decoder_create(SAMPLE_RATE, 1, ctypes.byref(err))
        if err.value != 0 or not self._handle:
            raise OpusError(f"opus_decoder_create : erreur {err.value}")

    def decode(self, data: bytes) -> np.ndarray:
        pcm = np.zeros(SAMPLE_RATE * 120 // 1000, dtype=np.int16)  # 120 ms, la plus longue trame Opus
        n = self._lib.opus_decode(
            self._handle, data, len(data), pcm.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)), len(pcm), 0
        )
        if n <= 0:
            raise OpusError(f"opus_decode : erreur {n}")
        return pcm[:n].copy()

    def close(self) -> None:
        if self._handle:
            self._lib.opus_decoder_destroy(self._handle)
            self._handle = None

    def __del__(self):
        self.close()


def encode_pcm(lib: ctypes.CDLL, pcm: np.ndarray) -> list[bytes]:
    """PCM int16 16 kHz mono → trames Opus de 40 ms (la dernière est complétée de silence)."""
    pad = (-len(pcm)) % FRAME_SAMPLES
    if pad:
        pcm = np.concatenate([pcm, np.zeros(pad, dtype=np.int16)])
    enc = Encoder(lib)
    try:
        return [enc.encode(pcm[i : i + FRAME_SAMPLES]) for i in range(0, len(pcm), FRAME_SAMPLES)]
    finally:
        enc.close()

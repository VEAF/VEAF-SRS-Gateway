"""Traitement audio : rééchantillonnage vers 16 kHz et décodage des fichiers MP3/OGG.

- Rééchantillonnage : filtre polyphase à sinus cardinal fenêtré (Kaiser), comme `scipy.signal.resample_poly`,
  écrit en NumPy pour ne pas ajouter SciPy à l'image (et à la question du CPU kvm64).
- Décodage : `ffmpeg` du système (paquet Debian, compilé pour le x86-64 de base, donc sûr sur kvm64),
  appelé avec le démultiplexeur imposé (`-f mp3` ou `-f ogg`) pour qu'il ne devine aucun autre format.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import shutil
from functools import lru_cache

import numpy as np

from .protocol import SAMPLE_RATE


class AudioError(ValueError):
    """Fichier audio refusé ou illisible."""


# --------------------------------------------------------------------------- Rééchantillonnage

_KAISER_BETA = 5.0
_HALF_LEN_FACTOR = 10  # taille du filtre, comme scipy.signal.resample_poly
_CHUNK = 16384  # sorties calculées par bloc, pour borner la mémoire


@lru_cache(maxsize=8)
def _polyphase_filter(up: int, down: int) -> tuple[np.ndarray, int]:
    """Coefficients rangés par phase : `table[p, k] = h[p + k * up]`, et le décalage du centre."""
    max_rate = max(up, down)
    half_len = _HALF_LEN_FACTOR * max_rate
    n = np.arange(-half_len, half_len + 1, dtype=np.float64)
    cutoff = 0.5 / max_rate  # en cycles par échantillon du signal suréchantillonné
    h = 2 * cutoff * np.sinc(2 * cutoff * n) * np.kaiser(len(n), _KAISER_BETA)
    h *= up / h.sum()  # gain unité malgré l'insertion de zéros
    taps = math.ceil(len(h) / up)
    h = np.concatenate([h, np.zeros(taps * up - len(h))])
    return h.reshape(taps, up).T.copy(), half_len


def resample(pcm: np.ndarray, src_rate: int, dst_rate: int = SAMPLE_RATE) -> np.ndarray:
    """Rééchantillonne un signal mono. Entrée int16 ou flottante ; sortie int16."""
    x = np.asarray(pcm, dtype=np.float64).ravel()
    if src_rate <= 0 or dst_rate <= 0:
        raise ValueError("fréquence d'échantillonnage invalide")
    if src_rate == dst_rate or not len(x):
        return np.clip(np.round(x), -32768, 32767).astype(np.int16)
    g = math.gcd(src_rate, dst_rate)
    up, down = dst_rate // g, src_rate // g
    table, half = _polyphase_filter(up, down)
    taps = table.shape[1]
    n_out = math.ceil(len(x) * up / down)
    # y[m] = somme_k h[p + k*up] * x[base - k],
    # avec p = (m*down + half) % up et base = (m*down + half - p) / up
    xpad = np.concatenate([np.zeros(taps), x, np.zeros(taps)])
    out = np.empty(n_out, dtype=np.float64)
    k = np.arange(taps)
    for start in range(0, n_out, _CHUNK):
        m = np.arange(start, min(start + _CHUNK, n_out), dtype=np.int64)
        pos = m * down + half
        p = pos % up
        base = (pos - p) // up
        idx = (base[:, None] - k[None, :]) + taps  # décalage du remplissage à gauche
        idx = np.clip(idx, 0, len(xpad) - 1)  # au-delà du remplissage : des zéros de toute façon
        out[start : start + len(m)] = np.einsum("ij,ij->i", table[p], xpad[idx])
    return np.clip(np.round(out), -32768, 32767).astype(np.int16)


# --------------------------------------------------------------------------- Décodage de fichiers


def sniff_format(data: bytes) -> str:
    """`mp3` ou `ogg` d'après les premiers octets ; tout le reste est refusé."""
    if data[:4] == b"OggS":
        return "ogg"
    if data[:3] == b"ID3" or (len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0):
        return "mp3"
    raise AudioError("format non reconnu : seuls MP3 et OGG sont acceptés")


def _kill(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()


def ffmpeg_path() -> str | None:
    return shutil.which("ffmpeg")


async def decode_file(data: bytes, max_seconds: float, timeout_s: float = 30.0) -> np.ndarray:
    """MP3 ou OGG → PCM int16 16 kHz mono, tronqué à `max_seconds`."""
    fmt = sniff_format(data)
    exe = ffmpeg_path()
    if exe is None:
        raise RuntimeError("ffmpeg introuvable : l'installer (paquet Debian ffmpeg)")
    proc = await asyncio.create_subprocess_exec(
        exe,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        fmt,
        "-i",
        "pipe:0",
        "-t",
        f"{max_seconds:.3f}",
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(SAMPLE_RATE),
        "-f",
        "s16le",
        "pipe:1",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(data), timeout_s)
    except TimeoutError:
        _kill(proc)
        await proc.wait()
        raise AudioError("décodage trop long") from None
    except BaseException:  # annulation (arrêt du service, client parti) : pas de ffmpeg orphelin
        _kill(proc)
        raise
    if proc.returncode != 0 or len(out) < 2:
        detail = err.decode("utf-8", "replace").strip().splitlines()[-1:] or ["aucun son"]
        raise AudioError(f"fichier {fmt} illisible : {detail[0][:200]}")
    return np.frombuffer(out[: len(out) // 2 * 2], dtype="<i2").astype(np.int16)

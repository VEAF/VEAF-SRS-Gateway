"""Synthèse vocale Piper, limitée à un thread, avec cache disque des messages déjà dits."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

from .audio import resample
from .protocol import SAMPLE_RATE
from .radio_speech import RadioSpeech, clean

log = logging.getLogger(__name__)

CACHE_FORMAT = "v1"  # à changer si le contenu du cache change (rééchantillonneur, format)


SILENCE_RMS = 300  # sous ce niveau (int16, fenêtre de 10 ms), Piper ne parle pas
# En fin de son, seuil plus bas : l'explosion d'une consonne finale (le k de « cinq », de « lac ») est
# faible, de 50 à 250 ; le silence de Piper reste sous 30. Mesuré le 2026-12-07.
SILENCE_END_RMS = 60
SILENCE_MARGIN_S = 0.02  # gardé de part et d'autre de la voix : ne pas couper une attaque ou une fin


def trim_silence(pcm: np.ndarray, start: bool = True, end: bool = True) -> np.ndarray:
    """Retire le silence de début et/ou de fin d'un PCM 16 kHz. Un PCM sans voix est rendu vide."""
    win = SAMPLE_RATE // 100
    n = len(pcm) // win
    if n == 0:
        return pcm[:0]
    rms = np.sqrt((pcm[: n * win].astype(np.float64).reshape(n, win) ** 2).mean(axis=1))
    voiced = np.flatnonzero(rms >= SILENCE_RMS)
    if not len(voiced):
        return pcm[:0]
    tail = np.flatnonzero(rms >= SILENCE_END_RMS)  # contient `voiced` : jamais vide ici
    margin = round(SILENCE_MARGIN_S * SAMPLE_RATE)
    first = max(0, voiced[0] * win - margin) if start else 0
    last = min(len(pcm), (tail[-1] + 1) * win + margin) if end else len(pcm)
    return pcm[first:last]


class VoiceError(ValueError):
    """Voix inconnue ou non autorisée."""


def _load_piper_voice(model: Path, threads: int):
    """Charge une voix Piper avec une session ONNX limitée à `threads` threads.

    `PiperVoice.load` crée une session avec les réglages par défaut (autant de threads que de cœurs) :
    on construit la session nous-mêmes. Sur docker2 (CPU kvm64, vCPU partagés avec DCS), un thread
    étale la charge au lieu d'occuper les 4 vCPU (mesure S1 bis, `docs/ETUDE.md` §10).
    """
    import onnxruntime
    from piper_tts import PiperVoice
    from piper_tts.config import PiperConfig

    config = json.loads(Path(f"{model}.json").read_text(encoding="utf-8"))
    opts = onnxruntime.SessionOptions()
    opts.intra_op_num_threads = threads
    opts.inter_op_num_threads = threads
    opts.execution_mode = onnxruntime.ExecutionMode.ORT_SEQUENTIAL
    session = onnxruntime.InferenceSession(str(model), sess_options=opts, providers=["CPUExecutionProvider"])
    return PiperVoice(config=PiperConfig.from_dict(config), session=session)


class PcmCache:
    """Cache disque du PCM 16 kHz déjà synthétisé, clé = (voix, texte dit par Piper).

    Taille bornée : au-delà, les fichiers les moins récemment utilisés partent.
    """

    def __init__(self, directory: Path, max_bytes: int):
        self.directory = directory
        self.max_bytes = max_bytes
        self._lock = threading.Lock()
        directory.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def key(voice: str, text: str) -> str:
        return hashlib.sha256(f"{CACHE_FORMAT}\0{voice}\0{text}".encode()).hexdigest()

    def _path(self, key: str) -> Path:
        return self.directory / f"{key}.s16"

    def get(self, key: str) -> np.ndarray | None:
        path = self._path(key)
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            return None
        with contextlib.suppress(OSError):
            os.utime(path)  # dernier usage : décide de l'ordre d'éviction
        return np.frombuffer(data[: len(data) // 2 * 2], dtype="<i2").astype(np.int16)

    def put(self, key: str, pcm: np.ndarray) -> None:
        if self.max_bytes <= 0:
            return
        path = self._path(key)
        tmp = path.with_suffix(".tmp")
        with self._lock:
            tmp.write_bytes(pcm.astype("<i2").tobytes())
            os.replace(tmp, path)
            self._evict()

    def _evict(self) -> None:
        files = []
        for p in self.directory.glob("*.s16"):
            try:
                st = p.stat()
            except FileNotFoundError:
                continue
            files.append((st.st_mtime, st.st_size, p))
        total = sum(size for _, size, _ in files)
        for _, size, p in sorted(files):
            if total <= self.max_bytes:
                break
            p.unlink(missing_ok=True)
            total -= size


class TtsEngine:
    """Synthèse Piper dans un unique thread de travail : un seul message synthétisé à la fois."""

    def __init__(
        self,
        voices_dir: Path,
        allowed: list[str],
        default_voice: str,
        threads: int,
        cache: PcmCache | None,
        speech: RadioSpeech | None = None,
        max_seconds: float | None = None,
    ):
        self.voices_dir = voices_dir
        self.default_voice = default_voice
        self.threads = threads
        self.cache = cache
        self.speech = speech
        self.max_samples = None if max_seconds is None else round(max_seconds * SAMPLE_RATE)
        self._voices: dict = {}
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="piper")
        self.available = [
            v for v in allowed if self._model(v).is_file() and Path(f"{self._model(v)}.json").is_file()
        ]
        missing = sorted(set(allowed) - set(self.available))
        if missing:
            log.warning("Voix autorisées mais absentes de %s : %s", voices_dir, ", ".join(missing))
        if default_voice not in self.available:
            raise VoiceError(f"voix par défaut {default_voice} absente de {voices_dir}")

    def _model(self, voice: str) -> Path:
        return self.voices_dir / f"{voice}.onnx"

    def resolve(self, voice: str | None) -> str:
        name = voice or self.default_voice
        if name not in self.available:
            raise VoiceError(f"voix inconnue : {name} (disponibles : {', '.join(self.available)})")
        return name

    def _synthesize_blocking(self, text: str, voice: str) -> np.ndarray:
        piper_voice = self._voices.get(voice)
        if piper_voice is None:
            log.info("Chargement de la voix %s", voice)
            piper_voice = self._voices[voice] = _load_piper_voice(self._model(voice), self.threads)
        chunks = list(piper_voice.synthesize(text))
        if not chunks:
            return np.zeros(0, dtype=np.int16)
        pcm = np.concatenate([c.audio_int16_array for c in chunks])
        return resample(pcm, chunks[0].sample_rate, SAMPLE_RATE)

    def spoken(self, text: str, voice: str) -> list[str | float]:
        """Ce que Piper dira, la règle « parler radio » appliquée (`radio_speech`) : des morceaux de
        texte et des silences en secondes."""
        return self.speech.segments(text, voice) if self.speech is not None else [clean(text)]

    def _synthesize_segments_blocking(self, segments: list[str | float], voice: str) -> np.ndarray:
        """Chaque morceau synthétisé à part, puis recollé avec les silences demandés.

        Piper entoure un morceau de son propre silence : on le retire du côté d'un silence demandé,
        pour que la pause entendue soit celle de la configuration.
        Le son est coupé à `max_seconds` (`limits.max_audio_seconds`), comme un fichier de `/play` :
        les silences des coordonnées allongent beaucoup un texte qui en est rempli. La synthèse s'arrête
        dès que la borne est atteinte.
        """
        if len(segments) == 1:
            pcm = self._synthesize_blocking(str(segments[0]), voice)
        else:
            parts, total = [], 0
            for i, seg in enumerate(segments):
                if self.max_samples is not None and total >= self.max_samples:
                    break
                if isinstance(seg, str):
                    piece = self._synthesize_blocking(seg, voice)
                    piece = trim_silence(piece, start=i > 0, end=i < len(segments) - 1)
                else:
                    piece = np.zeros(round(seg * SAMPLE_RATE), dtype=np.int16)
                parts.append(piece)
                total += len(piece)
            pcm = np.concatenate(parts) if parts else np.zeros(0, dtype=np.int16)
        if self.max_samples is not None and len(pcm) > self.max_samples:
            log.warning("Texte trop long à dire : son coupé à %g s", self.max_samples / SAMPLE_RATE)
            pcm = pcm[: self.max_samples]
        return pcm

    async def synthesize(self, text: str, voice: str) -> np.ndarray:
        """Texte → PCM int16 16 kHz mono, depuis le cache si possible.

        La clé du cache porte sur le texte transformé et ses silences : un changement de la règle ou
        des pauses ne ressert pas l'ancien rendu.
        """
        segments = self.spoken(text, voice)
        text = "".join(s if isinstance(s, str) else f"\0{s:g}\0" for s in segments)
        log.debug("Texte dit (%s) : %s", voice, text.replace("\0", "|"))
        key = PcmCache.key(voice, text)
        loop = asyncio.get_running_loop()
        if (
            self.cache is not None
            and (pcm := await loop.run_in_executor(None, self.cache.get, key)) is not None
        ):
            log.debug("Cache TTS : %s", key[:12])
            return pcm
        pcm = await loop.run_in_executor(self._executor, self._synthesize_segments_blocking, segments, voice)
        if self.cache is not None and len(pcm):
            await loop.run_in_executor(None, self.cache.put, key, pcm)
        return pcm

    def close(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)

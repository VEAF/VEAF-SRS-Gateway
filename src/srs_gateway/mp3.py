"""MP3 à débit constant : la piste mixée que Tacview lit sur un Windows sans pack de codecs.

Tacview lit l'audio par les décodeurs de Windows, qui n'en ont aucun pour l'Opus ; il lit le MP3, et
déconseille le débit variable, qui se cale mal (doc Tacview, « Synchronized Audio/Video Playback »).

L'encodeur est `libmp3lame` du `ffmpeg` du système (paquet Debian de l'image). Mono 16 kHz, comme la voix
SRS : c'est du MPEG-2 Layer III, trames de 576 échantillons (36 ms). 32 kbit/s gardent la voix jusqu'à
7 kHz environ ; à 24 kbit/s, LAME coupe vers 5,5 kHz. 32 kbit/s font 4 000 octets par seconde, 14,4 Mo
par heure, silence compris : en débit constant, une trame de silence coûte autant qu'une trame de parole.

Ni en-tête Xing/Info ni étiquette ID3 : le fichier n'est que des trames, toutes de la même taille, et sa
durée se lit à sa taille. LAME ajoute en tête un retard d'environ 1 100 échantillons (70 ms), qu'un
décodeur sans en-tête Info ne retire pas : la voix arrive 70 ms plus tard, sans effet sur le calage.
"""

from __future__ import annotations

import contextlib
import subprocess
import tempfile
from collections.abc import Iterable
from typing import IO

import numpy as np

from .audio import ffmpeg_path
from .protocol import SAMPLE_RATE

BITRATE_KBPS = 32
ENCODE_TIMEOUT_S = 600.0  # après la dernière écriture ; 6 h de piste s'encodent en bien moins


class Mp3Error(RuntimeError):
    """ffmpeg absent, ou l'encodage a échoué."""


def encode_mp3(pcm: Iterable[np.ndarray], out: IO[bytes]) -> None:
    """Encode du PCM int16 16 kHz mono, morceau par morceau, en MP3 CBR écrit dans `out`.

    `out` doit être un vrai fichier (`fileno`) : ffmpeg y écrit directement, et le PCM lui arrive par
    un tube, sans que la piste entière soit jamais en mémoire.
    """
    exe = ffmpeg_path()
    if exe is None:
        raise Mp3Error("ffmpeg introuvable : l'installer (paquet Debian ffmpeg)")
    with tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(
            [
                exe,
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "s16le",
                "-ar",
                str(SAMPLE_RATE),
                "-ac",
                "1",
                "-i",
                "pipe:0",
                "-c:a",
                "libmp3lame",
                "-b:a",
                f"{BITRATE_KBPS}k",  # sans -q:a ni -abr : débit constant
                "-write_xing",
                "0",
                "-id3v2_version",
                "0",
                "-write_id3v1",
                "0",
                "-map_metadata",
                "-1",
                "-f",
                "mp3",
                "pipe:1",
            ],
            stdin=subprocess.PIPE,
            stdout=out,
            stderr=err,
        )
        try:
            assert proc.stdin is not None
            try:
                for chunk in pcm:
                    proc.stdin.write(np.ascontiguousarray(chunk, dtype="<i2").tobytes())
                proc.stdin.close()
            except BrokenPipeError:  # ffmpeg est parti : son message dit pourquoi
                with contextlib.suppress(OSError):
                    proc.stdin.close()
            proc.wait(timeout=ENCODE_TIMEOUT_S)
        except BaseException:  # annulation, délai dépassé : pas de ffmpeg orphelin
            with contextlib.suppress(OSError):
                proc.kill()
            proc.wait()
            raise
        if proc.returncode != 0:
            err.seek(0)
            detail = err.read().decode("utf-8", "replace").strip().splitlines()[-1:] or ["sans message"]
            raise Mp3Error(f"encodage MP3 : ffmpeg a rendu {proc.returncode} ({detail[0][:200]})")

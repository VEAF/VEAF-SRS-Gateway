import subprocess

import numpy as np
import pytest
from conftest import tone

from srs_gateway.audio import AudioError, decode_file, ffmpeg_path, resample, sniff_format
from srs_gateway.opus import Decoder, encode_pcm
from srs_gateway.protocol import FRAME_SAMPLES, SAMPLE_RATE

PIPER_RATE = 22050  # taux des voix Piper « medium »


def peak_hz(pcm: np.ndarray, rate: int) -> float:
    spectrum = np.abs(np.fft.rfft(pcm.astype(np.float64) * np.hanning(len(pcm))))
    return float(np.fft.rfftfreq(len(pcm), 1 / rate)[np.argmax(spectrum)])


def rms(pcm: np.ndarray) -> float:
    return float(np.sqrt(np.mean(pcm.astype(np.float64) ** 2)))


def test_resample_keeps_frequency_amplitude_and_duration():
    src = tone(1.0, 1000, PIPER_RATE)
    out = resample(src, PIPER_RATE, SAMPLE_RATE)
    assert out.dtype == np.int16
    assert len(out) == SAMPLE_RATE
    assert abs(peak_hz(out, SAMPLE_RATE) - 1000) < 2
    core = slice(1000, -1000)  # hors des bords
    assert rms(out[core]) == pytest.approx(rms(src[1000:-1000]), rel=0.01)


def test_resample_matches_ideal_sine():
    """Écart à une sinusoïde parfaite à 16 kHz : l'interpolation linéaire du spike ferait bien pire."""
    out = resample(tone(1.0, 3000, PIPER_RATE), PIPER_RATE, SAMPLE_RATE).astype(np.float64)
    ideal = tone(1.0, 3000, SAMPLE_RATE).astype(np.float64)
    err = rms((out - ideal)[1000:-1000]) / rms(ideal)
    assert err < 0.01


def test_resample_removes_alias():
    """Un son de 10 kHz n'existe pas à 16 kHz (Nyquist 8 kHz).

    Il doit disparaître, pas se replier à 6 kHz.
    """
    src = tone(1.0, 10000, PIPER_RATE)
    out = resample(src, PIPER_RATE, SAMPLE_RATE)
    attenuation_db = 20 * np.log10(rms(out[1000:-1000]) / rms(src))
    assert attenuation_db < -40


def test_resample_identity_and_empty():
    src = tone(0.1, 440)
    assert np.array_equal(resample(src, SAMPLE_RATE, SAMPLE_RATE), src)
    assert len(resample(np.zeros(0, dtype=np.int16), PIPER_RATE)) == 0


def test_resample_other_rates():
    for rate in (8000, 24000, 44100, 48000):
        out = resample(tone(0.5, 500, rate), rate, SAMPLE_RATE)
        assert len(out) == SAMPLE_RATE // 2
        assert abs(peak_hz(out, SAMPLE_RATE) - 500) < 3


def test_sniff_format():
    assert sniff_format(b"OggS\x00rest") == "ogg"
    assert sniff_format(b"ID3\x04rest") == "mp3"
    assert sniff_format(b"\xff\xfb\x90\x00") == "mp3"
    for bad in (b"RIFF....WAVE", b"#EXTM3U\nfile:///etc/passwd", b"", b"<html>"):
        with pytest.raises(AudioError):
            sniff_format(bad)


needs_ffmpeg = pytest.mark.skipif(ffmpeg_path() is None, reason="ffmpeg absent")


def make_file(fmt: str, seconds: float, freq: float = 440) -> bytes:
    codec = ["-c:a", "libmp3lame"] if fmt == "mp3" else ["-c:a", "libvorbis"]
    return subprocess.run(
        [ffmpeg_path(), "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
         f"sine=frequency={freq}:sample_rate=44100:duration={seconds}",
         "-ac", "2", *codec, "-f", fmt, "pipe:1"],
        check=True, capture_output=True,
    ).stdout  # fmt: skip


@needs_ffmpeg
@pytest.mark.parametrize("fmt", ["mp3", "ogg"])
async def test_decode_file_to_16k_mono(fmt):
    data = make_file(fmt, 2.0, 440)
    pcm = await decode_file(data, max_seconds=60)
    assert pcm.dtype == np.int16
    assert abs(len(pcm) / SAMPLE_RATE - 2.0) < 0.1
    assert abs(peak_hz(pcm, SAMPLE_RATE) - 440) < 3


@needs_ffmpeg
async def test_decode_file_truncates_to_max_seconds():
    pcm = await decode_file(make_file("ogg", 5.0), max_seconds=1.5)
    assert abs(len(pcm) / SAMPLE_RATE - 1.5) < 0.05


@needs_ffmpeg
async def test_decode_file_rejects_garbage():
    with pytest.raises(AudioError):
        await decode_file(b"OggS" + b"\x00" * 500, max_seconds=10)
    with pytest.raises(AudioError):
        await decode_file(b"not audio", max_seconds=10)


def test_opus_roundtrip(opus_lib):
    pcm = tone(1.01, 440)  # 16 160 échantillons
    frames = encode_pcm(opus_lib, pcm)
    assert len(frames) == 26  # 25 trames pleines + 1 complétée de silence
    dec = Decoder(opus_lib)
    out = np.concatenate([dec.decode(f) for f in frames])
    assert len(out) == len(frames) * FRAME_SAMPLES
    assert abs(peak_hz(out[:SAMPLE_RATE], SAMPLE_RATE) - 440) < 3
    assert rms(out[:SAMPLE_RATE]) > 0.5 * rms(pcm)

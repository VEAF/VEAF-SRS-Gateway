"""Cache disque et synthèse Piper.

La synthèse réelle demande les voix : dossier `SRS_GATEWAY_VOICES_DIR`, sinon `./voices`.
"""

import os
import time
from pathlib import Path

import numpy as np
import pytest
from conftest import tone

from srs_gateway.protocol import SAMPLE_RATE
from srs_gateway.radio_speech import FIVE, Pause, RadioSpeech, spell
from srs_gateway.tts import PcmCache, TtsEngine, VoiceError, trim_silence

VOICES_DIR = Path(os.environ.get("SRS_GATEWAY_VOICES_DIR", "voices"))
EN, FR = "en_GB-cori-medium", "fr_FR-siwis-medium"


def test_cache_roundtrip(tmp_path):
    cache = PcmCache(tmp_path, 10_000_000)
    key = PcmCache.key(EN, "Hello")
    assert cache.get(key) is None
    pcm = tone(0.5, 440)
    cache.put(key, pcm)
    assert np.array_equal(cache.get(key), pcm)


def test_cache_key_depends_on_voice_and_text():
    assert PcmCache.key(EN, "a") != PcmCache.key(FR, "a")
    assert PcmCache.key(EN, "a") != PcmCache.key(EN, "b")
    assert PcmCache.key(EN, "a") == PcmCache.key(EN, "a")


def test_cache_evicts_least_recently_used(tmp_path):
    one = tone(0.25, 440)  # 8 000 octets
    cache = PcmCache(tmp_path, 2 * one.nbytes + 100)
    for i, name in enumerate(["a", "b"]):
        cache.put(PcmCache.key(EN, name), one)
        os.utime(cache._path(PcmCache.key(EN, name)), (1000 + i, 1000 + i))
    cache.get(PcmCache.key(EN, "a"))  # « a » devient le plus récent
    cache.put(PcmCache.key(EN, "c"), one)
    assert cache.get(PcmCache.key(EN, "b")) is None
    assert cache.get(PcmCache.key(EN, "a")) is not None
    assert cache.get(PcmCache.key(EN, "c")) is not None


def test_cache_disabled(tmp_path):
    cache = PcmCache(tmp_path, 0)
    cache.put("k", tone(0.1))
    assert cache.get("k") is None


def test_engine_refuses_missing_default_voice(tmp_path):
    with pytest.raises(VoiceError):
        TtsEngine(tmp_path, [EN], EN, 1, None)


needs_voices = pytest.mark.skipif(
    not (VOICES_DIR / f"{EN}.onnx").is_file() or not (VOICES_DIR / f"{FR}.onnx").is_file(),
    reason=f"voix Piper absentes de {VOICES_DIR}",
)


@pytest.fixture
def engine(tmp_path):
    e = TtsEngine(VOICES_DIR, [EN, FR], EN, 1, PcmCache(tmp_path, 50_000_000))
    yield e
    e.close()


@needs_voices
def test_resolve_voices(engine):
    assert engine.resolve(None) == EN
    assert engine.resolve(FR) == FR
    for bad in ("de_DE-thorsten-medium", "../voices/en_GB-cori-medium", ""):
        if bad:
            with pytest.raises(VoiceError):
                engine.resolve(bad)


@needs_voices
async def test_synthesize_16k_with_one_thread_and_cache(engine):
    t0 = time.perf_counter()
    pcm = await engine.synthesize("Kobuleti tower, runway two six in use.", EN)
    first = time.perf_counter() - t0
    assert pcm.dtype == np.int16
    assert 1.0 < len(pcm) / SAMPLE_RATE < 6.0
    assert np.sqrt(np.mean(pcm.astype(np.float64) ** 2)) > 300  # pas du silence
    session = engine._voices[EN].session
    assert session.get_session_options().intra_op_num_threads == 1
    t1 = time.perf_counter()
    again = await engine.synthesize("Kobuleti tower, runway two six in use.", EN)
    assert np.array_equal(again, pcm)
    assert time.perf_counter() - t1 < first  # servi par le cache
    assert len(list(engine.cache.directory.glob("*.s16"))) == 1


@needs_voices
async def test_synthesize_french(engine):
    pcm = await engine.synthesize("Ici la tour de Kobuléti, piste deux six en service.", FR)
    assert len(pcm) / SAMPLE_RATE > 1.0


@pytest.fixture
def fake_engine(tmp_path, monkeypatch):
    """Moteur sur des fichiers de voix vides : la synthèse est remplacée, on regarde le texte reçu."""
    voices = tmp_path / "voices"
    voices.mkdir()
    for v in (EN, FR):
        (voices / f"{v}.onnx").write_bytes(b"")
        (voices / f"{v}.onnx.json").write_text("{}", encoding="utf-8")
    said = []

    def fake_synthesize(text, voice):
        said.append((voice, text))
        return tone(0.1)

    e = TtsEngine(voices, [EN, FR], EN, 1, PcmCache(tmp_path / "cache", 10_000_000), RadioSpeech.create())
    monkeypatch.setattr(e, "_synthesize_blocking", fake_synthesize)
    yield e, said
    e.close()


async def test_piper_receives_the_radio_text(fake_engine):
    engine, said = fake_engine
    await engine.synthesize("Ici VEAF sur 251.000", FR)
    await engine.synthesize("Ici VEAF sur 251.000", EN)
    assert said == [
        (FR, f"Ici {spell('VEAF')} sur deux {FIVE} unité décimale zéro"),  # en phonèmes
        (EN, "Ici VEAF sur 251.000"),  # voix anglaise : texte inchangé
    ]


async def test_cache_key_is_the_spoken_text(fake_engine):
    engine, said = fake_engine
    await engine.synthesize("VEAF", FR)
    assert engine.cache.get(PcmCache.key(FR, spell("VEAF"))) is not None
    assert (
        engine.cache.get(PcmCache.key(FR, "VEAF")) is None
    )  # un ancien rendu de « VEAF » n'est pas resservi
    await engine.synthesize("VEAF", FR)
    assert len(said) == 1  # second appel : depuis le cache


async def test_rule_change_is_not_served_from_cache(fake_engine):
    engine, said = fake_engine
    await engine.synthesize("QNH", FR)
    engine.speech = RadioSpeech.create(words=["QNH"])
    await engine.synthesize("QNH", FR)
    assert [t for _, t in said] == [spell("QNH"), "QNH"]


def test_trim_silence():
    sound = tone(0.2, 440)
    silence = np.zeros(SAMPLE_RATE // 2, dtype=np.int16)
    pcm = np.concatenate([silence, sound, silence])
    trimmed = trim_silence(pcm)
    margin = round(0.02 * SAMPLE_RATE)
    assert len(sound) <= len(trimmed) <= len(sound) + 2 * margin + 2 * SAMPLE_RATE // 100
    assert len(trim_silence(pcm, start=False)) > len(silence) + len(sound)
    assert len(trim_silence(silence)) == 0


def test_trim_silence_keeps_a_weak_final_consonant():
    """L'explosion d'un k final est faible (niveau ~100) : gardée en fin, pas prise pour un début."""
    sound, burst = tone(0.2, 440), (tone(0.03, 3000) // 80).astype(np.int16)
    silence = np.zeros(SAMPLE_RATE // 2, dtype=np.int16)
    gap = np.zeros(SAMPLE_RATE // 20, dtype=np.int16)
    pcm = np.concatenate([silence, burst, gap, sound, gap, burst, silence])
    trimmed = trim_silence(pcm)
    tail = len(gap) + len(burst)
    assert (
        len(sound) + tail
        <= len(trimmed)
        <= len(sound) + tail + 2 * round(0.02 * SAMPLE_RATE) + 2 * SAMPLE_RATE // 100
    )


async def test_coordinate_pauses_are_pcm_silences(fake_engine):
    engine, said = fake_engine
    engine.speech = RadioSpeech.create(pauses={Pause.SYMBOL: 0.5, Pause.GROUP: 0.75, Pause.LAT_LON: 1.5})
    pcm = await engine.synthesize("N1°2 E3°4", FR)
    texts = [t for _, t in said]
    assert texts == [
        "Nord",
        "unité",
        "degrés",
        "deux",
        "minutes",
        "Èst",
        "trois",
        "degrés",
        "quatre",
        "minutes",
    ]
    silences = 0.75 * 4 + 0.5 * 4 + 1.5
    assert len(pcm) >= round(silences * SAMPLE_RATE) + 10 * round(0.1 * SAMPLE_RATE) * 0.9


async def test_cache_key_depends_on_pauses(fake_engine):
    engine, said = fake_engine
    await engine.synthesize("N1°2", FR)
    engine.speech = RadioSpeech.create(pauses={Pause.SYMBOL: 1.0})
    await engine.synthesize("N1°2", FR)
    assert len(said) == 2 * 5  # la seconde fois, pas de cache : les pauses ont changé


async def test_long_speech_is_cut_and_synthesis_stops(fake_engine):
    engine, said = fake_engine
    engine.max_samples = round(3.0 * SAMPLE_RATE)
    pcm = await engine.synthesize("N30°33.345 E032°45.444", FR)  # environ 15 s de silences seuls
    assert len(pcm) == engine.max_samples
    assert len(said) < 10  # les derniers symboles ne sont pas synthétisés


async def test_single_segment_is_cut_too(fake_engine):
    engine, _ = fake_engine
    engine.max_samples = round(0.05 * SAMPLE_RATE)
    assert len(await engine.synthesize("Bonjour", FR)) == engine.max_samples

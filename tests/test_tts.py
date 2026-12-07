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
from srs_gateway.radio_speech import RadioSpeech
from srs_gateway.tts import PcmCache, TtsEngine, VoiceError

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
        (FR, "Ici V.E.A.F sur deux cinq unité décimale zéro"),
        (EN, "Ici VEAF sur 251.000"),  # voix anglaise : texte inchangé
    ]


async def test_cache_key_is_the_spoken_text(fake_engine):
    engine, said = fake_engine
    await engine.synthesize("VEAF", FR)
    assert engine.cache.get(PcmCache.key(FR, "V.E.A.F")) is not None
    assert (
        engine.cache.get(PcmCache.key(FR, "VEAF")) is None
    )  # un ancien rendu de « VEAF » n'est pas resservi
    await engine.synthesize("VEAF", FR)
    assert len(said) == 1  # second appel : depuis le cache


async def test_rule_change_is_not_served_from_cache(fake_engine):
    engine, said = fake_engine
    await engine.synthesize("SAM", FR)
    engine.speech = RadioSpeech.create(words=["SAM"])
    await engine.synthesize("SAM", FR)
    assert [t for _, t in said] == ["S.A.M", "SAM"]

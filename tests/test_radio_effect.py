"""Effet radio du client SRS (`radio_effect.py`) : bande passante, bruit de fond, clics."""

import numpy as np
from conftest import tone
from test_audio import rms

from srs_gateway.protocol import SAMPLE_RATE, Modulation
from srs_gateway.radio_effect import _click, background_noise_db, radio_effect

CLICK = 416  # 26 ms à 16 kHz : `RADIO_TRANS_END.wav` du client, 1 248 échantillons à 48 kHz


def band_level(pcm: np.ndarray, freq: float) -> float:
    """Amplitude de la raie `freq` (±20 Hz) dans un signal."""
    spectrum = np.abs(np.fft.rfft(pcm.astype(np.float64) * np.hanning(len(pcm))))
    f = np.fft.rfftfreq(len(pcm), 1 / SAMPLE_RATE)
    return float(spectrum[np.abs(f - freq) < 20].max())


def voice(pcm: np.ndarray) -> np.ndarray:
    """La partie d'une émission traitée sans les clics ni la mise en route des filtres."""
    return pcm[CLICK * 2 : -CLICK * 2]


def test_band_is_cut_like_an_arc210():
    """Le modèle ARC-210 de SRS garde 1 à 5 kHz : un son grave ou très aigu ressort bien plus faible."""
    out = {f: band_level(voice(radio_effect(tone(1.0, f, amplitude=500), Modulation.AM, 251e6)), f)
           for f in (100, 300, 2000, 7500)}  # fmt: skip
    assert out[100] < out[2000] / 100  # -40 dB au moins
    assert out[300] < out[2000] / 10  # -20 dB
    assert out[7500] < out[2000] / 10


def test_background_noise_is_there_and_follows_the_frequency():
    """Sans voix, l'émission garde son souffle ; plus fort en VHF qu'en UHF, comme dans SRS."""
    silence = np.zeros(2 * SAMPLE_RATE, dtype=np.int16)
    uhf = rms(voice(radio_effect(silence, Modulation.AM, 251e6)))
    vhf = rms(voice(radio_effect(silence, Modulation.AM, 124e6)))
    assert 30 < uhf < 300  # vers -55 dBFS : présent, bien sous la voix
    assert vhf > uhf * 1.2
    assert background_noise_db(251e6) < background_noise_db(124e6) < background_noise_db(30e6)
    assert abs(background_noise_db(251e6) - (-5 * np.log(251) - 33)) < 1e-9


def test_hf_has_background_noise_too():
    """En HF (25 MHz et moins), SRS met du bruit rose plutôt que blanc : il y a aussi du souffle."""
    silence = np.zeros(2 * SAMPLE_RATE, dtype=np.int16)
    assert rms(voice(radio_effect(silence, Modulation.AM, 5e6))) > 10


def test_intercom_has_no_background_noise():
    silence = np.zeros(SAMPLE_RATE, dtype=np.int16)
    assert rms(voice(radio_effect(silence, Modulation.INTERCOM, 0))) < 1


def test_clicks_at_start_and_end():
    """Le clic de fin suit la dernière trame ; celui de début se mêle au début de la voix."""
    silence = np.zeros(SAMPLE_RATE, dtype=np.int16)
    out = radio_effect(silence, Modulation.INTERCOM, 0)  # l'intercom n'a pas de bruit : les clics seuls
    assert len(out) == len(silence) + CLICK
    end = np.round(_click("RADIO_TRANS_END") * 32767)
    assert np.abs(out[-CLICK:] - end).max() <= 1
    assert np.abs(out[-CLICK:]).max() > 5000  # 0,28 de crête dans le fichier du client
    assert np.abs(out[:CLICK]).max() > 5000
    assert np.abs(out[CLICK:-CLICK]).max() == 0


def test_same_transmission_same_noise():
    """Le bruit est tiré de l'identifiant de l'émission : une piste redemandée est la même."""
    x = tone(0.5, 1000, amplitude=2000)
    a = radio_effect(x, Modulation.AM, 251e6, seed=7)
    assert np.array_equal(a, radio_effect(x, Modulation.AM, 251e6, seed=7))
    assert not np.array_equal(a, radio_effect(x, Modulation.AM, 251e6, seed=8))


def test_loud_voice_stays_in_range():
    x = tone(1.0, 1000, amplitude=30000)
    out = radio_effect(x, Modulation.FM, 30e6)
    assert out.dtype == np.int32
    assert np.abs(out).max() <= 32767


def test_empty_and_unknown_modulation():
    assert len(radio_effect(np.zeros(0, dtype=np.int16), Modulation.AM, 251e6)) == CLICK
    assert len(radio_effect(tone(0.1), 99, 251e6)) == int(0.1 * SAMPLE_RATE) + CLICK

"""L'effet radio du client SRS, rejoué sur une émission enregistrée (`effects=radio` des mixages).

Ce qui est enregistré est la voix brute, telle qu'émise (D5) : le client SRS ajoute l'effet à l'écoute,
chez celui qui reçoit. Pour qu'une piste de replay sonne comme dans SRS, le mixage refait ce traitement,
émission par émission, avant de les additionner.

Source : le client SRS de ciribob, https://github.com/ciribob/DCS-SimpleRadioStandalone, branche
`master` au commit db2a8b1 (2026-12-14), réglages par défaut du profil (`ProfileSettingsStore`) :

- Chaîne d'une émission (`ClientTransmissionPipelineProvider.BuildRadioEffectsChain`) : la voix plus le
  bruit de fond (et la tonalité OTAN en FM), puis le modèle de radio émettrice, puis un écrêtage à ±1.
  Le modèle par défaut est l'ARC-210 (`DefaultRadioModels.BuildArc210`) ; les autres modèles sont dans
  `RadioModels/WIP`, que le client ne charge pas : tout le monde a l'ARC-210.
- ARC-210 : passe-haut 1 700 Hz (Q 0,53), bosse +5 dB à 2 801 Hz (Q 0,5), passe-bas du 1er ordre
  5 538 Hz ; saturation (gain +9 dB, seuil -23 dB, `SaturationProvider` : tanh au-delà du seuil) ;
  compresseur à chaîne latérale (attaque 10 ms, relâche 200 ms, seuil -33 dB, rapport 1,18, gain de
  rattrapage +6 dB, chaîne latérale passée au passe-haut du 1er ordre 709 Hz, `SidechainCompressor`) ;
  passe-haut 456 Hz (Q 0,36), passe-bas 5 435 Hz (Q 0,39) ; gain +12 dB.
- Bruit de fond (`BuildBackgroundNoiseEffect`) : au-dessus de 25 MHz, bruit blanc gaussien ; en dessous
  (HF), bruit rose. Son niveau suit la fréquence : -10·ln(f en MHz)/2 dB, plus le niveau de bruit du
  modèle (-33 dB pour l'ARC-210) ; puis un passe-bas du 1er ordre à 800 Hz. Il passe ensuite dans le
  modèle de radio, comme la voix.
- FM et SINCGARS : la tonalité OTAN (`NATO_TONE.wav`, volume 1,2 par défaut), un ronflement à 150 Hz.
- Intercom, MIDS, SATCOM : le modèle intercom (`BuildIntercom`), sans bruit ni écrêtage.
- Réception (`ClientEffectsPipeline`, modèle de la radio qui reçoit, ARC-210 ou intercom par défaut) :
  passe-haut du 1er ordre 270 Hz, passe-bas du 1er ordre 4 500 Hz.
- Clics de début et de fin (`RadioMixingProvider.HandleStartEndTones`) : `RADIO_TRANS_START.wav` au
  début de l'émission, `RADIO_TRANS_END.wav` à sa fin (fichiers du client, GPL-3.0 comme ce dépôt, copiés
  dans `radio_effects/`). Les clics de l'intercom sont les mêmes fichiers.

Ce qui n'est pas rejoué : le chiffrement (KY-58, effet CVSD, tonalités), la tonalité HAVE QUICK, les
tonalités MIDS, le bruit de cabine (`Ambient`), la perte de signal avec la distance et le relief, le
débruitage et le contrôle de gain du client. Ils dépendent de celui qui écoute, ou de données que
l'enregistrement n'a pas.

Différences voulues : SRS calcule à 48 kHz, la passerelle à 16 kHz. Les filtres ont les mêmes réglages
(formules de NAudio `BiQuadFilter` et de SRS `FirstOrderFilter`), à 16 kHz ; les deux passe-bas proches de
5,5 kHz sont un peu plus raides près de 8 kHz. Le bruit blanc garde la densité de SRS dans la bande
0-8 kHz (son écart-type est divisé par √3). Les filtres linéaires sont appliqués par convolution (réponse
impulsionnelle coupée quand elle s'éteint), et l'enveloppe du compresseur est calculée par pas de 2 ms :
le résultat sonne pareil, il n'est pas identique à l'échantillon près.
"""

from __future__ import annotations

import math
import wave
from functools import lru_cache
from pathlib import Path

import numpy as np

from .audio import resample
from .protocol import SAMPLE_RATE, Modulation

EFFECTS = ("none", "radio")  # `effects` des mixages : la voix brute, ou l'effet radio de SRS

_DIR = Path(__file__).with_name("radio_effects")
_FFT = 1 << 15  # taille des blocs de la convolution (recouvrement-addition)
_IR_MAX = 8192  # longueur maximale d'une réponse impulsionnelle
_HF_MAX_HZ = 25e6  # `hfNoiseFrequencyCutoff`
_INTERCOM_LIKE = frozenset({Modulation.INTERCOM, Modulation.MIDS, Modulation.SATCOM})
_TONED = frozenset({Modulation.FM, Modulation.SINCGARS})
_NATO_TONE_HZ = 150.0  # `NATO_TONE.wav` : 94 % de son énergie à 150 Hz
_NATO_TONE_RMS = 0.0063 * 1.2  # RMS du fichier, fois `NATOToneVolume` par défaut
_PINK_RMS = 0.1  # estimation : le bruit rose de NAudio (`SignalGenerator`, gain 1) n'a pas été mesuré
_ENVELOPE_STEP = 32  # échantillons par pas de l'enveloppe du compresseur (2 ms)

Filter = tuple[tuple[float, ...], tuple[float, ...]]  # (b, a), a[0] = 1


def _db(gain_db: float) -> float:
    return 10 ** (gain_db / 20)


def _biquad(kind: str, freq: float, q: float, gain_db: float = 0.0) -> Filter:
    """Un biquad de NAudio (`BiQuadFilter`, formules de R. Bristow-Johnson) à 16 kHz."""
    w0 = 2 * math.pi * freq / SAMPLE_RATE
    cos, alpha = math.cos(w0), math.sin(w0) / (2 * q)
    if kind == "lowpass":
        b = ((1 - cos) / 2, 1 - cos, (1 - cos) / 2)
        a = (1 + alpha, -2 * cos, 1 - alpha)
    elif kind == "highpass":
        b = ((1 + cos) / 2, -(1 + cos), (1 + cos) / 2)
        a = (1 + alpha, -2 * cos, 1 - alpha)
    else:  # peak
        amp = 10 ** (gain_db / 40)
        b = (1 + alpha * amp, -2 * cos, 1 - alpha * amp)
        a = (1 + alpha / amp, -2 * cos, 1 - alpha / amp)
    return tuple(x / a[0] for x in b), tuple(x / a[0] for x in a)


def _first_order(kind: str, freq: float) -> Filter:
    """Un filtre du 1er ordre de SRS (`FirstOrderFilter`) à 16 kHz."""
    w0 = 2 * math.pi * freq / SAMPLE_RATE
    sin, cos = math.sin(w0), math.cos(w0)
    a0, a1 = sin + 1 + cos, sin - 1 - cos
    b = (sin, sin) if kind == "lowpass" else (1 + cos, -1 - cos)
    return (b[0] / a0, b[1] / a0), (1.0, a1 / a0)


@lru_cache(maxsize=16)
def _impulse(filters: tuple[Filter, ...], gain: float = 1.0) -> np.ndarray:
    """La réponse impulsionnelle d'une suite de filtres, coupée quand elle s'est éteinte (1e-7 de son
    énergie). Calculée une fois : les filtres sont fixes."""
    x = np.zeros(_IR_MAX)
    x[0] = gain
    for b, a in filters:
        y = np.zeros_like(x)
        xs, ys = [0.0] * len(b), [0.0] * len(a)
        for n in range(len(x)):
            xs = [x[n], *xs[:-1]]
            acc = sum(bk * xk for bk, xk in zip(b, xs, strict=True))
            acc -= sum(ak * yk for ak, yk in zip(a[1:], ys[: len(a) - 1], strict=True))
            ys = [acc, *ys[:-1]]
            y[n] = acc
        x = y
    tail = np.cumsum((x**2)[::-1])[::-1]
    keep = int(np.searchsorted(-tail, -1e-7 * tail[0]))
    return x[: max(1, keep)].copy()


def _fir(x: np.ndarray, h: np.ndarray) -> np.ndarray:
    """`x` filtré par `h` (convolution par blocs, recouvrement-addition), même longueur que `x`."""
    n = len(x)
    out = np.zeros(n + len(h) - 1)
    step = _FFT - len(h) + 1
    spectrum = np.fft.rfft(h, _FFT)
    for start in range(0, n, step):
        block = x[start : start + step]
        y = np.fft.irfft(np.fft.rfft(block, _FFT) * spectrum, _FFT)[: len(block) + len(h) - 1]
        out[start : start + len(y)] += y
    return out[:n]


class _Model:
    """Un modèle de radio de SRS (`Dto.RadioModel`) : ses filtres, sa saturation, son compresseur."""

    def __init__(self, pre, saturation, compressor, post, gain_db, noise_db):
        self.pre = _impulse(tuple(pre))
        self.sat_gain, self.sat_threshold = _db(saturation[0]), _db(saturation[1])
        attack_s, release_s, self.threshold_db, self.ratio, self.makeup_db, side_hz = compressor
        self.side = _impulse((_first_order("highpass", side_hz),))
        rate = SAMPLE_RATE / _ENVELOPE_STEP
        # `AttRelEnvelope` : coefficient exp(-1 / (durée · fréquence))
        self.attack = math.exp(-1 / (attack_s * rate))
        self.release = math.exp(-1 / (release_s * rate))
        self.post = _impulse(tuple(post), _db(gain_db))
        self.noise_db = noise_db

    def apply(self, x: np.ndarray) -> np.ndarray:
        y = _fir(x, self.pre)
        g = y * self.sat_gain
        y = np.where(np.abs(g) > self.sat_threshold, np.tanh(g), g)
        y *= self._compressor_gain(_fir(y, self.side), len(y))
        return _fir(y, self.post)

    def _compressor_gain(self, side: np.ndarray, n: int) -> np.ndarray:
        """Le gain du compresseur à chaîne latérale de SRS, échantillon par échantillon.

        SRS : dépassement du seuil en dB de |chaîne latérale|, enveloppe attaque/relâche, gain
        `dépassement × (rapport - 1) + rattrapage` dB. Ici, l'enveloppe avance par pas de 2 ms (le
        dépassement le plus fort du pas), puis le gain est interpolé entre les pas.
        """
        if n == 0:
            return np.ones(0)
        steps = -(-n // _ENVELOPE_STEP)
        padded = np.zeros(steps * _ENVELOPE_STEP)
        padded[:n] = np.abs(side)
        peak = padded.reshape(steps, _ENVELOPE_STEP).max(axis=1)
        over = np.maximum(20 * np.log10(peak + 1e-25) - self.threshold_db, 0.0).tolist()
        env, state = [0.0] * steps, 0.0
        attack, release = self.attack, self.release
        for i, value in enumerate(over):
            coef = attack if value > state else release
            state = value + coef * (state - value)
            env[i] = state
        gain_db = np.asarray(env) * (self.ratio - 1) + self.makeup_db
        centers = np.arange(steps) * _ENVELOPE_STEP + _ENVELOPE_STEP / 2
        return 10 ** (np.interp(np.arange(n), centers, gain_db) / 20)


@lru_cache(maxsize=1)
def _arc210() -> _Model:
    return _Model(
        pre=(_biquad("highpass", 1700, 0.53), _biquad("peak", 2801, 0.5, 5), _first_order("lowpass", 5538)),
        saturation=(9, -23),
        compressor=(0.01, 0.2, -33, 1.18, 6, 709),
        post=(_biquad("highpass", 456, 0.36), _biquad("lowpass", 5435, 0.39)),
        gain_db=12,
        noise_db=-33,
    )


@lru_cache(maxsize=1)
def _intercom() -> _Model:
    return _Model(
        pre=(
            _biquad("highpass", 207, 0.5),
            _biquad("peak", 3112, 0.4, 16),
            _biquad("lowpass", 6036, 0.4),
            _first_order("lowpass", 5538),
        ),
        saturation=(2, -33),
        compressor=(0.01, 0.2, -17, 1.18, -1, 709),
        post=(_biquad("highpass", 393, 0.43), _biquad("lowpass", 4875, 0.3)),
        gain_db=8,
        noise_db=-60,
    )


def _receiver() -> np.ndarray:
    return _impulse((_first_order("highpass", 270), _first_order("lowpass", 4500)))


def _noise_lowpass() -> np.ndarray:
    return _impulse((_first_order("lowpass", 800),))


@lru_cache(maxsize=2)
def _click(name: str) -> np.ndarray:
    """Un clic du client SRS (WAV 48 kHz 16 bits mono), ramené à 16 kHz, en flottants."""
    with wave.open(str(_DIR / f"{name}.wav")) as w:
        pcm = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")
        rate = w.getframerate()
    return resample(pcm, rate).astype(np.float64) / 32768


def _pink(rng: np.random.Generator, n: int) -> np.ndarray:
    """Du bruit rose (densité en 1/f), d'écart-type `_PINK_RMS`."""
    if n == 0:
        return np.zeros(0)
    spectrum = np.fft.rfft(rng.standard_normal(n))
    f = np.fft.rfftfreq(n)
    f[0] = f[1] if n > 1 else 1.0
    pink = np.fft.irfft(spectrum / np.sqrt(f), n)
    return pink * (_PINK_RMS / (pink.std() or 1.0))


def background_noise_db(frequency_hz: float, model_noise_db: float = -33.0) -> float:
    """Le niveau du bruit de fond de SRS pour une fréquence : -10·ln(f en MHz)/2 + niveau du modèle."""
    return -math.log(max(frequency_hz, 1e6) / 1e6) * 10 / 2 + model_noise_db


def radio_effect(pcm: np.ndarray, modulation: int, frequency_hz: float, seed: int = 0) -> np.ndarray:
    """Une émission (PCM 16 kHz, entiers 16 bits) telle qu'un client SRS la fait entendre : modèle de
    radio, bruit de fond, clics. Rend des entiers 32 bits, plus longs que l'entrée du clic de fin.

    `seed` fixe le bruit : la même émission donne toujours la même piste.
    """
    x = np.asarray(pcm, dtype=np.float64) / 32768
    n = len(x)
    try:
        mod = Modulation(modulation)
    except ValueError:
        mod = Modulation.AM
    if mod in _INTERCOM_LIKE:
        y = _intercom().apply(x)
    else:
        model = _arc210()
        rng = np.random.default_rng(seed)
        noise_db = background_noise_db(frequency_hz, model.noise_db)
        if frequency_hz > _HF_MAX_HZ:
            # même densité que le bruit blanc de SRS à 48 kHz, dans la bande 0-8 kHz
            noise = rng.standard_normal(n) * _db(noise_db) / math.sqrt(3)
        else:
            noise = _pink(rng, n) * _db(noise_db)
        x = x + _fir(noise, _noise_lowpass())
        if mod in _TONED:
            # presque rien n'en passe le passe-haut à 1 700 Hz de l'ARC-210 : comme dans SRS
            phase = 2 * math.pi * _NATO_TONE_HZ / SAMPLE_RATE * np.arange(n)
            x += _NATO_TONE_RMS * math.sqrt(2) * np.sin(phase)
        y = np.clip(model.apply(x), -1.0, 1.0)
    y = _fir(y, _receiver())
    start, end = _click("RADIO_TRANS_START"), _click("RADIO_TRANS_END")
    out = np.concatenate([y, end])  # le clic de fin suit la dernière trame
    head = min(len(start), len(out))
    out[:head] += start[:head]  # le clic de début se mêle au début de la voix
    return np.round(np.clip(out, -1.0, 1.0) * 32767).astype(np.int32)

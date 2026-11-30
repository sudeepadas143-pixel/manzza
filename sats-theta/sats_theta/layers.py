"""The four layers, as stateful chunk generators.

1. Binaural carrier: L = carrier - fb/2, R = carrier + fb/2, integrated phase.
2. Phase-locked pulse: env = 1 - depth * 0.5 * (1 - cos(beat_phase)),
   beat_phase = phi_R - phi_L (exactly the binaural beat phase). Raised cosine only.
3. Sub-bass: one sine (identical L/R) times its own raised-cosine envelope from the same
   beat_phase.
4. Pink noise: decorrelated L/R, seeded, stateful IIR pinking (sosfilt state carried across
   chunks) and a 1st-order 4 kHz low-pass. Never modulated.

Pure sines only: no other waveforms and no added harmonics.
"""
from __future__ import annotations

import numpy as np
from scipy import fft as sfft
from scipy import signal

from .oscillators import PhaseOscillator


# ---------------------------------------------------------------- envelope

def pulse_envelope(beat_phase: np.ndarray, depth: float) -> np.ndarray:
    """Raised-cosine amplitude pulse in [1 - depth, 1]; 1 at beat_phase = 0."""
    return 1.0 - depth * 0.5 * (1.0 - np.cos(beat_phase))


# ---------------------------------------------------------------- binaural carrier

class BinauralCarrier:
    def __init__(self, sample_rate: int, carrier_hz: float):
        self.carrier_hz = float(carrier_hz)
        self.osc_l = PhaseOscillator(sample_rate)
        self.osc_r = PhaseOscillator(sample_rate)

    def frequencies(self, fb: np.ndarray, centre=None) -> tuple[np.ndarray, np.ndarray]:
        c = self.carrier_hz if centre is None else centre
        return c - fb / 2.0, c + fb / 2.0

    def render(self, fb: np.ndarray, centre=None) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Returns (phi_L, phi_R, beat_phase) for one chunk of beat frequencies. `centre`
        (array or None) lets the carrier centre glide; the beat is still exactly fb."""
        f_l, f_r = self.frequencies(fb, centre)
        phi_l = self.osc_l.phases(f_l)
        phi_r = self.osc_r.phases(f_r)
        return phi_l, phi_r, phi_r - phi_l


class SubBass:
    def __init__(self, sample_rate: int, sub_hz: float):
        self.sub_hz = float(sub_hz)
        self.osc = PhaseOscillator(sample_rate)

    def render(self, n: int) -> np.ndarray:
        return np.sin(self.osc.constant(self.sub_hz, n))


# ---------------------------------------------------------------- pink noise

def design_pinking_sos(sample_rate: int, f_lo: float = 5.0, f_hi: float = 25000.0,
                       pairs: int = 12) -> np.ndarray:
    """-3 dB/octave IIR: alternating real analog poles and zeros spaced log-uniformly
    (each pole/zero pair adds a -6 dB/oct step over half its interval), mapped to digital
    with the bilinear transform and grouped into second-order sections. Within +/-0.25 dB
    of an ideal 1/f slope from 20 Hz to 20 kHz at 48 kHz (checked in the tests)."""
    ratio = (f_hi / f_lo) ** (1.0 / pairs)
    pole_f = f_lo * ratio ** np.arange(pairs)
    zero_f = pole_f * np.sqrt(ratio)
    z, p, k = signal.bilinear_zpk(-2.0 * np.pi * zero_f, -2.0 * np.pi * pole_f, 1.0, sample_rate)
    sos = signal.zpk2sos(z, p, k)
    # normalise to unit gain at 1 kHz (overall level is set later from the power gain)
    _, h = signal.sosfreqz(sos, worN=[1000.0], fs=sample_rate)
    sos[0, :3] /= abs(h[0])
    return sos


def noise_chain_sos(sample_rate: int, lp_hz: float) -> np.ndarray:
    lp = signal.butter(1, lp_hz, btype="lowpass", fs=sample_rate, output="sos")
    return np.vstack([design_pinking_sos(sample_rate), lp])


def sos_power_gain(sos: np.ndarray, n: int = 1 << 18) -> float:
    """Output variance for unit-variance white input = sum of squared impulse response."""
    imp = np.zeros(n)
    imp[0] = 1.0
    h = signal.sosfilt(sos, imp)
    return float(np.sum(h * h))


class PinkNoise:
    """Stateful, decorrelated stereo pink noise with a fixed target RMS per channel."""

    def __init__(self, sample_rate: int, rms: float, lp_hz: float, seed: int):
        self.rng = np.random.default_rng(seed)
        self.sos = noise_chain_sos(sample_rate, lp_hz)
        self.scale = rms / np.sqrt(sos_power_gain(self.sos))
        self.zi = np.zeros((self.sos.shape[0], 2, 2))   # (sections, state, channel)

    def render(self, n: int) -> np.ndarray:
        white = self.rng.standard_normal((n, 2))
        y, self.zi = signal.sosfilt(self.sos, white, axis=0, zi=self.zi)
        return y * self.scale


def circular_pink_noise(n: int, sample_rate: int, rms: float, lp_hz: float, hp_hz: float,
                        rng: np.random.Generator) -> np.ndarray:
    """One channel of exactly periodic pink noise (period n samples) by circular FFT
    synthesis: random Gaussian spectrum shaped by 1/f power, a 1st-order low-pass and a
    2nd-order Butterworth high-pass magnitude, all in the frequency domain. Because the
    signal is defined on a circle there is no filter transient at the loop point."""
    nb = n // 2 + 1
    spec = (rng.standard_normal(nb, dtype=np.float32)
            + 1j * rng.standard_normal(nb, dtype=np.float32)).astype(np.complex64)
    f = np.fft.rfftfreq(n, 1.0 / sample_rate).astype(np.float32)
    mag = np.zeros(nb, dtype=np.float32)
    nz = f > 0
    fz = f[nz]
    mag[nz] = (1.0 / np.sqrt(fz)                                   # pink: power ~ 1/f
               / np.sqrt(1.0 + (fz / lp_hz) ** 2)                  # 1st-order low-pass
               * (fz / hp_hz) ** 2 / np.sqrt(1.0 + (fz / hp_hz) ** 4))  # 2nd-order HP
    if n % 2 == 0:
        mag[-1] = 0.0          # no energy at Nyquist
    spec *= mag
    del mag, f
    x = sfft.irfft(spec, n=n).astype(np.float32, copy=False)
    del spec
    x *= np.float32(rms / max(float(np.sqrt(np.mean(x.astype(np.float64) ** 2))), 1e-30))
    return x

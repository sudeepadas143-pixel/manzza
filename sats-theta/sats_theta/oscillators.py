"""Phase-continuous sine synthesis from an instantaneous-frequency array.

phi[n] = phi0 + 2*pi/sr * sum_{k<n} f[k]

The phase is integrated (never sin(2*pi*f(t)*t) with a time-varying f, which would add a
spurious chirp term t*f'(t)). The running phase is carried across chunks, so rendering
in chunks is identical to rendering in one block. The first sample of a fresh oscillator
has phase exactly phi0 (0 by default).
"""
from __future__ import annotations

import numpy as np

TWO_PI = 2.0 * np.pi


class PhaseOscillator:
    def __init__(self, sample_rate: int, phase0: float = 0.0):
        self.sr = float(sample_rate)
        self.phase = float(phase0)       # phase of the next sample, kept in [0, 2*pi)
        self.samples = 0

    def phases(self, freq: np.ndarray) -> np.ndarray:
        """Phases (float64, unwrapped within the chunk) for one chunk of instantaneous
        frequencies in Hz. Advances the oscillator state."""
        freq = np.asarray(freq, dtype=np.float64)
        inc = freq * (TWO_PI / self.sr)
        cs = np.cumsum(inc)
        ph = self.phase + (cs - inc)     # exclusive cumulative sum: first sample = phase0
        if cs.size:
            self.phase = float(np.mod(self.phase + cs[-1], TWO_PI))
        self.samples += freq.size
        return ph

    def constant(self, freq_hz: float, n: int) -> np.ndarray:
        return self.phases(np.full(n, float(freq_hz)))

    def sine(self, freq: np.ndarray) -> np.ndarray:
        return np.sin(self.phases(freq))


def wrap_phase(x: np.ndarray) -> np.ndarray:
    """Map phases to (-pi, pi]."""
    return np.angle(np.exp(1j * np.asarray(x)))

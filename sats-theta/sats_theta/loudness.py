"""Streaming ITU-R BS.1770-4 loudness, 4x-oversampled true peak, gain planning and a
last-resort safety limiter. Everything works on (start, stop) -> samples readers, so a
memmap or a file on disk is processed block by block and never loaded whole.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Callable

import numpy as np
from scipy import signal

from .config import db_to_lin, lin_to_db

Reader = Callable[[int, int], np.ndarray]   # (start, stop) -> float array (frames, channels)


# ---------------------------------------------------------------- K-weighting

def k_weighting_sos(sample_rate: int) -> np.ndarray:
    """BS.1770 K-weighting (pre-filter shelf + RLB high-pass) for any sample rate, using
    the analog-prototype parameters that reproduce the ITU 48 kHz coefficients exactly."""
    fs = float(sample_rate)
    # Stage 1: high-shelf
    f0, gain_db, q = 1681.974450955533, 3.999843853973347, 0.7071752369554196
    k = math.tan(math.pi * f0 / fs)
    vh = 10.0 ** (gain_db / 20.0)
    vb = vh ** 0.4996667741545416
    a0 = 1.0 + k / q + k * k
    b1 = [(vh + vb * k / q + k * k) / a0, 2.0 * (k * k - vh) / a0, (vh - vb * k / q + k * k) / a0]
    a1 = [1.0, 2.0 * (k * k - 1.0) / a0, (1.0 - k / q + k * k) / a0]
    # Stage 2: RLB high-pass
    f0, q = 38.13547087602444, 0.5003270373238773
    k = math.tan(math.pi * f0 / fs)
    a0 = 1.0 + k / q + k * k
    b2 = [1.0, -2.0, 1.0]
    a2 = [1.0, 2.0 * (k * k - 1.0) / a0, (1.0 - k / q + k * k) / a0]
    return np.array([b1 + a1, b2 + a2])


class StreamingLoudness:
    """Integrated (gated) and short-term loudness from successive chunks.

    Mean squares are accumulated per 100 ms hop; 400 ms gating blocks (75 % overlap) and
    3 s short-term windows are sums of consecutive hops. Block boundaries match
    pyloudnorm's, so results agree with it to a few hundredths of an LU."""

    def __init__(self, sample_rate: int, channels: int = 2):
        self.sr = sample_rate
        self.ch = channels
        self.sos = k_weighting_sos(sample_rate)
        self.zi = np.zeros((self.sos.shape[0], 2, channels))
        self.hop = int(round(0.1 * sample_rate))
        self._tail = np.zeros((0, channels))
        self._hops: list[np.ndarray] = []
        self.n = 0

    def process(self, x: np.ndarray) -> None:
        x = np.asarray(x, dtype=np.float64).reshape(len(x), self.ch)
        self.n += len(x)
        y, self.zi = signal.sosfilt(self.sos, x, axis=0, zi=self.zi)
        y = np.concatenate([self._tail, y]) if len(self._tail) else y
        k = len(y) // self.hop
        if k:
            sq = (y[: k * self.hop] ** 2).reshape(k, self.hop, self.ch).sum(axis=1)
            self._hops.append(sq)
        self._tail = y[k * self.hop:]

    def _hop_energy(self) -> np.ndarray:
        parts = list(self._hops)
        if len(self._tail):
            parts.append((self._tail ** 2).sum(axis=0, keepdims=True))
        return np.concatenate(parts) if parts else np.zeros((0, self.ch))

    def block_power(self) -> np.ndarray:
        """Mean square per channel for every 400 ms gating block, shape (blocks, ch)."""
        e = self._hop_energy()
        t = self.n / self.sr
        nb = int(np.round((t - 0.4) / 0.1)) + 1
        if nb <= 0:
            return np.zeros((0, self.ch))
        pad = np.zeros((max(0, nb + 3 - len(e)), self.ch))
        e = np.concatenate([e, pad])
        c = np.concatenate([np.zeros((1, self.ch)), np.cumsum(e, axis=0)])
        z = (c[4: nb + 4] - c[0:nb]) / (0.4 * self.sr)
        return z

    def integrated(self) -> float:
        z = self.block_power()
        if not len(z):
            return float("-inf")
        with np.errstate(divide="ignore"):
            lj = -0.691 + 10.0 * np.log10(z.sum(axis=1))
        g = lj >= -70.0
        if not g.any():
            return float("-inf")
        rel = -0.691 + 10.0 * np.log10(z[g].mean(axis=0).sum()) - 10.0
        g2 = (lj > rel) & (lj > -70.0)
        if not g2.any():
            return float("-inf")
        return float(-0.691 + 10.0 * np.log10(z[g2].mean(axis=0).sum()))

    def short_term(self, step_s: float = 1.0) -> tuple[np.ndarray, np.ndarray]:
        """Short-term loudness (3 s window, ungated) every step_s; returns (t_end, LUFS)."""
        e = self._hop_energy()
        if len(e) < 30:
            return np.zeros(0), np.zeros(0)
        c = np.concatenate([np.zeros((1, self.ch)), np.cumsum(e, axis=0)])
        stride = max(1, int(round(step_s / 0.1)))
        ends = np.arange(30, len(e) + 1, stride)
        p = (c[ends] - c[ends - 30]).sum(axis=1) / (3.0 * self.sr)
        with np.errstate(divide="ignore"):
            return ends * 0.1, -0.691 + 10.0 * np.log10(np.maximum(p, 1e-30))


# ---------------------------------------------------------------- readers

def memmap_reader(mm: np.ndarray, gain: float = 1.0) -> Reader:
    def read(s: int, e: int) -> np.ndarray:
        return np.asarray(mm[s:e], dtype=np.float64) * gain
    return read


def iter_blocks(n: int, block: int):
    for s in range(0, n, block):
        yield s, min(n, s + block)


def measure_loudness(read: Reader, n: int, sample_rate: int, channels: int = 2,
                     block_s: float = 10.0) -> StreamingLoudness:
    meter = StreamingLoudness(sample_rate, channels)
    for s, e in iter_blocks(n, int(block_s * sample_rate)):
        meter.process(read(s, e))
    return meter


def true_peak(read: Reader, n: int, sample_rate: int, oversample: int = 4,
              block_s: float = 10.0, pad: int = 256) -> tuple[float, float]:
    """(true_peak_dbtp, sample_peak_dbfs) via resample_poly 4x oversampling, block-wise
    with `pad` samples of real context on each side (zeros beyond the file edges)."""
    tp, sp = 0.0, 0.0
    block = int(block_s * sample_rate)
    for s, e in iter_blocks(n, block):
        a, b = max(0, s - pad), min(n, e + pad)
        seg = read(a, b)
        sp = max(sp, float(np.max(np.abs(seg[s - a: s - a + (e - s)]))) if e > s else 0.0)
        pre = np.zeros((pad - (s - a), seg.shape[1]))
        post = np.zeros((pad - (b - e), seg.shape[1]))
        seg = np.concatenate([pre, seg, post])
        up = signal.resample_poly(seg, oversample, 1, axis=0)
        core = up[pad * oversample: (pad + e - s) * oversample]
        tp = max(tp, float(np.max(np.abs(core))) if len(core) else 0.0)
    return lin_to_db(tp), lin_to_db(sp)


# ---------------------------------------------------------------- gain planning

@dataclass
class GainPlan:
    measured_lufs: float
    measured_true_peak_db: float
    target_lufs: float
    gain_db: float
    peak_limited: bool
    predicted_lufs: float
    predicted_true_peak_db: float
    message: str


def plan_gain(measured_lufs: float, tp_db: float, target_lufs: float,
              tp_limit_db: float, margin_db: float = 0.1) -> GainPlan:
    """One linear gain to reach the target loudness; the true-peak limit wins."""
    want = target_lufs - measured_lufs
    ceiling = tp_limit_db - margin_db - tp_db
    if want > ceiling:
        gain, limited = ceiling, True
        msg = (f"Peak limit wins: loudness gain reduced from {want:+.2f} dB to {gain:+.2f} dB; "
               f"output will be {measured_lufs + gain:.2f} LUFS instead of {target_lufs:g}.")
    else:
        gain, limited = want, False
        msg = f"Loudness gain {gain:+.2f} dB (true peak stays below {tp_limit_db:g} dBTP)."
    return GainPlan(measured_lufs, tp_db, target_lufs, gain, limited,
                    measured_lufs + gain, tp_db + gain, msg)


# ---------------------------------------------------------------- last-resort limiter

def limiter_gain_curve(read: Reader, n: int, sample_rate: int, ceiling_db: float,
                       attack_s: float = 0.005, release_s: float = 0.200,
                       ctrl_s: float = 0.001) -> tuple[np.ndarray, int]:
    """Control-rate gain curve for a transparent look-ahead peak limiter (5 ms attack,
    200 ms release). Returns (gain per control block, control block length)."""
    cb = max(1, int(round(ctrl_s * sample_rate)))
    nblk = (n + cb - 1) // cb
    peaks = np.zeros(nblk)
    for s, e in iter_blocks(n, cb * 10000):
        x = np.max(np.abs(read(s, e)), axis=1)
        k = (e - s + cb - 1) // cb
        x = np.pad(x, (0, k * cb - len(x)))
        peaks[s // cb: s // cb + k] = x.reshape(k, cb).max(axis=1)
    ceil = db_to_lin(ceiling_db)
    req = np.minimum(1.0, ceil / np.maximum(peaks, 1e-12))
    w = max(1, int(round(attack_s / ctrl_s)))
    from scipy.ndimage import minimum_filter1d, uniform_filter1d
    # forward-looking minimum over [k-1, k+w], then a w-long average ending at k:
    m = minimum_filter1d(req, size=w + 2, origin=-(w // 2), mode="nearest")
    a = uniform_filter1d(m, size=w, origin=(w - 1) // 2, mode="nearest")
    a = np.minimum(a, req)
    rel = 1.0 - math.exp(-ctrl_s / release_s)
    g = np.empty_like(a)
    prev = 1.0
    for i, v in enumerate(a):           # instant (pre-ramped) attack, exponential release
        prev = min(v, prev + (1.0 - prev) * rel)
        g[i] = prev
    return g, cb


def apply_gain_curve(x: np.ndarray, start: int, g: np.ndarray, cb: int) -> np.ndarray:
    idx = np.arange(start, start + len(x))
    centers = np.arange(len(g)) * cb + cb / 2.0
    gain = np.minimum(np.interp(idx, centers, g), g[np.minimum(idx // cb, len(g) - 1)])
    return x * gain[:, None]

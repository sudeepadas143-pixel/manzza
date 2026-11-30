"""Beat-frequency schedule fb(t): hold -> exponential glide -> hold.

    fb(t) = start                                   t <  t0
    fb(t) = start * (target/start) ** ((t-t0)/T)    t0 <= t < t0 + T
    fb(t) = target                                  t >= t0 + T

Defaults (30 min): t0 = 120 s, T = 600 s, 10 -> 6 Hz. An exponential glide moves by a
constant ratio per second, so each octave-like step of the beat takes the same time.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .config import Config


@dataclass(frozen=True)
class BeatSchedule:
    start_hz: float
    target_hz: float
    hold_s: float          # t0: end of the initial hold
    glide_s: float         # T: glide length (0 = constant)
    duration_s: float
    carrier_start_hz: float = 250.0
    carrier_end_hz: float = 250.0

    @classmethod
    def from_config(cls, cfg: Config, warn=print) -> "BeatSchedule":
        d = cfg.duration_s
        if cfg.is_loop:
            return cls(cfg.target_beat_hz, cfg.target_beat_hz, 0.0, 0.0, d, cfg.carrier_hz, cfg.carrier_hz)
        hold = min(120.0, 0.1 * d) if cfg.initial_hold_min is None else cfg.initial_hold_min * 60.0
        if cfg.glide_min is None:
            glide = 600.0 if d >= 1200.0 else d / 3.0
        else:
            glide = cfg.glide_min * 60.0
        # Always end on the target: keep a final hold of at least max(10% of duration, fade).
        final_min = max(0.1 * d, cfg.fade_len_s)
        max_glide = d - hold - final_min
        if max_glide <= 0:
            hold, max_glide = 0.0, d - final_min
        if glide > max_glide:
            msg = (f"glide of {glide / 60:g} min does not leave a final {cfg.target_beat_hz:g} Hz hold; "
                   f"shortened to {max_glide / 60:.2f} min.")
            cfg.notes.append(msg)
            warn("WARNING: " + msg)
            glide = max_glide
        c0 = cfg.carrier_hz if cfg.carrier_start_hz is None else cfg.carrier_start_hz
        return cls(cfg.start_beat_hz, cfg.target_beat_hz, hold, glide, d, c0, cfg.carrier_hz)

    @property
    def glide_end_s(self) -> float:
        return self.hold_s + self.glide_s

    def __call__(self, t) -> np.ndarray:
        t = np.asarray(t, dtype=np.float64)
        if self.glide_s <= 0 or self.start_hz == self.target_hz:
            fb = np.where(t < self.hold_s, self.start_hz, self.target_hz)
            return fb.astype(np.float64)
        u = (t - self.hold_s) / self.glide_s
        glide = self.start_hz * (self.target_hz / self.start_hz) ** np.clip(u, 0.0, 1.0)
        return np.where(u <= 0.0, self.start_hz, np.where(u >= 1.0, self.target_hz, glide))

    def carrier(self, t) -> np.ndarray:
        """Carrier centre frequency: glides exponentially from carrier_start_hz to
        carrier_end_hz over the same section (same progress u) as the beat."""
        t = np.asarray(t, dtype=np.float64)
        if self.carrier_start_hz == self.carrier_end_hz or self.glide_s <= 0:
            return np.full(t.shape, self.carrier_end_hz)
        u = np.clip((t - self.hold_s) / self.glide_s, 0.0, 1.0)
        c = self.carrier_start_hz * (self.carrier_end_hz / self.carrier_start_hz) ** u
        return np.where(u >= 1.0, self.carrier_end_hz, c)

    def region(self, t0: float, t1: float) -> str:
        """'hold' if [t0, t1] lies entirely within a hold section, else 'glide'."""
        if self.glide_s <= 0:
            return "hold"
        if t1 <= self.hold_s or t0 >= self.glide_end_s:
            return "hold"
        return "glide"

    def final_hold(self) -> tuple[float, float]:
        return self.glide_end_s, self.duration_s

    def describe(self) -> str:
        if self.glide_s <= 0:
            return f"{self.target_hz:g} Hz constant for {self.duration_s:g} s"
        car = (f"; carrier centre {self.carrier_start_hz:g} -> {self.carrier_end_hz:g} Hz"
               if self.carrier_start_hz != self.carrier_end_hz else "")
        return (f"{self.start_hz:g} Hz hold 0-{self.hold_s:g} s, exponential glide to "
                f"{self.target_hz:g} Hz until {self.glide_end_s:g} s, hold to {self.duration_s:g} s{car}")

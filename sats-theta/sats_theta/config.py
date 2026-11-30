"""Every render parameter in one dataclass, with validation and JSON preset load/save.

Validation follows three rules:
  * soft ranges are clamped with a printed warning (e.g. target beat 4-8 Hz),
  * safety limits are refused outright (loudness louder than -16 LUFS, sub-bass above
    0 dB relative to the carrier without --allow-loud-sub),
  * nothing outside the 4-12 Hz modulation band can be configured, so the track never
    carries amplitude or frequency modulation in the 15-300 Hz "roughness" range.
"""
from __future__ import annotations

import dataclasses
import json
import math
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Callable

HEADPHONE_NOTICE = (
    "HEADPHONES REQUIRED for the binaural component (L={l:g} Hz, R={r:g} Hz at {fb:g} Hz). "
    "On speakers only the pulse and sub-bass layers remain effective. Keep the volume low "
    "(about 50-60 dB, never above 60% of max device volume). Do not use while driving or "
    "operating machinery."
)

# Hard and soft limits (documented in the README).
MIN_MINUTES, MAX_MINUTES = 1.0, 90.0          # 10-90 intended; 1-10 allowed for tests/previews
INTENDED_MIN_MINUTES = 10.0
TARGET_CLAMP = (4.0, 8.0)
TARGET_COMFORT = (5.0, 7.0)
START_CLAMP = (4.0, 12.0)
CARRIER_CLAMP = (60.0, 400.0)
# A sub-bass tone closer than this to the lower carrier, in the same ear, beats against it
# at the difference frequency (heard as roughness), so the combination is refused.
MIN_SUB_CARRIER_GAP_HZ = 100.0
SUB_HZ_CLAMP = (35.0, 60.0)
SUB_DB_MIN, SUB_DB_SAFE_MAX, SUB_DB_LOUD_MAX = -40.0, 0.0, 6.0
NOISE_DB_CLAMP = (-40.0, -12.0)
LUFS_RANGE = (-30.0, -18.0)
LUFS_REFUSE_ABOVE = -16.0
MAX_LOOP_MINUTES = 10.0                       # circular FFT noise must fit in RAM


class ConfigError(ValueError):
    """A parameter was refused for safety reasons or is invalid."""


def _clamp(name: str, value: float, lo: float, hi: float, warn: Callable[[str], None]) -> float:
    if value < lo or value > hi:
        clamped = min(max(value, lo), hi)
        warn(f"{name}={value:g} is outside {lo:g}..{hi:g}; clamped to {clamped:g}.")
        return clamped
    return value


@dataclass
class Config:
    # Format
    sample_rate: int = 48000
    subtype: str = "PCM_24"
    duration_min: float = 30.0
    chunk_s: float = 10.0

    # Beat schedule
    carrier_hz: float = 250.0              # carrier centre at the target beat (end of the glide)
    carrier_start_hz: float | None = None  # carrier centre at the start beat; None = constant
    start_beat_hz: float = 10.0
    target_beat_hz: float = 6.0
    glide_min: float | None = None          # None = auto (10 min if duration >= 20 min, else duration/3)
    initial_hold_min: float | None = None   # None = auto (min(2 min, 10% of duration))

    # Layers
    carrier_amp: float = 0.25               # pre-normalisation amplitude of each carrier sine
    carrier_env_depth: float = 0.5
    use_sub: bool = True
    sub_hz: float = 45.0
    sub_db: float = -3.0                    # relative to the carrier layer
    sub_env_depth: float = 0.6
    use_noise: bool = True
    noise_db: float = -18.0                 # noise RMS relative to carrier sine RMS
    noise_lp_hz: float = 4000.0
    seed: int = 0

    # Mix
    master_hp_hz: float = 20.0
    fade_s: float = 90.0                    # scaled to 10% of duration for short renders

    # Loudness / safety
    target_lufs: float = -23.0
    true_peak_limit_db: float = -3.0
    true_peak_margin_db: float = 0.1        # head-room kept below the limit when peak wins
    allow_loud_sub: bool = False

    # Loop mode
    loop_minutes: float = 0.0

    # Output
    out: str | None = None                  # None = derived: out/sats_<fb>hz_<min>min
    format: str = "both"                    # wav | flac | both
    stems: bool = False

    notes: list[str] = field(default_factory=list, compare=False)

    # ------------------------------------------------------------------ derived values
    @property
    def duration_s(self) -> float:
        if self.loop_minutes > 0:
            return float(loop_length_seconds(self))
        return self.duration_min * 60.0

    @property
    def n_frames(self) -> int:
        return int(round(self.duration_s * self.sample_rate))

    @property
    def fade_len_s(self) -> float:
        if self.loop_minutes > 0:
            return 0.0
        return min(self.fade_s, 0.1 * self.duration_s)

    @property
    def is_loop(self) -> bool:
        return self.loop_minutes > 0

    def binaural_freqs(self, fb: float | None = None) -> tuple[float, float]:
        fb = self.target_beat_hz if fb is None else fb
        return self.carrier_hz - fb / 2.0, self.carrier_hz + fb / 2.0

    def out_base(self) -> Path:
        if self.out:
            p = Path(self.out)
            return p.with_suffix("") if p.suffix.lower() in (".wav", ".flac", ".json") else p
        if self.is_loop:
            return Path(f"out/sats_{self.target_beat_hz:g}hz_loop{int(loop_length_seconds(self))}s")
        return Path(f"out/sats_{self.target_beat_hz:g}hz_{self.duration_min:g}min")

    def headphone_notice(self) -> str:
        left, right = self.binaural_freqs()
        return HEADPHONE_NOTICE.format(l=left, r=right, fb=self.target_beat_hz)

    # ------------------------------------------------------------------ validation
    def validated(self, warn: Callable[[str], None] = print) -> "Config":
        """Return a copy with soft ranges clamped; raise ConfigError for refused values."""
        c = dataclasses.replace(self, notes=list(self.notes))

        def w(msg: str) -> None:
            c.notes.append(msg)
            warn("WARNING: " + msg)

        if c.sample_rate != 48000:
            w(f"sample_rate={c.sample_rate} is not the 48 kHz default; verification tolerances assume 48 kHz.")
        if c.format not in ("wav", "flac", "both"):
            raise ConfigError(f"format must be wav, flac or both (got {c.format!r}).")
        if c.loop_minutes < 0:
            raise ConfigError("loop_minutes must be >= 0.")
        if c.loop_minutes > MAX_LOOP_MINUTES:
            c.loop_minutes = _clamp("loop_minutes", c.loop_minutes, 0.0, MAX_LOOP_MINUTES, w)
        if not c.is_loop:
            c.duration_min = _clamp("minutes", c.duration_min, MIN_MINUTES, MAX_MINUTES, w)
            if c.duration_min < INTENDED_MIN_MINUTES:
                w(f"{c.duration_min:g} min is shorter than the intended 10-90 min; "
                  "the schedule and fades are scaled down (useful for previews and tests).")

        c.target_beat_hz = _clamp("target_hz", c.target_beat_hz, *TARGET_CLAMP, w)
        if not (TARGET_COMFORT[0] <= c.target_beat_hz <= TARGET_COMFORT[1]):
            w(f"target_hz={c.target_beat_hz:g} is outside the 5-7 Hz theta range this track is designed for.")
        c.start_beat_hz = _clamp("start_hz", c.start_beat_hz, *START_CLAMP, w)
        c.carrier_hz = _clamp("carrier_hz", c.carrier_hz, *CARRIER_CLAMP, w)
        if c.carrier_start_hz is not None:
            c.carrier_start_hz = _clamp("carrier_start_hz", c.carrier_start_hz, *CARRIER_CLAMP, w)
            if c.is_loop:
                c.carrier_start_hz = None      # a loop holds the target, so the carrier is constant
        if c.use_sub:
            lowest = min(c.carrier_hz, c.carrier_start_hz or c.carrier_hz) - max(c.start_beat_hz, c.target_beat_hz) / 2
            if lowest - c.sub_hz < MIN_SUB_CARRIER_GAP_HZ:
                raise ConfigError(
                    f"the {c.sub_hz:g} Hz sub-bass would sit {lowest - c.sub_hz:.0f} Hz from the {lowest:.1f} Hz carrier "
                    f"in the same ear and beat against it (roughness); keep them >= {MIN_SUB_CARRIER_GAP_HZ:g} Hz apart "
                    "or use --no-sub (a low carrier is itself the bass).")
        c.sub_hz = _clamp("sub_hz", c.sub_hz, *SUB_HZ_CLAMP, w)

        if c.sub_db > SUB_DB_SAFE_MAX and not c.allow_loud_sub:
            raise ConfigError(
                f"sub_db={c.sub_db:g} dB is above 0 dB relative to the carrier; "
                "pass --allow-loud-sub to permit up to +6 dB.")
        c.sub_db = _clamp("sub_db", c.sub_db, SUB_DB_MIN,
                          SUB_DB_LOUD_MAX if c.allow_loud_sub else SUB_DB_SAFE_MAX, w)
        c.noise_db = _clamp("noise_db", c.noise_db, *NOISE_DB_CLAMP, w)

        if c.target_lufs > LUFS_REFUSE_ABOVE:
            raise ConfigError(
                f"lufs={c.target_lufs:g} is louder than {LUFS_REFUSE_ABOVE:g} LUFS and is refused "
                "(this track is meant for quiet playback).")
        if c.target_lufs < LUFS_RANGE[0]:
            raise ConfigError(f"lufs={c.target_lufs:g} is below the supported {LUFS_RANGE[0]:g} LUFS.")
        c.target_lufs = _clamp("lufs", c.target_lufs, *LUFS_RANGE, w)

        if c.true_peak_limit_db > -1.0:
            raise ConfigError("true_peak_limit_db must be <= -1 dBTP.")
        for name in ("carrier_env_depth", "sub_env_depth"):
            v = getattr(c, name)
            if not 0.0 <= v <= 0.9:
                raise ConfigError(f"{name} must be within 0..0.9 (raised-cosine pulse, never on/off gating).")
        if c.glide_min is not None and c.glide_min <= 0:
            raise ConfigError("glide_minutes must be > 0.")
        if c.is_loop:
            loop_length_seconds(c)  # raises if no integer-cycle length exists
        return c

    # ------------------------------------------------------------------ JSON presets
    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("notes", None)
        return d

    def save(self, path: str | Path) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(json.dumps(self.to_dict(), indent=2) + "\n")

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Config":
        known = {f.name for f in fields(cls)} - {"notes"}
        unknown = set(data) - known
        if unknown:
            raise ConfigError(f"unknown preset keys: {sorted(unknown)}")
        return cls(**{k: v for k, v in data.items() if k in known})

    @classmethod
    def load(cls, path: str | Path) -> "Config":
        return cls.from_dict(json.loads(Path(path).read_text()))


def _is_whole(x: float, tol: float = 1e-9) -> bool:
    return abs(x - round(x)) < tol


def loop_frequencies(cfg: Config) -> list[float]:
    """Every frequency that must complete whole cycles over a loop."""
    left, right = cfg.binaural_freqs()
    freqs = [left, right, cfg.target_beat_hz]
    if cfg.use_sub:
        freqs.append(cfg.sub_hz)
    return freqs


def loop_length_seconds(cfg: Config, search_s: int = 3600) -> int:
    """Smallest whole number of seconds >= the requested loop length (rounded) over which
    every loop frequency completes an integer number of cycles."""
    want = max(1, int(round(cfg.loop_minutes * 60.0)))
    freqs = loop_frequencies(cfg)
    for length in range(want, want + search_s + 1):
        if all(_is_whole(f * length) for f in freqs) and _is_whole(cfg.sample_rate * length):
            return length
    raise ConfigError(
        f"no whole-second loop length near {want} s gives integer cycles for {freqs}; "
        "use frequencies with fewer decimals.")


def db_to_lin(db: float) -> float:
    return 10.0 ** (db / 20.0)


def lin_to_db(x: float) -> float:
    return 20.0 * math.log10(max(x, 1e-300))

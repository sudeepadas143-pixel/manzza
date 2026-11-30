"""Chunked rendering: layers -> gains -> fades -> master high-pass -> float32 memmaps.

Every oscillator phase and filter state is carried across chunks, so chunk size never
changes the result. The full render never lives in RAM: the mix and the three stems are
float32 np.memmap files in a temporary work directory, and each chunk is ~10 s.
"""
from __future__ import annotations

import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import numpy as np
from scipy import signal

from .config import Config, db_to_lin
from .layers import (BinauralCarrier, PinkNoise, SubBass, circular_pink_noise,
                     pulse_envelope)
from .schedule import BeatSchedule

STEM_NAMES = ("carrier", "sub", "noise")


def fade_gain(t: np.ndarray, fade_s: float, t_last: float) -> np.ndarray:
    """Equal-power style sin^2 fade-in and cos^2 fade-out (zero slope at both ends).
    Exactly 0 at the first and last sample."""
    g = np.ones_like(t)
    if fade_s <= 0:
        return g
    a = t < fade_s
    g[a] = np.sin(0.5 * np.pi * t[a] / fade_s) ** 2
    tail = t_last - t
    b = tail < fade_s
    g[b] *= np.sin(0.5 * np.pi * np.clip(tail[b], 0.0, None) / fade_s) ** 2
    return g


class F32File:
    """A float32 (frames, channels) file accessed through short-lived np.memmap windows.

    Each read or write maps only the requested frames and unmaps them straight away, so
    resident memory stays at one chunk no matter how long the render is (a single long-lived
    memmap would keep every touched page in the process's RSS)."""

    def __init__(self, path: Path, n: int, channels: int = 2, create: bool = True):
        self.path, self.n, self.ch = Path(path), int(n), channels
        if create:
            with open(self.path, "wb") as f:
                f.truncate(self.n * self.ch * 4)

    def _window(self, s: int, e: int, mode: str) -> np.memmap:
        return np.memmap(self.path, dtype=np.float32, mode=mode, offset=s * self.ch * 4,
                         shape=(e - s, self.ch))

    def __len__(self) -> int:
        return self.n

    def __getitem__(self, sl: slice) -> np.ndarray:
        s, e, _ = sl.indices(self.n)
        if e <= s:
            return np.zeros((0, self.ch), dtype=np.float32)
        mm = self._window(s, e, "r")
        out = np.array(mm)
        del mm
        return out

    def __setitem__(self, sl: slice, value) -> None:
        s, e, _ = sl.indices(self.n)
        if e <= s:
            return
        mm = self._window(s, e, "r+")
        mm[:] = value
        mm.flush()
        del mm

    def write_channel(self, ch: int, x: np.ndarray, block: int = 1 << 20) -> None:
        for s in range(0, self.n, block):
            e = min(self.n, s + block)
            mm = self._window(s, e, "r+")
            mm[:, ch] = x[s:e]
            mm.flush()
            del mm

    def __array__(self, dtype=None, copy=None):
        out = self[0:self.n]
        return out.astype(dtype) if dtype is not None else out


@dataclass
class RenderBuffers:
    workdir: Path
    n_frames: int
    sample_rate: int
    mix: F32File
    stems: dict[str, F32File] = field(default_factory=dict)

    def chunks(self, chunk_frames: int):
        for s in range(0, self.n_frames, chunk_frames):
            yield s, min(self.n_frames, s + chunk_frames)

    def cleanup(self) -> None:
        self.stems.clear()
        shutil.rmtree(self.workdir, ignore_errors=True)


def layer_levels(cfg: Config) -> tuple[float, float, float]:
    """(carrier amplitude, sub amplitude, noise RMS) before loudness normalisation."""
    amp = cfg.carrier_amp
    sub_amp = amp * db_to_lin(cfg.sub_db) if cfg.use_sub else 0.0
    noise_rms = (amp / np.sqrt(2.0)) * db_to_lin(cfg.noise_db)   # relative to carrier sine RMS
    return amp, sub_amp, noise_rms


class NoiseLayer:
    """The noise bed exactly as the renderer makes it (seeded, faded, pre-high-pass), served
    in sequential chunks. Verification re-creates it from the sidecar to separate the
    deterministic tonal signal from the random bed."""

    def __init__(self, cfg: Config, workdir: Path):
        self.cfg, self.n = cfg, cfg.n_frames
        sr = cfg.sample_rate
        _, _, rms = layer_levels(cfg)
        self.t_last = (self.n - 1) / sr
        self.loop_file: F32File | None = None
        self.gen: PinkNoise | None = None
        if not cfg.use_noise:
            return
        if cfg.is_loop:
            rng = np.random.default_rng(cfg.seed)
            self.loop_file = F32File(Path(workdir) / "loop_noise.f32", self.n)
            for ch in range(2):
                self.loop_file.write_channel(
                    ch, circular_pink_noise(self.n, sr, rms, cfg.noise_lp_hz, cfg.master_hp_hz, rng))
        else:
            self.gen = PinkNoise(sr, rms, cfg.noise_lp_hz, cfg.seed)

    def render(self, s: int, e: int) -> np.ndarray:
        m = e - s
        if self.loop_file is not None:
            return np.asarray(self.loop_file[s:e], dtype=np.float64)
        if self.gen is None:
            return np.zeros((m, 2))
        t = (s + np.arange(m)) / self.cfg.sample_rate
        return self.gen.render(m) * fade_gain(t, self.cfg.fade_len_s, self.t_last)[:, None]


def master_highpass(cfg: Config) -> np.ndarray:
    return signal.butter(2, cfg.master_hp_hz, btype="highpass", fs=cfg.sample_rate, output="sos")


def render_raw(cfg: Config, schedule: BeatSchedule, workdir: Path | None = None,
               progress: Callable[[float], None] | None = None) -> RenderBuffers:
    """Render the un-normalised mix and per-layer stems to float32 files."""
    sr = cfg.sample_rate
    n = cfg.n_frames
    wd = Path(tempfile.mkdtemp(prefix="sats_theta_", dir=workdir))
    buf = RenderBuffers(wd, n, sr, F32File(wd / "mix.f32", n))
    for name in STEM_NAMES:
        buf.stems[name] = F32File(wd / f"{name}.f32", n)

    amp, sub_amp, _ = layer_levels(cfg)
    carrier = BinauralCarrier(sr, cfg.carrier_hz)
    sub = SubBass(sr, cfg.sub_hz)
    noise = NoiseLayer(cfg, wd)
    hp = master_highpass(cfg)
    hp_zi = np.zeros((hp.shape[0], 2, 2))
    t_last = (n - 1) / sr
    chunk = max(1, int(round(cfg.chunk_s * sr)))

    for s, e in buf.chunks(chunk):
        m = e - s
        t = (s + np.arange(m)) / sr
        fb = schedule(t)
        phi_l, phi_r, beat = carrier.render(fb, schedule.carrier(t))
        fade = fade_gain(t, cfg.fade_len_s, t_last)

        g_c = amp * pulse_envelope(beat, cfg.carrier_env_depth) * fade
        c_stem = np.empty((m, 2))
        c_stem[:, 0] = g_c * np.sin(phi_l)
        c_stem[:, 1] = g_c * np.sin(phi_r)

        s_wave = sub.render(m)
        if cfg.use_sub:
            sv = sub_amp * pulse_envelope(beat, cfg.sub_env_depth) * fade * s_wave
            s_stem = np.repeat(sv[:, None], 2, axis=1)
        else:
            s_stem = np.zeros((m, 2))

        n_stem = noise.render(s, e)

        mix = c_stem + s_stem + n_stem
        if not cfg.is_loop:        # loop mode: HP applied in the noise spectrum instead
            mix, hp_zi = signal.sosfilt(hp, mix, axis=0, zi=hp_zi)

        buf.mix[s:e] = mix
        buf.stems["carrier"][s:e] = c_stem
        buf.stems["sub"][s:e] = s_stem
        buf.stems["noise"][s:e] = n_stem
        if progress:
            progress(e / n)
    return buf


# ---------------------------------------------------------------- full pipeline

def _writers(base: Path, cfg: Config, sr: int) -> dict[str, "object"]:
    import soundfile as sf
    base.parent.mkdir(parents=True, exist_ok=True)
    kinds = {"wav": ("WAV", ".wav"), "flac": ("FLAC", ".flac")}
    wanted = ("wav", "flac") if cfg.format == "both" else (cfg.format,)
    return {k: sf.SoundFile(str(base.with_suffix(kinds[k][1])), "w", sr, 2, cfg.subtype, format=kinds[k][0])
            for k in wanted}


def to_pcm24(x: np.ndarray) -> np.ndarray:
    """Round to 24-bit integers ourselves (left-justified in int32) so WAV and FLAC get
    bit-identical samples. Values are already far below full scale; the clip only guards
    the integer range and never engages (verification counts any |x| >= 1.0)."""
    q = np.rint(np.asarray(x, dtype=np.float64) * 8388608.0)
    np.clip(q, -8388608, 8388607, out=q)
    return q.astype(np.int32) << 8


def write_outputs(buf: RenderBuffers, cfg: Config, base: Path, gain: float,
                  limiter: tuple[np.ndarray, int] | None = None) -> list[str]:
    import soundfile as sf
    from .loudness import apply_gain_curve
    chunk = int(cfg.chunk_s * buf.sample_rate)
    writers = _writers(base, cfg, buf.sample_rate)
    stem_writers = {}
    if cfg.stems:
        d = base.with_name(base.name + "_stems")
        d.mkdir(parents=True, exist_ok=True)
        stem_writers = {k: sf.SoundFile(str(d / f"{k}.wav"), "w", buf.sample_rate, 2, cfg.subtype, format="WAV")
                        for k in STEM_NAMES}
    try:
        for s, e in buf.chunks(chunk):
            x = np.asarray(buf.mix[s:e], dtype=np.float64) * gain
            if limiter is not None:
                x = apply_gain_curve(x, s, *limiter)
            q = to_pcm24(x)
            for w in writers.values():
                w.write(q)
            for k, w in stem_writers.items():
                w.write(to_pcm24(np.asarray(buf.stems[k][s:e], dtype=np.float64) * gain))
    finally:
        for w in [*writers.values(), *stem_writers.values()]:
            w.close()
    files = [w.name for w in writers.values()] + [w.name for w in stem_writers.values()]
    return [str(f) for f in files]


def render_to_files(cfg: Config, log: Callable[[str], None] = print,
                    plots_dir: str | Path | None = None, tmp_dir: str | Path | None = None) -> dict:
    """Render, normalise, write WAV/FLAC (+ stems), verify and write the JSON sidecar.
    Returns the sidecar dict. Raises verify.VerificationFailed if any check fails."""
    import datetime
    import json

    from . import __version__
    from .loudness import (limiter_gain_curve, measure_loudness, memmap_reader, plan_gain,
                           true_peak)
    from .verify import VerificationFailed, verify_file

    sched = BeatSchedule.from_config(cfg, warn=log)
    base = cfg.out_base()
    sr = cfg.sample_rate
    log(f"Schedule: {sched.describe()}")
    log(f"Rendering {cfg.duration_s / 60:.2f} min at {sr} Hz in {cfg.chunk_s:g} s chunks ...")

    step = [0.0]

    def progress(p: float) -> None:
        if p >= step[0] + 0.1 or p >= 1.0:
            step[0] = p
            log(f"  render {p * 100:5.1f} %")

    buf = render_raw(cfg, sched, Path(tmp_dir) if tmp_dir else None, progress)
    try:
        n = buf.n_frames
        log("Measuring loudness (BS.1770-4, gated) and 4x true peak ...")
        raw = memmap_reader(buf.mix)
        raw_lufs = measure_loudness(raw, n, sr).integrated()
        raw_tp, _ = true_peak(raw, n, sr)
        plan = plan_gain(raw_lufs, raw_tp, cfg.target_lufs, cfg.true_peak_limit_db, cfg.true_peak_margin_db)
        log(f"  raw {raw_lufs:.2f} LUFS, {raw_tp:.2f} dBTP -> {plan.message}")
        if plan.peak_limited:
            cfg.notes.append(plan.message)
        gain = db_to_lin(plan.gain_db)

        files = write_outputs(buf, cfg, base, gain)
        primary = Path(files[0])
        from .verify import FileReader
        rd = FileReader(primary)
        out_tp, _ = true_peak(rd, rd.n, rd.sr)
        rd.close()
        limiter_engaged = False
        if out_tp > cfg.true_peak_limit_db:
            # last resort only; the gain plan keeps the default render well below the limit
            limiter_engaged = True
            msg = f"Safety limiter engaged: written true peak {out_tp:.2f} dBTP exceeded the limit."
            cfg.notes.append(msg)
            log("WARNING: " + msg)
            curve = limiter_gain_curve(memmap_reader(buf.mix, gain), n, sr, cfg.true_peak_limit_db - 0.5)
            files = write_outputs(buf, cfg, base, gain, limiter=curve)

        log(f"Verifying {primary} ...")
        stems = {k: memmap_reader(v) for k, v in buf.stems.items()}
        results = verify_file(primary, plots_dir if plots_dir is not None else base.parent / "verify",
                              cfg=cfg, stems=stems, gain_plan=plan.__dict__, log=log, raise_on_fail=False)
        safety = results["checks"].get("safety", {})
        sidecar = {
            "tool": "sats-theta",
            "version": __version__,
            "created_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "config": cfg.to_dict(),
            "schedule": {"start_hz": sched.start_hz, "target_hz": sched.target_hz,
                         "hold_s": sched.hold_s, "glide_s": sched.glide_s,
                         "glide_end_s": sched.glide_end_s, "duration_s": sched.duration_s,
                         "formula": "fb(t) = start * (target/start) ** ((t - hold_s) / glide_s)"},
            "binaural_hz": dict(zip(("left", "right"), cfg.binaural_freqs())),
            "fade_s": cfg.fade_len_s,
            "files": files,
            "gain": plan.__dict__,
            "measured": {"integrated_lufs": safety.get("integrated_lufs"),
                         "true_peak_dbtp": safety.get("true_peak_dbtp"),
                         "sample_peak_dbfs": safety.get("sample_peak_dbfs")},
            "limiter_engaged": limiter_engaged,
            "notes": cfg.notes,
            "headphone_notice": cfg.headphone_notice(),
            "verification": results,
        }
        side = base.with_suffix(".json")
        side.write_text(json.dumps(sidecar, indent=2, default=float) + "\n")
        sidecar["sidecar"] = str(side)
        if not results["passed"]:
            raise VerificationFailed(results)
        return sidecar
    finally:
        buf.cleanup()

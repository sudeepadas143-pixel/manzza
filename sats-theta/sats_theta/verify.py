"""Automated verification of a rendered file, block-wise from disk, plus plots.

Checks (each returns a dict with `passed` and the measured numbers):
  1. carrier   - FFT of a 20 s hold window: L/R peaks at carrier -/+ fb/2 (+/-0.05 Hz),
                 sub-bass peak present in both channels.
  2. beat      - band-pass 200-300 Hz, Hilbert phase, unwrapped interaural phase
                 difference, slope over 1 s windows; tracks fb(t) within +/-0.05 Hz in
                 holds and +/-0.1 Hz in the glide.
  3. envelope  - carrier and sub stems: Hilbert-envelope spectrum peaks at fb (+/-0.05 Hz),
                 nothing in 15-300 Hz above -40 dB re the peak; final mix: dominant
                 1-30 Hz envelope peak at fb.
  4. safety    - no |x| >= 1.0, true peak <= limit, loudness within +/-0.5 LU, DC < 1e-4.
  5. clicks    - no first-difference jump > 6x the local RMS of the first difference
                 (and, in loop mode, at the wrap point).
  6. plots     - spectrogram, fb(t), envelope spectra, short-term loudness.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Callable

import numpy as np
import soundfile as sf
from scipy import fft as sfft
from scipy import signal
from scipy.ndimage import uniform_filter1d

from .config import Config, lin_to_db
from .loudness import Reader, iter_blocks, measure_loudness, true_peak
from .mixer import fade_gain
from .schedule import BeatSchedule

CLICK_RATIO = 6.0             # applied to the deterministic (tonal) signal
MIX_CLICK_RATIO = 8.0         # applied to the full mix, whose first difference is Gaussian
CLICK_RMS_WINDOW_S = 0.1
CLICK_FLOOR = 1e-5            # -100 dBFS: below this a "jump" is quantisation, not a click
ENV_FLOOR_DB = -40.0


class VerificationFailed(RuntimeError):
    def __init__(self, results: dict):
        self.results = results
        failed = [k for k, v in results["checks"].items() if not v.get("passed", False)]
        super().__init__("verification failed: " + ", ".join(failed))


class FileReader:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.f = sf.SoundFile(str(path))
        self.n = self.f.frames
        self.sr = self.f.samplerate
        self.channels = self.f.channels
        self.subtype = self.f.subtype

    def __call__(self, s: int, e: int) -> np.ndarray:
        self.f.seek(s)
        return self.f.read(e - s, dtype="float64", always_2d=True)

    def close(self) -> None:
        self.f.close()


def _read_padded(read: Reader, n: int, s: int, e: int, pad: int) -> tuple[np.ndarray, int]:
    a, b = max(0, s - pad), min(n, e + pad)
    return read(a, b), s - a


def _peak_interp(freqs: np.ndarray, mag_db: np.ndarray, lo: float, hi: float) -> tuple[float, float]:
    idx = np.where((freqs >= lo) & (freqs <= hi))[0]
    i = idx[np.argmax(mag_db[idx])]
    if 0 < i < len(mag_db) - 1:
        a, b, c = mag_db[i - 1], mag_db[i], mag_db[i + 1]
        den = a - 2 * b + c
        p = 0.5 * (a - c) / den if den != 0 else 0.0
        return float(freqs[i] + p * (freqs[1] - freqs[0])), float(b - 0.25 * (a - c) * p)
    return float(freqs[i]), float(mag_db[i])


def _spectrum_db(x: np.ndarray, sr: int, zp: int = 8) -> tuple[np.ndarray, np.ndarray]:
    x = x - np.mean(x)
    w = np.hanning(len(x))
    nfft = sfft.next_fast_len(len(x) * zp)
    spec = np.abs(np.fft.rfft(x * w, n=nfft))
    f = np.fft.rfftfreq(nfft, 1.0 / sr)
    return f, 20.0 * np.log10(np.maximum(spec, 1e-300))


def carrier_band(cfg: Config, c_lo: float, c_hi: float) -> tuple[float, float]:
    """Band holding both carriers and their pulse sidebands: centre +/- (beat/2 + beat + 10 Hz),
    at most +/-50 Hz. Narrow enough that a sub-bass >= 100 Hz below never enters it."""
    half = min(50.0, max(cfg.start_beat_hz, cfg.target_beat_hz) * 1.5 + 10.0)
    return max(20.0, c_lo - half), c_hi + half


def hold_window(cfg: Config, sched: BeatSchedule, length_s: float) -> tuple[float, float]:
    """A window of up to length_s inside the final hold, clear of the fade-out."""
    a, b = sched.final_hold()
    b = b - cfg.fade_len_s
    if not cfg.is_loop:
        a = max(a, cfg.fade_len_s)
    a, b = a + 0.5, b - 0.5
    if b - a <= length_s:
        return a, b
    mid = 0.5 * (a + b)
    return mid - length_s / 2, mid + length_s / 2


# ---------------------------------------------------------------- 1. carrier

def check_carrier(read: Reader, n: int, sr: int, cfg: Config, sched: BeatSchedule) -> dict:
    a, b = hold_window(cfg, sched, 20.0)
    x = read(int(a * sr), int(b * sr))
    left_exp, right_exp = cfg.binaural_freqs()
    lo, hi = carrier_band(cfg, cfg.carrier_hz, cfg.carrier_hz)
    out: dict = {"window_s": [round(a, 2), round(b, 2)], "expected_L_hz": left_exp, "expected_R_hz": right_exp}
    fl, ml = _spectrum_db(x[:, 0], sr)
    fr, mr = _spectrum_db(x[:, 1], sr)
    pl, _ = _peak_interp(fl, ml, lo, hi)
    pr, _ = _peak_interp(fr, mr, lo, hi)
    out.update(measured_L_hz=round(pl, 4), measured_R_hz=round(pr, 4))
    ok = abs(pl - left_exp) <= 0.05 and abs(pr - right_exp) <= 0.05
    if cfg.use_sub:
        sub = {}
        for ch, (f, m) in (("L", (fl, ml)), ("R", (fr, mr))):
            pf, pdb = _peak_interp(f, m, cfg.sub_hz - 2, cfg.sub_hz + 2)
            band = (f >= 25) & (f <= 100) & (np.abs(f - cfg.sub_hz) > cfg.target_beat_hz + 2)
            floor = float(np.median(m[band]))
            sub[ch] = {"peak_hz": round(pf, 4), "above_floor_db": round(pdb - floor, 1)}
            ok &= abs(pf - cfg.sub_hz) <= 0.05 and pdb - floor >= 20.0
        out["sub"] = sub
    out["passed"] = bool(ok)
    return out


# ---------------------------------------------------------------- 2. beat rate

def measure_beat_track(read: Reader, n: int, sr: int, cfg: Config, sched: BeatSchedule,
                       block_s: float = 60.0, pad_s: float = 2.0) -> dict:
    win = sr                              # 1 s windows
    dec = 16
    nwin = n // win
    t_mid, measured, expected, regions = [], [], [], []
    pad = int(pad_s * sr)
    per_block = int(block_s) * win
    t_last = (n - 1) / sr
    for s, e in iter_blocks(nwin * win, per_block):
        cs = sched.carrier(np.array([s / sr, e / sr]))
        bp = signal.butter(4, carrier_band(cfg, cs.min(), cs.max()), btype="bandpass", fs=sr, output="sos")
        x, off = _read_padded(read, n, s, e, pad)
        y = signal.sosfiltfilt(bp, x, axis=0)
        nf = sfft.next_fast_len(len(y))
        z = signal.hilbert(y, N=nf, axis=0)[: len(y)]
        dphi = np.unwrap(np.angle(z[:, 1] * np.conj(z[:, 0])))
        core = dphi[off: off + (e - s)]
        for k in range(0, e - s, win):
            seg = core[k: k + win: dec]
            tt = (s + k + np.arange(0, win, dec)) / sr
            t0, t1 = (s + k) / sr, (s + k + win) / sr
            tc = 0.5 * (t0 + t1)
            if not cfg.is_loop and fade_gain(np.array([t0, t1 - 1 / sr]), cfg.fade_len_s, t_last).min() < 0.02:
                continue
            slope = np.polyfit(tt - tc, seg, 1)[0]
            t_mid.append(tc)
            measured.append(slope / (2 * np.pi))
            expected.append(float(np.mean(sched(tt))))
            regions.append(sched.region(t0, t1))
    return {"t": np.array(t_mid), "measured": np.array(measured),
            "expected": np.array(expected), "region": np.array(regions)}


def check_beat(track: dict) -> dict:
    err = track["measured"] - track["expected"]
    hold = track["region"] == "hold"
    glide = ~hold
    out = {"windows": int(len(err)), "hold_windows": int(hold.sum()), "glide_windows": int(glide.sum())}
    out["max_err_hold_hz"] = round(float(np.max(np.abs(err[hold]))), 5) if hold.any() else None
    out["max_err_glide_hz"] = round(float(np.max(np.abs(err[glide]))), 5) if glide.any() else None
    final = track["t"] >= track["t"].max() - 30 if len(err) else hold
    out["final_beat_hz"] = round(float(np.median(track["measured"][final])), 4) if len(err) else None
    ok = len(err) > 0
    ok &= (not hold.any()) or out["max_err_hold_hz"] <= 0.05
    ok &= (not glide.any()) or out["max_err_glide_hz"] <= 0.10
    out["passed"] = bool(ok)
    return out


# ---------------------------------------------------------------- 3. envelope

FLAT_LIMIT = 0.01            # a pulse-free tone's envelope may vary by at most 1 % peak-to-peak


def envelope(read: Reader, n: int, sr: int, a: float, b: float, channel: int,
             band: tuple[float, float] | None = None, pad_s: float = 2.0) -> np.ndarray:
    s, e = int(a * sr), int(b * sr)
    x, off = _read_padded(read, n, s, e, int(pad_s * sr))
    x = x[:, channel]
    if band is not None:
        sos = signal.butter(4, band, btype="bandpass", fs=sr, output="sos")
        x = signal.sosfiltfilt(sos, x)
    nf = sfft.next_fast_len(len(x))
    return np.abs(signal.hilbert(x, N=nf)[: len(x)])[off: off + (e - s)]


def _flat_metrics(env: np.ndarray) -> dict:
    p2p = float((env.max() - env.min()) / max(env.mean(), 1e-12))
    return {"pulse_depth_measured": round(p2p, 5), "limit": FLAT_LIMIT, "passed": bool(p2p <= FLAT_LIMIT)}


def envelope_spectrum(read: Reader, n: int, sr: int, a: float, b: float,
                      channel: int, band: tuple[float, float] | None = None,
                      pad_s: float = 2.0) -> tuple[np.ndarray, np.ndarray]:
    s, e = int(a * sr), int(b * sr)
    x, off = _read_padded(read, n, s, e, int(pad_s * sr))
    x = x[:, channel]
    if band is not None:
        sos = signal.butter(4, band, btype="bandpass", fs=sr, output="sos")
        x = signal.sosfiltfilt(sos, x)
    nf = sfft.next_fast_len(len(x))
    env = np.abs(signal.hilbert(x, N=nf)[: len(x)])[off: off + (e - s)]
    # the envelope only needs ~0-400 Hz: decimate for a fast, fine-resolution FFT
    env = signal.resample_poly(env, 1, 24)
    return _spectrum_db(env, sr // 24, zp=8)


def _env_metrics(f: np.ndarray, m: np.ndarray, fb: float, rough_band: bool = True) -> dict:
    pf, pdb = _peak_interp(f, m, 1.0, 30.0)
    out = {"peak_hz": round(pf, 4), "peak_err_hz": round(abs(pf - fb), 4)}
    ok = abs(pf - fb) <= 0.05
    if rough_band:
        band = (f >= 15.0) & (f <= 300.0)
        worst = float(np.max(m[band]) - pdb)
        out["max_15_300_db_re_peak"] = round(worst, 1)
        ok &= worst <= ENV_FLOOR_DB
    out["passed"] = bool(ok)
    return out


def check_envelope(mix: Reader, n: int, sr: int, cfg: Config, sched: BeatSchedule,
                   stems: dict[str, Reader] | None, tonal: Reader | None = None) -> tuple[dict, dict]:
    a, b = hold_window(cfg, sched, 40.0)
    fb = cfg.target_beat_hz
    out: dict = {"window_s": [round(a, 2), round(b, 2)], "expected_hz": fb}
    spectra: dict = {}
    if stems is not None:
        out["source"] = "stems"
        car, sub = stems["carrier"], stems.get("sub") if cfg.use_sub else None
        car_band = sub_band = None
    else:
        src = tonal if tonal is not None else mix
        out["source"] = ("band-isolated from the file with the seeded noise bed subtracted (no stems found)"
                         if tonal is not None and cfg.use_noise else "band-isolated from the file (no stems found)")
        car, sub = src, src if cfg.use_sub else None
        car_band = carrier_band(cfg, cfg.carrier_hz, cfg.carrier_hz)
        sub_band = (max(20.0, cfg.sub_hz - 15), cfg.sub_hz + 15)
    ok = True
    for name, rd, ch, band in (("carrier_L", car, 0, car_band), ("carrier_R", car, 1, car_band),
                               ("sub", sub, 0, sub_band)):
        if rd is None:
            continue
        f, m = envelope_spectrum(rd, n, sr, a, b, ch, band)
        spectra[name] = (f, m)
        depth = cfg.carrier_env_depth if name.startswith("carrier") else cfg.sub_env_depth
        if depth == 0:          # no pulse configured: the tone must be steady instead
            out[name] = _flat_metrics(envelope(rd, n, sr, a, b, ch, band))
        else:
            out[name] = _env_metrics(f, m, fb)
        ok &= out[name]["passed"]
    pulsing = cfg.carrier_env_depth > 0 or (cfg.use_sub and cfg.sub_env_depth > 0)
    f, m = envelope_spectrum(mix, n, sr, a, b, 0)
    spectra["mix"] = (f, m)
    if pulsing:
        out["mix"] = _env_metrics(f, m, fb, rough_band=False)
    elif not cfg.use_noise:
        out["mix"] = _flat_metrics(envelope(mix, n, sr, a, b, 0))
    else:
        out["mix"] = {"skipped": "no pulse configured; the noise bed makes the mix envelope irregular",
                      "passed": True}
    ok &= out["mix"]["passed"]
    out["passed"] = bool(ok)
    return out, spectra


# ---------------------------------------------------------------- 4. safety + 5. clicks

def scan_file(read: Reader, n: int, sr: int, block_s: float = 10.0) -> dict:
    """One streaming pass: clipping count, DC, and the click ratio."""
    clip = 0
    total = np.zeros(2)
    worst_ratio, worst_at = 0.0, 0
    w = int(CLICK_RMS_WINDOW_S * sr)
    prev_tail = None
    for s, e in iter_blocks(n, int(block_s * sr)):
        a, b = max(0, s - w), min(n, e + w)
        x = read(a, b)
        core = x[s - a: s - a + (e - s)]
        clip += int(np.count_nonzero(np.abs(core) >= 1.0))
        total += core.sum(axis=0)
        d = np.diff(x, axis=0)                      # d[i] = x[i+1] - x[i]
        rms = np.sqrt(uniform_filter1d(d * d, size=w, axis=0, mode="nearest"))
        rms = np.maximum(rms, CLICK_FLOOR)
        r = np.abs(d) / rms
        lo = max(0, s - a - 1)
        seg = r[lo: lo + (e - s)]
        if seg.size:
            i = int(np.argmax(seg.max(axis=1)))
            v = float(seg[i].max())
            if v > worst_ratio:
                worst_ratio, worst_at = v, a + lo + i + 1
        prev_tail = x[-1]
    del prev_tail
    return {"clipped_samples": clip, "dc": (total / max(n, 1)).tolist(),
            "click_ratio": worst_ratio, "click_at_s": worst_at / sr}


def noise_free_reader(rd: Reader, n: int, cfg: Config, workdir: Path,
                      noise_read: Reader | None, noise_gain: float) -> tuple[Reader, str]:
    """The file minus its noise bed, sample-exactly: the noise stem (or the noise re-created
    from the seed in the sidecar) is passed through the same 20 Hz high-pass as the mix,
    scaled by the output gain and subtracted. What remains is the deterministic tonal
    signal, where any discontinuity is a real click."""
    from .mixer import F32File, NoiseLayer, master_highpass
    if not cfg.use_noise:
        return rd, "no noise bed"
    source = "noise stem"
    if noise_read is None:
        layer = NoiseLayer(cfg, workdir)
        noise_read, noise_gain, source = layer.render, noise_gain, "noise re-created from the seed"
    hp = master_highpass(cfg)
    zi = np.zeros((hp.shape[0], 2, 2))
    f = F32File(workdir / "noise_hp.f32", n)
    for s, e in iter_blocks(n, int(cfg.chunk_s * cfg.sample_rate)):
        x = np.asarray(noise_read(s, e), dtype=np.float64) * noise_gain
        if not cfg.is_loop:
            x, zi = signal.sosfilt(hp, x, axis=0, zi=zi)
        f[s:e] = x
    return (lambda s, e: rd(s, e) - np.asarray(f[s:e], dtype=np.float64)), source


def hf_rms(read: Reader, n: int, sr: int, seconds: float = 20.0) -> float:
    """RMS of the second difference over a mid-file window (dominated by the noise bed)."""
    a = max(0, n // 2 - int(seconds * sr / 2))
    x = read(a, min(n, a + int(seconds * sr)))
    return float(np.sqrt(np.mean(np.diff(x, 2, axis=0) ** 2)))


def check_wrap(read: Reader, n: int, sr: int) -> dict:
    w = int(CLICK_RMS_WINDOW_S * sr)
    tail, head = read(n - w, n), read(0, w)
    joined = np.concatenate([tail, head])
    d = np.diff(joined, axis=0)
    rms = np.maximum(np.sqrt(np.mean(d * d, axis=0)), CLICK_FLOOR)
    jump = np.abs(head[0] - tail[-1])
    ratio = float(np.max(jump / rms))
    return {"wrap_jump": jump.tolist(), "local_diff_rms": rms.tolist(),
            "ratio": round(ratio, 3), "passed": bool(ratio <= CLICK_RATIO)}


# ---------------------------------------------------------------- 6. plots

def _decimated(read: Reader, n: int, sr: int, factor: int = 24, block_s: float = 60.0) -> np.ndarray:
    pad = 512
    out = []
    block = int(block_s * sr) // factor * factor
    for s, e in iter_blocks(n, block):
        x, off = _read_padded(read, n, s, e, pad)
        y = signal.resample_poly(x, 1, factor, axis=0)
        o = int(np.ceil(off / factor))
        out.append(y[o: o + (e - s + factor - 1) // factor].astype(np.float32))
    return np.concatenate(out)


def make_plots(out_dir: Path, read: Reader, n: int, sr: int, cfg: Config, track: dict,
               spectra: dict, st: tuple[np.ndarray, np.ndarray], target_lufs: float) -> list[str]:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    out_dir.mkdir(parents=True, exist_ok=True)
    paths = []

    dec = 24
    y = _decimated(read, n, sr, dec)
    fs2 = sr / dec
    fig, axes = plt.subplots(2, 1, figsize=(12, 7), sharex=True)
    for ch, ax in enumerate(axes):
        f, t, sxx = signal.spectrogram(y[:, ch], fs=fs2, nperseg=4096, noverlap=2048, scaling="spectrum")
        keep = f <= 600
        img = 10 * np.log10(np.maximum(sxx[keep], 1e-20))
        vmax = img.max()
        ax.imshow(img, origin="lower", aspect="auto", cmap="magma", vmin=vmax - 100, vmax=vmax,
                  extent=[t[0] / 60, t[-1] / 60, 0, f[keep][-1]])
        ax.set_ylabel(f"{'LR'[ch]}  Hz")
    axes[-1].set_xlabel("time (min)")
    axes[0].set_title("Spectrogram 0-600 Hz (log magnitude, dB)")
    fig.tight_layout()
    p = out_dir / "spectrogram.png"
    fig.savefig(p, dpi=110)
    plt.close(fig)
    paths.append(str(p))
    del y

    fig, axes = plt.subplots(2, 1, figsize=(12, 6), sharex=True, gridspec_kw={"height_ratios": [3, 1]})
    axes[0].plot(track["t"] / 60, track["expected"], label="expected fb(t)", lw=2, color="#888")
    axes[0].plot(track["t"] / 60, track["measured"], ".", ms=2, label="measured (1 s IPD slope)", color="C0")
    axes[0].set_ylabel("beat Hz")
    axes[0].legend()
    axes[0].set_title("Binaural beat frequency: expected vs measured")
    err = track["measured"] - track["expected"]
    axes[1].plot(track["t"] / 60, err, ".", ms=2)
    for v in (0.05, -0.05):
        axes[1].axhline(v, color="r", lw=0.8, ls="--")
    axes[1].set_ylabel("error Hz")
    axes[1].set_xlabel("time (min)")
    fig.tight_layout()
    p = out_dir / "beat_frequency.png"
    fig.savefig(p, dpi=110)
    plt.close(fig)
    paths.append(str(p))

    fig, axes = plt.subplots(1, 2, figsize=(13, 4.5))
    order = ["mix"] + [k for k in spectra if k != "mix"]       # stems drawn on top
    labels = {"mix": "mix (lines near 200 Hz = 247/253 Hz and 45 Hz sharing one ear, not modulation)"}
    for name in order:
        f, m = spectra[name]
        keep = f <= 320
        rel = m - np.max(m[(f >= 1) & (f <= 30)])
        axes[0].plot(f[f <= 30], rel[f <= 30], label=name, lw=1)
        axes[1].plot(f[keep], rel[keep], label=labels.get(name, name), lw=0.8)
    axes[0].set_title("Envelope spectrum 0-30 Hz (dB re peak)")
    axes[1].set_title("Envelope spectrum 0-320 Hz; -40 dB limit for 15-300 Hz")
    axes[1].axhline(ENV_FLOOR_DB, color="r", ls="--", lw=0.8)
    axes[1].axvspan(15, 300, color="r", alpha=0.05)
    for ax in axes:
        ax.set_xlabel("modulation frequency (Hz)")
        ax.set_ylim(-160, 5)
        ax.legend(fontsize=8)
    fig.tight_layout()
    p = out_dir / "envelope_spectrum.png"
    fig.savefig(p, dpi=110)
    plt.close(fig)
    paths.append(str(p))

    t, lu = st
    fig, ax = plt.subplots(figsize=(12, 4))
    ax.plot(t / 60, lu, lw=1)
    ax.axhline(target_lufs, color="r", ls="--", lw=0.8, label=f"target {target_lufs:g} LUFS")
    ax.set_ylim(max(-70, np.nanmin(lu[np.isfinite(lu)]) if len(lu) else -70) - 2, target_lufs + 8)
    ax.set_xlabel("time (min)")
    ax.set_ylabel("short-term LUFS (3 s)")
    ax.set_title("Short-term loudness")
    ax.legend()
    fig.tight_layout()
    p = out_dir / "short_term_lufs.png"
    fig.savefig(p, dpi=110)
    plt.close(fig)
    paths.append(str(p))
    return paths


# ---------------------------------------------------------------- driver

def config_for_file(path: Path) -> tuple[Config, dict]:
    side = path.with_suffix(".json")
    if side.exists():
        meta = json.loads(side.read_text())
        return Config.from_dict(meta["config"]), meta
    info = sf.info(str(path))
    return Config(duration_min=info.frames / info.samplerate / 60.0), {}


def find_stem_files(path: Path) -> dict[str, Path] | None:
    d = path.with_name(path.stem + "_stems")
    files = {k: d / f"{k}.wav" for k in ("carrier", "sub", "noise")}
    return files if all(p.exists() for p in files.values()) else None


def verify_file(path: str | Path, plots_dir: str | Path | None = "out/verify",
                cfg: Config | None = None, stems: dict[str, Reader] | None = None,
                gain_plan: dict | None = None, log: Callable[[str], None] = print,
                raise_on_fail: bool = True) -> dict:
    path = Path(path)
    meta: dict = {}
    if cfg is None:
        cfg, meta = config_for_file(path)
        gain_plan = gain_plan or meta.get("gain")
    sched = BeatSchedule.from_config(cfg, warn=lambda m: None)
    rd = FileReader(path)
    n, sr = rd.n, rd.sr
    opened: list[FileReader] = []
    if stems is None:
        files = find_stem_files(path)
        if files:
            opened = [FileReader(p) for p in files.values()]
            stems = dict(zip(files.keys(), opened))
    checks: dict = {}
    import shutil
    import tempfile
    workdir = Path(tempfile.mkdtemp(prefix="sats_verify_"))
    try:
        checks["format"] = {
            "sample_rate": sr, "channels": rd.channels, "subtype": rd.subtype,
            "frames": n, "duration_s": round(n / sr, 3),
            "passed": bool(sr == cfg.sample_rate and rd.channels == 2 and abs(n - cfg.n_frames) <= 1),
        }
        log("  [1/6] carrier peaks")
        checks["carrier"] = check_carrier(rd, n, sr, cfg, sched)
        log("  [2/6] beat-rate tracking")
        track = measure_beat_track(rd, n, sr, cfg, sched)
        checks["beat"] = check_beat(track)
        noise_read, noise_gain = None, 1.0
        if stems is not None and "noise" in stems:
            noise_read = stems["noise"]
            noise_gain = 10 ** (gain_plan["gain_db"] / 20) if (gain_plan and not opened) else 1.0
        elif gain_plan:
            noise_gain = 10 ** (gain_plan["gain_db"] / 20)
        tonal_rd, source = noise_free_reader(rd, n, cfg, workdir, noise_read, noise_gain)
        log("  [3/6] envelope spectra")
        checks["envelope"], spectra = check_envelope(rd, n, sr, cfg, sched, stems, tonal_rd)
        log("  [4/6] loudness, true peak, DC, clipping")
        meter = measure_loudness(rd, n, sr)
        lufs = meter.integrated()
        tp_db, sp_db = true_peak(rd, n, sr)
        scan = scan_file(rd, n, sr)
        target = cfg.target_lufs
        limited = bool(gain_plan and gain_plan.get("peak_limited"))
        expect = gain_plan["predicted_lufs"] if limited else target
        checks["safety"] = {
            "integrated_lufs": round(lufs, 2), "target_lufs": target, "expected_lufs": round(expect, 2),
            "peak_limited": limited,
            "true_peak_dbtp": round(tp_db, 2), "sample_peak_dbfs": round(sp_db, 2),
            "true_peak_limit_dbtp": cfg.true_peak_limit_db,
            "clipped_samples": scan["clipped_samples"],
            "dc_offset": [float(f"{v:.3g}") for v in scan["dc"]],
            "passed": bool(abs(lufs - expect) <= 0.5 and tp_db <= cfg.true_peak_limit_db
                           and scan["clipped_samples"] == 0 and max(abs(v) for v in scan["dc"]) < 1e-4),
        }
        log("  [5/6] clicks")
        removed_db = 20 * np.log10(max(hf_rms(tonal_rd, n, sr), 1e-12) / max(hf_rms(rd, n, sr), 1e-12))
        tonal = scan_file(tonal_rd, n, sr)
        clicks = {
            "tonal_max_jump_ratio": round(tonal["click_ratio"], 3), "tonal_at_s": round(tonal["click_at_s"], 4),
            "tonal_limit_ratio": CLICK_RATIO,
            "mix_max_jump_ratio": round(scan["click_ratio"], 3), "mix_at_s": round(scan["click_at_s"], 4),
            "mix_limit_ratio": MIX_CLICK_RATIO,
            "noise_separation": source, "noise_removed_db": round(float(removed_db), 1),
            "local_rms_window_s": CLICK_RMS_WINDOW_S,
        }
        ok = tonal["click_ratio"] <= CLICK_RATIO and scan["click_ratio"] <= MIX_CLICK_RATIO
        if cfg.use_noise:
            ok &= removed_db <= -20.0          # the bed really was separated
        if cfg.is_loop:
            clicks["wrap"] = check_wrap(rd, n, sr)
            clicks["wrap_tonal"] = check_wrap(tonal_rd, n, sr)
            ok &= clicks["wrap"]["passed"] and clicks["wrap_tonal"]["passed"]
        clicks["passed"] = bool(ok)
        checks["clicks"] = clicks
        if path.suffix.lower() == ".wav" and path.with_suffix(".flac").exists():
            checks["flac_matches_wav"] = compare_files(path, path.with_suffix(".flac"))
        plots: list[str] = []
        if plots_dir:
            log("  [6/6] plots")
            plots = make_plots(Path(plots_dir), rd, n, sr, cfg, track, spectra,
                               meter.short_term(), cfg.target_lufs if not limited else expect)
    finally:
        rd.close()
        for o in opened:
            o.close()
        shutil.rmtree(workdir, ignore_errors=True)
    results = {
        "file": str(path),
        "passed": all(c.get("passed", False) for c in checks.values()),
        "checks": checks,
        "plots": plots,
    }
    if raise_on_fail and not results["passed"]:
        raise VerificationFailed(results)
    return results


def compare_files(a: Path, b: Path, block_s: float = 30.0) -> dict:
    ra, rb = FileReader(a), FileReader(b)
    try:
        same = ra.n == rb.n and ra.sr == rb.sr
        diff = 0.0
        if same:
            for s, e in iter_blocks(ra.n, int(block_s * ra.sr)):
                diff = max(diff, float(np.max(np.abs(ra(s, e) - rb(s, e)))))
        return {"frames_equal": bool(ra.n == rb.n), "max_abs_diff": diff,
                "passed": bool(same and diff == 0.0)}
    finally:
        ra.close()
        rb.close()


def format_report(results: dict) -> str:
    c = results["checks"]
    lines = []

    def mark(ok):
        return "PASS" if ok else "FAIL"

    if "format" in c:
        f = c["format"]
        lines.append(f"{mark(f['passed'])}  format     {f['sample_rate']} Hz, {f['channels']} ch, {f['subtype']}, {f['duration_s']} s")
    if "carrier" in c:
        k = c["carrier"]
        sub = ""
        if "sub" in k:
            sub = "; sub " + ", ".join(f"{ch} {v['peak_hz']} Hz (+{v['above_floor_db']} dB)" for ch, v in k["sub"].items())
        lines.append(f"{mark(k['passed'])}  carrier    L {k['measured_L_hz']} Hz (exp {k['expected_L_hz']:g}), "
                     f"R {k['measured_R_hz']} Hz (exp {k['expected_R_hz']:g}){sub}")
    if "beat" in c:
        k = c["beat"]
        lines.append(f"{mark(k['passed'])}  beat       {k['windows']} x 1 s windows; max error hold "
                     f"{k['max_err_hold_hz']} Hz, glide {k['max_err_glide_hz']} Hz; final {k['final_beat_hz']} Hz")
    if "envelope" in c:
        k = c["envelope"]
        parts = []
        for name in ("carrier_L", "carrier_R", "sub", "mix"):
            if name in k:
                v = k[name]
                if "pulse_depth_measured" in v:
                    parts.append(f"{name} steady (no pulse; varies {v['pulse_depth_measured'] * 100:.3f} %)")
                    continue
                if "skipped" in v:
                    continue
                extra = f", 15-300 Hz {v['max_15_300_db_re_peak']} dB" if "max_15_300_db_re_peak" in v else ""
                parts.append(f"{name} {v['peak_hz']} Hz{extra}")
        lines.append(f"{mark(k['passed'])}  envelope   " + "; ".join(parts) + f"  [{k['source']}]")
    if "safety" in c:
        k = c["safety"]
        lines.append(f"{mark(k['passed'])}  safety     {k['integrated_lufs']} LUFS (target {k['target_lufs']:g}), "
                     f"true peak {k['true_peak_dbtp']} dBTP (limit {k['true_peak_limit_dbtp']:g}), "
                     f"clipped {k['clipped_samples']}, DC {k['dc_offset']}")
    if "clicks" in c:
        k = c["clicks"]
        wrap = (f"; loop wrap {k['wrap']['ratio']}x / tonal {k['wrap_tonal']['ratio']}x"
                if "wrap" in k else "")
        lines.append(f"{mark(k['passed'])}  clicks     tonal max jump {k['tonal_max_jump_ratio']}x local diff RMS "
                     f"(limit {k['tonal_limit_ratio']:g}x), full mix {k['mix_max_jump_ratio']}x "
                     f"(limit {k['mix_limit_ratio']:g}x){wrap}; noise removed {k['noise_removed_db']} dB "
                     f"[{k['noise_separation']}]")
    if "flac_matches_wav" in c:
        k = c["flac_matches_wav"]
        lines.append(f"{mark(k['passed'])}  flac       identical to WAV (max diff {k['max_abs_diff']:g})")
    lines.append(("ALL CHECKS PASSED" if results["passed"] else "VERIFICATION FAILED"))
    return "\n".join(lines)

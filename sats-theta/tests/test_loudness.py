import json

import numpy as np
import pyloudnorm as pyln
import pytest
import soundfile as sf

from sats_theta.config import Config, db_to_lin
from sats_theta.loudness import (apply_gain_curve, limiter_gain_curve, measure_loudness,
                                 memmap_reader, plan_gain, true_peak)
from sats_theta.mixer import render_raw, render_to_files
from sats_theta.schedule import BeatSchedule

SR = 48000


def test_streaming_matches_pyloudnorm_on_render(tmp_path):
    cfg = Config(duration_min=1.0).validated(warn=lambda m: None)
    buf = render_raw(cfg, BeatSchedule.from_config(cfg, warn=lambda m: None), tmp_path)
    try:
        x = np.asarray(buf.mix, dtype=np.float64)
        ref = pyln.Meter(SR).integrated_loudness(x)
        ours = measure_loudness(memmap_reader(buf.mix), buf.n_frames, SR, block_s=7.3).integrated()
        assert abs(ours - ref) < 0.1
    finally:
        buf.cleanup()


@pytest.mark.parametrize("seconds", [3.0, 12.34])
def test_streaming_matches_pyloudnorm_on_noise_and_tones(seconds, rng):
    n = int(seconds * SR)
    t = np.arange(n) / SR
    x = np.stack([0.1 * np.sin(2 * np.pi * 60 * t) + 0.05 * rng.standard_normal(n),
                  0.2 * np.sin(2 * np.pi * 3000 * t) * (t > seconds / 2)], axis=1)
    ref = pyln.Meter(SR).integrated_loudness(x)
    ours = measure_loudness(lambda s, e: x[s:e], n, SR, block_s=1.1).integrated()
    assert abs(ours - ref) < 0.1


def test_true_peak_finds_intersample_peaks():
    # fs/4 sine with 45 degree phase: samples at 0.707, true peak 1.0 (0 dBTP)
    n = 4800
    x = 0.5 * np.sin(2 * np.pi * (SR / 4) * np.arange(n) / SR + np.pi / 4)
    x = np.stack([x, x], 1)
    tp, sp = true_peak(lambda s, e: x[s:e], n, SR, block_s=0.01)
    assert sp == pytest.approx(20 * np.log10(0.5 * np.sqrt(0.5)), abs=0.01)
    assert tp > sp + 2.5


def test_gain_plan_peak_wins():
    p = plan_gain(-30.0, -4.0, -23.0, -3.0, 0.1)
    assert p.peak_limited and p.predicted_true_peak_db == pytest.approx(-3.1)
    q = plan_gain(-30.0, -20.0, -23.0, -3.0)
    assert not q.peak_limited and q.gain_db == pytest.approx(7.0)


def test_normalised_output_on_target(tmp_path):
    cfg = Config(duration_min=1.0, out=str(tmp_path / "n"), format="wav").validated(warn=lambda m: None)
    side = render_to_files(cfg, log=lambda m: None, plots_dir=None, tmp_dir=tmp_path)
    x, sr = sf.read(tmp_path / "n.wav")
    assert sr == SR and sf.info(str(tmp_path / "n.wav")).subtype == "PCM_24"
    lufs = pyln.Meter(SR).integrated_loudness(x)
    assert abs(lufs - (-23.0)) <= 0.5
    tp, _ = true_peak(lambda s, e: x[s:e], len(x), SR)
    assert tp <= -3.0
    meta = json.loads((tmp_path / "n.json").read_text())
    assert meta["measured"]["true_peak_dbtp"] <= -3.0
    assert meta["limiter_engaged"] is False
    assert side["verification"]["passed"]


def test_limiter_is_last_resort_and_works(rng):
    n = 2 * SR
    x = 0.1 * rng.standard_normal((n, 2))
    x[SR: SR + 50] = 0.95
    ceiling = -6.0
    g, cb = limiter_gain_curve(lambda s, e: x[s:e], n, SR, ceiling)
    y = apply_gain_curve(x, 0, g, cb)
    assert np.max(np.abs(y)) <= db_to_lin(ceiling) + 1e-9
    quiet = 0.01 * x
    g2, _ = limiter_gain_curve(lambda s, e: quiet[s:e], n, SR, ceiling)
    assert np.all(g2 == 1.0)

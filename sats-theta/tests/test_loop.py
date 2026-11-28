import json

import numpy as np
import pytest
import soundfile as sf

from sats_theta.config import Config, ConfigError, loop_frequencies, loop_length_seconds
from sats_theta.layers import circular_pink_noise
from sats_theta.mixer import render_to_files
from sats_theta.oscillators import PhaseOscillator

SR = 48000


def test_integer_cycle_property():
    cfg = Config(loop_minutes=1.0)
    length = loop_length_seconds(cfg)
    assert length == 60
    for f in (247.0, 253.0, 45.0, 6.0):
        assert (f * length) == round(f * length)


def test_fractional_frequencies_pick_a_valid_length():
    cfg = Config(loop_minutes=1.0, target_beat_hz=6.5, sub_hz=45.5)
    length = loop_length_seconds(cfg)
    assert length >= 60
    for f in loop_frequencies(cfg):
        assert abs(f * length - round(f * length)) < 1e-9


def test_oscillators_return_to_zero_phase():
    length = 7
    for f in (247.0, 253.0, 45.0, 6.0):
        osc = PhaseOscillator(SR)
        osc.constant(f, length * SR)
        assert min(osc.phase, 2 * np.pi - osc.phase) < 1e-6


def test_circular_noise_wraps_without_transient():
    n = 5 * SR
    x = circular_pink_noise(n, SR, 0.01, 4000.0, 20.0, np.random.default_rng(0)).astype(np.float64)
    d = np.diff(x)
    rms = np.sqrt(np.mean(d * d))
    assert abs(x[0] - x[-1]) < 6 * rms
    assert np.sqrt(np.mean(x ** 2)) == pytest.approx(0.01, rel=1e-3)


def test_loop_render_is_gapless(tmp_path):
    cfg = Config(loop_minutes=0.25, out=str(tmp_path / "loop"), format="both").validated(warn=lambda m: None)
    side = render_to_files(cfg, log=lambda m: None, plots_dir=None, tmp_dir=tmp_path)
    x, sr = sf.read(tmp_path / "loop.wav")
    assert len(x) == 15 * SR
    # concatenating the loop with itself shows no jump at the seam
    seam = np.diff(np.concatenate([x[-SR:], x[:SR]]), axis=0)
    rms = np.sqrt(np.mean(seam ** 2, axis=0))
    assert np.all(np.abs(seam[SR - 1]) < 6 * rms)
    wrap = side["verification"]["checks"]["clicks"]["wrap"]
    assert wrap["passed"]
    meta = json.loads((tmp_path / "loop.json").read_text())
    assert meta["fade_s"] == 0.0
    assert meta["verification"]["checks"]["beat"]["max_err_hold_hz"] <= 0.05


def test_loop_too_long_is_clamped():
    cfg = Config(loop_minutes=30.0).validated(warn=lambda m: None)
    assert cfg.loop_minutes == 10.0


def test_loop_without_integer_cycles_refused():
    with pytest.raises(ConfigError):
        loop_length_seconds(Config(loop_minutes=1.0, carrier_hz=250.0001234), search_s=10)

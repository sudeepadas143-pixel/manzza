"""Gliding low carrier (bass-heavy variant) and the sub-bass roughness guard."""
import numpy as np
import pytest

from sats_theta.config import Config, ConfigError
from sats_theta.layers import BinauralCarrier
from sats_theta.mixer import render_to_files
from sats_theta.schedule import BeatSchedule

SR = 48000


def low_cfg(**kw):
    base = dict(carrier_hz=85.7, carrier_start_hz=100.0, use_sub=False)
    base.update(kw)
    return Config(**base).validated(warn=lambda m: None)


def test_carrier_glides_with_the_beat():
    s = BeatSchedule.from_config(low_cfg())
    assert s.carrier(0.0) == 100.0 and s.carrier(1800.0) == 85.7
    t = np.linspace(120, 720, 50)
    u = (t - 120) / 600
    assert np.allclose(s.carrier(t), 100.0 * (85.7 / 100.0) ** u)
    assert np.all(np.diff(s.carrier(np.linspace(0, 1800, 5000))) <= 0)


@pytest.mark.parametrize("t_s", [0.0, 300.0, 700.0, 1500.0])
def test_beat_stays_exact_while_carrier_glides(t_s):
    s = BeatSchedule.from_config(low_cfg())
    t = t_s + np.arange(4096) / SR
    phi_l, phi_r, beat = BinauralCarrier(SR, 85.7).render(s(t), s.carrier(t))
    inst = lambda p: np.diff(p) * SR / (2 * np.pi)
    assert np.allclose(inst(beat), s(t)[:-1], atol=1e-6)
    assert np.allclose(inst(phi_l), (s.carrier(t) - s(t) / 2)[:-1], atol=1e-6)


def test_default_carrier_is_constant():
    s = BeatSchedule.from_config(Config())
    assert np.all(s.carrier(np.linspace(0, 1800, 100)) == 250.0)


def test_sub_too_close_to_low_carrier_refused():
    with pytest.raises(ConfigError, match="roughness"):
        Config(carrier_hz=85.7, carrier_start_hz=100.0).validated(warn=lambda m: None)
    Config().validated(warn=lambda m: None)          # 247 vs 45 Hz: fine


def test_low_carrier_render_verifies(tmp_path):
    cfg = low_cfg(duration_min=1.0, out=str(tmp_path / "low"), format="wav")
    side = render_to_files(cfg, log=lambda m: None, plots_dir=None, tmp_dir=tmp_path)
    c = side["verification"]["checks"]
    assert side["verification"]["passed"]
    assert c["carrier"]["measured_L_hz"] == pytest.approx(82.7, abs=0.05)
    assert c["carrier"]["measured_R_hz"] == pytest.approx(88.7, abs=0.05)


def test_pure_two_tone_variant_verifies(tmp_path):
    """Their style: only the two low tones; no pulse, no sub, no noise."""
    cfg = low_cfg(duration_min=1.0, use_noise=False, carrier_env_depth=0.0,
                  out=str(tmp_path / "pure"), format="wav")
    side = render_to_files(cfg, log=lambda m: None, plots_dir=None, tmp_dir=tmp_path)
    c = side["verification"]["checks"]
    assert side["verification"]["passed"]
    assert c["envelope"]["carrier_L"]["pulse_depth_measured"] <= 0.01
    assert c["envelope"]["mix"]["pulse_depth_measured"] <= 0.01
    assert c["beat"]["max_err_hold_hz"] <= 0.05

import numpy as np
import pytest

from sats_theta.config import Config
from sats_theta.schedule import BeatSchedule


def sched(minutes=30.0, **kw):
    return BeatSchedule.from_config(Config(duration_min=minutes, **kw), warn=lambda m: None)


def test_default_shape():
    s = sched()
    assert s.hold_s == 120.0 and s.glide_s == 600.0 and s.glide_end_s == 720.0
    assert s(0.0) == 10.0
    assert s(720.0) == 6.0
    assert s(1800.0) == 6.0


def test_formula_matches_spec():
    s = sched()
    t = np.linspace(120.0, 720.0, 101)
    assert np.allclose(s(t), 10.0 * (6.0 / 10.0) ** ((t - 120.0) / 600.0), rtol=0, atol=1e-12)


def test_monotonic_decrease():
    s = sched()
    fb = s(np.linspace(0, 1800, 20001))
    assert np.all(np.diff(fb) <= 0)
    assert np.any(np.diff(fb) < 0)


def test_holds_are_exact():
    s = sched()
    assert np.all(s(np.linspace(0, 119.999, 1000)) == 10.0)
    assert np.all(s(np.linspace(720.0, 1800, 1000)) == 6.0)


@pytest.mark.parametrize("minutes", [1.0, 5.0, 10.0, 15.0, 19.9, 20.0, 45.0, 90.0])
def test_scaling_ends_on_target(minutes):
    s = sched(minutes)
    d = minutes * 60.0
    assert s.hold_s == pytest.approx(min(120.0, 0.1 * d))
    assert s.glide_s == pytest.approx(600.0 if d >= 1200 else d / 3.0)
    assert s(d) == 6.0
    assert s.glide_end_s < d


def test_overlong_glide_is_shortened():
    s = sched(10.0, glide_min=9.5)
    assert s(600.0) == 6.0
    assert s.glide_end_s <= 600.0 - 60.0 + 1e-9


def test_loop_is_constant():
    s = BeatSchedule.from_config(Config(loop_minutes=1.0), warn=lambda m: None)
    assert np.all(s(np.linspace(0, 60, 100)) == 6.0)

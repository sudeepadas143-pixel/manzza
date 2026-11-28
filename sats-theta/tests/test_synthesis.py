"""Oscillators, binaural carrier and envelope."""
import numpy as np
import pytest
from scipy import signal

from sats_theta.config import Config
from sats_theta.layers import (BinauralCarrier, PinkNoise, design_pinking_sos,
                               pulse_envelope)
from sats_theta.oscillators import PhaseOscillator
from sats_theta.schedule import BeatSchedule

SR = 48000


def test_phase_continuity_three_chunks_vs_one_block():
    sched = BeatSchedule.from_config(Config(duration_min=1.0), warn=lambda m: None)
    n = 3 * 48000 + 777
    t = np.arange(n) / SR
    f = 250.0 + sched(t * 10)          # a fast-changing frequency to stress the carry
    one = PhaseOscillator(SR).sine(f)
    osc = PhaseOscillator(SR)
    cuts = [0, 40000, 100001, n]
    parts = [osc.sine(f[a:b]) for a, b in zip(cuts[:-1], cuts[1:])]
    assert np.max(np.abs(np.concatenate(parts) - one)) < 1e-6


def test_first_sample_phase_is_zero():
    assert PhaseOscillator(SR).phases(np.full(4, 253.0))[0] == 0.0


def test_constant_frequency_is_exact_sine():
    n = SR
    ph = PhaseOscillator(SR).constant(247.0, n)
    assert np.allclose(np.sin(ph), np.sin(2 * np.pi * 247.0 * np.arange(n) / SR), atol=1e-9)


def _inst_freq(phi):
    return np.diff(phi) * SR / (2 * np.pi)


@pytest.mark.parametrize("t_s", [0.0, 60.0, 300.0, 420.0, 719.0, 900.0, 1799.0])
def test_binaural_frequencies(t_s):
    sched = BeatSchedule.from_config(Config(), warn=lambda m: None)
    car = BinauralCarrier(SR, 250.0)
    t = t_s + np.arange(2048) / SR
    fb = sched(t)
    phi_l, phi_r, beat = car.render(fb)
    fl, fr = _inst_freq(phi_l), _inst_freq(phi_r)
    assert np.allclose(fl, 250.0 - fb[:-1] / 2, atol=1e-6)
    assert np.allclose(fr, 250.0 + fb[:-1] / 2, atol=1e-6)
    assert np.allclose(_inst_freq(beat), fb[:-1], atol=1e-6)


def test_target_frequencies_247_253():
    assert Config().binaural_freqs() == (247.0, 253.0)


def test_beat_phase_is_phase_difference():
    car = BinauralCarrier(SR, 250.0)
    fb = np.linspace(10, 6, 30000)
    phi_l, phi_r, beat = car.render(fb)
    assert np.array_equal(beat, phi_r - phi_l)


@pytest.mark.parametrize("depth", [0.5, 0.6, 0.0, 0.9])
def test_envelope_range(depth):
    ph = np.linspace(0, 8 * np.pi, 100001)
    env = pulse_envelope(ph, depth)
    assert env.max() == pytest.approx(1.0, abs=1e-12)
    assert env.min() == pytest.approx(1.0 - depth, abs=1e-9)


def test_envelope_is_smooth():
    car = BinauralCarrier(SR, 250.0)
    _, _, beat = car.render(np.full(5 * SR, 6.0))
    env = pulse_envelope(beat, 0.5)
    d = np.abs(np.diff(env))
    # raised cosine: max slope = depth/2 * 2*pi*fb / sr
    assert d.max() <= 0.25 * 2 * np.pi * 6.0 / SR * 1.0001
    assert np.abs(np.diff(env, 2)).max() < 1e-6


def test_pinking_filter_slope():
    sos = design_pinking_sos(SR)
    f = np.geomspace(20, 20000, 60)
    _, h = signal.sosfreqz(sos, worN=f, fs=SR)
    err = 20 * np.log10(np.abs(h)) + 10 * np.log10(f / 1000.0)
    assert np.max(np.abs(err)) < 0.25


def test_noise_chunking_and_decorrelation():
    a = PinkNoise(SR, 0.01, 4000.0, seed=0)
    b = PinkNoise(SR, 0.01, 4000.0, seed=0)
    whole = a.render(3 * SR)
    parts = np.concatenate([b.render(SR), b.render(SR + 5), b.render(SR - 5)])
    assert np.max(np.abs(whole - parts)) < 1e-12
    assert np.sqrt(np.mean(whole[SR:] ** 2)) == pytest.approx(0.01, rel=0.1)
    corr = np.corrcoef(whole[SR:, 0], whole[SR:, 1])[0, 1]
    assert abs(corr) < 0.05

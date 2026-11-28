import json

import pytest
import soundfile as sf
from typer.testing import CliRunner

from sats_theta.cli import app
from sats_theta.config import Config, ConfigError

runner = CliRunner()


def test_one_minute_render_and_verify(tmp_path):
    out = tmp_path / "cli"
    plots = tmp_path / "plots"
    r = runner.invoke(app, ["render", "--minutes", "1", "--out", str(out), "--format", "both",
                            "--plots", str(plots), "--stems"])
    assert r.exit_code == 0, r.output
    assert "HEADPHONES REQUIRED" in r.output and "L=247 Hz, R=253 Hz at 6 Hz" in r.output
    assert "ALL CHECKS PASSED" in r.output
    for ext in (".wav", ".flac"):
        info = sf.info(str(out.with_suffix(ext)))
        assert info.samplerate == 48000 and info.channels == 2 and info.subtype == "PCM_24"
    assert (tmp_path / "cli_stems" / "sub.wav").exists()
    meta = json.loads(out.with_suffix(".json").read_text())
    assert meta["config"]["target_beat_hz"] == 6.0 and meta["verification"]["passed"]

    v = runner.invoke(app, ["verify", str(out.with_suffix(".wav")), "--plots", str(plots)])
    assert v.exit_code == 0, v.output
    assert "ALL CHECKS PASSED" in v.output and "[stems]" in v.output
    for name in ("spectrogram", "beat_frequency", "envelope_spectrum", "short_term_lufs"):
        assert (plots / f"{name}.png").exists()


def test_lufs_louder_than_minus16_refused(tmp_path):
    r = runner.invoke(app, ["render", "--minutes", "1", "--lufs", "-15", "--out", str(tmp_path / "x")])
    assert r.exit_code == 2
    assert not (tmp_path / "x.wav").exists()


def test_sub_db_above_zero_refused_without_flag(tmp_path):
    r = runner.invoke(app, ["render", "--minutes", "1", "--sub-db", "1", "--out", str(tmp_path / "x")])
    assert r.exit_code == 2
    assert not (tmp_path / "x.wav").exists()


def test_config_limits():
    with pytest.raises(ConfigError):
        Config(target_lufs=-15.9).validated(warn=lambda m: None)
    with pytest.raises(ConfigError):
        Config(sub_db=0.5).validated(warn=lambda m: None)
    assert Config(sub_db=3.0, allow_loud_sub=True).validated(warn=lambda m: None).sub_db == 3.0
    assert Config(sub_db=12.0, allow_loud_sub=True).validated(warn=lambda m: None).sub_db == 6.0
    assert Config(target_lufs=-17.0).validated(warn=lambda m: None).target_lufs == -18.0
    assert Config(target_beat_hz=9.0).validated(warn=lambda m: None).target_beat_hz == 8.0
    assert Config(sub_hz=80.0).validated(warn=lambda m: None).sub_hz == 60.0
    warnings = []
    Config(target_beat_hz=4.5).validated(warn=warnings.append)
    assert any("outside the 5-7 Hz" in w for w in warnings)


def test_preset_roundtrip(tmp_path):
    p = tmp_path / "p.json"
    Config(target_beat_hz=5.5, seed=7).save(p)
    c = Config.load(p)
    assert c.target_beat_hz == 5.5 and c.seed == 7


def test_default_preset_matches_defaults():
    assert Config.load("presets/default.json").to_dict() == Config().to_dict()


def test_info_prints_notice():
    r = runner.invoke(app, ["info"])
    assert r.exit_code == 0 and "HEADPHONES REQUIRED" in r.output and "247" in r.output

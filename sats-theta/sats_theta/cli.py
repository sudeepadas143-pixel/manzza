"""Command line: sats-theta render | verify | info."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

import typer

from .config import Config, ConfigError
from .schedule import BeatSchedule

app = typer.Typer(add_completion=False, no_args_is_help=True,
                  help="Render and verify a smooth 10 -> 6 Hz theta headphone track.")


def _say(msg: str) -> None:
    if msg.startswith("WARNING"):
        typer.secho(msg, fg=typer.colors.YELLOW, err=True)
    else:
        typer.echo(msg)


def _notice(cfg: Config) -> None:
    typer.secho(cfg.headphone_notice(), fg=typer.colors.CYAN, bold=True)


@app.command()
def render(
    minutes: Optional[float] = typer.Option(None, help="Duration in minutes [30; 10-90, 1+ for previews]."),
    target_hz: Optional[float] = typer.Option(None, help="Final beat frequency [6.0; clamp 4-8]."),
    carrier_hz: Optional[float] = typer.Option(None, help="Binaural carrier centre at the target beat [250; 60-400]."),
    carrier_start_hz: Optional[float] = typer.Option(None, help="Carrier centre at the start beat; glides with the beat [= carrier]."),
    start_hz: Optional[float] = typer.Option(None, help="Starting beat frequency [10]."),
    glide_minutes: Optional[float] = typer.Option(None, help="Glide length [10 if >= 20 min, else duration/3]."),
    pulse_depth: Optional[float] = typer.Option(None, help="Carrier pulse depth [0.5; 0 = steady tones, max 0.9]."),
    sub_hz: Optional[float] = typer.Option(None, help="Sub-bass frequency [45; clamp 35-60]."),
    sub_db: Optional[float] = typer.Option(None, help="Sub-bass gain re carrier [-3; max 0 without --allow-loud-sub]."),
    noise_db: Optional[float] = typer.Option(None, help="Pink-noise RMS re carrier RMS [-18]."),
    no_noise: bool = typer.Option(False, "--no-noise", help="Leave out the pink-noise bed."),
    no_sub: bool = typer.Option(False, "--no-sub", help="Leave out the sub-bass layer."),
    lufs: Optional[float] = typer.Option(None, help="Integrated loudness target [-23; -30..-18, refused above -16]."),
    format: Optional[str] = typer.Option(None, "--format", help="wav | flac | both [both]."),
    out: Optional[str] = typer.Option(None, help="Output path without extension [out/sats_6hz_30min]."),
    loop_minutes: Optional[float] = typer.Option(None, help="Render a gapless loop of the target hold [0 = off; max 10]."),
    seed: Optional[int] = typer.Option(None, help="Noise RNG seed [0]."),
    stems: bool = typer.Option(False, "--stems", help="Also write per-layer stems as WAV."),
    allow_loud_sub: bool = typer.Option(False, "--allow-loud-sub", help="Permit --sub-db up to +6 dB."),
    preset: Optional[Path] = typer.Option(None, help="JSON preset; explicit options override it."),
    plots: Optional[Path] = typer.Option(None, help="Verification plot directory [<out dir>/verify]."),
    save_preset: Optional[Path] = typer.Option(None, help="Write the final parameters to this JSON preset."),
) -> None:
    """Render the track, normalise it, verify it and write a JSON sidecar."""
    from .mixer import render_to_files
    from .verify import VerificationFailed, format_report

    try:
        cfg = Config.load(preset) if preset else Config()
        overrides = {
            "duration_min": minutes, "target_beat_hz": target_hz, "carrier_hz": carrier_hz,
            "carrier_start_hz": carrier_start_hz,
            "carrier_env_depth": pulse_depth,
            "start_beat_hz": start_hz, "glide_min": glide_minutes, "sub_hz": sub_hz, "sub_db": sub_db,
            "noise_db": noise_db, "target_lufs": lufs, "format": format, "out": out,
            "loop_minutes": loop_minutes, "seed": seed,
        }
        for k, v in overrides.items():
            if v is not None:
                setattr(cfg, k, v)
        if no_noise:
            cfg.use_noise = False
        if no_sub:
            cfg.use_sub = False
        if stems:
            cfg.stems = True
        if allow_loud_sub:
            cfg.allow_loud_sub = True
        cfg = cfg.validated(warn=_say)
    except (ConfigError, ValueError, TypeError) as exc:
        typer.secho(f"ERROR: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(2)

    _notice(cfg)
    if save_preset:
        cfg.save(save_preset)
    try:
        side = render_to_files(cfg, log=_say, plots_dir=plots)
    except VerificationFailed as exc:
        typer.echo(format_report(exc.results))
        typer.secho("RENDER WRITTEN BUT VERIFICATION FAILED (see the sidecar JSON).",
                    fg=typer.colors.RED, bold=True, err=True)
        raise typer.Exit(1)
    typer.echo(format_report(side["verification"]))
    m = side["measured"]
    typer.echo(f"\nLoudness {m['integrated_lufs']} LUFS, true peak {m['true_peak_dbtp']} dBTP, "
               f"final beat {side['verification']['checks']['beat']['final_beat_hz']} Hz")
    for f in side["files"]:
        typer.echo(f"  wrote {f}")
    typer.echo(f"  wrote {side['sidecar']}")
    for p in side["verification"]["plots"]:
        typer.echo(f"  plot  {p}")
    _notice(cfg)


@app.command()
def verify(
    file: Path = typer.Argument(..., exists=True, dir_okay=False, help="Rendered WAV or FLAC."),
    plots: Path = typer.Option(Path("out/verify"), help="Directory for the verification plots."),
    json_out: Optional[Path] = typer.Option(None, "--json", help="Also write the results as JSON."),
) -> None:
    """Re-run every check on a rendered file (uses the sidecar JSON for its parameters)."""
    from .verify import VerificationFailed, format_report, verify_file

    typer.echo(f"Verifying {file} ...")
    try:
        results = verify_file(file, plots, log=_say)
        ok = True
    except VerificationFailed as exc:
        results, ok = exc.results, False
    typer.echo(format_report(results))
    for p in results["plots"]:
        typer.echo(f"  plot  {p}")
    if json_out:
        json_out.parent.mkdir(parents=True, exist_ok=True)
        json_out.write_text(json.dumps(results, indent=2, default=float) + "\n")
    if not ok:
        typer.secho("VERIFICATION FAILED", fg=typer.colors.RED, bold=True, err=True)
        raise typer.Exit(1)


@app.command()
def info(preset: Optional[Path] = typer.Option(None, help="Show a preset instead of the defaults.")) -> None:
    """Print the parameter table and the headphone notice."""
    cfg = (Config.load(preset) if preset else Config()).validated(warn=lambda m: None)
    sched = BeatSchedule.from_config(cfg, warn=lambda m: None)
    left, right = cfg.binaural_freqs()
    rows = [
        ("sample rate / format", f"{cfg.sample_rate} Hz, stereo, 24-bit PCM ({cfg.format})"),
        ("duration", f"{cfg.duration_min:g} min" if not cfg.is_loop else f"loop {cfg.duration_s:g} s"),
        ("beat schedule", sched.describe()),
        ("carrier", f"{cfg.carrier_hz:g} Hz -> L {left:g} Hz / R {right:g} Hz at {cfg.target_beat_hz:g} Hz"),
        ("carrier pulse", f"raised cosine, depth {cfg.carrier_env_depth:g}, locked to the beat phase"),
        ("sub-bass", f"{cfg.sub_hz:g} Hz, {cfg.sub_db:+g} dB re carrier, depth {cfg.sub_env_depth:g}"
                     if cfg.use_sub else "off"),
        ("pink noise", f"{cfg.noise_db:+g} dB re carrier RMS, decorrelated L/R, LP {cfg.noise_lp_hz:g} Hz, seed {cfg.seed}"
                       if cfg.use_noise else "off"),
        ("master filter", f"2nd-order Butterworth high-pass {cfg.master_hp_hz:g} Hz"),
        ("fades", f"{cfg.fade_len_s:g} s sin^2 in / cos^2 out"),
        ("loudness", f"{cfg.target_lufs:g} LUFS integrated (BS.1770-4), true peak <= {cfg.true_peak_limit_db:g} dBTP (4x)"),
        ("output", str(cfg.out_base()) + ".{wav,flac,json}"),
    ]
    w = max(len(k) for k, _ in rows)
    for k, v in rows:
        typer.echo(f"{k.ljust(w)}  {v}")
    typer.echo("")
    _notice(cfg)


def main() -> None:
    app()


if __name__ == "__main__":
    main()

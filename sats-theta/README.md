# sats-theta

Renders a 30-minute stereo headphone track for drifting off to sleep. It starts at a 10 Hz
(alpha) beat and glides down to a 6.0 Hz (theta) beat, where it stays. Everything is built
from pure sines and slow raised-cosine pulses, so the sound stays smooth. It is mastered
quiet, and every file is checked automatically before the render counts as done.

| | Default |
|---|---|
| Beat | 10 Hz hold (0:00-2:00), exponential glide to **6.0 Hz** (2:00-12:00), 6.0 Hz hold to the end |
| Carrier | **250 Hz**: left 247 Hz, right 253 Hz at 6 Hz |
| Length | **30 min** (10-90 min), 90 s fade in and out |
| Output | 48 kHz, 24-bit PCM, stereo, WAV + FLAC + JSON sidecar |
| Loudness | -23 LUFS integrated (EBU R128 programme level), true peak <= -3 dBTP |

## Layers

```
            beat schedule fb(t): 10 Hz ──hold── exponential glide ──► 6 Hz ──hold──►
                                │
             ┌──────────────────┴───────────────────┐
             │ integrated phase  φL = 2π∫(250 − fb/2)  φR = 2π∫(250 + fb/2)
             │ beat phase        β = φR − φL          (exactly the binaural beat)
             └──────────────────┬───────────────────┘
                                │
 1  binaural carrier   L: sin φL ─┐                 R: sin φR ─┐
 2  phase-locked pulse    × (1 − 0.5·½(1 − cos β)) ─┤   (same envelope on both)
                                                     │
 3  sub-bass 45 Hz     sin(2π∫45) × (1 − 0.6·½(1 − cos β)), identical L/R, −3 dB re carrier
                                                     │
 4  pink noise         decorrelated L/R, seeded, IIR pinking + 4 kHz LP, −18 dB re carrier,
                       never modulated              │
                                                     ▼
          Σ  → equal-power fades (all layers) → 20 Hz Butterworth HP (2nd order)
             → one loudness gain (-23 LUFS, true peak wins) → 24-bit WAV / FLAC
```

The only modulation rate anywhere in the track is fb(t), which stays between 4 and 10 Hz.
Nothing is amplitude- or frequency-modulated at 15-300 Hz, the range heard as roughness, and
verification checks this. The left and right carriers sit in different ears, so on
headphones they cannot beat acoustically. The 6 Hz beat exists only as the difference
between the two ears, the binaural beat. The pulse and the sub-bass carry the same 6 Hz in a
form that still works without headphones.

## Quick start

```bash
pip install -e .
```

```bash
sats-theta render
```

```bash
sats-theta verify out/sats_6hz_30min.wav
```

`render` writes `out/sats_6hz_30min.wav`, `out/sats_6hz_30min.flac` and
`out/sats_6hz_30min.json`, verifies the WAV, and writes plots to `out/verify/`. A failed check
gives a non-zero exit code. Run the tests with `pip install -e ".[test]"` and then `pytest`;
the suite takes about 30 s.

```bash
sats-theta info
```

`info` prints the parameter table and the headphone notice.

## Headphone notice

Every render prints this:

> **HEADPHONES REQUIRED** for the binaural component (L=247 Hz, R=253 Hz at 6 Hz). On speakers
> only the pulse and sub-bass layers remain effective. Keep the volume low (about 50-60 dB,
> never above 60% of max device volume). Do not use while driving or operating machinery.

## Safe volume

- The WHO's safe-listening guidance for adults is **80 dB(A) for up to 40 hours a week**. Each
  +3 dB halves the safe time.
- This track is designed for quiet playback at **about 50-60 dB**: roughly the level of a
  quiet conversation. Set it to a level where you could still hear someone speaking next to
  you.
- The file is mastered at -23 LUFS, which is quieter than most music (streaming services
  normalise to about -14 LUFS). Do not compensate by turning the device up past 60%.
- The safety limits are enforced in the code: loudness above -16 LUFS is refused, true peak is
  held at or below -3 dBTP, and the sub-bass cannot exceed the carrier level unless you pass
  `--allow-loud-sub`, which permits up to +6 dB.

## About the vibration (sub-bass) layer

The 45 Hz layer pulses at the beat rate. It gives the felt "throb" in the ears and head and is
kept smooth: a pure sine with a raised-cosine pulse, no square gating and no harmonics.

- **Many earbuds roll off below about 50 Hz**, so on those the layer is mostly lost. The feel is
  strongest on **over-ear (closed-back) headphones with good bass response**.
- Hearing is least sensitive at low frequencies. At 50-60 dB listening levels, 45 Hz sits
  close to the threshold of hearing (ISO 226), so the default -3 dB setting is gentle. If you
  want more feel, raise it toward `--sub-db 0`, or try `--sub-hz 50`/`55`, which most
  headphones reproduce better. Don't turn up the overall volume instead.

## Low-carrier ("bass") variant

```bash
sats-theta render --carrier-hz 85.7 --carrier-start-hz 100 --no-sub --out out/sats_6hz_30min_lowbass
```

This moves the binaural carrier down into the bass range, so the tones themselves give a
felt throb. The carrier centre glides from 100 Hz (while the beat is 10 Hz) to 85.7 Hz (at
6 Hz), on the same exponential curve as the beat. The ear tones end at 82.7 Hz left and
88.7 Hz right. The values come from analysing a reference recording: at the same beat
rates, its carriers sat at these centres, as pure tones with no pulse or noise. Here the
phase-locked pulse and the quiet noise bed are kept.

The 45 Hz sub-bass has to be off in this mode. A sub within 100 Hz of the lower carrier, in
the same ear, beats against it at the difference frequency (about 38 Hz here), which is
heard as roughness. sats-theta refuses that combination. Verification narrows its carrier
band to the centre ± (1.5 × beat + 10 Hz), so a sub-bass tone can never be mistaken for the
carrier.

## Changing parameters

```bash
sats-theta render --minutes 45 --target-hz 5.5 --sub-db -1 --stems
```

```bash
sats-theta render --no-noise --format flac --out out/quiet_version
```

```bash
sats-theta render --preset presets/default.json --seed 3
```

```bash
sats-theta render --loop-minutes 5
```

The last command renders a gapless 6 Hz loop, with no fades.

| Option | Default | Limits |
|---|---|---|
| `--minutes` | 30 | 10-90 intended; 1-10 allowed for previews and tests, with a warning |
| `--target-hz` | 6.0 | clamped to 4-8; warns outside 5-7 |
| `--start-hz` | 10 | clamped to 4-12 |
| `--glide-minutes` | 10 if >= 20 min, else duration/3 | shortened if it would leave no final hold |
| `--carrier-hz` | 250 | centre at the target beat; clamped to 60-400 |
| `--carrier-start-hz` | = carrier | centre at the start beat; glides with the beat |
| `--sub-hz` / `--sub-db` | 45 / -3 | 35-60 Hz; <= 0 dB, or <= +6 dB with `--allow-loud-sub` |
| `--noise-db` | -18 | clamped to -40..-12 |
| `--lufs` | -23 | -30..-18; -18..-16 is clamped to -18; above -16 is refused |
| `--loop-minutes` | 0 (off) | up to 10 (the circular-FFT noise has to fit in RAM) |
| `--seed` | 0 | noise RNG seed |
| `--stems` | off | writes `<out>_stems/{carrier,sub,noise}.wav` |
| `--preset` | none | JSON preset; options given on the command line override it |
| `--save-preset FILE` | | writes the final parameters to a JSON preset |
| `--plots DIR` | `<out dir>/verify` | where the verification plots go |

Every parameter, including the ones without a CLI flag (pulse depths, fade length, noise
low-pass, true-peak limit, chunk size), lives in `sats_theta/config.py`. You can also set them
in a preset: copy `presets/default.json` and edit it.

## How it is built

- **Phase-continuous synthesis** (`oscillators.py`). Each sine is generated from integrated
  phase, φ[n] = φ0 + 2π/sr · Σ_{k<n} f[k], with the running phase carried across chunks.
  It is never computed as `sin(2π f(t) t)` with a changing f, which would add a chirp. Rendering
  in three chunks matches one block to better than 1e-6 (tested).
- **Chunked rendering** (`mixer.py`). Chunks are 10 s. Oscillator phases, the noise filter
  state, the RNG and the 20 Hz high-pass state all carry over between chunks. The mix and
  three stems go to float32 files in a temporary directory. They are accessed through
  short-lived `np.memmap` windows, so mapped pages never pile up in the process. Measured peak
  RSS for render + verify is 775 MB at 30 min and 793 MB at 90 min. Verification also reads
  the file block by block.
- **Loudness** (`loudness.py`). This is a streaming ITU-R BS.1770-4 meter. K-weighting uses
  the exact ITU 48 kHz coefficients, computed for any rate. Energies are kept per 100 ms hop
  and summed into 400 ms gating blocks with 75% overlap, then -70 LUFS absolute and -10 LU
  relative gates are applied. It matches pyloudnorm to within 0.1 LU (tested).
- **True peak**. The signal is oversampled 4x block-wise with `scipy.signal.resample_poly`,
  with real context on each block edge. One linear gain sets the loudness. If that gain would
  push the true peak above -3 dBTP (less a 0.1 dB margin), the peak limit wins: the gain is
  reduced and this is reported. Nothing is ever hard-clipped.
- **Safety limiter**. A 5 ms look-ahead, 200 ms release limiter exists only as a last resort.
  It engages only if the written file still measured above the limit, which the gain plan
  makes impossible in normal renders. The sidecar records `limiter_engaged` (false for the
  default render).
- **24-bit output**. Samples are rounded to 24-bit integers in code, so WAV and FLAC are
  bit-identical, and verification checks this. No dither is added: at 24 bits the rounding
  error sits around -144 dBFS, far below anything audible at these levels.
- **Loop mode**. The 6 Hz hold is rendered with no fades. The length is the nearest whole
  number of seconds at or above the request over which 247, 253, 45 and 6 Hz all complete
  whole cycles, with every phase starting at 0. With integer frequencies any whole second
  works. Fractional settings search for a longer valid length. The noise comes from circular
  FFT synthesis of exactly the loop length: 1/f power, the 4 kHz 1st-order low-pass and the
  20 Hz 2nd-order high-pass are all applied in the frequency domain. Because of that, it wraps
  with no filter transient, and the time-domain high-pass is skipped.

Choices not fixed by the brief, made on engineering judgement:

- Fades are sin² in and cos² out in amplitude. Both have zero slope at the ends, and every
  layer starts and ends at exactly 0.
- Noise level is defined as its RMS relative to the carrier sine's RMS (A/√2). Sub level is a
  sine amplitude ratio.
- The pinking filter has 12 log-spaced real pole/zero pairs, mapped to digital with the
  bilinear transform. It stays within ±0.25 dB of a true −3 dB/octave slope from 20 Hz to
  20 kHz (tested).
- Stems are taken before the master 20 Hz high-pass. With `--stems` they are written with the
  same normalisation gain as the mix.
- A final hold of at least max(10% of the duration, the fade length) is always kept, so the
  track ends on the target even with a long `--glide-minutes`.
- **Click check on the tonal signal.** The noise bed's first difference is Gaussian. Over 1.7e8
  samples (30 min of stereo), a 6σ excursion happens naturally, so a plain 6× rule on the full
  mix would fail at random: the default render measured 5.06×, and longer renders or other
  seeds would cross 6×. So verification removes the noise bed sample-exactly first. It uses
  the noise stem, or re-creates the noise from the seed in the sidecar, passes it through the
  same 20 Hz high-pass, scales it by the output gain and subtracts it. It then applies the
  strict **6×** rule to the deterministic tonal signal that remains, which is where a chunk
  seam, fade or loop wrap would show. The full mix is still checked against **8×**, a level
  Gaussian noise effectively never reaches (about 1e-15 per sample). The check also requires
  the subtraction to remove at least 20 dB of the high-frequency bed, so a mismatched
  re-creation fails loudly instead of passing quietly.
- The click detector ignores jumps smaller than 1e-5 (-100 dBFS), so 1-LSB steps in the
  near-silent first and last samples of the fades are not counted as clicks. Its local RMS
  window is 100 ms.
- The pre-normalisation carrier amplitude is 0.25 per channel. The final level is set only by
  the loudness and peak rules.

## Verification

`sats-theta verify FILE` (it also runs after every render) reads the file block by block from
disk. It reads parameters from the JSON sidecar and fails loudly, with a non-zero exit code,
if any check fails:

1. **Carrier.** FFT of a 20 s window in the final hold (Hann, 8× zero-pad, interpolated peak).
   Left peak 247.00 ± 0.05 Hz, right peak 253.00 ± 0.05 Hz. A 45 Hz peak at least 20 dB above
   the surrounding floor in both channels.
2. **Beat rate.** Both channels are band-passed to 200-300 Hz and the Hilbert phase is taken.
   The interaural phase difference is unwrapped, and a slope is fitted over every 1 s window
   for the whole track. Slope / 2π must match fb(t) within ±0.05 Hz in the holds and ±0.1 Hz in
   the glide.
3. **Envelope.** This runs on the carrier and 45 Hz stems: in-memory during render, or
   `<file>_stems/` if it exists. Without stems, it band-isolates them (carrier ± 50 Hz,
   sub ± 15 Hz) from the file after subtracting the seeded noise bed, and the report says so.
   The Hilbert-envelope spectrum must peak at fb ± 0.05 Hz in the hold, with nothing between 15
   and 300 Hz above -40 dB relative to that peak. On the final mix, the strongest envelope peak
   between 1 and 30 Hz must be at fb. The mix's envelope also shows lines near 200 Hz. They come
   from the 247/253 Hz carrier and the 45 Hz sub sharing one ear: two partials about 200 Hz
   apart, far wider than a critical band, so they are heard as two separate tones, not as
   roughness. That is why the 15-300 Hz rule is applied to each layer.
4. **Safety.** No sample with |x| ≥ 1.0. True peak ≤ -3.0 dBTP. Integrated loudness within
   ±0.5 LU of the target, or of the reported value if the peak limit won. DC offset below
   1e-4.
5. **Clicks.** No sample-to-sample jump larger than 6× the local RMS (100 ms) of the first
   difference in the tonal signal (the file with the noise bed subtracted sample-exactly;
   see above). The full mix must stay under 8×. In loop mode the jump from the last sample back
   to the first is checked against the same limits.
6. **Plots** in `out/verify/`: `spectrogram.png` (0-600 Hz, log magnitude, L and R),
   `beat_frequency.png` (fb(t) expected vs measured, with error), `envelope_spectrum.png` and
   `short_term_lufs.png`.

When both WAV and FLAC are written, verification also confirms they decode to identical
samples. The results, measured LUFS and true peak go into the JSON sidecar next to the audio,
along with every parameter.

## Evidence basis

The evidence that beats like these change brain activity or help sleep is **modest and
mixed**. Treat this as a pleasant, quiet sound for winding down, not as a treatment.

- **Jirakittayakorn & Wongsawat (2017).** A 6 Hz binaural beat on a 250 Hz carrier raised
  theta power within about 10 minutes. This is the basis for the carrier and target used here.
- **Pratt et al. (2009, 2010).** Lower carrier frequencies, and acoustic rather than purely
  binaural beats, produced larger brain responses. This is why a low 250 Hz carrier is used
  and the beat is reinforced with an amplitude pulse.
- **Orozco Perez et al. (2020).** Monaural and amplitude-modulated beats entrained brain
  activity more strongly than binaural beats alone. This is the reason for the phase-locked
  pulse and the pulsing sub-bass.
- **Lee et al. (2024, *Sleep*).** A dynamic, changing beat shortened the time to fall asleep in a
  small study. This is the reason for the 10 → 6 Hz glide.
- **Ingendoh et al. (2023), systematic review.** Results across EEG studies of binaural beats
  are mixed. Many studies are small and use different methods, and effects are not reliably
  reproduced.

Nothing here makes claims beyond these studies. There are no "healing frequencies", no
solfeggio tones and no other unsupported claims.

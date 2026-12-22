# glamp — standalone OpenGL 3D spectrum visualizer

A standalone Python reimplementation of the **Audacious "OpenGL Spectrum
Analyzer"** visualization plugin. Instead of running inside Audacious, it
captures whatever audio is **currently playing on your system** (the default
audio sink's monitor, via PulseAudio/PipeWire) and renders the same rotating
32×32 time×frequency 3D bar field — in the spirit of [GLava](https://github.com/jarcode-foss/glava).

<p align="center">
  <img src="screenshots/3d-mono.png" alt="GLAmp — 3D field (mono)" width="420"><br>
  <em>3D field — mono</em>
</p>

<p align="center">
  <img src="screenshots/2d-stereo.png" alt="GLAmp — 2D spectrum (stereo)" width="820"><br>
  <em>2D spectrum — stereo, the two channels side by side</em>
</p>

```
┌ frequency (left→right) ─────────┐
│  a field of coloured 3D bars     │   newer ──┐
│  scrolls toward you over time,   │           │ time
│  gently swaying left and right   │   older ──┘
└──────────────────────────────────┘
```

## What it reproduces from the original

The original plugin lives in
[`audacious-plugins`](https://github.com/audacious-media-player/audacious-plugins)
(`src/glspectrum`, `src/qtglspectrum`); the DSP comes from
[`audacious`](https://github.com/audacious-media-player/audacious)
(`src/libaudcore/fft.cc`, `util.cc`, `visualization.cc`). This port faithfully
reproduces:

- **32 log-spaced frequency bands** (`compute_log_xscale` = `256^(i/32) − 0.5`).
- **512-point FFT** with Audacious's custom Hamming window
  (`1 − 0.85·cos(n·2π/512)`), magnitudes as in `libaudcore/fft.cc`.
- **Band levels in dB**, mapped `(−40 dB, 0) → (0, 1)` and clamped
  (`compute_freq_band`).
- A **32×32 ring buffer** of bands over time, drawn as shaded 3D boxes
  (top / two sides / front faces at 1.0 / 0.65 / 0.8 brightness, plus a
  per-bar height brightness of `0.2 + 0.8·h`).
- The exact camera: `glFrustum(-1.1, 1, -1.5, 1, 2, 10)`, translate
  `(0, −0.5, −5)`, rotate 38° about X, and the **gentle ±45° sway** about Y.
- The **colour gradient** `colors[x][y] = ((1−xf)(1−yf), xf, yf)`.

The only departure is the *input*: the original is handed PCM by Audacious;
this app captures the system output monitor itself, so it visualizes anything
you play (browser, Spotify, a media player, …). Rendering uses fixed-function
OpenGL (ported almost line-for-line) but batches the 1024 bars into one
`glDrawArrays(GL_QUADS)` call via NumPy, so it stays smooth.

One optional extension beyond Audacious (which always mixes to mono): a
**`--stereo`** mode (toggle `s`) that renders the left and right channels as
two half-width fields side by side (2048 bars), each with the same gradient.
Mono remains the default, identical to Audacious.

## Requirements

- Linux with PulseAudio **or** PipeWire (provides `parec` / `pactl`).
- Python 3.9+ and an OpenGL-capable display.

## Install & run

```bash
cd app
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

python glamp.py              # visualize current system audio
```

Controls:

- **Esc** / close window — quit
- **`[`** / **`]`** — background more / less transparent (bars stay opaque)
- **`o`** — toggle overlay (borderless / no title bar); press again to restore
- **`T`** — toggle always-on-top (X11/XWayland; no-op on native Wayland)
- **`s`** — toggle stereo (two side-by-side L/R fields) vs mono
- **`2`** / **`3`** — flat 2D spectrum (GLava-style, smoothed + peak-hold) / 3D field

### Options

```
python glamp.py --list-sources     # show capture sources + the detected monitor
python glamp.py --source NAME       # capture a specific source (e.g. a mic, or
                                      #   another sink's .monitor)
python glamp.py --rate 48000        # sample rate
python glamp.py --bg-alpha 0.0      # transparent background (desktop shows through); 1.0 = solid black
python glamp.py --overlay           # start borderless (GLava-style); toggle with 'o'
python glamp.py --atop              # always on top (X11/XWayland only); toggle with 'T'
python glamp.py --stereo            # two side-by-side L/R fields; toggle with 's'
python glamp.py --2d                # flat GLava-style 2D spectrum (smoothed + peak-hold); switch with 2 / 3
python glamp.py --speed 0.5         # scale the 30 Hz cadence (rarely needed; <1 slower, >1 faster)
python glamp.py --gpu               # require hardware GL; error out if only software (default)
python glamp.py --cpu               # allow/force software (llvmpipe) rendering
python glamp.py --no-remember       # don't load or save the remembered config this run
python glamp.py --reset-config      # delete the saved config and exit
python glamp.py --width 1280 --height 720
python glamp.py --selftest          # verify DSP + geometry without a window
```

**Speed:** nothing to tune — it runs at the same fixed **30 Hz** Audacious uses
(its vis-runner calls `render_freq` every 33 ms via a 30 Hz timer), so the
scroll is smooth and identical out of the box regardless of audio or monitor
refresh. `--speed` only scales that cadence if you ever want to.

**Remembered settings:** on a clean exit it saves your last setup to
`~/.config/glamp/config.json` and restores it next launch — GPU/CPU, 2D/3D,
stereo/mono, overlay, background opacity, speed, and window size. Any explicit
flag overrides the saved value for that run (and is then remembered). Use
`--no-remember` for a one-off that neither loads nor saves, or `--reset-config`
to wipe it. Window **position** is saved/restored too, and is validated against
the current monitors so a stale position (after a resolution / HiDPI / monitor
change) is discarded and the window opens in a safe, visible spot.

Native Wayland does not let a client set or query its own window position, so
to make position persistence work the app runs as an **X11/XWayland client by
default** (`--x11`). This stays on your Wayland session — it does not switch or
log you out — and GPU rendering, transparency and the desktop-icon association
all work through it. Pass **`--no-x11`** to use the native Wayland backend
instead; then only position stops being remembered (size and every other
setting still are). If X11/XWayland isn't available, it falls back to native
Wayland automatically.

By default it captures `"$(pactl get-default-sink).monitor"`, i.e. exactly what
you are hearing. **Play some audio** before (or after) launching — with silence
the bars are flat (but the scene still sways).

## Troubleshooting

- **Bars stay flat while audio plays:** check `--list-sources`; the monitor of
  the sink you're actually outputting to may differ from the default (e.g. when
  audio is routed to a specific device). Pass it with `--source`.
- **`parec: command not found`:** install `pipewire-pulse`/`pulseaudio-utils`.
- **Renderer / acceleration:** the app prints the GL renderer at startup, e.g.
  `Renderer: NVIDIA ...  [GPU/hardware]`. By default (`--gpu`) it refuses to run
  on a software renderer and tells you so, rather than silently crawling on the
  CPU. Pass `--cpu` to allow llvmpipe on purpose. If `--gpu` unexpectedly reports
  software, it prints NVIDIA diagnostics (running kernel, loaded module version,
  `nvidia-smi`). The most common cause is a **kernel/driver module mismatch** —
  the kernel was updated but the GPU module wasn't rebuilt for it, or there's
  been no reboot since (`uname -r` vs `/proc/driver/nvidia/version`); fix by
  rebooting into the matching kernel or rebuilding the module (e.g.
  `sudo akmods --force` then reboot). Other causes: a Wayland/EGL-vs-GLX or
  XWayland/SSH context mismatch. Compare with `glxinfo | grep -i renderer`.

## Licensing / attribution

The original plugin is **GPLv2-or-later**
(© 2013 Christophe Budé, John Lindgren, Carlo Bramini; © 2014, 2020 Ariadne
Conill; based on the XMMS plugin © 1998–2000 Peter Alm et al.); the DSP it
builds on is © 2010–2011 John Lindgren. As the original permits "version 2 or
any later version," this reimplementation is distributed under the **GNU GPL
version 3** — see [`COPYING`](COPYING).

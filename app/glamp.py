#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""
glamp - a standalone OpenGL 3D spectrum visualizer.

This is a faithful standalone reimplementation of the Audacious "OpenGL
Spectrum Analyzer" visualization plugin (src/glspectrum and src/qtglspectrum
in audacious-plugins, GPLv2-or-later). Instead of running inside Audacious it captures
the audio that is *currently playing on the system* (the default sink monitor,
via PulseAudio/PipeWire) and renders the same 32x32 time x frequency 3D bar
field - in the spirit of tools like GLava.

Original plugin: Copyright 2013 Christophe Bude, John Lindgren, Carlo Bramini;
2014,2020 Ariadne Conill. Based on the XMMS plugin (1998-2000 Peter Alm et al).
DSP (FFT / Hamming window / log band scaling) ported from Audacious libaudcore
(fft.cc, util.cc, visualization.cc), Copyright 2010-2011 John Lindgren.

This port is a derivative work of the above (GPLv2-or-later), so under the
"or any later version" grant it is distributed under the GNU General Public
License version 3. See the COPYING file.
"""

import argparse
import json
import math
import os
import subprocess
import sys
import threading
import time

import numpy as np

# ----------------------------------------------------------------------------
# Constants (match the original plugin)
# ----------------------------------------------------------------------------
NUM_BANDS = 32
DB_RANGE = 40
BAR_SPACING = 3.2 / NUM_BANDS
BAR_WIDTH = 0.8 * BAR_SPACING

N = 512          # DFT size, as in libaudcore/fft.cc
NFREQ = N // 2   # 256 frequency bins
RATE = 44100
CHANNELS = 1     # parec mixes to mono for us

# Audacious drives the visualizer at a fixed 30 Hz: its vis-runner calls
# render_freq (advance one row + repaint) every INTERVAL=33ms via a 30 Hz timer
# (src/libaudcore/vis-runner.cc). Replicating that constant cadence is what
# makes the scroll smooth out of the box, with nothing to tune.
VIS_HZ = 30

# In stereo mode each channel's field is scaled to half width (xscale 0.5) and
# shifted by +/-STEREO_OFFSET so the two half-width fields sit side by side and
# together fill the original footprint.
STEREO_OFFSET = 0.8

# 2D meter smoothing (GLava/VU-meter style), applied only to the flat 2D view.
# Each 30 Hz frame bars ease toward the new value: fast up (ATTACK), slow down
# (RELEASE). A peak-hold cap jumps to the bar then falls by PEAK_FALL/frame.
# 3D is left raw/faithful to Audacious.
SMOOTH_ATTACK = 0.5     # 0..1, higher = snappier rise
SMOOTH_RELEASE = 0.18   # 0..1, lower = slower fall
PEAK_FALL = 0.012       # peak-cap gravity, per frame
PEAK_CAP_H = 0.03       # peak-cap thickness (model units)


# ----------------------------------------------------------------------------
# Persisted configuration (remember last used settings)
# ----------------------------------------------------------------------------
CONFIG_DIR = os.path.join(
    os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")),
    "glamp")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")

# Keys persisted between runs, with built-in defaults.
CONFIG_DEFAULTS = {
    "require_gpu": True, "mode_3d": True, "stereo": False, "overlay": False,
    "bg_alpha": 0.0, "speed": 1.0, "width": 720, "height": 540,
    "x": None, "y": None, "x11": True, "atop": False,
}


def load_config():
    """Saved settings merged over the defaults (defaults if no/invalid file)."""
    cfg = dict(CONFIG_DEFAULTS)
    try:
        with open(CONFIG_PATH) as f:
            saved = json.load(f)
        if isinstance(saved, dict):
            for k in CONFIG_DEFAULTS:
                if k in saved:
                    cfg[k] = saved[k]
    except (OSError, ValueError):
        pass
    return cfg


def save_config(cfg):
    """Write settings atomically; failures are non-fatal."""
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        data = {k: cfg.get(k) for k in CONFIG_DEFAULTS}
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, CONFIG_PATH)
    except OSError:
        pass

# ----------------------------------------------------------------------------
# DSP - ported from Audacious libaudcore
# ----------------------------------------------------------------------------

# Hamming window scaled exactly like fft.cc: 1 - 0.85*cos(n * 2pi/N)
_TWO_PI = 6.2831853
_HAMMING = (1 - 0.85 * np.cos(np.arange(N) * (_TWO_PI / N))).astype(np.float64)


def calc_freq(data):
    """512 PCM samples (mono, float) -> 256 frequency magnitudes.

    Mirrors calc_freq() in libaudcore/fft.cc: Hamming window, FFT, magnitudes
    divided by N, bins 1..N/2-1 doubled, bin N/2 not doubled.
    """
    windowed = data * _HAMMING
    spec = np.fft.rfft(windowed)          # indices 0..256 (a[0]..a[256])
    mag = np.abs(spec) / N
    freq = np.empty(NFREQ, dtype=np.float64)
    freq[:NFREQ - 1] = 2.0 * mag[1:NFREQ]  # bins 1..255, doubled
    freq[NFREQ - 1] = mag[NFREQ]           # bin 256, not doubled
    return freq


def compute_log_xscale(bands):
    """logscale[i] = 256^(i/bands) - 0.5  (libaudcore/util.cc)."""
    i = np.arange(bands + 1, dtype=np.float64)
    return np.power(256.0, i / bands) - 0.5


def compute_freq_band(freq, xscale, band, bands):
    """One log-spaced band's level in dB (libaudcore/util.cc)."""
    a = int(math.ceil(xscale[band]))
    b = int(math.floor(xscale[band + 1]))
    n = 0.0

    if b < a:
        n += freq[b] * (xscale[band + 1] - xscale[band])
    else:
        if a > 0:
            n += freq[a - 1] * (a - xscale[band])
        for k in range(a, b):
            n += freq[k]
        if b < NFREQ:
            n += freq[b] * (xscale[band + 1] - b)

    # fudge factor so overall height is independent of band count
    n *= bands / 12.0

    if n <= 1e-20:
        return -1000.0  # 20*log10(0) == -inf; clamp handles it downstream
    return 20.0 * math.log10(n)


# ----------------------------------------------------------------------------
# Audio capture: the current system playback, via the default sink monitor
# ----------------------------------------------------------------------------

def list_sources():
    try:
        out = subprocess.run(["pactl", "list", "short", "sources"],
                             capture_output=True, text=True, check=True).stdout
    except Exception as e:
        return f"(could not list sources: {e})"
    return out


def default_monitor_source():
    """Return the monitor source of the default sink (what you hear)."""
    try:
        sink = subprocess.run(["pactl", "get-default-sink"],
                              capture_output=True, text=True, check=True).stdout.strip()
        if sink:
            return sink + ".monitor"
    except Exception:
        pass
    # Fallback: first source whose name contains "monitor"
    try:
        out = subprocess.run(["pactl", "list", "short", "sources"],
                             capture_output=True, text=True, check=True).stdout
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2 and "monitor" in parts[1]:
                return parts[1]
    except Exception:
        pass
    return None


class AudioCapture:
    """Reads float32 mono PCM from `parec` into a shared latest-window buffer."""

    def __init__(self, source=None, rate=RATE):
        self.source = source
        self.rate = rate
        # Always capture stereo; mono is derived by averaging (exactly what
        # Audacious does). Toggling mono<->stereo then needs no capture restart.
        self.latest = np.zeros((N, 2), dtype=np.float64)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._proc = None
        self._thread = None
        self.error = None

    def start(self):
        cmd = ["parec", "--format=float32le", f"--rate={self.rate}",
               "--channels=2", "--latency-msec=30", "--raw"]
        if self.source:
            cmd += [f"--device={self.source}"]
        try:
            self._proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                          stderr=subprocess.DEVNULL,
                                          bufsize=0)
        except FileNotFoundError:
            self.error = "parec not found (install pipewire-pulse / pulseaudio-utils)"
            return False
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return True

    def _run(self):
        bytes_per_block = N * 2 * 4  # float32 stereo (interleaved L,R)
        buf = b""
        stream = self._proc.stdout
        while not self._stop.is_set():
            try:
                chunk = stream.read(bytes_per_block - len(buf))
            except Exception:
                break
            if not chunk:
                if self._proc.poll() is not None:
                    self.error = "parec exited (is the monitor source valid?)"
                    break
                continue
            buf += chunk
            if len(buf) >= bytes_per_block:
                samples = np.frombuffer(buf[:bytes_per_block], dtype="<f4")
                samples = samples.astype(np.float64).reshape(N, 2)
                with self._lock:
                    self.latest = samples
                buf = buf[bytes_per_block:]

    def read_window(self):
        """Latest 512-sample window mixed to mono (L+R)/2."""
        with self._lock:
            return self.latest.mean(axis=1)

    def read_window_stereo(self):
        """Latest window as (left, right), each 512 samples."""
        with self._lock:
            return self.latest[:, 0].copy(), self.latest[:, 1].copy()

    def stop(self):
        self._stop.set()
        if self._proc:
            try:
                self._proc.terminate()
            except Exception:
                pass


# ----------------------------------------------------------------------------
# Visualization state (ring buffer + colors), ported from the plugin
# ----------------------------------------------------------------------------

class SpectrumState:
    def __init__(self):
        self.logscale = compute_log_xscale(NUM_BANDS)
        # colors[x][y] = ((1-xf)(1-yf), xf, yf)  (from plugin init())
        x = np.arange(NUM_BANDS) / (NUM_BANDS - 1)
        y = np.arange(NUM_BANDS) / (NUM_BANDS - 1)
        xf, yf = np.meshgrid(x, y, indexing="ij")
        self.colors = np.stack([(1 - xf) * (1 - yf), xf, yf], axis=-1)  # (32,32,3)

        # two channel ring buffers: [channel][time][band]. Mono uses channel 0;
        # stereo uses 0 = left, 1 = right.
        self.bars = np.zeros((2, NUM_BANDS, NUM_BANDS), dtype=np.float64)
        # smoothed bar heights and peak-hold caps per channel, for the 2D view
        self.smooth = np.zeros((2, NUM_BANDS), dtype=np.float64)
        self.peaks = np.zeros((2, NUM_BANDS), dtype=np.float64)
        self.pos = 0
        self.angle = 25.0
        self.anglespeed = 0.05

        # static grid geometry
        j = np.arange(NUM_BANDS)
        self.x = 1.6 - BAR_SPACING * j                      # band -> x
        i = np.arange(NUM_BANDS)
        self.z = -1.6 + (NUM_BANDS - i) * BAR_SPACING       # time row -> z

    def update(self, freqs):
        """One render_freq() step. `freqs` is a list of 1 (mono) or 2 (L, R)
        frequency arrays, written into the matching channel buffers at the
        current ring position; then advance the ring and the sway once."""
        for ch, freq in enumerate(freqs):
            row = self.bars[ch][self.pos]
            for i in range(NUM_BANDS):
                val = 1 + compute_freq_band(freq, self.logscale, i, NUM_BANDS) / DB_RANGE
                row[i] = min(max(val, 0.0), 1.0)

            # smoothed heights + peak-hold caps (used by the 2D meter only)
            sm = self.smooth[ch]
            coef = np.where(row > sm, SMOOTH_ATTACK, SMOOTH_RELEASE)
            sm += coef * (row - sm)
            pk = self.peaks[ch]
            self.peaks[ch] = np.where(sm > pk, sm,
                                      np.maximum(0.0, pk - PEAK_FALL))
        self.pos = (self.pos + 1) % NUM_BANDS

        self.angle += self.anglespeed
        if self.angle > 45 or self.angle < -45:
            self.anglespeed = -self.anglespeed

    def clear(self):
        self.bars[:] = 0.0

    def _build_field(self, bars, xscale=1.0, xoffset=0.0):
        """Build (vertices, colors) float32 arrays for one 32x32 field.

        Vectorized equivalent of draw_bars()/draw_bar()/draw_rectangle().
        4 faces per bar (top, left, right, front), 4 verts each. `xscale`/
        `xoffset` shrink/place the field along x (used to put two half-width
        fields side by side in stereo mode).
        """
        order = (self.pos + np.arange(NUM_BANDS)) % NUM_BANDS
        H = bars[order] * 1.6                     # (i=time, j=band)
        bright = 0.2 + 0.8 * H                    # per-bar height brightness
        base = self.colors * bright[..., None]    # (32,32,3)

        xs = self.x * xscale + xoffset
        X1 = np.broadcast_to(xs[None, :], (NUM_BANDS, NUM_BANDS))
        X2 = X1 + BAR_WIDTH * xscale
        Z1 = np.broadcast_to(self.z[:, None], (NUM_BANDS, NUM_BANDS))
        Z2 = Z1 + BAR_WIDTH
        Y0 = np.zeros_like(H)

        def q(ax, ay, az, bx, by, bz, cx, cy, cz, dx, dy, dz):
            # stack 4 vertices -> (32,32,4,3)
            v = np.empty((NUM_BANDS, NUM_BANDS, 4, 3), dtype=np.float64)
            v[..., 0, :] = np.stack([ax, ay, az], -1)
            v[..., 1, :] = np.stack([bx, by, bz], -1)
            v[..., 2, :] = np.stack([cx, cy, cz], -1)
            v[..., 3, :] = np.stack([dx, dy, dz], -1)
            return v

        top = q(X1, H, Z1, X2, H, Z1, X2, H, Z2, X1, H, Z2)
        left = q(X1, Y0, Z1, X1, H, Z1, X1, H, Z2, X1, Y0, Z2)
        right = q(X2, H, Z1, X2, Y0, Z1, X2, Y0, Z2, X2, H, Z2)
        front = q(X1, Y0, Z1, X2, Y0, Z1, X2, H, Z1, X1, H, Z1)

        verts = np.concatenate([top, left, right, front], axis=2)  # (32,32,16,3)

        cols = np.empty((NUM_BANDS, NUM_BANDS, 16, 3), dtype=np.float64)
        cols[..., 0:4, :] = base[..., None, :]
        cols[..., 4:8, :] = 0.65 * base[..., None, :]
        cols[..., 8:12, :] = 0.65 * base[..., None, :]
        cols[..., 12:16, :] = 0.80 * base[..., None, :]

        return (verts.reshape(-1, 3).astype(np.float32),
                cols.reshape(-1, 3).astype(np.float32))

    def build_geometry(self, stereo=False):
        """Mono: one full-width field. Stereo: two half-width fields side by
        side (channel 0 = left, 1 = right), each using the same gradient."""
        if not stereo:
            return self._build_field(self.bars[0])
        vL, cL = self._build_field(self.bars[0], 0.5, STEREO_OFFSET)
        vR, cR = self._build_field(self.bars[1], 0.5, -STEREO_OFFSET)
        return np.concatenate([vL, vR]), np.concatenate([cL, cR])

    def _quads_2d(self, x1, x2, ybot, ytop, color):
        """One front-facing quad per band at z=0, from ybot to ytop, given
        per-band x extents and (32,3) colors. Returns (verts, cols)."""
        z = np.zeros(NUM_BANDS)
        v = np.empty((NUM_BANDS, 4, 3), dtype=np.float64)
        v[:, 0, :] = np.stack([x1, ybot, z], -1)
        v[:, 1, :] = np.stack([x2, ybot, z], -1)
        v[:, 2, :] = np.stack([x2, ytop, z], -1)
        v[:, 3, :] = np.stack([x1, ytop, z], -1)
        c = np.repeat(color[:, None, :], 4, axis=1)
        return v.reshape(-1, 3), c.reshape(-1, 3)

    def _build_bars_2d(self, ch, xscale=1.0, xoffset=0.0):
        """Flat (GLava-style) bars for one channel: smoothed heights plus a
        peak-hold cap. Colored by frequency (palette's time=0 row: low freq red
        -> high freq blue), scaled by the same 0.2 + 0.8*h brightness as 3D."""
        xs = self.x * xscale + xoffset
        x1, x2 = xs, xs + BAR_WIDTH * xscale
        z0 = np.zeros(NUM_BANDS)

        # bars (smoothed)
        H = self.smooth[ch] * 1.6
        bright = 0.2 + 0.8 * H
        base = self.colors[0] * bright[:, None]          # (32,3) red->blue
        bv, bc = self._quads_2d(x1, x2, z0, H, base)

        # peak-hold caps: a thin bright bar riding on top of each peak; collapse
        # to zero height where the peak is negligible so it stays hidden.
        pk = self.peaks[ch] * 1.6
        cap_top = np.where(self.peaks[ch] > 0.02, pk + PEAK_CAP_H, pk)
        cap_col = np.minimum(1.0, self.colors[0] * 0.5 + 0.55)  # toward white
        pv, pc = self._quads_2d(x1, x2, pk, cap_top, cap_col)

        verts = np.concatenate([bv, pv]).astype(np.float32)
        cols = np.concatenate([bc, pc]).astype(np.float32)
        return verts, cols

    def build_geometry_2d(self, stereo=False):
        """Flat 2D spectrum. Mono: full-width bars. Stereo: two half-width
        groups side by side (left, right)."""
        if not stereo:
            return self._build_bars_2d(0)
        vL, cL = self._build_bars_2d(0, 0.5, STEREO_OFFSET)
        vR, cR = self._build_bars_2d(1, 0.5, -STEREO_OFFSET)
        return np.concatenate([vL, vR]), np.concatenate([cL, cR])


# ----------------------------------------------------------------------------
# Rendering (GLFW + fixed-function OpenGL, matching the plugin's paintGL)
# ----------------------------------------------------------------------------

_SOFTWARE_RENDERERS = ("llvmpipe", "softpipe", "swrast", "software",
                       "lavapipe", "soft ")


def is_software_renderer(name):
    low = name.lower()
    return any(tag in low for tag in _SOFTWARE_RENDERERS)


def diagnose_nvidia():
    """Best-effort check for the usual reason a GPU falls back to software on
    NVIDIA: the loaded kernel module not matching the running kernel/driver
    (e.g. kernel updated but the akmod/kmod wasn't rebuilt, or no reboot yet)."""
    out = []

    def run(cmd):
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        except Exception:
            return None

    k = run(["uname", "-r"])
    if k and k.returncode == 0:
        out.append(f"running kernel : {k.stdout.strip()}")

    try:
        with open("/proc/driver/nvidia/version") as f:
            out.append("nvidia module  : loaded -> " + f.readline().strip())
    except FileNotFoundError:
        out.append("nvidia module  : NOT loaded (/proc/driver/nvidia absent) "
                   "-> module missing or not built for this kernel")
    except Exception as e:
        out.append(f"nvidia module  : unknown ({e})")

    smi = run(["nvidia-smi"])
    if smi is None:
        out.append("nvidia-smi     : not installed")
    elif smi.returncode != 0:
        msg = ((smi.stderr or smi.stdout).strip().splitlines() or ["unknown"])[0]
        out.append(f"nvidia-smi     : FAILED -> {msg}")
        if "mismatch" in msg.lower():
            out.append("                 ^ userspace driver vs kernel module "
                       "mismatch: reboot into the matching kernel, or rebuild "
                       "the module (e.g. `sudo akmods --force` then reboot).")
    else:
        for ln in smi.stdout.splitlines():
            if "Driver Version" in ln:
                out.append("nvidia-smi     : " + ln.strip())
                break
    return out


def _window_visible(glfw, x, y, w, h, min_frac=0.3):
    """True if a saved window rect would land visibly on some monitor: at least
    `min_frac` of its area overlaps a monitor work area and its top edge is
    within that monitor (so the title bar is reachable). Guards against stale
    positions after a resolution/monitor/HiDPI change."""
    try:
        monitors = glfw.get_monitors() or []
    except Exception:
        return False
    area = max(1, w * h)
    for m in monitors:
        try:
            mx, my, mw, mh = glfw.get_monitor_workarea(m)
        except Exception:
            continue
        ix = max(0, min(x + w, mx + mw) - max(x, mx))
        iy = max(0, min(y + h, my + mh) - max(y, my))
        if ix * iy >= min_frac * area and my <= y <= my + mh - 24:
            return True
    return False


def run_gui(state, audio, width=720, height=540, speed=1.0, require_gpu=True,
            bg_alpha=0.0, overlay=False, stereo=False, mode_3d=True,
            x=None, y=None, state_out=None, force_x11=False, atop=False):
    import os
    import glfw
    # Ask NVIDIA's GL to sync buffer swaps to the vertical blank (real vsync
    # on the GLX path), beyond the advisory glfw.swap_interval below. Set before
    # the GL context is created. `setdefault` so an explicit env var wins.
    os.environ.setdefault("__GL_SYNC_TO_VBLANK", "1")
    os.environ.setdefault("vblank_mode", "1")  # Mesa equivalent
    # NOTE: OpenGL (PyOpenGL) is imported LATER, after the GL context exists, so
    # we can point PYOPENGL_PLATFORM at the backend GLFW actually used. PyOpenGL
    # otherwise auto-selects EGL whenever WAYLAND_DISPLAY is set -- even for an
    # XWayland window whose context is GLX -- and then eglGetCurrentContext()
    # returns nothing, raising "Attempt to retrieve context when no valid
    # context" on the first array draw.

    # Run as an X11 (XWayland) client even on a Wayland session (the default;
    # disable with --no-x11). This does NOT leave Wayland or change the session;
    # it only makes GLFW use the X11 backend, which -- unlike native Wayland --
    # lets the app set and query its own window position, so position (not just
    # size) can be saved and restored. Must be set before glfw.init(); skipped
    # if X11 is absent (then native Wayland is used, without position restore).
    x11_active = False
    if force_x11:
        try:
            if glfw.platform_supported(glfw.PLATFORM_X11):
                glfw.init_hint(glfw.PLATFORM, glfw.PLATFORM_X11)
                x11_active = True
            else:
                print("Note: --x11 requested but no X11/XWayland available; "
                      "using the default platform.", file=sys.stderr)
        except Exception:
            # Older GLFW without platform selection: ignore, use default.
            pass

    if not glfw.init():
        print("Failed to initialize GLFW", file=sys.stderr)
        return 1

    # Identify the window as "glamp" so the desktop shell maps it to
    # glamp.desktop and shows the GLAmp icon (not a generic one). GNOME/Wayland
    # matches the app_id to the .desktop basename; X11 uses the WM class. Must
    # be set before the window is created; guarded in case a hint is absent.
    for _hint, _val in (("WAYLAND_APP_ID", "glamp"),
                        ("X11_CLASS_NAME", "glamp"),
                        ("X11_INSTANCE_NAME", "glamp")):
        _h = getattr(glfw, _hint, None)
        if _h is not None:
            try:
                glfw.window_hint_string(_h, _val)
            except Exception:
                pass

    # Compatibility profile: the plugin uses legacy fixed-function GL.
    glfw.window_hint(glfw.DEPTH_BITS, 24)
    # Per-pixel alpha so the compositor can show the desktop through the window.
    # The background is cleared with alpha = bg_alpha (0 = fully see-through);
    # the bars are drawn with alpha = 1, so they stay fully opaque.
    glfw.window_hint(glfw.TRANSPARENT_FRAMEBUFFER, glfw.TRUE)
    glfw.window_hint(glfw.ALPHA_BITS, 8)
    # Start in overlay by creating the window ALREADY undecorated, rather than
    # creating it decorated and toggling afterwards. On X11/Mutter, undecorating
    # a decorated window reflows the title-bar height into the content area, so
    # the content -- and thus the saved height -- grows by that amount every
    # restart, and the window visibly creeps downward. Born undecorated, there
    # is no reflow and nothing to accumulate.
    if overlay:
        glfw.window_hint(glfw.DECORATED, glfw.FALSE)
    if atop:
        # Always-on-top: GLFW_FLOATING sets _NET_WM_STATE_ABOVE, which the WM
        # honors for X11/XWayland windows (the default here). It is a no-op on
        # native Wayland, which does not let a client force its stacking order.
        glfw.window_hint(glfw.FLOATING, glfw.TRUE)
    if require_gpu:
        # Prefer the platform's native GL (GLX/WGL) over GLFW's EGL default:
        # on NVIDIA/X11 the EGL path is what tends to land on Mesa/llvmpipe.
        try:
            glfw.window_hint(glfw.CONTEXT_CREATION_API, glfw.NATIVE_CONTEXT_API)
        except Exception:
            pass
    else:
        # --cpu: select an EGL context so the Mesa EGL vendor steered in via
        # __EGL_VENDOR_LIBRARY_FILENAMES is used, giving llvmpipe even when the
        # NVIDIA driver is installed. EGL works on both X11 and Wayland.
        try:
            glfw.window_hint(glfw.CONTEXT_CREATION_API, glfw.EGL_CONTEXT_API)
        except Exception:
            pass
    window = glfw.create_window(width, height,
                                "glamp - OpenGL Spectrum Analyzer", None, None)
    if not window:
        glfw.terminate()
        print("Failed to create window", file=sys.stderr)
        return 1
    glfw.make_context_current(window)

    # Point PyOpenGL at the SAME backend GLFW used for this context, before
    # importing it. On a Wayland session PyOpenGL would otherwise default to
    # EGL, but an X11/XWayland window (the default here) gets a GLX context, and
    # the mismatch makes PyOpenGL unable to find the current context ("Attempt
    # to retrieve context when no valid context") on the first array draw --
    # seen on Asahi/Mesa. Native Wayland and --cpu both use an EGL context.
    try:
        _ctx_api = glfw.get_window_attrib(window, glfw.CONTEXT_CREATION_API)
        _on_wl = glfw.get_platform() == glfw.PLATFORM_WAYLAND
        _pyogl = "egl" if (_ctx_api == glfw.EGL_CONTEXT_API or _on_wl) else "glx"
        os.environ.setdefault("PYOPENGL_PLATFORM", _pyogl)
    except Exception:
        pass

    from OpenGL.GL import (
        glViewport, glMatrixMode, glLoadIdentity, glPushMatrix, glPopMatrix,
        glFrustum, glOrtho, glTranslatef, glRotatef, glEnable, glDisable, glDepthFunc,
        glPolygonMode, glClearColor, glClear, glEnableClientState,
        glDisableClientState, glVertexPointer, glColorPointer, glDrawArrays,
        glGetString, GL_RENDERER, GL_VENDOR, GL_VERSION,
        GL_PROJECTION, GL_MODELVIEW, GL_DEPTH_TEST, GL_LESS, GL_FRONT_AND_BACK,
        GL_FILL, GL_COLOR_BUFFER_BIT, GL_DEPTH_BUFFER_BIT, GL_VERTEX_ARRAY,
        GL_COLOR_ARRAY, GL_FLOAT, GL_QUADS, GL_BLEND,
    )

    # Report what we actually got, and honor the user's choice.
    renderer = (glGetString(GL_RENDERER) or b"").decode("latin-1", "replace")
    vendor = (glGetString(GL_VENDOR) or b"").decode("latin-1", "replace")
    version = (glGetString(GL_VERSION) or b"").decode("latin-1", "replace")
    software = is_software_renderer(renderer)
    kind = "CPU/software" if software else "GPU/hardware"
    print(f"Renderer: {renderer}  [{kind}]")
    print(f"  vendor={vendor}  version={version}")

    if software and require_gpu:
        glfw.terminate()
        print(
            "\nERROR: asked for GPU rendering (--gpu, the default) but got the\n"
            f"       software renderer '{renderer}'. The GL context for this\n"
            "       process is not hardware-accelerated.", file=sys.stderr)
        diag = diagnose_nvidia()
        if diag:
            print("\n  NVIDIA diagnostics:", file=sys.stderr)
            for line in diag:
                print("    " + line, file=sys.stderr)
        print(
            "\n  Most common cause: the loaded GPU kernel module doesn't match\n"
            "  the running kernel/driver (kernel updated without rebuilding the\n"
            "  module, or no reboot since). Also possible: a Wayland/EGL-vs-GLX\n"
            "  or XWayland/SSH context mismatch. Compare with\n"
            "  `glxinfo | grep -i renderer`. If software rendering is fine,\n"
            "  re-run with --cpu.", file=sys.stderr)
        return 2

    if not require_gpu and not software:
        print("  note: --cpu was requested but a hardware renderer was "
              "selected anyway;\n        could not force software GL on this "
              "system (continuing on it).", file=sys.stderr)

    glfw.swap_interval(1)  # tear-free swaps; the 30 Hz timer below sets the pace

    stereo_on = bool(stereo)
    s_prev = False

    # Exactly like Audacious: advance one row + repaint at a steady 30 Hz,
    # independent of audio block rate and monitor refresh. `speed` only scales
    # that cadence (1.0 == Audacious's 30 Hz); the default needs no tuning.
    tick = 1.0 / (VIS_HZ * speed) if speed > 0 else 1.0 / VIS_HZ
    next_frame = time.monotonic()

    bg_alpha = min(max(bg_alpha, 0.0), 1.0)  # background opacity, live-adjustable

    # Overlay mode (GLava-style borderless): just toggles the window's own
    # DECORATED attribute, which works on Wayland native and is fully reversible
    # (set it back to TRUE). Nothing here touches the compositor, platform or
    # the transparent framebuffer. Always-on-top is intentionally not forced:
    # GNOME/Wayland does not allow it via GLFW, so we don't fake it.
    def set_overlay(on):
        try:
            # Preserve the CONTENT size across the decoration change. Toggling
            # DECORATED on X11/Mutter otherwise reflows the title-bar height in
            # or out of the content area, which (saved and restored) would make
            # the window drift/grow on every restart.
            cw, ch = glfw.get_window_size(window)
            glfw.set_window_attrib(window, glfw.DECORATED,
                                   glfw.FALSE if on else glfw.TRUE)
            glfw.set_window_size(window, cw, ch)
        except Exception:
            pass

    # The window was already created undecorated above when overlay is on, so
    # no decoration toggle (hence no size reflow) is needed at startup.
    overlay_on = bool(overlay)
    o_prev = False

    # Always-on-top toggle ('T'). Born floating above when --atop; the attrib
    # flips _NET_WM_STATE_ABOVE at runtime on X11/XWayland (no-op on Wayland).
    def set_atop(on):
        try:
            glfw.set_window_attrib(window, glfw.FLOATING,
                                   glfw.TRUE if on else glfw.FALSE)
        except Exception:
            pass

    atop_on = bool(atop)
    t_prev = False

    # Restore saved window position, if any and still on-screen. GLFW cannot
    # position windows on Wayland (compositor-controlled), so this is a no-op
    # there; on X11 it is applied only when _window_visible() confirms the rect
    # would land on a current monitor (otherwise we leave default placement, so
    # a stale position after a resolution/monitor change can't hide the window).
    try:
        on_wayland = glfw.get_platform() == glfw.PLATFORM_WAYLAND
    except Exception:
        on_wayland = False
    if (not on_wayland) and x is not None and y is not None:
        ww, wh = glfw.get_window_size(window)
        if _window_visible(glfw, x, y, ww, wh):
            tx, ty = int(x), int(y)
            # Self-correcting restore: some X11 WMs (seen on Asahi/Mutter) place
            # the window a constant offset off the requested content origin -- a
            # window that was moved interactively reports its position frame-
            # relative, while set_window_pos places the content top-left -- so it
            # reopens shifted (e.g. a little higher) from where it was saved.
            # Apply the move, let the WM map/settle, read the realized position,
            # and nudge by the measured delta until they agree. Fully dynamic (no
            # assumed frame size) and a no-op where set/get already match.
            req_x, req_y = tx, ty
            for _ in range(3):
                glfw.set_window_pos(window, req_x, req_y)
                for _ in range(8):
                    glfw.poll_events()
                    time.sleep(0.01)
                try:
                    gx, gy = glfw.get_window_pos(window)
                except Exception:
                    break
                dx, dy = tx - gx, ty - gy
                if dx == 0 and dy == 0:
                    break
                req_x += dx
                req_y += dy

    while not glfw.window_should_close(window):
        # one render_freq-equivalent step (mono: averaged; stereo: L and R)
        if stereo_on:
            left, right = audio.read_window_stereo()
            state.update([calc_freq(left), calc_freq(right)])
        else:
            state.update([calc_freq(audio.read_window())])

        if mode_3d:
            verts, cols = state.build_geometry(stereo_on)
        else:
            verts, cols = state.build_geometry_2d(stereo_on)

        fw, fh = glfw.get_framebuffer_size(window)
        if mode_3d:
            # 3D keeps a square aspect so the rotating field is never skewed: a
            # centered viewport of side min(fw, fh) letterboxes a rectangular
            # window (margins show the background) instead of stretching it.
            side = min(fw, fh)
            glViewport((fw - side) // 2, (fh - side) // 2, side, side)
        else:
            # 2D spreads to the full window, taking advantage of a wide shape
            # the way the flat GLava-style bars are meant to.
            glViewport(0, 0, fw, fh)

        # --- paintGL ---
        glDisable(GL_BLEND)
        glMatrixMode(GL_PROJECTION)
        glLoadIdentity()
        if mode_3d:
            glFrustum(-1.1, 1, -1.5, 1, 2, 10)
        else:
            # flat, straight-on orthographic view (GLava-style 2D bars)
            glOrtho(-1.8, 1.8, -0.15, 1.9, -1.0, 1.0)
        glMatrixMode(GL_MODELVIEW)
        glLoadIdentity()
        glEnable(GL_DEPTH_TEST)
        glDepthFunc(GL_LESS)
        glPolygonMode(GL_FRONT_AND_BACK, GL_FILL)

        # Background: black at the chosen opacity. The transparent framebuffer
        # lets whatever alpha<1 leaves here show the desktop beneath. The bars,
        # drawn below with a 3-component color (alpha defaults to 1) and no
        # blending, always write alpha = 1, so they remain fully opaque.
        glClearColor(0.0, 0.0, 0.0, bg_alpha)
        glClear(GL_COLOR_BUFFER_BIT | GL_DEPTH_BUFFER_BIT)

        glPushMatrix()
        if mode_3d:
            # draw_bars transform: push back, tilt 38 deg, gentle sway.
            # In 2D there is no transform (and no rotation), as requested.
            glTranslatef(0.0, -0.5, -5.0)
            glRotatef(38.0, 1.0, 0.0, 0.0)
            glRotatef(state.angle + 180.0, 0.0, 1.0, 0.0)

        glEnableClientState(GL_VERTEX_ARRAY)
        glEnableClientState(GL_COLOR_ARRAY)
        glVertexPointer(3, GL_FLOAT, 0, verts)
        glColorPointer(3, GL_FLOAT, 0, cols)
        glDrawArrays(GL_QUADS, 0, len(verts))  # 1024 bars mono, 2048 stereo
        glDisableClientState(GL_COLOR_ARRAY)
        glDisableClientState(GL_VERTEX_ARRAY)

        glPopMatrix()
        glDisable(GL_DEPTH_TEST)

        glfw.swap_buffers(window)
        glfw.poll_events()

        if glfw.get_key(window, glfw.KEY_ESCAPE) == glfw.PRESS:
            break

        # Live background opacity: '[' more transparent, ']' more opaque.
        if glfw.get_key(window, glfw.KEY_LEFT_BRACKET) == glfw.PRESS:
            bg_alpha = max(0.0, bg_alpha - 0.03)
        if glfw.get_key(window, glfw.KEY_RIGHT_BRACKET) == glfw.PRESS:
            bg_alpha = min(1.0, bg_alpha + 0.03)

        # 'o' toggles overlay (borderless) mode on/off; edge-detected so one
        # press flips once. Pressing it again restores the title bar.
        o_down = glfw.get_key(window, glfw.KEY_O) == glfw.PRESS
        if o_down and not o_prev:
            overlay_on = not overlay_on
            set_overlay(overlay_on)
        o_prev = o_down

        # 'T' toggles always-on-top (X11/XWayland); edge-detected.
        t_down = glfw.get_key(window, glfw.KEY_T) == glfw.PRESS
        if t_down and not t_prev:
            atop_on = not atop_on
            set_atop(atop_on)
        t_prev = t_down

        # 's' toggles stereo (two side-by-side channels) vs mono; edge-detected.
        s_down = glfw.get_key(window, glfw.KEY_S) == glfw.PRESS
        if s_down and not s_prev:
            stereo_on = not stereo_on
        s_prev = s_down

        # '2' = flat 2D spectrum, '3' = 3D field. Idempotent, no edge detection.
        if glfw.get_key(window, glfw.KEY_2) == glfw.PRESS:
            mode_3d = False
        if glfw.get_key(window, glfw.KEY_3) == glfw.PRESS:
            mode_3d = True

        # Pace to a steady 30 Hz (Audacious's cadence), regardless of vsync.
        next_frame += tick
        delay = next_frame - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        else:
            next_frame = time.monotonic()  # fell behind: resync, don't spiral

    # Capture the final settings for persistence (while the window still exists).
    if state_out is not None:
        state_out.update(require_gpu=require_gpu, mode_3d=mode_3d,
                         stereo=stereo_on, overlay=overlay_on,
                         bg_alpha=float(bg_alpha), speed=float(speed),
                         x11=bool(force_x11), atop=bool(atop_on))
        try:
            cw, ch = glfw.get_window_size(window)
            state_out["width"], state_out["height"] = int(cw), int(ch)
        except Exception:
            pass
        try:
            # Position is only meaningful/queryable off Wayland.
            if glfw.get_platform() != glfw.PLATFORM_WAYLAND:
                px, py = glfw.get_window_pos(window)
                state_out["x"], state_out["y"] = int(px), int(py)
        except Exception:
            pass

    glfw.terminate()
    return 0


# ----------------------------------------------------------------------------
# Self-test: exercise capture + DSP + geometry without a window
# ----------------------------------------------------------------------------

def run_selftest(audio):
    print("Self-test: DSP + geometry (no window)")
    state = SpectrumState()
    # synthetic signal if no real audio: a 440 Hz tone
    t = np.arange(N) / RATE
    tone = 0.5 * np.sin(2 * np.pi * 440 * t)

    freq = calc_freq(tone)
    print(f"  calc_freq -> {freq.shape}, peak bin {int(np.argmax(freq))}, "
          f"max {freq.max():.4f}")
    for _ in range(NUM_BANDS):
        state.update([freq])
    verts, cols = state.build_geometry(False)
    vs, cs = state.build_geometry(True)
    print(f"  geometry mono -> verts {verts.shape}; stereo -> {vs.shape}")
    assert verts.shape == (NUM_BANDS * NUM_BANDS * 16, 3)
    assert vs.shape == (2 * NUM_BANDS * NUM_BANDS * 16, 3)
    assert cols.shape == verts.shape and cs.shape == vs.shape
    assert np.isfinite(verts).all() and np.isfinite(cols).all()
    assert np.isfinite(vs).all() and np.isfinite(cs).all()
    band = compute_freq_band(freq, state.logscale, 5, NUM_BANDS)
    print(f"  compute_freq_band(band 5) = {band:.2f} dB")

    # test live capture briefly if available
    if audio is not None and audio.error is None:
        time.sleep(0.3)
        w = audio.read_window()
        rms = float(np.sqrt(np.mean(w ** 2)))
        print(f"  live capture RMS over last window: {rms:.5f} "
              f"(0 if nothing is playing)")
        if audio.error:
            print(f"  capture note: {audio.error}")
    print("Self-test OK")
    return 0


# ----------------------------------------------------------------------------
def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Standalone OpenGL 3D spectrum visualizer of current "
                    "system audio (Audacious gl-spectrum, standalone).")
    ap.add_argument("--source", help="PulseAudio/PipeWire source to capture "
                    "(default: the default sink's .monitor). Use --list-sources.")
    ap.add_argument("--list-sources", action="store_true",
                    help="List available capture sources and exit.")
    ap.add_argument("--rate", type=int, default=RATE, help="Sample rate (Hz).")
    # Persisted options default to None here so we can tell "user passed it"
    # (overrides saved config) from "unspecified" (use saved / built-in).
    ap.add_argument("--width", type=int, default=None,
                    help="Window width (remembered between runs).")
    ap.add_argument("--height", type=int, default=None,
                    help="Window height (remembered between runs).")
    ap.add_argument("--bg-alpha", type=float, default=None, dest="bg_alpha",
                    help="Background opacity 0.0-1.0 (0 = fully transparent, "
                         "desktop shows through; 1 = solid black). Bars stay "
                         "opaque. Live: [ and ].")
    ap.add_argument("--overlay", action=argparse.BooleanOptionalAction,
                    default=None,
                    help="Borderless GLava-style window (--no-overlay forces "
                         "off). Toggle at runtime with 'o'.")
    ap.add_argument("--stereo", action=argparse.BooleanOptionalAction,
                    default=None,
                    help="Two side-by-side L/R fields (--no-stereo = mono, the "
                         "Audacious default). Toggle with 's'.")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--2d", dest="mode_3d", action="store_const",
                      const=False, default=None,
                      help="Flat 2D (GLava-style) spectrum. Switch live: 2 / 3.")
    mode.add_argument("--3d", dest="mode_3d", action="store_const",
                      const=True, default=None,
                      help="3D field (default). Switch live: 2 / 3.")
    ap.add_argument("--speed", type=float, default=None,
                    help="Scale the fixed 30 Hz cadence (1.0 = Audacious; "
                         "rarely needed).")
    gpu = ap.add_mutually_exclusive_group()
    gpu.add_argument("--gpu", dest="require_gpu", action="store_const",
                     const=True, default=None,
                     help="Require hardware (GPU) rendering; error out if only "
                          "software GL is available (default).")
    gpu.add_argument("--cpu", dest="require_gpu", action="store_const",
                     const=False,
                     help="Allow/force software (CPU) rendering via llvmpipe.")
    ap.add_argument("--x11", dest="x11", action=argparse.BooleanOptionalAction,
                    default=None,
                    help="Run as an X11/XWayland client (the default; still on "
                         "your Wayland session) so window POSITION can be saved "
                         "and restored, which native Wayland forbids. "
                         "--no-x11 forces native Wayland (no position restore).")
    ap.add_argument("--atop", dest="atop", action=argparse.BooleanOptionalAction,
                    default=None,
                    help="Keep the window always on top of other windows "
                         "(X11/XWayland only; no-op on native Wayland). Toggle "
                         "at runtime with 'T'.")
    ap.add_argument("--no-remember", action="store_true",
                    help="Do not load or save the remembered configuration "
                         "this run.")
    ap.add_argument("--reset-config", action="store_true",
                    help="Delete the saved configuration and exit.")
    ap.add_argument("--selftest", action="store_true",
                    help="Run DSP/geometry self-test without opening a window.")
    args = ap.parse_args(argv)

    if args.reset_config:
        try:
            os.remove(CONFIG_PATH)
            print("Removed", CONFIG_PATH)
        except FileNotFoundError:
            print("No saved configuration at", CONFIG_PATH)
        return 0

    # Merge: explicit CLI flag > saved config > built-in default.
    cfg = dict(CONFIG_DEFAULTS) if args.no_remember else load_config()

    def pick(name):
        v = getattr(args, name)
        return cfg[name] if v is None else v

    eff = {k: pick(k) for k in ("require_gpu", "mode_3d", "stereo", "overlay",
                                "bg_alpha", "speed", "width", "height", "x11",
                                "atop")}
    eff["x"], eff["y"] = cfg.get("x"), cfg.get("y")

    # --cpu: actually force software rendering. On systems where GL is served
    # by the NVIDIA driver through GLVND, LIBGL_ALWAYS_SOFTWARE alone does
    # nothing (it only affects Mesa), so we also steer GLVND's EGL/GLX loaders
    # to Mesa and select the llvmpipe gallium driver. run_gui then picks an EGL
    # context (works on both X11 and Wayland).
    if not eff["require_gpu"]:
        import glob
        os.environ["LIBGL_ALWAYS_SOFTWARE"] = "1"
        os.environ.setdefault("GALLIUM_DRIVER", "llvmpipe")
        os.environ.setdefault("MESA_LOADER_DRIVER_OVERRIDE", "llvmpipe")
        os.environ.setdefault("__GLX_VENDOR_LIBRARY_NAME", "mesa")
        for d in ("/usr/share/glvnd/egl_vendor.d",
                  "/usr/lib64/glvnd/egl_vendor.d"):
            cands = sorted(f for f in glob.glob(d + "/*.json")
                           if "mesa" in f.lower())
            if cands:
                os.environ.setdefault("__EGL_VENDOR_LIBRARY_FILENAMES", cands[0])
                break

    if args.list_sources:
        print("Default monitor:", default_monitor_source())
        print(list_sources())
        return 0

    source = args.source or default_monitor_source()
    if source is None and not args.selftest:
        print("Warning: could not determine a monitor source; "
              "parec will use the default input.", file=sys.stderr)

    audio = AudioCapture(source=source, rate=args.rate)
    started = audio.start()
    if not started and not args.selftest:
        print(f"Audio capture failed: {audio.error}", file=sys.stderr)
        return 1

    if source:
        print(f"Capturing: {source}")
    else:
        print("Capturing: default input source")

    try:
        if args.selftest:
            return run_selftest(audio)
        state = SpectrumState()
        state_out = dict(eff)  # run_gui fills this with the final settings
        rc = run_gui(state, audio, eff["width"], eff["height"], eff["speed"],
                     eff["require_gpu"], eff["bg_alpha"], eff["overlay"],
                     eff["stereo"], eff["mode_3d"], eff["x"], eff["y"],
                     state_out, eff["x11"], eff["atop"])
        if rc == 0 and not args.no_remember:
            save_config(state_out)
        return rc
    finally:
        audio.stop()


if __name__ == "__main__":
    sys.exit(main())

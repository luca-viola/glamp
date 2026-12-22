# SPDX-License-Identifier: GPL-3.0-or-later
Name:           glamp
Version:        0.1.5
Release:        1%{?dist}
Summary:        Standalone OpenGL 3D audio spectrum visualizer

License:        GPL-3.0-or-later
URL:            https://github.com/luca-viola/glamp
Source0:        %{url}/archive/v%{version}/%{name}-%{version}.tar.gz

BuildArch:      noarch
BuildRequires:  python3-devel
BuildRequires:  desktop-file-utils

# parec (from pulseaudio-utils) is used at runtime to capture system audio;
# it is not a Python dependency, so require it explicitly. The Python deps
# (numpy, glfw, PyOpenGL) are generated automatically from the wheel metadata,
# but are listed here too for clarity and robustness.
Requires:       pulseaudio-utils
Requires:       python3-numpy
Requires:       python3-glfw
Requires:       python3-pyopengl

%description
GLAmp is a standalone reimplementation of the Audacious "OpenGL Spectrum
Analyzer" visualization. It captures the current system audio (the default
sink's monitor) and renders a real-time 3D or 2D spectrum, with borderless
overlay, stereo, transparency and GPU/CPU render options. It remembers the
last window size, position and settings between runs.

Run `glamp --help` for all options.

%prep
%autosetup -n %{name}-%{version}

%generate_buildrequires
# -R: don't pull runtime deps into the build root (packaging a pure-Python
# module needs none of them to build). Runtime Requires are still generated
# automatically from the installed wheel metadata.
%pyproject_buildrequires -R

%build
%pyproject_wheel

%install
%pyproject_install

desktop-file-install \
    --dir=%{buildroot}%{_datadir}/applications \
    packaging/%{name}.desktop
install -Dm0644 app/%{name}.svg \
    %{buildroot}%{_datadir}/icons/hicolor/scalable/apps/%{name}.svg

%check
desktop-file-validate %{buildroot}%{_datadir}/applications/%{name}.desktop

%files
%license COPYING
%doc README.md
%{_bindir}/%{name}
%{python3_sitelib}/%{name}.py
%{python3_sitelib}/__pycache__/%{name}.cpython-*.pyc
%{python3_sitelib}/%{name}-%{version}.dist-info/
%{_datadir}/applications/%{name}.desktop
%{_datadir}/icons/hicolor/scalable/apps/%{name}.svg

%changelog
* Mon Dec 22 2025 Luca Viola <25868012+luca-viola@users.noreply.github.com> - 0.1.5-1
- Add --atop / "T" always-on-top (X11/XWayland): sets _NET_WM_STATE_ABOVE,
  remembered between runs. No-op on native Wayland.

* Mon Dec 22 2025 Luca Viola <25868012+luca-viola@users.noreply.github.com> - 0.1.4-1
- Apply the square viewport to 3D only; 2D again spreads to the full
  window width (the flat GLava-style bars use the extra estate).

* Mon Dec 22 2025 Luca Viola <25868012+luca-viola@users.noreply.github.com> - 0.1.3-1
- Keep the visualization square (centered viewport of min(width,height));
  a rectangular window now letterboxes instead of stretching the graph.

* Mon Dec 22 2025 Luca Viola <25868012+luca-viola@users.noreply.github.com> - 0.1.2-1
- Self-correcting window-position restore: read back the realized position and
  nudge by the measured delta, cancelling a constant frame offset some X11 WMs
  apply (window reopened slightly higher than saved on Asahi/Mutter). Dynamic,
  no assumed frame size, and a no-op where set/get already agree.

* Mon Dec 22 2025 Luca Viola <25868012+luca-viola@users.noreply.github.com> - 0.1.1-1
- Match PyOpenGL's backend (GLX/EGL) to the GL context GLFW creates, fixing
  "Attempt to retrieve context when no valid context" on Wayland sessions
  whose X11/XWayland window gets a GLX context (e.g. Asahi/Mesa).

* Mon Dec 22 2025 Luca Viola <25868012+luca-viola@users.noreply.github.com> - 0.1.0-1
- Initial package

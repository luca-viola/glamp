#!/usr/bin/env bash
# Launcher for the audio3d visualizer: runs it from its own virtualenv.
# Extra arguments are passed through (the .desktop Actions use this).
set -e
HERE="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
cd "$HERE"
exec ./.venv/bin/python audio3d.py "$@"

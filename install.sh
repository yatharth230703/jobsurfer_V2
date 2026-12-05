#!/bin/sh
# Install or update jobsurfer on a Mac, then run its setup. Paste into Terminal:
#   curl -fsSL https://raw.githubusercontent.com/yatharth230703/jobsurfer_V2/main/install.sh | sh
set -e
PKG="jobsurfer @ https://github.com/yatharth230703/jobsurfer_V2/archive/refs/heads/main.zip"

if [ ! -d "/Applications/Google Chrome.app" ] && [ ! -d "$HOME/Applications/Google Chrome.app" ]; then
  echo "Install Google Chrome first (https://www.google.com/chrome/), log in to LinkedIn, Naukri and Wellfound in it, then run this again."
  exit 1
fi
# uv brings its own Python, so nothing else needs installing
command -v uv >/dev/null 2>&1 || curl -LsSf https://astral.sh/uv/install.sh | sh
export PATH="$HOME/.local/bin:$PATH"
uv tool install --quiet --python 3.12 --force --reinstall "$PKG"
uv tool update-shell >/dev/null 2>&1 || true  # puts `jobsurfer` on PATH in new Terminal windows
echo "jobsurfer installed. Starting setup..."
jobsurfer init </dev/tty  # stdin is this script's pipe; setup's questions need the keyboard

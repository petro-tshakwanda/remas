#!/usr/bin/env bash
# Optional: prepare the stack to run WITHOUT Docker (scripts/run_native.sh, STACK=native).
#   sudo scripts/setup_native.sh
# Ryu 4.34 needs Python 3.9, which Ubuntu 22.04/24.04 do not ship; 'uv' downloads a
# standalone CPython 3.9 and builds the virtual environment at /opt/ryu-venv.
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "run with sudo"; exit 1; }
cd "$(dirname "$0")/.."
VENV=${RYU_VENV:-/opt/ryu-venv}
export UV_PYTHON_INSTALL_DIR=/opt/uv-python
if ! command -v uv >/dev/null; then
  curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin sh
fi
uv venv --python 3.9 "$VENV"
uv pip install --python "$VENV/bin/python" "setuptools==57.5.0" wheel
uv pip install --python "$VENV/bin/python" ryu==4.34 eventlet==0.30.2 "paho-mqtt==1.6.1"
uv pip install --python "$VENV/bin/python" "setuptools==57.5.0"
"$VENV/bin/ryu-manager" --version
# agents run with the system python3
PIP="python3 -m pip install"
$PIP --help | grep -q break-system-packages && PIP="$PIP --break-system-packages"
$PIP -r requirements-agents.txt
echo "Native stack ready: RYU_VENV=$VENV scripts/run_native.sh"

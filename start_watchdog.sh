#!/usr/bin/env bash
set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR" || exit 1

find_python() {
    if [ -x "$SCRIPT_DIR/.venv/bin/python" ]; then
        echo "$SCRIPT_DIR/.venv/bin/python"
        return 0
    fi
    for cand in python3 /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
        if command -v "$cand" >/dev/null 2>&1; then
            command -v "$cand"
            return 0
        fi
    done
    return 1
}

PY_BIN="$(find_python || true)"
if [ -z "$PY_BIN" ]; then
    echo "[ERROR] Python 3 not found."
    if [ "$(uname -s)" = "Darwin" ]; then
        echo "Install with Homebrew: brew install python python-tk"
    else
        echo "Install on Debian/Ubuntu: sudo apt update && sudo apt install -y python3 python3-venv python3-tk"
        echo "Install on Fedora:        sudo dnf install -y python3 python3-tkinter"
        echo "Install on Arch Linux:    sudo pacman -S --noconfirm python tk"
    fi
    exit 1
fi

if ! "$PY_BIN" -c "import tkinter" >/dev/null 2>&1; then
    echo "[ERROR] Python at '$PY_BIN' is missing tkinter."
    if [ "$(uname -s)" = "Darwin" ]; then
        echo "Run: brew install python-tk"
    else
        echo "Install python3-tk (Debian/Ubuntu) or python3-tkinter (Fedora) or tk (Arch)."
    fi
    exit 1
fi

if ! "$PY_BIN" -c "import customtkinter, discord, PIL, numpy, pystray" >/dev/null 2>&1; then
    echo "[*] Missing dependencies detected. Setting up virtual environment & installing requirements..."
    if [ ! -x "$SCRIPT_DIR/.venv/bin/python" ]; then
        if ! "$PY_BIN" -m venv "$SCRIPT_DIR/.venv"; then
            echo "[ERROR] Failed to create .venv (on Debian/Ubuntu run: sudo apt install -y python3-venv)."
            exit 1
        fi
    fi
    PY_BIN="$SCRIPT_DIR/.venv/bin/python"
    "$PY_BIN" -m pip install --disable-pip-version-check -r "$SCRIPT_DIR/requirements.txt" || exit 1
fi

if ! "$PY_BIN" -c "import watchdog, discord_bot, i18n, roblox_updater, gui"; then
    echo "[ERROR] Startup import check failed."
    exit 1
fi

exec "$PY_BIN" gui.py "$@"

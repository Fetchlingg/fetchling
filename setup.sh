#!/usr/bin/env bash
# One-time setup for Ubuntu/Debian. Run from the bot folder:  bash setup.sh
# Works as a normal user (uses sudo for packages) or as root. If the packages are already
# there, it doesn't touch the system at all.
set -e
cd "$(dirname "$0")"

TMPD="$(mktemp -d)"; trap 'rm -rf "$TMPD"' EXIT

can_venv() { rm -rf "$TMPD/probe"; "$1" -m venv "$TMPD/probe" >/dev/null 2>&1; }
has_py312() {
  for v in python3.14 python3.13 python3.12 python3; do
    if command -v "$v" >/dev/null && "$v" -c 'import sys; sys.exit(sys.version_info < (3, 12))' 2>/dev/null \
       && can_venv "$v"; then
      echo "$v"; return 0
    fi
  done
  return 1
}

if command -v ffmpeg >/dev/null && command -v curl >/dev/null && command -v unzip >/dev/null \
   && command -v python3 >/dev/null && can_venv python3; then
  echo "==> System packages already installed, skipping"
else
  echo "==> Installing system packages"
  if [ "$(id -u)" -eq 0 ]; then SUDO=""; elif command -v sudo >/dev/null; then SUDO="sudo"; else
    echo "Some packages are missing and there is no sudo. Ask an admin to run:"
    echo "  apt-get install -y python3 python3-venv python3-pip ffmpeg aria2 curl unzip"
    exit 1
  fi
  $SUDO apt-get update -y
  $SUDO env DEBIAN_FRONTEND=noninteractive apt-get install -y python3 python3-venv python3-pip ffmpeg aria2 curl unzip
fi

case "$(uname -m)" in
  x86_64|amd64) ARCH=x86_64 ;;
  aarch64|arm64) ARCH=aarch64 ;;
  *) echo "Unsupported CPU: $(uname -m)"; exit 1 ;;
esac

echo "==> Installing Deno (needed for YouTube)"
if [ ! -x bin/deno ]; then
  mkdir -p bin
  curl -fsSL -o "$TMPD/deno.zip" "https://github.com/denoland/deno/releases/latest/download/deno-$ARCH-unknown-linux-gnu.zip"
  unzip -o -q "$TMPD/deno.zip" -d bin && chmod +x bin/deno
fi

echo "==> Installing YouTube PO-token helper (bgutil-pot)"
if [ ! -x bin/bgutil-pot ]; then
  url=$(curl -fsSL https://api.github.com/repos/jim60105/bgutil-ytdlp-pot-provider-rs/releases/latest \
        | grep -o "\"browser_download_url\": *\"[^\"]*linux[^\"]*$ARCH[^\"]*\"" | head -1 | cut -d'"' -f4) || true
  if [ -n "$url" ]; then curl -fsSL -o bin/bgutil-pot "$url" && chmod +x bin/bgutil-pot; else echo "   (skipped: no linux build found)"; fi
fi

echo "==> Creating Python environment"
if [ -x .venv/bin/python ] && .venv/bin/python -c 'import sys; sys.exit(sys.version_info < (3, 12))' 2>/dev/null; then
  :  # keep the existing one
elif PY="$(has_py312)"; then
  "$PY" -m venv .venv
else
  # Older systems (Ubuntu 22.04, Debian 12) ship Python 3.10/3.11. Fetch a private Python 3.13 with uv,
  # kept inside this folder (.python), without changing the system Python.
  echo "   This system has $(python3 --version 2>&1); getting a private Python 3.13 for the bot"
  python3 -m venv "$TMPD/uv"
  "$TMPD/uv/bin/pip" install -q uv
  rm -rf .venv
  UV_PYTHON_INSTALL_DIR="$PWD/.python" "$TMPD/uv/bin/uv" venv -q --seed --python 3.13 .venv
fi
.venv/bin/python -m pip install -q -U pip
.venv/bin/python -m pip install -q -U -r requirements.txt

mkdir -p cookies data downloads
chmod 700 cookies data downloads
[ -f .env ] || { cp .env.example .env; chmod 600 .env; }
chmod +x run.sh
echo
echo "Done. Next: open .env (nano .env) and fill in BOT_TOKEN, API_ID, API_HASH, OWNER_ID."
echo "Then start the bot with:  ./run.sh"
echo "Or install it as a 24/7 service:  sudo bash install-service.sh"

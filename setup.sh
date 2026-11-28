#!/usr/bin/env bash
# One-time setup for Ubuntu/Debian. Run from the bot folder:  bash setup.sh
set -e
cd "$(dirname "$0")"

echo "==> Installing system packages (needs sudo)"
sudo apt-get update -y
sudo apt-get install -y python3 python3-venv python3-pip ffmpeg aria2 curl unzip

PY=""
for v in python3.14 python3.13 python3.12 python3; do
  if command -v "$v" >/dev/null && "$v" -c 'import sys; sys.exit(sys.version_info < (3, 12))'; then PY="$v"; break; fi
done
if [ -z "$PY" ]; then
  echo "Python 3.12 or newer is required (this system has $(python3 --version 2>&1))."
  echo "Ubuntu 22.04: sudo add-apt-repository ppa:deadsnakes/ppa && sudo apt install python3.12 python3.12-venv"
  exit 1
fi
case "$(uname -m)" in
  x86_64|amd64) ARCH=x86_64 ;;
  aarch64|arm64) ARCH=aarch64 ;;
  *) echo "Unsupported CPU: $(uname -m)"; exit 1 ;;
esac

echo "==> Installing Deno (needed for YouTube)"
if [ ! -x bin/deno ]; then
  mkdir -p bin
  TMPD="$(mktemp -d)"; trap 'rm -rf "$TMPD"' EXIT
  curl -fsSL -o "$TMPD/deno.zip" "https://github.com/denoland/deno/releases/latest/download/deno-$ARCH-unknown-linux-gnu.zip"
  unzip -o -q "$TMPD/deno.zip" -d bin && chmod +x bin/deno
fi

echo "==> Installing YouTube PO-token helper (bgutil-pot)"
if [ ! -x bin/bgutil-pot ]; then
  url=$(curl -fsSL https://api.github.com/repos/jim60105/bgutil-ytdlp-pot-provider-rs/releases/latest \
        | grep -o "\"browser_download_url\": *\"[^\"]*linux[^\"]*$ARCH[^\"]*\"" | head -1 | cut -d'"' -f4)
  if [ -n "$url" ]; then curl -fsSL -o bin/bgutil-pot "$url" && chmod +x bin/bgutil-pot; else echo "   (skipped: no linux build found)"; fi
fi

echo "==> Creating Python environment"
"$PY" -m venv .venv
.venv/bin/pip install -q -U pip
.venv/bin/pip install -q -U -r requirements.txt

mkdir -p cookies data downloads
chmod 700 cookies data downloads
[ -f .env ] || { cp .env.example .env; chmod 600 .env; }
chmod +x run.sh
echo
echo "Done. Next: open .env (nano .env) and fill in BOT_TOKEN, API_ID, API_HASH, OWNER_ID."
echo "Then start the bot with:  ./run.sh"
echo "Or install it as a 24/7 service:  sudo bash install-service.sh"

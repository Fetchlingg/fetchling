#!/usr/bin/env bash
# Installs Fetchling as a systemd service: starts on boot, restarts on crash.
#   sudo bash install-service.sh              # the bot (+ the YouTube PO token helper if bin/bgutil-pot exists)
#   sudo bash install-service.sh --office     # also the optional sandboxed Office (LibreOffice) converter
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
# The bot runs as the bot folder's owner; for a folder owned by root, as the user who ran sudo.
USER_NAME="$(stat -c %U "$DIR")"
if [ "$USER_NAME" = "root" ]; then USER_NAME="${SUDO_USER:-root}"; fi
OFFICE=0
[ "${1:-}" = "--office" ] && OFFICE=1

if [ "$(id -u)" -ne 0 ]; then echo "Run with sudo: sudo bash install-service.sh"; exit 1; fi
if [ "$USER_NAME" = "root" ]; then
  echo "Warning: the bot will run as root. A normal user account is safer: put the bot folder in that"
  echo "user's home, run setup.sh as that user, then run this script again."
fi
[ -x "$DIR/.venv/bin/python" ] || { echo "No .venv found. Run: bash setup.sh"; exit 1; }
[ -f "$DIR/.env" ] || { echo "No .env found. Copy .env.example to .env and fill it in first."; exit 1; }

case "$DIR" in
  *[[:space:]]*) echo "The bot folder path contains spaces; systemd cannot use it. Move the folder (e.g. to ~/fetchling)."; exit 1;;
esac

if [ "$OFFICE" = 1 ]; then
  # The Office service cannot see /home or /root.
  CONV_PY="$(readlink -f "$DIR/.venv/bin/python")"
  case "$CONV_PY" in
    /home/*|/root/*)
      echo "The Office converter cannot use Python from /home or /root."
      echo "Install a system Python 3.12 or newer (for example, sudo apt install python3 python3-venv)."
      echo "Recreate the bot's .venv with that Python, then run: sudo bash install-service.sh --office"
      echo "To keep the bot without Office conversion, run: sudo bash install-service.sh"
      exit 1
      ;;
  esac
  "$CONV_PY" -c 'import sys; sys.exit(sys.version_info < (3, 12))' || { echo "Office converter needs Python 3.12+"; exit 1; }
fi

if [ -x "$DIR/bin/bgutil-pot" ]; then
cat >/etc/systemd/system/fetchling-pot.service <<EOF
[Unit]
Description=YouTube PO token helper for Fetchling
After=network-online.target
[Service]
User=$USER_NAME
ExecStart=$DIR/bin/bgutil-pot server --host 127.0.0.1 --port 4416
Restart=always
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=read-only
[Install]
WantedBy=multi-user.target
EOF
fi

sed -e "s|@DIR@|$DIR|g" -e "s|@USER@|$USER_NAME|g" "$DIR/tools/systemd/fetchling.service" \
  >/etc/systemd/system/fetchling.service

if [ "$OFFICE" = 1 ]; then
  command -v soffice >/dev/null || apt-get install -y --no-install-recommends libreoffice-core libreoffice-writer libreoffice-calc libreoffice-impress
  install -d -m 0755 /opt/fetchling-convert
  install -m 0644 "$DIR/tools/convert_service.py" /opt/fetchling-convert/convert_service.py
  # only the bot's own user may talk to the converter socket
  sed -e "s|^ExecStart=/usr/bin/python3 |ExecStart=$CONV_PY |" \
      -e "s|convert_service.py$|convert_service.py --allow-uid $(id -u "$USER_NAME")|" \
    "$DIR/tools/systemd/fetchling-convert.service" >/etc/systemd/system/fetchling-convert.service
fi

# secrets (.env, Telegram session, cookies) readable by the bot user only
mkdir -p "$DIR/data" "$DIR/cookies" "$DIR/downloads"
chown -R "$USER_NAME": "$DIR"
chmod 600 "$DIR/.env"
chmod 700 "$DIR/data" "$DIR/cookies"

systemctl daemon-reload
[ -x "$DIR/bin/bgutil-pot" ] && systemctl enable --now fetchling-pot.service
if [ "$OFFICE" = 1 ]; then
  systemctl enable fetchling-convert.service
  systemctl restart fetchling-convert.service   # an upgrade must run the new unit, not the old process
  for _ in 1 2 3 4 5 6 7 8 9 10; do [ -S /run/fetchling-convert/convert.sock ] && break; sleep 1; done
  # ask it, as the bot's own user, whether it answers (a socket alone can belong to a broken old service)
  if runuser -u "$USER_NAME" -- "$DIR/.venv/bin/python" -c 'import asyncio, sys; sys.path.insert(0, sys.argv[1]); from bot.conversion import office_call; asyncio.run(office_call("/run/fetchling-convert/convert.sock", timeout=20))' "$DIR" 2>/dev/null; then
    echo "Office converter is running."
  else
    echo "Warning: the Office converter does not answer the bot. See: journalctl -u fetchling-convert"
  fi
fi
systemctl enable --now fetchling.service
echo "Installed. Status: sudo systemctl status fetchling   Logs: journalctl -u fetchling -f"

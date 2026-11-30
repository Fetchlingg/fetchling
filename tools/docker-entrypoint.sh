#!/bin/sh
# Starts the YouTube PO token helper (restarted if it ever stops), then the bot.
# When the bot exits (for example after /update), Docker's restart policy starts the container again.
set -eu
umask 077
mkdir -p /data/data

if [ -x /app/bin/bgutil-pot ]; then
  (
    while true; do
      /app/bin/bgutil-pot server --host 127.0.0.1 --port 4416 >/data/data/bgutil.log 2>&1 || true
      sleep 5
    done
  ) &
fi

exec python -m bot

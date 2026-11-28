#!/usr/bin/env bash
# Runs the bot in the foreground, restarting it if it exits. Stop with Ctrl+C.
cd "$(dirname "$0")"
umask 077   # cookies, session and database readable by you only
POT_PID=""
if [ -x bin/bgutil-pot ] && ! pgrep -f "bgutil-pot server" >/dev/null; then
  bin/bgutil-pot server --host 127.0.0.1 --port 4416 >data/bgutil.log 2>&1 &
  POT_PID=$!
fi
cleanup() { [ -n "$POT_PID" ] && kill "$POT_PID" 2>/dev/null; }
trap cleanup EXIT
trap 'echo; echo "stopping"; exit 0' INT TERM
mkdir -p data
while true; do
  echo "[$(date)] starting bot"
  .venv/bin/python -m bot
  echo "[$(date)] bot exited ($?), restarting in 5s (Ctrl+C to stop)"
  sleep 5
done

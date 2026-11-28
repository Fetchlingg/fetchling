#!/usr/bin/env bash
# Add cookies to the bot. Run on the server from the bot folder.
#   ./cookie-adder.sh youtube.txt         # from a file (Netscape .txt or Cookie-Editor .json)
#   ./cookie-adder.sh                     # paste the cookies, then press Enter and Ctrl+D
# Pasting is fine even if tabs turn into spaces; the bot's parser repairs that.
# The bot picks the new file up on the next download, no restart needed.
set -e
cd "$(dirname "$0")"
name="${COOKIE_NAME:-}"
umask 077
if [ "${1:-}" = "-" ]; then   # from stdin (cookie-adder.bat streams the file over SSH): never written to /tmp
  src="-"
  name="${name:-auto}"
elif [ -n "${1:-}" ]; then
  src="$1"; name="${name:-$(basename "${1%.*}")}"
else
  echo "Paste cookies now, then press Enter and Ctrl+D:"
  src="-"
  name="${name:-pasted-$(date +%Y%m%d-%H%M%S)}"
fi
# validate with the bot's own parser and save under cookies/ (same code path as the /cookies upload)
SCRIPT=$(cat <<'EOF'
import sys
from pathlib import Path
from bot.cookies import CookieManager
from bot.cookies import parse_any, _root_domain
src, name = sys.argv[1], sys.argv[2]
data = sys.stdin.buffer.read(4 * 1024 * 1024 + 1) if src == "-" else Path(src).read_bytes()
if name == "auto":  # name the file after the site the cookies are for, e.g. youtube.com.txt
    try:
        roots = [_root_domain(c.domain) for c in parse_any(data)]
        name = max(set(roots), key=roots.count) if roots else "cookies"
    except Exception:
        name = "cookies"
try:
    print(CookieManager(Path("cookies"), Path("data")).save_upload(name, data))
except ValueError as e:
    sys.exit(f"Not saved: {e}")
EOF
)
.venv/bin/python -c "$SCRIPT" "$src" "$name"
chmod 600 cookies/*

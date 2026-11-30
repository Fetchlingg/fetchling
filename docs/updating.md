# Updating

[← Docs](README.md)

YouTube and other sites change often. If downloads break, update first.

- **From Telegram**: send `/update` to update yt-dlp, gallery-dl and the YouTube PO-token plugin.
  After a successful upgrade the bot waits for running downloads, then restarts. If the offline
  check after the update fails, it puts the previous versions back.
- **Windows**: run `update.bat`, then start `run.bat` again.
- **Linux**:

  ```sh
  git pull && .venv/bin/pip install -U -r requirements.txt && sudo systemctl restart fetchling
  ```
- **Docker**: `git pull && docker compose up -d --build` (see [Docker](docker.md)).

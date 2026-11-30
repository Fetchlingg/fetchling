# Updating

[← Docs](README.md)

YouTube and other sites change often. If downloads break, update first.

- **From Telegram**: send `/update` to update yt-dlp, gallery-dl and the YouTube PO-token plugin.
  After a successful upgrade the bot waits for running downloads, then restarts. If the offline
  check after the update fails, it puts the previous versions back.
- **Windows**: run `update.bat` to update the downloaders, then start `run.bat` again. For a new
  Fetchling version, download the new ZIP and unzip it over your Fetchling folder (your `.env`, `data`
  and `cookies` stay), run `setup.ps1` again (it keeps your `.env`) and start `run.bat`.
- **Linux**:

  ```sh
  git pull && .venv/bin/pip install -U -r requirements.txt && sudo systemctl restart fetchling
  ```
- **Docker**: `git pull && docker compose up -d --build` (see [Docker](docker.md)).

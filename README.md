<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/brand/fletchling-logo-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/brand/fletchling-logo-light.svg">
  <img src="docs/brand/fletchling-logo-light.svg" alt="Fetchling" width="480">
</picture>

[![Tests](https://github.com/YOUR_GITHUB_NAME/fetchling/actions/workflows/tests.yml/badge.svg)](https://github.com/YOUR_GITHUB_NAME/fetchling/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776ab.svg)](https://www.python.org)
[![Powered by yt-dlp](https://img.shields.io/badge/powered%20by-yt--dlp-red.svg)](https://github.com/yt-dlp/yt-dlp)
[![GitHub stars](https://img.shields.io/github/stars/YOUR_GITHUB_NAME/fetchling?style=social)](https://github.com/YOUR_GITHUB_NAME/fetchling/stargazers)

**Your own private Telegram bot that downloads videos, music and photos from almost anywhere.**

Send it a link from YouTube, TikTok, Instagram, X, Reddit, SoundCloud, Spotify and
[1000+ other sites](https://github.com/yt-dlp/yt-dlp/blob/master/supportedsites.md), and it sends the
file back in Telegram. It runs on your own computer or server, only answers **you**, and you decide who
else may use it.

- 🎬 **Video & audio**: pick quality, MP3/M4A, whole playlists, clips (`/cut`), chapter splitting
- 🗣 **Dubbed audio tracks**: pick the language of a YouTube video's dub, or keep every track in one MKV
- 💬 **Subtitles**: embedded in the video, in the languages you choose
- 🔗 **Stream links** to play in VLC or mpv without downloading, and **📋 all formats** to pick an exact one
- 📋 **Bulk**: many links in one message or a `.txt` file; 📦 **unzip** archives you send; `#tags` in captions
- 👥 **Groups** you allow (only people you granted are served there) and an optional **must-join channel**
- 🧭 **Simple by default**, with an 🧪 **Advanced** switch in `/settings` (codec, audio language, subtitle languages…)
- 🖼 **Photos & albums**: Instagram carousels, TikTok slideshows, X and Reddit galleries
- 🎵 **Music**: song search (`/song`), Spotify / Apple Music / Deezer / Tidal links, lyrics, song recognition
- 📜 **Speech to text**: transcribe voice notes and videos (Google AI Studio, OpenAI, or offline Whisper)
- 🌐 **Translate** text and transcripts
- 🔄 **Convert files**: images, PDFs, audio, video, GIFs, and (optional) Office documents
- 🔔 **Follow channels**: get new uploads automatically, wait for upcoming live streams
- 🕘 **History**, instant re-sends from cache, automatic retries and fallbacks
- 🔒 **Private by default**: `/grant` and `/revoke` access, no payments, no admin feed; logs keep only the site name, never full links
- 💾 Optional database backups sent to you (`BACKUP_HOURS`)

## Screenshots

<!-- Add your own: put images in docs/ and link them here, e.g. ![Quality picker](docs/quality.png) -->
| Send a link | Pick quality or a dub | Settings (simple / advanced) |
|---|---|---|
| *screenshot* | *screenshot* | *screenshot* |

> Only download content you have the right to download. Respect each site's terms and copyright law.
> You run this bot yourself, so you are responsible for how it is used.

---

## What you need (5 minutes)

You need four values. Write them down; you'll paste them into a file called `.env`.

| Value | Where to get it |
|---|---|
| `BOT_TOKEN` | In Telegram, message [@BotFather](https://t.me/BotFather), send `/newbot`, follow the steps, copy the token. Optional: send `/setinline` there too, so the ↗️ Share button and `@yourbot link` in any chat work. |
| `API_ID` and `API_HASH` | Log in at [my.telegram.org](https://my.telegram.org) → **API development tools** → create an app (any name) → copy `api_id` and `api_hash`. |
| `OWNER_ID` | Your own numeric Telegram user id. Message [@userinfobot](https://t.me/userinfobot) and copy the number. |

Keep the token and hash secret. Anyone who has them can control your bot.

---

## Install

Pick **one** of the two ways.

### Option A: Windows (double-click)

1. Download this project (green **Code** button → **Download ZIP**) and unzip it, for example to `C:\Fetchling`.
2. Right-click `setup.ps1` → **Run with PowerShell**.
   It installs Python, ffmpeg, Deno and the YouTube helper, then opens `.env` in Notepad.
   (If Windows blocks the script, open PowerShell in the folder and run
   `powershell -ExecutionPolicy Bypass -File setup.ps1`.)
3. Fill in `BOT_TOKEN`, `API_ID`, `API_HASH` and `OWNER_ID` in Notepad. Save and close.
4. Double-click `run.bat`. Leave the window open; the bot runs while it is open.
5. Open your bot in Telegram and send `/start`.

### Option B: Linux server (Ubuntu / Debian), runs 24/7

```sh
git clone https://github.com/YOUR_GITHUB_NAME/fetchling.git   # use this repository's address
cd fetchling
bash setup.sh          # installs everything and creates .env
nano .env              # fill in BOT_TOKEN, API_ID, API_HASH, OWNER_ID  (Ctrl+O, Enter, Ctrl+X)
./run.sh               # test it; press Ctrl+C to stop
sudo bash install-service.sh   # run it in the background, start on boot
```

Logs: `journalctl -u fetchling -f`. Restart: `sudo systemctl restart fetchling`.

Want Office documents (Word/Excel/PowerPoint → PDF etc.)? Use
`sudo bash install-service.sh --office`. It installs LibreOffice in a locked-down sandbox.

---

## Using it

Send the bot a link. Use the buttons to choose video quality or audio. Open ➕ **More** under a file
for clips, song recognition, stream links and more formats.

- Several links at once: put them in one message, or send a `.txt` file with one link per line (up to
  `BULK_MAX_LINKS`, default 20).
- Add `#tags` next to a link (`https://… #holiday`) and they are put under the caption and in your history.
- Send a `.zip`, `.tar` or `.7z` and tap **📦 Unzip** to get the files inside (up to 50).
- Want more control? `/settings` → **🧪 Advanced** shows codec (AV1/VP9), preferred audio language and
  subtitle languages. Videos with dubs show a **🗣 Audio** button in the quality picker.

### Advanced download options

- **Per-site defaults**. After a download, open **More** → **Defaults for …** and choose **Always ask**,
  **Always video** or **Always audio**. Reset the choice in `/settings` → **Site defaults**.
- **🌙 Tonight**. On the download card for a single video, tap **Tonight** and pick video or audio.
  The bot starts queued downloads during `QUIET_HOURS` (default `01-06` in the server's local time).
  Use `/status` to cancel a queued download. Leave `QUIET_HOURS` empty to disable Tonight.
- **Follow targets**. In `/following`, tap **Choose a chat** for a feed and reply with a group or
  channel's `@username` or numeric chat ID. You must be an admin there and the bot must be able to
  send files. If it loses permission, uploads return to your private chat. Set `FOLLOW_TARGETS` to
  `granted` (default), `owner`, or `off` to control who can choose a chat.

| Command | What it does |
|---|---|
| `/start` | Main menu |
| `/tools` | All tools: convert, transcribe, translate, find a song, clip… |
| `/song` | Find and download a song (then send its name) |
| `/cut` | Download only part of a video |
| `/transcribe` · `/translate` | Speech to text, translation |
| `/convert` | Convert a file you send |
| `/history` | Your recent downloads |
| `/status` | What's running now, with cancel buttons |
| `/following` · `/waiting` | Followed channels, upcoming live streams |
| `/settings` | Language, default quality and more |
| `/help` | Help topics |

### Owner commands (only you see these)

| Command | What it does |
|---|---|
| `/grant <user_id>` | Let someone use the bot (forever). `/grant <user_id> 30` = for 30 days. |
| `/revoke <user_id>` | Take access away |
| `/users` | Who has access |
| `/cookies` | Cookie status. Send a cookie file with the caption `/cookies` to add one. |
| `/admin` | Bot status, active jobs, cookies and counts |
| `/health` | Failing sites, cookies, disk space and AI budgets |
| `/doctor` | Check local tools, the PO-token helper, cookies, disk and database access, AI and proxy settings |
| `/update` | Check downloader updates and restart after a successful upgrade |
| `/backup` | Send a database backup now |
| `/logs` | Last log lines |
| `/uncache <url>` | Forget a cached file |

When someone without access messages the bot, it replies with their user id, so they can send it to
you and you can `/grant` them.

---

## Sites blocking you? Use your own cookies

Servers in data centers often get "sign in to confirm you're not a bot", "login required" or rate
limits, especially on YouTube and Instagram. **The fix is your own cookies:**

1. Log in to the site in a **private/incognito** window with a **throwaway account**.
2. Export cookies with the [Cookie-Editor](https://cookie-editor.com) extension (Netscape or JSON).
3. Send the file to your bot with the caption `/cookies` (or put it in the `cookies/` folder).
4. Close the private window **without logging out**.

Full guide: [`cookies/README.txt`](cookies/README.txt). The bot tells you when cookies are probably
the problem and when they expire.

---

## Optional extras

All settings live in `.env`, and every line is explained in [`.env.example`](.env.example).

- **Speech to text & translation**: set `AI_PROVIDER=google` and an `AI_API_KEY` from
  [Google AI Studio](https://aistudio.google.com/apikey) (has a free tier), or `AI_PROVIDER=openai` with
  an OpenAI key. Any OpenAI-compatible API works through `AI_BASE_URL`. Offline alternative:
  `WHISPER_MODEL=base` (no key, slower).
- **Limits**: `DAILY_LIMIT`, `MAX_FILESIZE_MB`, `MAX_JOBS_PER_USER`, budgets for the AI features.
- **Working sticker**. The default is the UtyaDuck duck. Set `WAIT_STICKER_PACK` to another pack's
  short name to use its first sticker, or set it to `off` to disable the sticker.
- **Proxies**: `PROXY`, `YOUTUBE_PROXY`, `FALLBACK_PROXY`.
- **A different IP for each download**: list several proxies in `PROXY_POOL` and each download takes the
  next one.
- **Groups**: add the bot to a group and put the group's id in `ALLOWED_GROUPS`. It only answers links from
  you and people you `/grant`; everyone else is ignored.
- **Must-join channel**: set `JOIN_CHANNEL=@yourchannel` (the bot must be an admin there). People have to
  join before they can use the bot.
- **Backups** (off by default): set `BACKUP_HOURS` to send yourself a copy of the database every N hours, e.g. `48` = every 2 days. The copy includes who has access, follows and download history; tell the people you grant.
- **cobalt fallback** for stubborn TikTok/Instagram/X posts: [`tools/cobalt/README.md`](tools/cobalt/README.md).
- **Extra yt-dlp options**: copy `ytdlp.json.example` to `ytdlp.json`.

Restart the bot after editing `.env`.

---

## Good to know

- People you `/grant` download with **your** cookies. A heavy user can get your account rate-limited
  or banned. Use a spare account for cookies.
- In groups you allow, everyone in the group can see the links people post and the files the bot sends.
- `/update` saves the current downloader versions, installs updates and runs an offline check.
  If the update or check fails, it automatically tries to restore the saved versions.
- Treat database backups as private. They contain access grants, follows and download history.

---

## Updating

- From Telegram, send `/update` to update yt-dlp, gallery-dl and the YouTube PO-token plugin.
  After a successful upgrade, the bot waits for running downloads before restarting.
- Windows: run `update.bat`, then restart `run.bat`.
- Linux: `git pull && .venv/bin/pip install -U -r requirements.txt && sudo systemctl restart fetchling`

YouTube changes often. If downloads break, update first.

---

## Troubleshooting

If the bot replies, the owner can run `/doctor` for a quick setup check.

| Problem | Fix |
|---|---|
| Bot doesn't answer | Check the window/logs for an error. Make sure `OWNER_ID` is **your** id, not the bot's. |
| "Missing required setting" | A value in `.env` is empty. Fill it in and start again. |
| "Sign in to confirm you're not a bot" | Add your own cookies (see above), or update with `/update`. |
| "… is a private bot" | You're not the owner. Send the shown user id to the owner. |
| Big files fail | Telegram's limit is 2 GB. Lower quality or use `/cut`. |
| Office conversions missing | Linux only: `sudo bash install-service.sh --office`. |

Data the bot stores (all on your machine): `data/bot.db` (people you granted, each person's own
history and settings, which they can clear; download stats keep only the site name),
`data/bot.session` (Telegram login, keep secret), `cookies/`, `data/logs/`. People without access are
not stored. The optional backup (`BACKUP_HOURS`) is a copy of `data/bot.db`.

Running it at home? Links people send can redirect to devices on your network. The bot refuses every
connection it makes itself (redirects and links found inside pages included) to private, loopback and
link-local addresses. The only exceptions are the services you set in `.env` (`PROXY`, `COBALT_API_URL`,
`POT_PROVIDER_URL`, an AI base URL) and the YouTube helper on port 4416, each only on its own port.
The helper programs it starts (aria2c, ffmpeg) and its browser-imitating HTTP client open their own
connections, which that check can't see. The Linux service blocks private network ranges for those at the
system level, but still allows localhost, so don't run other unprotected services on localhost of the bot's
server. On Windows there is no system-level block: only `/grant` people you trust.

---

## For developers

```sh
python -m venv .venv && .venv/bin/pip install -r requirements.txt pytest
.venv/bin/python -m pytest -q
```

The code lives in `bot/` (Telegram handlers in `bot/tg/`). Translations: `bot/locales/`
(`python tools/i18n_extract.py --check`). See [`CONTRIBUTING.md`](CONTRIBUTING.md) for pull requests
and [`SECURITY.md`](SECURITY.md) for private security reports.

## Star history

[![Star History Chart](https://api.star-history.com/svg?repos=YOUR_GITHUB_NAME/fetchling&type=Date)](https://star-history.com/#YOUR_GITHUB_NAME/fetchling&Date)

## License

[MIT](LICENSE). Fetchling uses [yt-dlp](https://github.com/yt-dlp/yt-dlp),
[gallery-dl](https://github.com/mikf/gallery-dl), [Kurigram](https://github.com/KurimuzonAkuma/pyrogram)
and other open-source projects under their own licenses.

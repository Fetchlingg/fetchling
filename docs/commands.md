# Using Fetchling

[← Docs](README.md)

## The basics

Send the bot a link. By default (**⚡ Quick** mode) it downloads the video in your default quality
(1080p, change it in `/settings`) and sends the file straight back. Open **➕ More** under the file for clips, song recognition, stream links and more
formats.

Prefer to choose every time? In `/settings`, switch to **🎚 Ask**. The bot then shows the video's
qualities (with file sizes) and **🎵 M4A** / **🎵 MP3** before it downloads.

- **Several links at once**: put them in one message, or send a `.txt` file with one link per line
  (up to `BULK_MAX_LINKS`, default 20).
- **Tags**: add `#tags` next to a link (`https://… #holiday`) and they're added under the caption and
  in your history.
- **Archives**: send a `.zip`, `.tar` or `.7z` and tap **📦 Unzip** to get the files inside (up to 50).
- **Playlists**: send a playlist link to get all items as video or audio, or pick the ones you want.
- **More control**: `/settings` → **🧪 Advanced** shows codec (AV1/VP9), preferred audio language and
  subtitle languages. Videos with dubbed audio show a **🗣 Audio** button in the quality picker, and
  **🎞 All tracks (MKV)** keeps up to four audio languages in one file.

## Commands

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

## Owner commands

Only you (the `OWNER_ID`) see these.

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

When someone without access messages the bot, it replies with their user id. They send it to you,
and you `/grant` them.

## Advanced download options

- **Per-site defaults**. After a download, open **➕ More** → **Defaults for …** and choose
  **Always ask**, **Always video** or **Always audio**. Reset the choice in `/settings` →
  **Site defaults**.
- **🌙 Tonight**. On the download card for a single video, tap **Tonight** and pick video or audio.
  The bot starts queued downloads during `QUIET_HOURS` (default `01-06`, the server's local time).
  Use `/status` to cancel a queued download. Leave `QUIET_HOURS` empty to turn Tonight off.
- **Follow channels**. Follow a channel to get its new uploads automatically, and wait for upcoming
  live streams (`/following`, `/waiting`).
- **Follow targets**. In `/following`, tap **Choose a chat** for a feed and reply with a group or
  channel's `@username` or numeric chat id. You must be an admin there and the bot must be allowed
  to send files. If it loses permission, uploads come back to your private chat. `FOLLOW_TARGETS`
  (`granted`, the default, `owner` or `off`) controls who can choose a chat.

# Configuration

[← Docs](README.md)

All settings live in `.env`. Only the four values from the [install guide](install.md) are required;
everything else has a sensible default. **Every option is explained, line by line, in
[`.env.example`](../.env.example).** This page groups the ones people use most.

Restart the bot after you edit `.env`.

## Speech to text and translation

- **Cloud**: set `AI_PROVIDER=google` and an `AI_API_KEY` from
  [Google AI Studio](https://aistudio.google.com/apikey) (it has a free tier), or
  `AI_PROVIDER=openai` with an OpenAI key. Any OpenAI-compatible API works through `AI_BASE_URL`.
  Cloud providers may charge you; the daily and monthly budgets in `.env` keep the bill predictable.
- **Offline**: `WHISPER_MODEL=base` runs speech to text on your own machine. No key, but slower.

## Limits

`DAILY_LIMIT` (downloads per person per day, 0 = unlimited), `MAX_FILESIZE_MB` (up to 2000),
`MAX_JOBS_PER_USER`, `MAX_CONCURRENT_JOBS`, `PLAYLIST_MAX_ITEMS`, `BULK_MAX_LINKS`, and budgets for
the AI features. You, the owner, are never limited by `DAILY_LIMIT`.

## Network and proxies

- `PROXY` for all downloads, `YOUTUBE_PROXY` for YouTube only, `FALLBACK_PROXY` retried once when a
  site blocks a request.
- **A different IP for each download**: list several proxies in `PROXY_POOL`; each download takes the
  next one.
- **cobalt fallback** for stubborn TikTok, Instagram and X posts:
  [`tools/cobalt/README.md`](../tools/cobalt/README.md).
- **Extra yt-dlp options**: copy `ytdlp.json.example` to `ytdlp.json`.

## Groups and channels

- **Groups**: add the bot to a group and put the group's id in `ALLOWED_GROUPS`. It only answers
  links from you and people you `/grant`; everyone else is ignored.
- **Must-join channel**: set `JOIN_CHANNEL=@yourchannel` (the bot must be an admin there). People
  have to join before they can use the bot. Off by default.

## Look and feel

- **Languages**: English and Dutch (`LANGUAGES=en,nl`). Each person sees their Telegram app's
  language, or picks one in `/settings`.
- **Working sticker**: the default is the UtyaDuck duck. Set `WAIT_STICKER_PACK` to another pack's
  short name to use its first sticker, or to `off`.
- `BRAND_NAME` changes the name the bot uses for itself.

## Backups

Off by default. Set `BACKUP_HOURS` to get a copy of the database in your private chat every N hours
(for example `48` = every 2 days). The copy includes who has access, follows and everyone's
download history, so tell the people you grant, and keep backups private.

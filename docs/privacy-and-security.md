# Privacy and security

[← Docs](README.md)

## Who can use your bot

Only you (`OWNER_ID`) and the people you `/grant`. Everyone else gets a short reply with their own
user id, so they can ask you for access. People without access are not stored.

## What the bot stores

Everything stays on your machine:

- `data/bot.db`: the people you granted, their settings, and each person's own download history
  (links and titles, so `/history` and instant re-sends work; they can clear it). Download stats
  keep only the site name.
- `data/bot.session`: the Telegram login. Keep it secret.
- `cookies/`: your cookie files.
- `data/logs/`: logs. Links are cut down to the site name (`https://www.youtube.com/.`), so logs never
  show what someone downloaded.

The optional backup (`BACKUP_HOURS`, off by default) is a copy of `data/bot.db`. Treat it as
private.

## Who else can see a link

- **Mirrors**: when yt-dlp can't read a post, the bot can try public embed-fixer mirrors, which see
  that post's link. Set `USE_MIRRORS=false` to never use them.
- **Optional services you set up yourself** (a proxy, a cobalt instance, a cloud AI provider) see the
  requests sent to them.
- **Groups**: in a group you allow, everyone in the group sees the links people post and the files
  the bot sends.

## Running it at home

Links people send can redirect to devices on your network. The bot refuses every connection it makes
itself (redirects and links found inside pages included) to private, loopback and link-local
addresses. The only exceptions are the services you set in `.env` (`PROXY`, `COBALT_API_URL`,
`POT_PROVIDER_URL`, an AI base URL) and the YouTube helper on port 4416, each only on its own port.

The helper programs it starts (aria2c, ffmpeg) and its browser-imitating HTTP client open their own
connections, which that check can't see. The Linux service blocks private network ranges for those
at the system level, but still allows localhost, so don't run other unprotected services on the
bot's server's localhost. On Windows and in Docker there is no system-level block: only `/grant` people you trust.

## Updates

`/update` first saves the current versions of the downloaders and of every package the update would
change, then installs the update and runs an offline check. If that fails, it puts the saved
versions back.

## Found a security problem?

Please report it privately: see [SECURITY.md](../SECURITY.md).

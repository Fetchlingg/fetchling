# Run Fetchling with Docker

[← Docs](README.md)

One container holds everything: the bot, ffmpeg, Deno and the YouTube helper. Your settings stay in
`.env`, and everything the bot saves (database, Telegram session, cookies, logs) lives in a Docker
volume, so updating or rebuilding the container keeps it.

You need [Docker](https://docs.docker.com/engine/install/) with the Compose plugin, on Linux
(x86-64 or ARM64) or with Docker Desktop on Windows or macOS.

## Install

First get the four Telegram values (`BOT_TOKEN`, `API_ID`, `API_HASH`, `OWNER_ID`), see
[Install, step 1](install.md#1-get-four-values-from-telegram).

```sh
git clone https://github.com/Fetchlingg/fetchling.git
cd fetchling
cp .env.example .env
nano .env                      # fill in BOT_TOKEN, API_ID, API_HASH, OWNER_ID
docker compose up -d --build   # builds the image and starts the bot in the background
```

The first build takes a few minutes. The bot starts again on its own after a crash or a reboot.

> [!NOTE]
> **On a Mac or a Windows PC** the bot only runs while Docker Desktop is open and the computer is
> awake. To bring it back after a restart, turn on **Settings → General → Start Docker Desktop when you
> sign in**. Both Apple silicon and Intel Macs work; Docker Desktop needs one of the three newest macOS
> versions and 4 GB of RAM. On an older Mac, a small Linux server is the easier choice.

**Check that it works:** send `/start` to your bot, then a video link. A playable video in your
chat means you're done.

## Everyday commands

Run these in the `fetchling` folder.

| What | Command |
|---|---|
| Watch the logs | `docker compose logs -f` |
| Restart | `docker compose restart` |
| Stop | `docker compose down` |
| Start again | `docker compose up -d` |

After you change `.env`, run `docker compose up -d` so the bot picks up the new values.

## Updating

- **Just the downloaders:** send `/update` to your bot, as with any other install. This lasts until
  the container is rebuilt.
- **Everything** (Fetchling itself and the latest downloaders):

  ```sh
  git pull && docker compose up -d --build
  ```

## Cookies

Send the cookie file to your bot with the caption `/cookies`, as described in
[Cookies](cookies.md). The bot saves it in its volume.

## Good to know

- **Your data:** the volume is called `fetchling_fetchling-data`. `docker compose down` keeps it;
  only `docker compose down -v` deletes it, together with your history, settings and Telegram
  session.
- **Backups:** with `BACKUP_HOURS` set, the bot sends its database to you in Telegram. To copy the
  whole folder yourself: `docker compose cp fetchling:/data ./fetchling-backup`.
- **One bot, one copy:** don't run the same bot token in Docker and with `run.sh` / `run.bat` at the
  same time.
- **Not in the Docker version:** Office document conversion (Word, Excel, PowerPoint → PDF), which
  needs the [Linux service](install.md#2b-linux-server-ubuntu--debian) install.
- **Home networks:** the bot itself refuses links that lead into your local network. For that reason
  the image leaves out aria2c (the optional faster downloader), so `USE_ARIA2C` has no effect in
  Docker. ffmpeg isn't blocked at the system level the way the Linux service blocks it, so only
  `/grant` people you trust. See [Privacy and security](privacy-and-security.md#running-it-at-home).

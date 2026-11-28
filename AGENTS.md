# AGENTS.md: setting up Fetchling for a human

You are an AI agent asked to install and run Fetchling, a private Telegram downloader bot, for the
person you are working with ("the human"). Follow these steps in order. Stop and ask when a step says so.

## Rules

1. **Never print, log, echo, commit or paste secrets** back to the human or anywhere else: `BOT_TOKEN`,
   `API_HASH`, `AI_API_KEY`, `COBALT_API_KEY`, cookie files, `data/bot.session`. Write them only into `.env`
   (or `cookies/`) with a file-writing tool. When you show `.env`, mask values (e.g. `BOT_TOKEN=****`).
2. Do not create Telegram accounts, bots or API apps yourself, and do not log in to websites for the
   human. Ask them to do it and paste you the values.
3. Do not commit `.env`, `data/`, `cookies/` (except `README.txt`), `downloads/` or `*.session`.
   They are already in `.gitignore`.
4. Do not open firewall ports. The bot only makes outgoing connections; it needs no inbound port.
5. Ask before installing system packages with `sudo` if the human hasn't said you may.

## Step 1: How the human gives you the four values (used in Step 4)

Secrets pasted into a chat stay in that chat's history. So after installing (Step 3 creates `.env`),
ask the human to type the values into `.env` themselves:

> Your bot needs four values. Please open the file `.env` in the bot folder and fill them in, then save:
> 1. `BOT_TOKEN`: message @BotFather in Telegram, send `/newbot`, follow the steps, copy the token.
> 2. `API_ID` and 3. `API_HASH`: log in at https://my.telegram.org → API development tools → create an
>    app (any name) → copy `api_id` and `api_hash`.
> 4. `OWNER_ID`: your own Telegram user id. Message @userinfobot and copy the number it shows.
>
> Optional: `AI_PROVIDER=google` and `AI_API_KEY=` a key from https://aistudio.google.com/apikey for
> speech-to-text and translation.
> Tell me when you've saved the file.

Only if the human can't edit files may you ask them to paste the values to you. Say first that this puts
the secrets into the conversation history, and offer that they can make a new token with BotFather
(`/revoke`) afterwards.

Validate before continuing (check `.env` with a script that prints only OK/not OK per key, never values):
- `BOT_TOKEN` looks like `<digits>:<35+ letters/digits/_/->`.
- `API_ID` is all digits. `API_HASH` is 32 hex characters.
- `OWNER_ID` is all digits. It is the human's id, **not** the bot's id (the digits before `:` in the token).
  If they match, ask again.

## Step 2: Pick the install method

| Machine | Method |
|---|---|
| Windows PC | `setup.ps1` + `run.bat` |
| Linux (Ubuntu/Debian) with sudo | `setup.sh` + `install-service.sh` (recommended for 24/7) |
| Docker is installed and the human prefers it | `docker compose` |

If unsure, ask the human which machine should run the bot. It must stay on for the bot to work.

## Step 3: Install

Work from the project folder (the one containing `bot/` and this file).

**Windows**
```powershell
powershell -ExecutionPolicy Bypass -File setup.ps1
```
This creates `.venv`, downloads ffmpeg/Deno/bgutil-pot into `bin\`, and creates `.env` from `.env.example`.

**Linux**
```sh
bash setup.sh
```

**Docker**
```sh
[ -e .env ] || install -m 600 .env.example .env
```

## Step 4: Fill in `.env`

Now ask the human to fill in `.env` as described in Step 1, and validate it. Only if they gave you the
values instead, write them into `.env` yourself (create it from `.env.example` if missing):

```dotenv
BOT_TOKEN=<token>
API_ID=<api id>
API_HASH=<api hash>
OWNER_ID=<human's user id>
```

If the human gave an AI key:
```dotenv
AI_PROVIDER=google
AI_API_KEY=<key>
```
(For an OpenAI key use `AI_PROVIDER=openai`.) Leave everything else at its default unless asked.
On Linux, run `chmod 600 .env`.

## Step 5: Start and check

**Windows**: start `run.bat` (it loops and restarts the bot). For a quick check you may run
`.venv\Scripts\python.exe -m bot` and stop it after the startup lines.

**Linux**: first a foreground test, then the service:
```sh
timeout 60 .venv/bin/python -m bot     # look for a successful start, no "Missing required setting"
sudo bash install-service.sh
systemctl is-active fetchling          # expect: active
journalctl -u fetchling -n 50 --no-pager
```

**Docker**:
```sh
docker compose up -d --build
docker compose logs --tail 50 bot
```

Healthy signs in the log: no traceback, no `Invalid setting` / `Missing required setting`, and the line
`bot is up (yt-dlp <version>)`. Errors and their usual fixes:

| Log says | Fix |
|---|---|
| `Missing required setting(s)` | A required value is empty in `.env`. |
| `Invalid setting: OWNER_ID` | Not a number. |
| `API_ID_INVALID` / `API_ID_PUBLISHED_FLOOD` | Wrong API ID/hash, or ask the human to create a new app at my.telegram.org. |
| `ACCESS_TOKEN_INVALID` / `AUTH_KEY_UNREGISTERED` | Wrong bot token. Ask for it again. If the token changed, delete `data/bot.session` and restart. |
| `database is locked` | Two copies are running. Stop one. |

## Step 6: Hand over

Tell the human:
1. Open the bot in Telegram and send `/start`. Then send any video link.
2. Only they can use it. To let a friend in: the friend messages the bot, gets their user id, and the
   human sends `/grant <id>`. `/revoke <id>` removes access.
3. If YouTube/Instagram start blocking ("sign in", "not a bot", rate limited): add **their own** cookies
   by sending a cookie file to the bot with the caption `/cookies`. Guide: `cookies/README.txt`.
4. `/update` keeps yt-dlp fresh. Backups are off by default; set `BACKUP_HOURS` (e.g. 48) to get the database in their chat every N hours.

Do not include any secret values in this summary.

## Working on the code

- Python 3.12+. Entry point: `python -m bot`. Code in `bot/`, Telegram layer in `bot/tg/`.
- Tests: `python -m pytest -q` (offline; some tests need Linux, e.g. the Office converter sandbox).
- User-visible strings go through `_()` / `_f()` in `bot/tg/i18n.py`. After changing strings run
  `python tools/i18n_extract.py` and update `bot/locales/nl.json`, then `--check`.
- Access model: owner (`OWNER_ID`) always has access; others only through `/grant` (stored as
  `access_until` in the `users` table and mirrored to `data/grants.json`).
- Keep the private-by-default gate (`bot/tg/access_gate.py`) intact. Do not add features that show the
  owner what other users download.

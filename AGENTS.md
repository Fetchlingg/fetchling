# AGENTS.md: setting up Fetchling for a human

You are an AI agent asked to install and run Fetchling, a private Telegram downloader bot, for the
person you are working with ("the human"). Follow these steps in order. Stop and ask when a step says so.

## Rules

1. **Secrets never go through this chat.** Never ask for, print, log, echo, commit or paste a password,
   `BOT_TOKEN`, `API_HASH`, `AI_API_KEY`, `COBALT_API_KEY`, cookie file, `data/bot.session`, or a
   screenshot showing one. The human types them into `.env` (or sends cookies to the bot) themselves.
   When you check `.env`, print only OK / not OK per field, never values.
2. Do not create Telegram accounts, bots or API apps, and do not log in to websites for the human.
   Tell them what to do; they do it.
3. Do not commit `.env`, `data/`, `cookies/` (except `README.txt`), `downloads/` or `*.session`.
   They are already in `.gitignore`.
4. Do not open firewall ports. The bot only makes outgoing connections; it needs no inbound port.
5. Explain and ask before anything that uses `sudo` or changes the system (packages, users, services).
6. **On a server that already runs other things, touch nothing outside the Fetchling folder and its own
   services**: no firewall, network, Docker or system-wide changes, and don't restart other services.
7. Don't paste raw logs to the human. Read them yourself and report what they mean.

## Step 1: Where should the bot run?

Ask the human, in plain words:

> Where should your bot run?
> 1. **This computer.** Simple, but the bot only works while it's switched on.
> 2. **A server you already use from this computer** (it runs 24/7).
> 3. **A new server** you rent (for example a small Ubuntu VPS), so it runs 24/7.

Then pick the method:

| Where | Method |
|---|---|
| This computer, Windows | `setup.ps1` + `run.bat` |
| This computer or a server, Ubuntu/Debian | `setup.sh` + `install-service.sh` (24/7, recommended) |
| Anywhere Docker + Compose already exist | `docker compose up -d --build` (see `docs/docker.md`) |

Use Docker only if it's already installed or the human asks for it. Never install Docker on a server
that already runs other things (rule 6).

### Option 2: a server this computer already reaches

Ask which server to use. You may offer the `Host` names from `~/.ssh/config` (never print private key
files) or ask for the address and login name. Test only the server they chose:
`ssh -o BatchMode=yes -o ConnectTimeout=10 <host> true`.

Before installing, look (read-only) at what's there:
- running and installed services (`systemctl list-units --type=service --all`), especially existing
  `fetchling*` units, Fetchling processes or containers;
- whether something already listens on `127.0.0.1:4416` (the YouTube helper's port);
- free disk (10 GB+) and RAM (1 GB+), the CPU type (`x86_64` or `aarch64`), and whether Python 3.12+
  with `venv`, `ffmpeg` and `curl` are already installed.

If another Fetchling install or something on port 4416 exists, stop and ask. Leave it running.

### Option 3: a new server

The human needs Ubuntu 22.04+ or Debian 12+ with at least 1 GB RAM and 10 GB disk. Connect with an
SSH key, never a password (rule 1):
1. If this computer has no key yet, create one: `ssh-keygen -t ed25519` (accept the defaults).
2. Show the human the **public** key (`~/.ssh/id_ed25519.pub`, safe to share).
3. If the server doesn't exist yet: they add that key in the provider's panel ("SSH keys") while
   creating it. If it already exists (they got a root password by email): they open the provider's
   **web console**, log in as `root` typing the password themselves, and run the commands you give
   them to create a normal user with the key:
   ```sh
   adduser fetchling                      # they choose a password here, privately
   usermod -aG sudo fetchling
   install -d -m 700 -o fetchling -g fetchling /home/fetchling/.ssh
   echo '<their public key>' > /home/fetchling/.ssh/authorized_keys
   chown fetchling:fetchling /home/fetchling/.ssh/authorized_keys
   chmod 600 /home/fetchling/.ssh/authorized_keys
   ```
   They keep the console open until the next step works.
4. Ask only for the server's address. On the first connection, ask them to compare the host key
   fingerprint with the one in the provider console. Then check
   `ssh -o BatchMode=yes fetchling@<address> true`.

Install as that normal user (not `root`), in `~/fetchling`. When `sudo` asks for a password, the human
types it in **their own** terminal (`ssh -t fetchling@<address>`), not in this chat.

## Step 2: Install

On the machine you chose, get the code and run setup. Explain first that setup installs system packages
(Python, ffmpeg, aria2, curl, unzip) and ask permission (rule 5).

**Windows**
```powershell
git clone https://github.com/Fetchlingg/fetchling.git
cd fetchling
powershell -ExecutionPolicy Bypass -File setup.ps1
```
(No git? Download the ZIP from GitHub and unzip it.) Setup creates `.venv`, downloads ffmpeg, Deno and
the YouTube helper into `bin\`, creates `.env` and opens it in Notepad. Check its final messages for
errors before you continue.

**Linux**
```sh
git clone https://github.com/Fetchlingg/fetchling.git ~/fetchling && cd ~/fetchling
bash setup.sh
chmod 600 .env
```
On a shared server where Python 3.12+, `venv`, `ffmpeg` and `curl` are already installed, skip the
`apt` part: run only the project steps of `setup.sh` (Deno, the YouTube helper, the `.venv`, the
folders and `.env`) as the normal user. If something is missing, say what and ask.

**Docker**
```sh
git clone https://github.com/Fetchlingg/fetchling.git && cd fetchling
cp .env.example .env && chmod 600 .env
```
Don't start it yet.

## Step 3: The human fills in `.env`

Tell the human (adapt the first line to where `.env` lives):

> Your bot needs four values. Open the file `.env` in the bot folder, fill them in, and save:
> 1. `BOT_TOKEN`: message @BotFather in Telegram, send `/newbot`, follow the steps, copy the token.
> 2. `API_ID` and 3. `API_HASH`: log in at https://my.telegram.org → API development tools → create an
>    app (any name) → copy `api_id` and `api_hash`.
> 4. `OWNER_ID`: your own Telegram user id. Message @userinfobot and copy the number it shows.
>
> Optional: `AI_PROVIDER=google` and `AI_API_KEY=` a key from https://aistudio.google.com/apikey for
> speech-to-text and translation.
> Tell me when you've saved the file. Please don't paste these values here.

Where `.env` is:
- **Windows:** setup already opened it in Notepad (otherwise `notepad .env` in the bot folder).
- **A server:** the human opens their own terminal, connects (`ssh fetchling@<address>`) and runs
  `nano ~/fetchling/.env`. Saving in nano: <kbd>Ctrl</kbd>+<kbd>O</kbd>, <kbd>Enter</kbd>, then
  <kbd>Ctrl</kbd>+<kbd>X</kbd>.

Then validate that file with a script that prints only OK / not OK per field:
- `BOT_TOKEN` looks like `<digits>:<35+ letters/digits/_/->`.
- `API_ID` is all digits. `API_HASH` is 32 hex characters.
- `OWNER_ID` is all digits and **not** the bot's own id (the digits before `:` in the token).

If a field fails, name the field and ask them to fix it in the file. Leave everything else at its
defaults unless the human asks.

## Step 4: Start and check

Start the bot **once**, then look for the line `bot is up (yt-dlp <version>)` from that start.

**Windows**: double-click `run.bat` (or start it for them). It restarts the bot if it stops. Tell the
human: keep that window open and the PC awake; after a reboot, start `run.bat` again.

**Linux**: a foreground test, then the service:
```sh
timeout 60 .venv/bin/python -m bot     # exit status 124 after "bot is up" is the healthy result
sudo bash install-service.sh           # only if the test printed "bot is up"
systemctl is-active fetchling          # expect: active
journalctl -u fetchling --since "-2min" --no-pager | grep -c "bot is up"   # expect: 1 or more
```
Run `install-service.sh` from the normal user with `sudo`, so the bot runs as that user, not as root.

**Docker**:
```sh
docker compose up -d --build
docker compose logs --since 5m | grep -c "bot is up"   # expect: 1 or more (wait for the build)
```

If there's no `bot is up`, read the log yourself and use this table:

| Log says | Fix |
|---|---|
| `Missing required setting(s)` | A required value is empty in `.env`. |
| `Invalid setting: OWNER_ID` | Not a number. |
| `API_ID_INVALID` / `API_ID_PUBLISHED_FLOOD` | Wrong API ID/hash, or the human creates a new app at my.telegram.org. |
| `ACCESS_TOKEN_INVALID` / `AUTH_KEY_UNREGISTERED` | Wrong bot token: the human corrects it in `.env`. If the token changed, delete `data/bot.session` and restart. |
| `database is locked` / `Another copy of the bot is already running` | Two copies are running. Stop one. |

## Step 5: Hand over

Tell the human:
1. Open the bot in Telegram and send `/start`. Then send any video link.
2. Only they can use it. To let a friend in: the friend messages the bot, gets their user id, and the
   human sends `/grant <id>`. `/revoke <id>` removes access.
3. If YouTube/Instagram start blocking ("sign in", "not a bot", rate limited): add **their own** cookies
   by sending a cookie file to the bot with the caption `/cookies`. Guide: `cookies/README.txt`.
4. `/update` keeps yt-dlp fresh. Backups are off by default; set `BACKUP_HOURS` (e.g. 48) to get the
   database in their chat every N hours.
5. On a server: where it runs, and how to see its status (`systemctl status fetchling` or
   `docker compose ps`).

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

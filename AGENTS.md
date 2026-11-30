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

First check where *you* are running (`uname -s`, `id -u`, `systemctl is-system-running`, whether there is
a desktop). Then always ask the human, in plain words. If you are on a Linux server already (for
example the human started you over SSH on their VPS), say so and recommend option 1: here, 24/7.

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
`ssh -o BatchMode=yes -o ConnectTimeout=10 <host> true`. If it fails because the host key is unknown,
ask the human to connect once in their own terminal (`ssh <login>@<address>`), check the fingerprint
and answer `yes`, then test again. If the login is `root`, follow "Running as root" below.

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
1. If this computer has no key yet (`~/.ssh/id_ed25519`), create one without prompts:
   `ssh-keygen -t ed25519 -N "" -f ~/.ssh/id_ed25519`. Never overwrite an existing key.
2. Show the human the **public** key (`~/.ssh/id_ed25519.pub`, safe to share).
3. If the server doesn't exist yet: they add that key in the provider's panel ("SSH keys") while
   creating it. The key then works for the provider's default login (usually `root`, sometimes
   `ubuntu` or `debian`; the panel shows it). If it already exists (they got a root password by
   email): they open the provider's **web console**, log in as `root` typing the password
   themselves, and run:
   ```sh
   mkdir -p /root/.ssh && chmod 700 /root/.ssh
   echo '<their public key>' >> /root/.ssh/authorized_keys && chmod 600 /root/.ssh/authorized_keys
   ```
4. Ask for the server's address and that login. Ask the human to connect once in **their own**
   terminal (`ssh <login>@<address>`), compare the host key fingerprint with the one in the provider
   panel if it shows one, and answer `yes`. Then check `ssh -o BatchMode=yes <login>@<address> true`.

If the login is `root`, follow "Running as root". Otherwise install as that user in `~/fetchling`.

### Commands that need sudo

As a normal user, check `sudo -n true` first. If it fails, sudo wants a password: don't run `sudo`
yourself (you can't type the password and it may hang). Give the human the exact command, they run it
in **their own** terminal (e.g. `ssh -t <login>@<address>`), and they tell you when it's done. For
setup that command is:
`sudo apt-get update && sudo apt-get install -y python3 python3-venv python3-pip ffmpeg aria2 curl unzip git`.
After it, `setup.sh` skips the system packages and needs no sudo.

### Running as root

If your commands run as `root` (common on a fresh VPS, whether you are on it or reach it over SSH),
don't run the bot as root. Explain and ask once (rule 5), then create a normal user without a password
and install as that user; `setup.sh` then skips the system packages because they are already there:
```sh
apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y git python3 python3-venv python3-pip ffmpeg aria2 curl unzip
id fetchling >/dev/null 2>&1 || useradd -m -s /bin/bash fetchling
runuser -u fetchling -- git clone https://github.com/Fetchlingg/fetchling.git /home/fetchling/fetchling
cd /home/fetchling/fetchling && runuser -u fetchling -- bash setup.sh
```
That replaces Step 2: go on with Step 3. There, `.env` is `/home/fetchling/fetchling/.env`. Step 4
has its own commands for this case.

## Step 2: Install

On the machine you chose, get the code and run setup. Explain first that setup installs system packages
(Python, ffmpeg, aria2, curl, unzip) and ask permission (rule 5). No `git`? On Windows download the
ZIP; on Linux it's part of the package command in "Commands that need sudo".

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
`setup.sh` only installs system packages when something is missing, so on a server that already has
`ffmpeg`, `curl`, `unzip` and Python with `venv` it changes nothing outside the bot folder. On older
systems (Ubuntu 22.04, Debian 12) it puts a private Python 3.13 in the bot folder (`.python/`); that is
expected. If it stops because packages are missing and there is no `sudo`, say what is missing and ask.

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
- **A server:** the human opens a **second** terminal window (this one is busy with you), connects to
  the server the way they normally do (for example `ssh fetchling@<address>`, or `ssh root@<address>`
  after "Running as root") and runs `nano <full path of .env>`; give them the exact command.
  Saving in nano: <kbd>Ctrl</kbd>+<kbd>O</kbd>, <kbd>Enter</kbd>, then <kbd>Ctrl</kbd>+<kbd>X</kbd>.
  (No `nano`? Check with `command -v nano`; offer to install it, or use `vi`.)

Then validate that file with a script that prints only OK / not OK per field:
- `BOT_TOKEN` looks like `<digits>:<35+ letters/digits/_/->`.
- `API_ID` is all digits. `API_HASH` is 32 hex characters.
- `OWNER_ID` is a positive whole number (not `0`) and **not** the bot's own id (the digits before
  `:` in the token).

If a field fails, name the field and ask them to fix it in the file. Leave everything else at its
defaults unless the human asks.

## Step 4: Start and check

Start the bot **once**, then look for the line `bot is up (yt-dlp <version>)` from that start.

**Windows**: double-click `run.bat` (or start it for them). It restarts the bot if it stops. Tell the
human: keep that window open and the PC awake; after a reboot, start `run.bat` again.

**Linux**: a foreground test in the bot folder, then the service. As a normal user:
```sh
timeout 60 .venv/bin/python -m bot     # exit status 124 after "bot is up" is the healthy result
sudo bash install-service.sh           # only if the test printed "bot is up"
```
As root (after "Running as root"), in `/home/fetchling/fetchling`:
```sh
runuser -u fetchling -- timeout 60 .venv/bin/python -m bot
bash install-service.sh                # runs the bot as the folder's owner, fetchling
```
`install-service.sh` needs root: if `sudo -n true` fails, the human runs it (see "Commands that need
sudo"). Then wait up to a minute for the service to log in (use `sudo` for `journalctl` if needed):
```sh
systemctl is-active fetchling          # expect: active
for i in $(seq 12); do journalctl -u fetchling --since "-3min" --no-pager | grep -q "bot is up" && echo UP && break; sleep 5; done
```

**Docker**:
```sh
docker compose up -d --build
docker compose logs --since 5m | grep -c "bot is up"   # expect: 1 or more (wait for the build)
```

If there's no `bot is up`, read the log yourself and use this table:

| Log says | Fix |
|---|---|
| `Missing required setting(s)` | A required value is empty in `.env`. |
| `Invalid setting: OWNER_ID` | Not a positive whole number. |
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

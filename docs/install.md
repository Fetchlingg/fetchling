# Install Fetchling

[← Docs](README.md)

Fetchling runs on your own Windows PC or on a Linux server. A PC works while it is switched on; a
small Linux server (Ubuntu or Debian) runs it 24/7.

## Prefer an AI assistant?

If you use an AI coding assistant that can run commands on your computer (for example Claude Code or
Codex), paste this to it and let it run commands:

```text
Install Fetchling for me: https://github.com/Fetchlingg/fetchling
Clone it and follow its AGENTS.md step by step. Ask me where the bot should run,
and never ask me to paste passwords or tokens into this chat.
```

It asks whether the bot should run on this computer, on a server you already use, or on a new server,
and it never needs your passwords in the chat. You still create the bot in Telegram yourself (step 1).

You can also start the assistant on the server itself and paste the same text; it then installs the
bot right there. Some assistants refuse full permissions when logged in as `root`; then approve its
commands as they come.

## 1. Get four values from Telegram

You'll paste these into a file called `.env`.

| Value | Where to get it |
|---|---|
| `BOT_TOKEN` | In Telegram, message [@BotFather](https://t.me/BotFather), send `/newbot`, follow the steps and copy the token. |
| `API_ID` and `API_HASH` | Log in at [my.telegram.org](https://my.telegram.org) → **API development tools** → create an app (any name) → copy `api_id` and `api_hash`. |
| `OWNER_ID` | Your own numeric Telegram user id. Message [@userinfobot](https://t.me/userinfobot) and copy the number. |

Keep the token and the hash secret. Anyone who has them can control your bot.

> [!TIP]
> Also send `/setinline` to @BotFather. Then the ↗️ **Share** button and typing `@yourbot link` in
> any chat work too.

<details>
<summary>Why does a bot need <code>API_ID</code> and <code>API_HASH</code>?</summary>

Bots normally talk to Telegram through the Bot API, which limits uploads to 50 MB. Fetchling uses
Telegram's own protocol (MTProto, through the Kurigram library) instead, so it can send files up to
2 GB. That protocol needs an app id and hash. They belong to your Telegram account, so keep them
private.
</details>

## 2a. Windows

1. Download this project (green **Code** button → **Download ZIP**) and unzip it, for example to
   `C:\Fetchling`.
2. Right-click `setup.ps1` → **Run with PowerShell**. It installs Python, ffmpeg, Deno and the
   YouTube helper, then opens `.env` in Notepad.
3. Fill in `BOT_TOKEN`, `API_ID`, `API_HASH` and `OWNER_ID`. Save and close Notepad.
4. Double-click `run.bat`. Leave the window open: the bot runs while it is open.

<details>
<summary>Windows blocks the script?</summary>

Open PowerShell in the Fetchling folder and run:

```powershell
powershell -ExecutionPolicy Bypass -File setup.ps1
```
</details>

## 2b. Linux server (Ubuntu / Debian)

```sh
git clone https://github.com/Fetchlingg/fetchling.git
cd fetchling
bash setup.sh                  # installs everything and creates .env
nano .env                      # fill in BOT_TOKEN, API_ID, API_HASH, OWNER_ID
./run.sh                       # test it, press Ctrl+C to stop
sudo bash install-service.sh   # run it in the background and start on boot
```

In `nano`, save with <kbd>Ctrl</kbd>+<kbd>O</kbd>, <kbd>Enter</kbd> and quit with
<kbd>Ctrl</kbd>+<kbd>X</kbd>.

- Logs: `journalctl -u fetchling -f`
- Restart: `sudo systemctl restart fetchling`

<details>
<summary>Office documents (Word, Excel, PowerPoint → PDF)</summary>

Install the service with `sudo bash install-service.sh --office`. It installs LibreOffice in a
locked-down sandbox. This is Linux only.
</details>

## 2c. Docker

Prefer containers? See **[Run Fetchling with Docker](docker.md)**.

## 3. Check that it works

Open your bot in Telegram, send `/start`, then send a video link. **A playable video in your chat
means everything works.** If something's wrong, the owner can send `/doctor` for a setup check, or
see [Troubleshooting](troubleshooting.md).

## Next steps

- Let friends use it: `/grant <their user id>` ([commands](commands.md)).
- YouTube or Instagram asking you to sign in? [Add your own cookies](cookies.md).
- Speech to text, proxies, groups and more: [Configuration](configuration.md).
- Keep it up to date: [Updating](updating.md).

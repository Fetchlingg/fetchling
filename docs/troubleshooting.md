# Troubleshooting

[← Docs](README.md)

If the bot replies at all, the owner can send `/doctor` for a quick setup check, and `/health` for
failing sites, cookies and disk space.

| Problem | Fix |
|---|---|
| The bot doesn't answer | Look in the window (Windows) or `journalctl -u fetchling -f` (Linux) for an error. Make sure `OWNER_ID` is **your** id, not the bot's. |
| "Missing required setting" | A value in `.env` is empty. Fill it in and start again. |
| "Sign in to confirm you're not a bot" | [Add your own cookies](cookies.md), or update with `/update`. |
| "… is a private bot" | You're not the owner. Send the user id it shows you to the owner. |
| Big files fail | Telegram's limit is 2 GB. Pick a lower quality, or use `/cut`. |
| Office conversions are missing | Linux only: `sudo bash install-service.sh --office`. |
| Downloads from one site suddenly break | Sites change often. Send `/update` first. |

Still stuck? Open a [bug report](https://github.com/Fetchlingg/fetchling/issues/new/choose) with the
error from `/logs`. Remove tokens, cookies and personal links first.

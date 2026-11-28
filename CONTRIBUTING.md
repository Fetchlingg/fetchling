# Contributing to Fetchling

Thanks for helping. Keep changes small and focused. One fix or one feature per pull request.

## Set up a dev copy

You need Python 3.12 or newer.

```sh
python -m venv .venv
.venv/bin/pip install -r requirements.txt pytest ruff==0.17.6
```

On Windows use `.venv\Scripts\` instead of `.venv/bin/`:

```powershell
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt pytest ruff==0.17.6
```

You do not need a real bot token to run the tests. Do not run a second copy against the same
`data/` folder as a running bot.

## Run the tests

```sh
.venv/bin/python -m pytest -q
.venv/bin/python -m ruff check bot tests tools
.venv/bin/python -m ruff format --check bot tests tools
```

Some tests need Linux (for example the Office converter sandbox). They are skipped on Windows.
If you add a feature, add a test for it. A bug fix should come with a test that would have failed before.

## Check translations

All user-visible text goes through `_()` or `_f()` in `bot/tg/i18n.py`. After you change a string:

```sh
.venv/bin/python tools/i18n_extract.py          # refresh bot/locales/_source.json
.venv/bin/python tools/i18n_extract.py --check  # report missing or stale entries
```

Update `bot/locales/nl.json` for new strings, then run `--check` again. We support English and
Dutch only. Do not add other languages.

## Keep the UI simple

- The default screens stay short. Put power-user options (codec, audio language, subtitle
  languages, and similar) behind the **Advanced** switch in `/settings`.
- A normal user should never have to open Advanced to send a link and get a file.
- Prefer one clear button over a menu tree.

## Never commit secrets or data

Do not commit any of these. They are already in `.gitignore`, but check your diff anyway:

- `.env`
- `cookies/` (except `README.txt`)
- `data/` (database, session, logs)
- `downloads/`
- `*.session`

Remove any private data posted in an issue. Revoke a leaked bot token through @BotFather.
If you expose a cookie file, end the affected browser sessions.

## Small pull requests

- Explain what changed and why in the pull request template.
- Do not mix refactoring with behaviour changes.
- Do not reformat files you did not otherwise touch.
- Keep commit messages plain, for example "Fix playlist title parsing".

## Reporting bugs and security problems

Use the issue templates for bugs and feature requests. For security problems, follow
[`SECURITY.md`](SECURITY.md) and report privately. Never open a public issue for a security bug.

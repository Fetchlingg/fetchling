## What changed

<!-- A short description. One fix or one feature per pull request. -->

## Why

<!-- The problem this solves. Link an issue if there is one. -->

## How I tested it

<!-- Commands you ran, what you tried in Telegram, and what you saw. -->

## Checklist

- [ ] Tests pass (`python -m pytest -q`)
- [ ] Ruff lint and format checks pass
- [ ] Translations checked (`python tools/i18n_extract.py --check`)
- [ ] No secrets or private data in the diff (no `.env`, cookies, `data/`, `downloads/`, `*.session`)
- [ ] User-visible strings go through `_()` / `_f()`, English and Dutch only
- [ ] Power-user options stay behind Advanced mode

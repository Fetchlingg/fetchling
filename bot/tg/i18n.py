"""Tiny translation layer.

Every user-visible English string is wrapped in ``_()``. The English text itself is the lookup key, and
``bot/locales/<lang>.json`` maps it to a translation. Placeholders use ``{name}`` and are filled *after*
translating (``_("Hi {name}").format(name=...)`` or ``_f("Hi {name}", name=...)``), so translators see one
stable template per message.

The active language lives in a ContextVar. ``Ctx.gate()`` sets it for every incoming update, and asyncio tasks
started from a handler inherit it, so code deep inside the pipeline just calls ``_()``. Background jobs that
talk to a specific user (subscriptions, resumed downloads) wrap their work in ``use_lang(code)``.

Which languages the bot offers is set with ``LANGUAGES`` in .env (default: en,nl). To add a language, copy
``bot/locales/nl.json`` to ``<code>.json``, translate the values, and add the code to LANG_NAMES below and to
``_KNOWN_LANGS`` in bot/config.py. A missing translation silently falls back to English, so a half-translated
catalog never breaks the bot.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import logging
from pathlib import Path
from typing import Any, Iterator

log = logging.getLogger(__name__)

DEFAULT_LANG = "en"
LOCALES_DIR = Path(__file__).resolve().parent.parent / "locales"

# Native names shown on the language picker.
LANG_NAMES: dict[str, str] = {
    "en": "🇬🇧 English",
    "nl": "🇳🇱 Nederlands",
}

_current: contextvars.ContextVar[str] = contextvars.ContextVar("lang", default=DEFAULT_LANG)
_catalogs: dict[str, dict[str, str]] = {}


def load_catalog(lang: str) -> dict[str, str]:
    """The translation dict for `lang` (empty for English or a missing/broken file). Cached."""
    if lang == DEFAULT_LANG:
        return {}
    if lang not in _catalogs:
        path = LOCALES_DIR / f"{lang}.json"
        data: dict[str, str] = {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                data = {str(k): str(v) for k, v in raw.items() if isinstance(v, str) and v.strip()}
        except FileNotFoundError:
            log.warning("no translation file for %r (%s)", lang, path)
        except (OSError, ValueError):
            log.warning("translation file for %r is unreadable", lang, exc_info=True)
        _catalogs[lang] = data
    return _catalogs[lang]


def current_lang() -> str:
    return _current.get()


def set_lang(lang: str | None) -> None:
    _current.set(lang or DEFAULT_LANG)


@contextlib.contextmanager
def use_lang(lang: str | None) -> Iterator[None]:
    token = _current.set(lang or DEFAULT_LANG)
    try:
        yield
    finally:
        _current.reset(token)


def _(text: str) -> str:
    """Translate `text` into the current language (English fallback)."""
    lang = _current.get()
    if lang == DEFAULT_LANG:
        return text
    return load_catalog(lang).get(text, text)


def _f(text: str, **kw: Any) -> str:
    """Translate, then fill ``{placeholders}``. A broken translation falls back to the English template."""
    out = _(text)
    try:
        return out.format(**kw)
    except (KeyError, IndexError, ValueError):
        log.warning("bad placeholders in %s translation of %r", _current.get(), text)
        return text.format(**kw)


def pick_lang(stored: str | None, telegram_code: str | None, allowed: tuple[str, ...]) -> str:
    """User's saved choice if still offered, else their Telegram app language if offered, else the first one."""
    if stored and stored in allowed:
        return stored
    code = (telegram_code or "").lower().split("-")[0]
    if code in allowed:
        return code
    return allowed[0] if allowed else DEFAULT_LANG

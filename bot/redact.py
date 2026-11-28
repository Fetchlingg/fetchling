"""Keep what people download out of logs and alerts: every URL is cut down to its site."""

from __future__ import annotations

import logging
import re

_URL = re.compile(r"\b(https?://)([^/\s?#<>\"']+)[^\s<>\"']*", re.I)


def redact_urls(text: str) -> str:
    """'https://www.youtube.com/watch?v=abc' -> 'https://www.youtube.com/…' (credentials in the host part dropped)."""
    return _URL.sub(lambda m: m.group(1) + m.group(2).rsplit("@", 1)[-1] + "/…", text)


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact_urls(super().format(record))

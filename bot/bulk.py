"""Collect many links from one message or a .txt file."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

_URL_RE = re.compile(r"""https?://[^\s<>"']+""", re.I)
_TRAILING = """).,;:!?]}>'\""""


def links_from_text(text: str, *, limit: int = 50) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for m in _URL_RE.finditer(text):
        url = m.group(0)
        # Strip trailing punctuation, but keep a ")" that closes a "(" inside the URL.
        while url and url[-1] in _TRAILING:
            if url[-1] == ")" and url.count("(") >= url.count(")"):
                break
            url = url[:-1]
        parts = urlsplit(url)
        if not parts.hostname:
            continue
        key = url.replace(parts.netloc, parts.netloc.lower(), 1)
        if key in seen:
            continue
        seen.add(key)
        out.append(url)
        if len(out) >= limit:
            break
    return out


def links_from_file(data: bytes, *, limit: int = 50, max_bytes: int = 512 * 1024) -> list[str]:
    if len(data) > max_bytes:
        raise ValueError("file too large")
    return links_from_text(data.decode("utf-8", errors="replace"), limit=limit)

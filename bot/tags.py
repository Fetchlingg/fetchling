"""Hashtag extraction and formatting helpers."""

from __future__ import annotations

import re

# Hashtag: '#' + 1..32 Unicode letters/digits/underscore, preceded by start or whitespace.
TAG_RE: re.Pattern[str] = re.compile(r"(?<!\S)#(\w{1,32})(?!\w)")


def split_tags(text: str, *, limit: int = 10) -> tuple[str, list[str]]:
    """Strip hashtags from *text* and return ``(cleaned_text, tags)``.

    Tags are lowercased without ``'#'``, deduplicated preserving order, and capped at *limit*.
    URLs (including ``#fragment``) and mid-word ``#`` anchors are left intact.
    """
    seen: set[str] = set()
    tags: list[str] = []

    def _collect(match: re.Match[str]) -> str:
        tag = match.group(1).lower()
        if tag not in seen and len(tags) < limit:
            seen.add(tag)
            tags.append(tag)
        return ""

    cleaned = " ".join(TAG_RE.sub(_collect, text).split())
    return cleaned, tags


_TAG_LINE = re.compile(r"\n(?:#\w{1,32})(?: #\w{1,32})*\s*$")


def strip_tag_line(caption: str) -> str:
    """Remove the #tags line a person's own tags added under a caption (captions in the shared cache must
    never carry one person's tags to someone else)."""
    return _TAG_LINE.sub("", caption or "")


def format_tags(tags: list[str]) -> str:
    """Format tag names (without ``'#'``) as ``'#a #b'``, or ``''`` when empty."""
    return " ".join(f"#{tag}" for tag in tags)

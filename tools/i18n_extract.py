"""Collect every translatable string (_("..."), _f("..."), N_("...")) from bot/ into a JSON list.

    python tools/i18n_extract.py              -> writes bot/locales/_source.json (sorted English strings)
    python tools/i18n_extract.py --check      -> reports missing / stale / broken entries in every catalog

A catalog bot/locales/<lang>.json maps the English text to its translation. Missing entries simply fall
back to English, so a half-translated catalog is safe.
"""

from __future__ import annotations

import ast
import io
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "bot"
LOCALES = SRC / "locales"
MARKERS = {"_", "_f", "N_"}
PLACEHOLDER = re.compile(r"\{(\w*)\}")
TAG = re.compile(r"</?\w+[^>]*>")


def _name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def extract() -> list[str]:
    found: set[str] = set()
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and _name(node.func) in MARKERS
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                text = node.args[0].value
                if text.strip():
                    found.add(text)
    return sorted(found)


def problems(src: str, dst: str) -> list[str]:
    out = []
    if sorted(PLACEHOLDER.findall(src)) != sorted(PLACEHOLDER.findall(dst)):
        out.append("placeholders differ")
    if sorted(TAG.findall(src)) != sorted(TAG.findall(dst)):
        out.append("HTML tags differ")
    return out


def check() -> int:
    source = set(extract())
    bad = 0
    for cat in sorted(LOCALES.glob("*.json")):
        if cat.name.startswith("_"):
            continue
        data = json.loads(cat.read_text(encoding="utf-8"))
        missing = source - set(data)
        stale = set(data) - source
        broken = {k: problems(k, v) for k, v in data.items() if k in source and problems(k, v)}
        empty = [k for k, v in data.items() if not str(v).strip()]
        print(
            f"{cat.name}: {len(data)} entries, {len(missing)} missing, {len(stale)} stale, "
            f"{len(broken)} broken, {len(empty)} empty"
        )
        for k, why in list(broken.items())[:20]:
            print(f"   broken ({', '.join(why)}): {k[:80]!r}")
        for k in list(missing)[:10]:
            print(f"   missing: {k[:80]!r}")
        bad += len(broken) + len(empty)
    return 1 if bad else 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "buffer"):  # Windows consoles are cp1252: the strings are full of emoji
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    if "--check" in sys.argv:
        sys.exit(check())
    strings = extract()
    LOCALES.mkdir(exist_ok=True)
    (LOCALES / "_source.json").write_text(
        json.dumps(strings, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n"
    )
    print(f"{len(strings)} strings -> {LOCALES / '_source.json'}")

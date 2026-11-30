"""Cookie handling: merge any number of user-supplied cookie exports into one Netscape file.

Accepted inputs (any filename inside ``cookies_dir``):
  * Netscape ``.txt`` (also whitespace-mangled pastes: tabs turned into spaces, missing header, CRLF)
  * Cookie-Editor / EditThisCookie JSON exports (``[...]`` or ``{"cookies": [...]}``)

The merged file lives in ``data_dir/cookies_merged.txt``.  yt-dlp writes cookies back to its cookie
file on close, so every job gets its own private copy (``job_cookiefile``).

Pure stdlib, thread-safe.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

HEADER = "# Netscape HTTP Cookie File"
HTTPONLY = "#HttpOnly_"
MAX_UPLOAD_BYTES = 5 * 1024 * 1024
_SECOND_LEVEL = {"co", "com", "org", "net", "gov", "ac", "edu", "or", "ne", "go"}


@dataclass(frozen=True)
class Cookie:
    domain: str  # without HttpOnly prefix, with leading dot iff include_subdomains
    include_subdomains: bool
    path: str
    secure: bool
    expires: int  # 0 = session
    name: str
    value: str
    http_only: bool = False

    def key(self) -> tuple[str, str, str]:
        return (self.domain.lstrip(".").lower(), self.path, self.name)

    def line(self) -> str:
        dom = (HTTPONLY if self.http_only else "") + self.domain
        return "\t".join(
            (
                dom,
                "TRUE" if self.include_subdomains else "FALSE",
                self.path,
                "TRUE" if self.secure else "FALSE",
                str(self.expires),
                self.name,
                self.value,
            )
        )


def _to_int(v) -> int | None:
    try:
        if isinstance(v, bool):
            return None
        return int(float(v))
    except (TypeError, ValueError, OverflowError):
        return None


def _truthy(v: str) -> bool | None:
    s = v.strip().upper()
    if s in ("TRUE", "1"):
        return True
    if s in ("FALSE", "0"):
        return False
    return None


def _make_cookie(
    domain: str, sub: bool | None, path: str, secure: bool, expires: int, name: str, value: str, http_only: bool
) -> Cookie | None:
    # Netscape fields must fit on one tab-separated row and encode as UTF-8.
    if any(
        not isinstance(field, str) or re.search(r"[\t\r\n\ud800-\udfff]", field)
        for field in (domain, path, name, value)
    ):
        return None
    domain = domain.strip()
    if domain.startswith(HTTPONLY):
        domain = domain[len(HTTPONLY) :]
        http_only = True
    if not domain or not name:
        return None
    if sub is None:
        sub = domain.startswith(".")
    # MozillaCookieJar requires the flag to agree with the leading dot
    if sub and not domain.startswith("."):
        domain = "." + domain
    elif not sub and domain.startswith("."):
        domain = domain.lstrip(".")
    return Cookie(domain, sub, path or "/", secure, max(expires, 0), name, value, http_only)


# ----------------------------------------------------------------------------- parsers
def parse_netscape(text: str) -> list[Cookie]:
    out: list[Cookie] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw.strip("﻿ \t")
        if not line:
            continue
        http_only = False
        if line.startswith(HTTPONLY):
            http_only = True
            line = line[len(HTTPONLY) :]
        elif line.startswith("#"):
            continue
        # proper tabs first; otherwise (mangled paste) split on any whitespace
        parts = line.split("\t")
        if len(parts) < 6:
            parts = line.split(None, 6)
        if len(parts) == 6:  # empty value
            parts.append("")
        if len(parts) != 7:
            continue
        domain, flag, path, secure, expiry, name, value = (p.strip() for p in parts)
        sub = _truthy(flag)
        sec = _truthy(secure)
        exp = _to_int(expiry) if expiry else 0
        if sub is None or sec is None or exp is None or not path.startswith("/"):
            continue
        c = _make_cookie(domain, sub, path, sec, exp, name, value, http_only)
        if c:
            out.append(c)
    return out


def parse_json(text: str) -> list[Cookie]:
    data = json.loads(text.lstrip("﻿"))
    if isinstance(data, dict):
        data = data.get("cookies", [])
    if not isinstance(data, list):
        raise ValueError("JSON must be a list of cookies or an object with a 'cookies' list")
    out: list[Cookie] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        domain = item.get("domain", "")
        if domain == "":
            domain = item.get("host", "")
        host_only = item.get("hostOnly")
        sub: bool | None
        if host_only is True:
            sub = False
        elif host_only is False:
            sub = True
        else:
            sub = None
        session = bool(item.get("session"))
        exp = _to_int(item.get("expirationDate", item.get("expires", item.get("expiry"))))
        if session or exp is None or exp < 0:
            exp = 0
        c = _make_cookie(
            domain,
            sub,
            item.get("path", "/"),
            bool(item.get("secure")),
            exp,
            item.get("name"),
            item.get("value", ""),
            bool(item.get("httpOnly")),
        )
        if c:
            out.append(c)
    return out


def parse_any(data: bytes | str) -> list[Cookie]:
    if isinstance(data, bytes):
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("latin-1")
    else:
        text = data
    stripped = text.lstrip("﻿ \t\r\n")
    if stripped[:1] in ("[", "{"):
        return parse_json(text)
    return parse_netscape(text)


def _root_domain(domain: str) -> str:
    labels = domain.lstrip(".").lower().split(".")
    if len(labels) <= 2:
        return ".".join(labels)
    if len(labels[-1]) == 2 and labels[-2] in _SECOND_LEVEL:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


# ----------------------------------------------------------------------------- manager
class CookieManager:
    def __init__(self, cookies_dir: Path, data_dir: Path):
        self.cookies_dir = Path(cookies_dir)
        self.data_dir = Path(data_dir)
        self.merged_path = self.data_dir / "cookies_merged.txt"
        self.cookies_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._sig: tuple | None = None
        self._by_file: dict[str, list[Cookie]] = {}
        self._count = 0

    # -- source scanning
    def _scan(self) -> tuple:
        items = []
        try:
            with os.scandir(self.cookies_dir) as it:
                for e in it:
                    low = e.name.lower()
                    if not (low.endswith(".txt") or low.endswith(".json")) or low.startswith("readme"):
                        continue
                    try:
                        if not e.is_file():
                            continue
                        st = e.stat()
                    except OSError:
                        log.warning("cookie file %s ignored: could not inspect file", e.name)
                        continue
                    items.append((e.name, st.st_mtime_ns, st.st_size))
        except FileNotFoundError:
            pass
        items.sort()
        return tuple(items)

    def refresh(self) -> bool:
        """Re-merge when source files changed. Returns True if the merged file was rewritten."""
        with self._lock:
            sig = self._scan()
            # unchanged sources: nothing to do (also when they held no usable cookies and no merged file exists)
            if sig == self._sig and (self.merged_path.exists() or not self._count):
                return False
            by_file: dict[str, list[Cookie]] = {}
            merged: dict[tuple[str, str, str], str] = {}
            # oldest first so that newer files win on duplicates
            for name, _mt, _sz in sorted(sig, key=lambda t: (t[1], t[0])):
                try:
                    with (self.cookies_dir / name).open("rb") as source:
                        data = source.read(MAX_UPLOAD_BYTES + 1)
                    if len(data) > MAX_UPLOAD_BYTES:
                        log.warning("cookie file %s ignored: file is too large", name)
                        continue
                    cookies = parse_any(data)
                    lines_by_key = {c.key(): c.line() for c in cookies}
                except Exception:  # noqa: BLE001 - never break a job because of a bad cookie file
                    log.warning("cookie file %s ignored: could not read or parse cookies", name)
                    continue
                if cookies:
                    by_file[name] = cookies
                    merged.update(lines_by_key)
                else:
                    log.warning("cookie file %s contains no usable cookies", name)
            if merged:
                lines = [HEADER, "# Generated by Fetchling, do not edit", ""]
                lines.extend(merged.values())
                tmp = self.merged_path.with_suffix(".tmp")
                tmp.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
                os.replace(tmp, self.merged_path)
            else:
                try:
                    self.merged_path.unlink()
                except FileNotFoundError:
                    pass
            self._by_file = by_file
            self._count = len(merged)
            self._sig = sig
            log.info("cookies re-merged: %d cookies from %d file(s)", len(merged), len(by_file))
            return True

    def job_cookiefile(self, job_dir: Path) -> Path | None:
        with self._lock:
            self.refresh()
            if not self._count or not self.merged_path.exists():
                return None
            job_dir = Path(job_dir)
            job_dir.mkdir(parents=True, exist_ok=True)
            dst = job_dir / "cookies.txt"
            shutil.copyfile(self.merged_path, dst)
            return dst

    def status(self) -> list[dict]:
        with self._lock:
            self.refresh()
            groups: dict[tuple[str, str], list[int]] = {}
            for fname, cookies in self._by_file.items():
                for c in cookies:
                    groups.setdefault((_root_domain(c.domain), fname), []).append(c.expires)
            out = []
            for (dom, fname), exps in sorted(groups.items()):
                real = [e for e in exps if e > 0]
                out.append(
                    {
                        "domain": dom,
                        "count": len(exps),
                        "expires": min(real) if real else None,
                        "latest": max(real) if real else None,
                        "file": fname,
                    }
                )
            return out

    def has_cookies_for(self, domain_suffix: str) -> bool:
        suffix = domain_suffix.lstrip(".").lower()
        with self._lock:
            self.refresh()
            for cookies in self._by_file.values():
                for c in cookies:
                    d = c.domain.lstrip(".").lower()
                    if d == suffix or d.endswith("." + suffix):
                        return True
        return False

    def save_upload(self, filename: str, data: bytes) -> str:
        if not data:
            raise ValueError("file is empty")
        if len(data) > MAX_UPLOAD_BYTES:
            raise ValueError("file is too large")
        try:
            cookies = parse_any(data)
        except json.JSONDecodeError as e:
            raise ValueError(f"invalid JSON: {e.msg}") from None
        except ValueError as e:
            raise ValueError(str(e)) from None
        if not cookies:
            raise ValueError("no cookies found (expected Netscape cookies.txt or Cookie-Editor JSON)")
        base = os.path.basename(filename.replace("\\", "/")) or "cookies"
        stem = re.sub(r"[^A-Za-z0-9._-]+", "_", os.path.splitext(base)[0]).strip("._") or "cookies"
        if stem.lower().startswith("readme"):  # never replace the instructions file
            stem = "cookies_" + stem
        head = data.lstrip(b"\xef\xbb\xbf \t\r\n")[:1]
        ext = ".json" if head in (b"[", b"{") else ".txt"
        target = self.cookies_dir / (stem + ext)
        with self._lock:
            tmp = target.with_name(target.name + ".part")
            tmp.write_bytes(data)
            os.replace(tmp, target)
            self.refresh()
        by_root: dict[str, int] = {}
        for c in cookies:
            r = _root_domain(c.domain)
            by_root[r] = by_root.get(r, 0) + 1
        top = ", ".join(f"{d} ({n})" for d, n in sorted(by_root.items(), key=lambda kv: -kv[1])[:8])
        return f"Saved {target.name}: {len(cookies)} cookies - {top}"

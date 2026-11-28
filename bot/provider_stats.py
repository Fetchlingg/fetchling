"""Small, thread-safe per-process fallback counters; no URLs or credentials."""

import logging
import threading
import time

log = logging.getLogger(__name__)
_LOCK = threading.Lock()
_COUNTS: dict[str, dict[str, int]] = {}


def record(provider: str, stage: str, ok: bool, started: float | None = None) -> None:
    key = stage + ("_ok" if ok else "_fail")
    with _LOCK:
        counts = _COUNTS.setdefault(provider, {})
        counts[key] = counts.get(key, 0) + 1
    log.info(
        "provider: %s stage=%s result=%s elapsed=%.3fs",
        provider,
        stage,
        "ok" if ok else "fail",
        time.monotonic() - started if started is not None else 0,
    )


def snapshot() -> dict[str, dict[str, int]]:
    with _LOCK:
        return {name: dict(counts) for name, counts in sorted(_COUNTS.items())}

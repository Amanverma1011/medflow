"""Sliding-window limits, kept in the memory of this process.

With more than one backend process each has its own counters. Move them to Redis before scaling out.
"""
import time
from collections import deque
from threading import Lock

from fastapi import Request

from app.core.errors import AppError
from app.core.network import client_ip

SWEEP_EVERY = 1000  # remove expired entries after this many hits, so the memory stays bounded
_hits: dict[str, tuple[deque[float], int]] = {}
_lock = Lock()
_since_sweep = 0


def _sweep(now: float) -> None:
    for key in [k for k, (hits, window) in _hits.items() if not hits or now - hits[-1] > window]:
        del _hits[key]


def _recent(key: str, window_seconds: int, now: float) -> deque[float]:
    hits = _hits.setdefault(key, (deque(), window_seconds))[0]
    while hits and now - hits[0] > window_seconds:
        hits.popleft()
    return hits


def check(key: str, limit: int, window_seconds: int, count: bool = False) -> None:
    global _since_sweep
    with _lock:
        now = time.monotonic()
        if count:
            _since_sweep += 1
            if _since_sweep >= SWEEP_EVERY:
                _since_sweep = 0
                _sweep(now)
        hits = _recent(key, window_seconds, now)
        if len(hits) >= limit:
            retry = int(window_seconds - (now - hits[0])) + 1
            raise AppError(429, "Too many requests. Please slow down and try again shortly.",
                           headers={"Retry-After": str(retry)})
        if count:
            hits.append(now)


def hit(key: str, limit: int, window_seconds: int) -> None:
    check(key, limit, window_seconds, count=True)


def record(key: str, window_seconds: int) -> None:
    """Count without refusing, for events that are only known afterwards, such as a wrong password."""
    with _lock:
        now = time.monotonic()
        _recent(key, window_seconds, now).append(now)


def rate_limit(bucket: str, limit: int, window_seconds: int):
    """Dependency: at most `limit` requests per visitor address."""

    def dependency(request: Request) -> None:
        hit(f"{bucket}:{client_ip(request)}", limit, window_seconds)

    return dependency


def reset() -> None:
    global _since_sweep
    with _lock:
        _hits.clear()
        _since_sweep = 0

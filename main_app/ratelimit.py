"""Small in-memory sliding-window limiter. Fine for one server process (our setup); resets on restart."""
import threading
import time
from collections import defaultdict, deque

from fastapi import HTTPException, status

_lock = threading.Lock()
_hits = defaultdict(deque)


def _prune(q: deque, window: float, now: float) -> None:
    while q and now - q[0] > window:
        q.popleft()


def count(key: str, window: float) -> int:
    now = time.monotonic()
    with _lock:
        q = _hits[key]
        _prune(q, window, now)
        return len(q)


def record(key: str) -> None:
    with _lock:
        _hits[key].append(time.monotonic())
        if len(_hits) > 20000:  # drop idle keys so memory stays bounded
            cutoff = time.monotonic() - 3600
            for k in [k for k, q in _hits.items() if not q or q[-1] < cutoff]:
                del _hits[k]


def clear(key: str) -> None:
    with _lock:
        _hits.pop(key, None)


def limit(key: str, max_hits: int, window: float, message: str) -> None:
    """Count one hit for the key; raise 429 when it is over the limit."""
    if count(key, window) >= max_hits:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=message)
    record(key)

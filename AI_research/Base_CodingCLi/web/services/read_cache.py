"""Short-lived, revision-keyed in-process cache for expensive read-only list endpoints."""
from __future__ import annotations

import glob
import os
import threading
import time
from collections.abc import Callable
from typing import Any, TypeVar

from core.video import store

T = TypeVar("T")

_lock = threading.Lock()
_entries: dict[str, dict[Any, tuple[float, Any]]] = {}
_inflight: dict[tuple[str, Any], tuple[threading.Event, list]] = {}
_generations: dict[str, int] = {}
_global_gen = 0
_MAX_KEYS_PER_NAMESPACE = 16


def _stat_pair(path: str) -> tuple[int, int]:
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return (0, 0)


def state_revision(state_dir: str) -> tuple:
    """Fast (~0.1 ms) composite revision of video.db and platform SQLite stores."""
    vrev = store.db_revision()
    db_files = [
        os.path.join(state_dir, "platforms.db"),
        os.path.join(state_dir, "douyin.db"),
        *sorted(glob.glob(os.path.join(state_dir, "platforms", "*", "queue.db"))),
    ]
    extra = tuple((_stat_pair(p), _stat_pair(p + "-wal")) for p in db_files)
    return (vrev, extra)


def cached(namespace: str, key: Any, ttl_seconds: float, compute: Callable[[], T]) -> T:
    flight_key = (namespace, key)
    while True:
        now = time.monotonic()
        with _lock:
            bucket = _entries.get(namespace)
            if bucket and key in bucket:
                expires_at, value = bucket[key]
                if now < expires_at:
                    return value
            existing = _inflight.get(flight_key)
            if existing is None:
                event = threading.Event()
                slot: list = []
                _inflight[flight_key] = (event, slot)
                start_gen = (_global_gen, _generations.get(namespace, 0))
                is_leader = True
            else:
                event, slot = existing
                is_leader = False
        if not is_leader:
            event.wait()
            if slot:
                ok, payload = slot[0]
                if ok:
                    return payload
                raise payload
            continue
        try:
            value = compute()
        except BaseException as exc:
            slot.append((False, exc))
            with _lock:
                _inflight.pop(flight_key, None)
            event.set()
            raise
        slot.append((True, value))
        with _lock:
            _inflight.pop(flight_key, None)
            if (_global_gen, _generations.get(namespace, 0)) == start_gen:
                bucket = _entries.setdefault(namespace, {})
                bucket[key] = (time.monotonic() + ttl_seconds, value)
                if len(bucket) > _MAX_KEYS_PER_NAMESPACE:
                    oldest = next(iter(bucket))
                    bucket.pop(oldest, None)
        event.set()
        return value


def invalidate(namespace: str | None = None) -> None:
    global _global_gen
    with _lock:
        if namespace is None:
            _entries.clear()
            _global_gen += 1
        else:
            _entries.pop(namespace, None)
            _generations[namespace] = _generations.get(namespace, 0) + 1

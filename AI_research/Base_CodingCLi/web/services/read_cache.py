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
_entries: dict[str, dict[Any, tuple[float, float, Any]]] = {}
_inflight: dict[tuple[str, Any], tuple[threading.Event, list]] = {}
_refreshing: set[tuple[str, Any]] = set()
_generations: dict[str, int] = {}
_global_gen = 0
_MAX_KEYS_PER_NAMESPACE = 32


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


def _store_entry(namespace: str, key: Any, value: Any, ttl_seconds: float, stale_seconds: float, start_gen: tuple[int, int]) -> None:
    now = time.monotonic()
    expires_at = now + ttl_seconds
    stale_until = expires_at + max(0.0, stale_seconds)
    with _lock:
        if (_global_gen, _generations.get(namespace, 0)) == start_gen:
            bucket = _entries.setdefault(namespace, {})
            bucket[key] = (expires_at, stale_until, value)
            if len(bucket) > _MAX_KEYS_PER_NAMESPACE:
                oldest = next(iter(bucket))
                bucket.pop(oldest, None)


def _trigger_bg_refresh(namespace: str, key: Any, ttl_seconds: float, stale_seconds: float,
                        compute: Callable[[], T], start_gen: tuple[int, int]) -> None:
    flight_key = (namespace, key)
    with _lock:
        if flight_key in _refreshing or flight_key in _inflight:
            return
        _refreshing.add(flight_key)

    def _run() -> None:
        try:
            value = compute()
            _store_entry(namespace, key, value, ttl_seconds, stale_seconds, start_gen)
        except BaseException:  # noqa: BLE001 - background refresh must never crash the thread
            pass
        finally:
            with _lock:
                _refreshing.discard(flight_key)

    threading.Thread(target=_run, name=f"rc-refresh-{namespace}", daemon=True).start()


def cached(namespace: str, key: Any, ttl_seconds: float, compute: Callable[[], T], *, stale_seconds: float = 0.0) -> T:
    flight_key = (namespace, key)
    while True:
        now = time.monotonic()
        stale_hit = None
        stale_gen = None
        with _lock:
            bucket = _entries.get(namespace)
            if bucket and key in bucket:
                expires_at, stale_until, value = bucket[key]
                if now < expires_at:
                    return value
                if stale_seconds > 0.0 and now < stale_until:
                    stale_hit = value
                    stale_gen = (_global_gen, _generations.get(namespace, 0))
            if stale_hit is None:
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
        if stale_hit is not None:
            _trigger_bg_refresh(namespace, key, ttl_seconds, stale_seconds, compute, stale_gen)
            return stale_hit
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
        _store_entry(namespace, key, value, ttl_seconds, stale_seconds, start_gen)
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

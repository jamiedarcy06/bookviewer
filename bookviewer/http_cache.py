"""Shared conditional-HTTP cache for bookie clients whose API sends real
freshness headers -- `Cache-Control: max-age=N` plus `Last-Modified`/`ETag` --
that were LIVE-VERIFIED to track actual odds movement.

This is the pattern pointsbet.py proved out first (see its module docstring, the
original); this module is that logic factored out so a second book can reuse it
in a few lines. Read pointsbet's docstring for the full reasoning; the load-
bearing points:

  * The verification is not optional. A cache is only safe here when the
    server's `max-age` genuinely reflects how fast the odds change. That is true
    for pointsbet (6s event / 25s board, verified) and betr (10-20s tiered
    windows, verified in docs/betr.txt) -- and emphatically NOT for a CDN whose
    `max-age` outlives the odds (Pinnacle quotes `max-age=905` on live markets;
    honouring that would paint 15-minute-stale sharp prices and fabricate arbs).
    Point this at an API only after confirming its `max-age` tracks the board.

  * Only the fresh-window tier reduces request COUNT. Within a response's own
    `max-age`, the cached parse is served with NO network request at all -- this
    is what lets a 15s poll skip a call still inside its server-stated window.
    Once stale, revalidation still costs a round trip: it rides
    If-None-Match/If-Modified-Since and an unchanged board comes back as a 0-byte
    `304`, reusing the cached body (saves bandwidth/origin load, not count). A
    pure per-request-count limit is therefore only helped by the fresh window,
    never by the 304.

Keyed per (url, params) and lock-guarded: one client instance is shared by a
sport's poll and scan threads (see web/datastore.py), so the cache dict is
written from several threads. The lock is held only across the small dict
read/write, never across the network call.

The cached parse is handed back BY REFERENCE. Callers here only ever read it
(they build fresh NormalizedEvent/PropCategory objects off it), so the shared
instance is safe and a defensive copy of a ~100 KB payload is avoided.
"""
from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

_MAX_AGE_RE = re.compile(r"max-age\s*=\s*(\d+)", re.IGNORECASE)


def parse_max_age(cache_control: str | None) -> float:
    """Seconds of freshness from a `Cache-Control` header's `max-age`, or 0.0 if
    the header is absent or names no max-age (in which case the cache keeps no
    fresh window and always revalidates -- still cheap, since revalidation is a
    304). `private`/`no-cache`/`no-store` all lack a max-age and so read as 0.0,
    which is the correct, safe behaviour: never serve them without asking."""
    if not cache_control:
        return 0.0
    match = _MAX_AGE_RE.search(cache_control)
    return float(match.group(1)) if match else 0.0


@dataclass
class _CacheEntry:
    """One URL's cached response: the parsed body plus what's needed to decide,
    without a network call, whether it's still fresh (`stored_at`/`max_age`) and,
    once stale, how to revalidate it cheaply (`last_modified`/`etag`). `stored_at`
    is a `time.monotonic()` stamp."""
    payload: Any
    stored_at: float
    max_age: float
    last_modified: str | None
    etag: str | None


class ConditionalGetCache:
    """A per-URL cache that serves fresh entries with no request and revalidates
    stale ones with a conditional GET (see the module docstring). One instance
    per client, shared by that client's threads.

    Usage: the client supplies a `do_request(conditional_headers)` closure that
    performs the actual GET -- merging in the given conditional headers, choosing
    the session (so a client that rotates sessions per thread stays compatible),
    and returning the raw response WITHOUT calling raise_for_status (this class
    inspects the status to handle 304 before raising). The closure is invoked at
    most once on a fresh-window hit (zero times), and once or twice otherwise (a
    second time only if a racing thread evicted the entry between the 304 and our
    reuse of it)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[Any, _CacheEntry] = {}

    def get(self, cache_key: Any, do_request: Callable[[dict], Any]) -> Any:
        """Return the parsed JSON for `cache_key`, from cache when fresh and from
        the network (conditionally) otherwise. `cache_key` is any hashable
        identity for the URL+params (the caller builds it, since only the caller
        knows which params are significant)."""
        with self._lock:
            entry = self._entries.get(cache_key)
            if entry is not None and (time.monotonic() - entry.stored_at) < entry.max_age:
                return entry.payload  # still fresh -- no request leaves the process
            validators = (entry.last_modified, entry.etag) if entry is not None else (None, None)

        conditional: dict[str, str] = {}
        if validators[0]:
            conditional["If-Modified-Since"] = validators[0]
        if validators[1]:
            conditional["If-None-Match"] = validators[1]

        response = do_request(conditional)
        if response.status_code == 304:
            # Unchanged: slide the freshness window forward (re-reading max-age
            # from the 304's own headers) and reuse the cached body. If the entry
            # vanished under us, fall through to an unconditional refetch.
            with self._lock:
                entry = self._entries.get(cache_key)
                if entry is not None:
                    entry.stored_at = time.monotonic()
                    entry.max_age = parse_max_age(response.headers.get("Cache-Control")) or entry.max_age
                    return entry.payload
            response = do_request({})

        response.raise_for_status()
        payload = response.json()
        with self._lock:
            self._entries[cache_key] = _CacheEntry(
                payload=payload,
                stored_at=time.monotonic(),
                max_age=parse_max_age(response.headers.get("Cache-Control")),
                last_modified=response.headers.get("Last-Modified"),
                etag=response.headers.get("ETag"),
            )
        return payload

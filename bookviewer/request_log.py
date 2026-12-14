"""Cross-bookie HTTP request logging.

Every bookie client's Session gets wrapped by instrument_session() below, so
every request it makes is timed and counted -- without touching each
client's individual _get/_post call sites (there are ~40 of them across
bookies/, on top of a mix of requests.Session and curl_cffi.requests.Session).
Both libraries route .get()/.post()/etc through self.request(), which is the
one place worth patching per session instance.

Three things this buys:

  - A per-bookie rolling request-rate counter, so a 429 log line reads
    "23 req/60s" instead of a bare error -- that's the number needed to tune
    a bookie's poll_interval_seconds (or fetch_all_props batching) down to a
    rate that stops tripping the limit. Caught live: PlayUp event_market_group
    fetches 429ing under the per-match detail-tab sweep.
  - A reactive rate-limit cooldown (see the cooldown section below): once a
    bookie answers 429, every request to it is parked for a short spell
    instead of continuing to fire -- which is what turns a brief throttle
    into a sustained ban. Universal across all bookies precisely because
    every one of them routes through this one wrapper.
  - Optional full request tracing (BOOKVIEWER_LOG_REQUESTS=1) for when the
    rate counter alone isn't enough to see what's happening.

Nothing is configured by default (this app never calls logging.basicConfig),
so as with every other logger here, a 429/5xx still reaches the terminal via
Python's zero-config "warnings and above go to stderr" behaviour; successful
requests only show up once BOOKVIEWER_LOG_REQUESTS=1 is set (or a handler at
DEBUG is attached), so a healthy board doesn't spam the console.
"""
from __future__ import annotations

import contextvars
import json
import logging
import os
import threading
import time
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Iterator
from urllib.parse import urlencode

_log = logging.getLogger("bookviewer.requests")

_VERBOSE = os.environ.get("BOOKVIEWER_LOG_REQUESTS") == "1"
_WINDOW_SECONDS = 60.0

# One deque of request timestamps per bookie. Each bookie polls/scans on its
# own thread (see web/datastore.py's _Poller/_Scanner), so this dict is written
# from multiple threads; deque.append/popleft are individually atomic under the
# GIL and every bookie only ever touches its own deque, so no lock is needed.
_history: dict[str, deque] = {}

# -- reactive rate-limit cooldown ----------------------------------------------
#
# When a bookie's server answers 429 (its way of saying "you're over the rate"),
# we park EVERY request to that bookie for a short cooldown instead of continuing
# to fire. Firing straight through a 429 is what turns a brief throttle into a
# sustained ban -- caught live: palmerbet answered a burst of per-match
# detail-tab calls with 429 + Retry-After=79398 (~22h), and because both the
# bulk board sweep and the open detail sheet kept polling it every 15s, we held
# our own rate tripped instead of letting it drain.
#
# Keyed by bookie NAME, so the two DataStore instances (tennis + mlb) that each
# build their own client/session for the same bookie share one cooldown -- they
# share the server's rate budget too. The dict is written from many worker
# threads; float writes/reads are atomic under the GIL and a slightly racy
# read-then-write here only ever means one extra probe request, never a crash,
# so it stays lock-free like _history.
#
# We honour the server's Retry-After but CAP it. The limit is volume-based, not
# a hard IP ban (verified live: a single manual browser request from the same IP
# loaded fine while our client was 429'd), so once our rate drops the throttle
# clears well before a punitive Retry-After elapses. Capping means we pause, let
# the window drain, then probe again on the next tick -- re-parking only if it
# 429s again -- rather than sidelining a book for hours on its say-so. Books
# differ in how generous their limits are; the default policy is reactive so a
# generous book that never 429s never cools down, and a book that needs a
# different cap/floor can pass overrides to instrument_session (see below).
_COOLDOWN_STATUSES = frozenset({429})
# 429 with no (or unparseable) Retry-After: park for this long by default.
_DEFAULT_COOLDOWN_SECONDS = 30.0
# The most we'll honour from a Retry-After, however large the server states.
_COOLDOWN_CAP_SECONDS = 120.0

_cooldown_until: dict[str, float] = {}

# -- proactive per-bookie pacer ------------------------------------------------
#
# The cooldown above is REACTIVE -- it only kicks in after a 429. Some books
# (caught live: palmerbet) rate-limit on burstiness, not just sustained volume:
# a whole detail sheet's ~40 per-market price calls fired 8-wide over a
# ThreadPoolExecutor storms straight past the limit, while the exact same calls
# spaced out sail through. Worse, under that concurrency the reactive cooldown
# is useless -- one of the 8 in-flight requests succeeding instantly clears the
# park the others just set, so there's no backoff at all.
#
# So a book can opt into PROACTIVE pacing: instrument_session(min_interval=X)
# spaces every request to that book at least X apart, ACROSS all its threads and
# sessions (keyed by bookie name, like the cooldown -- so the four per-sport
# DataStores' sessions and the detail fan-out's pool threads all draw from one
# paced stream). Threads reserve their slot under the lock but sleep outside it,
# so N concurrent callers come out evenly spread at now, now+X, now+2X, ...
# rather than serialising on the lock. Default 0.0 = disabled, so no other book
# pays for palmerbet's quirk.
_pace_lock = threading.Lock()
_next_send_at: dict[str, float] = {}

# -- request trace ring buffer (feeds the /analytics page) ---------------------
#
# Everything above turns each outbound request into a rate number and a log
# line. This keeps the requests themselves: a bounded, in-memory ring of the
# most recent N -- to whom (bookie + URL), why (see the reason machinery below),
# what came back (status/outcome/latency), and when. It's the same one-wrapper
# chokepoint the rate counter and cooldown use, so it captures every bookie's
# traffic (requests.Session and curl_cffi alike) with no per-client work, and
# it also records the requests we deliberately DIDN'T send -- the ones a 429
# cooldown suppressed -- since "why did nothing go out" is as much a question
# the analytics page answers as "what went out".
#
# In-process only (cleared on restart) and capped, so it never grows unbounded
# and never touches disk -- the rotating log file (web.py) remains the durable
# record; this is the live view. Guarded by its own lock (the deque is read in
# whole-buffer scans by the request handler, not just append/popleft), kept
# separate from the board state so an analytics poll never contends with odds.
_TRACE_CAPACITY = 5000
_trace: deque[dict[str, Any]] = deque(maxlen=_TRACE_CAPACITY)
_trace_lock = threading.Lock()
_trace_seq = 0  # ever-increasing id, so the page can fetch only what's new

# The "why" behind a request. The poll/scan/bulk worker threads are already
# named (poll-<book>, scan-<book>, bulk-<book> -- see web/datastore.py), so
# their reason is read straight off the thread name for free. On-demand fetches
# (the detail sheet's per-match fan-out, the Polymarket order-book viewer) run
# on generic pool/request threads with no such name, so those set this
# ContextVar explicitly via the reason() context manager. A ContextVar (not a
# thread-local) so the value is naturally scoped to the `with` block and can't
# leak past it; note ThreadPoolExecutor does NOT copy context into its workers,
# so reason() must be entered INSIDE the submitted callable (see web/app.py).
_reason_var: contextvars.ContextVar[str] = contextvars.ContextVar(
    "bookviewer_request_reason", default=""
)
# The specific event/match a request is for, when the caller knows it (a
# detail-sheet or order-book fetch is for one match; a board poll/scan spans
# the whole board, so it stays blank). Set alongside the reason by reason().
_event_var: contextvars.ContextVar[str] = contextvars.ContextVar(
    "bookviewer_request_event", default=""
)

# Thread-name prefix -> human reason, for the workers that are already named.
# The worker threads are named "<prefix><sport>-<book>" (see web/datastore.py),
# so the sport is parsed back out of the name and folded into the reason.
_THREAD_REASONS: tuple[tuple[str, str], ...] = (
    ("poll-", "moneyline poll"),
    ("scan-", "market scan"),
    ("bulk-", "board fetch"),
)


# -- on-demand raw-response capture (feeds the detail sheet's [D] download) -----
#
# The trace ring above keeps request METADATA (to whom / why / status / latency)
# but never the response BODY. The detail sheet's per-column [D] link wants
# exactly the body: the un-parsed JSON a bookie's own API returned for one match,
# to audit against how that column was parsed. So a request handler arms a
# capture for one bookie, runs that bookie's live per-match fetch synchronously,
# and gets back every response body it produced.
#
# Keyed by bookie NAME (not a ContextVar) on purpose: a couple of clients
# (sportsbet, palmerbet) fan a single match's fetch out over their own
# ThreadPoolExecutor, and a pool doesn't inherit the caller's context -- a
# name-keyed dict the wrapper checks is the only thing that reaches those sub-
# requests. The one contamination risk is a background poll/scan for the SAME
# bookie firing during the (brief, synchronous) capture window; each captured
# entry carries its own URL, so the request actually for this match stays
# identifiable among any strays.
_capture_lock = threading.Lock()
_captures: dict[str, list[dict[str, Any]]] = {}


@contextmanager
def capture_responses(bookie: str) -> Iterator[list[dict[str, Any]]]:
    """Collect the raw response body of every request `bookie` makes inside this
    block. Yields the growing list (each entry: method/url/status/body, body
    parsed as JSON when it is JSON, else kept as text). Scope it around a single
    synchronous fetch. Only one capture per bookie is active at a time -- a
    second concurrent one for the same bookie replaces the first's bucket; fine
    for the single-user debug button this feeds."""
    bucket: list[dict[str, Any]] = []
    with _capture_lock:
        _captures[bookie] = bucket
    try:
        yield bucket
    finally:
        with _capture_lock:
            _captures.pop(bookie, None)


def _build_capture_entry(method: str, url: str, response: Any) -> dict[str, Any]:
    """One captured response, body decoded to JSON when possible. Reading
    `response.text` is safe here in both requests and curl_cffi (it caches the
    body, so the client's own later .json()/.text still works) and never raises
    out -- a body we can't read is recorded as null rather than breaking the
    fetch we're only observing."""
    try:
        text = response.text
    except Exception:  # noqa: BLE001 -- capture must never disturb the real fetch
        text = None
    if text is None:
        body: Any = None
    else:
        try:
            body = json.loads(text)
        except (ValueError, TypeError):
            body = text  # non-JSON (an HTML error page, etc.) -- keep verbatim
    return {"method": method, "url": url, "status": response.status_code, "body": body}


@contextmanager
def reason(label: str, event: str = "") -> Iterator[None]:
    """Tag every request made inside this block with `label` (WHY it fired) and,
    when known, `event` (the specific match it's for). For requests off the
    named worker threads (detail-sheet fan-out, order-book viewer) whose thread
    name carries no clue. Must wrap the code that actually sends -- for a
    ThreadPoolExecutor fan-out that means inside the submitted callable, since
    the pool doesn't inherit the caller's context."""
    reason_token = _reason_var.set(label)
    event_token = _event_var.set(event)
    try:
        yield
    finally:
        _event_var.reset(event_token)
        _reason_var.reset(reason_token)


def _current_reason() -> str:
    """The reason for the request being sent on this thread right now: an
    explicit reason() wins; otherwise the worker thread's name names it (with
    the sport it's for, parsed from the name); failing both (an unnamed caller)
    it's 'sub-fetch' for a client's own pool worker, else 'other'."""
    explicit = _reason_var.get()
    if explicit:
        return explicit
    name = threading.current_thread().name
    for prefix, label in _THREAD_REASONS:
        if name.startswith(prefix):
            sport = name[len(prefix):].split("-", 1)[0]  # "<sport>-<book>" -> sport
            return f"{label} ({sport})" if sport else label
    # A few clients (sportsbet, palmerbet) fan a fetch out over their own
    # ThreadPoolExecutor; those pool workers carry neither the driving worker's
    # thread name nor its context (a pool doesn't inherit either), so a request
    # they make lands here. It's a secondary fetch inside a bookie client's own
    # concurrency -- name it as such rather than the opaque "other".
    if name.startswith("ThreadPoolExecutor"):
        return "sub-fetch"
    return "other"


def _record_trace(
    bookie: str,
    method: str,
    url: str,
    *,
    status: int | None,
    outcome: str,
    elapsed_ms: float | None,
    rate: int | None,
    detail: str = "",
) -> None:
    """Append one request to the ring buffer. `outcome` is a small fixed
    vocabulary the page colours by: ok / server-error / rate-limited (a 429 we
    then parked on) / suppressed (a request we short-circuited mid-cooldown, so
    nothing left the process) / error (the send raised)."""
    global _trace_seq
    entry = {
        "ts": time.time(),
        "bookie": bookie,
        "reason": _current_reason(),
        "event": _event_var.get(),
        "method": method,
        "url": url,
        "status": status,
        "outcome": outcome,
        "elapsed_ms": round(elapsed_ms, 1) if elapsed_ms is not None else None,
        "rate": rate,
        "detail": detail,
    }
    with _trace_lock:
        _trace_seq += 1
        entry["seq"] = _trace_seq
        _trace.append(entry)


def recent_requests(limit: int = 500, since_seq: int = 0) -> list[dict[str, Any]]:
    """The most recent traced requests, newest first. `since_seq` returns only
    those newer than a seq the caller already has (for incremental polling);
    `limit` caps how many come back on a cold (since_seq=0) read."""
    with _trace_lock:
        items = [e for e in _trace if e["seq"] > since_seq]
    if len(items) > limit:
        items = items[-limit:]
    items.reverse()
    return items


def request_stats(window_seconds: float = 60.0) -> dict[str, Any]:
    """Rolling aggregates for the analytics header: how many requests went out
    in the last `window_seconds`, split by outcome / bookie / reason, plus which
    bookies are currently parked in a rate-limit cooldown and how full the
    buffer is."""
    now_wall = time.time()
    now_mono = time.monotonic()
    cutoff = now_wall - window_seconds
    per_outcome: dict[str, int] = {}
    per_bookie: dict[str, int] = {}
    per_reason: dict[str, int] = {}
    windowed = 0
    with _trace_lock:
        buffered = len(_trace)
        max_seq = _trace_seq
        for e in _trace:
            if e["ts"] < cutoff:
                continue
            windowed += 1
            per_outcome[e["outcome"]] = per_outcome.get(e["outcome"], 0) + 1
            per_bookie[e["bookie"]] = per_bookie.get(e["bookie"], 0) + 1
            per_reason[e["reason"]] = per_reason.get(e["reason"], 0) + 1
    cooldowns = {
        b: round(until - now_mono, 1)
        for b, until in list(_cooldown_until.items())
        if until > now_mono
    }
    return {
        "window_seconds": window_seconds,
        "windowed_total": windowed,
        "per_outcome": per_outcome,
        "per_bookie": per_bookie,
        "per_reason": per_reason,
        "cooldowns": cooldowns,
        "buffered": buffered,
        "capacity": _TRACE_CAPACITY,
        "max_seq": max_seq,
    }


def _effective_url(url: str, kwargs: dict[str, Any]) -> str:
    """The URL as it actually goes over the wire, with the query string folded
    back in. Both requests and curl_cffi take query parameters through a
    `params=` kwarg rather than baked into `url`, so the raw `url` string a
    client passes to .get()/.post() omits everything that distinguishes one
    call from another -- sportsId, fromDate/toDate, competitionId, the
    includeLiveEvents flag, and so on. Left uncorrected, the trace (and the
    /analytics page it feeds) collapses every Sportsbet /Events call -- upcoming
    vs live vs per-competition sweep vs the MLB/AFL/NRL variants -- into one
    identical-looking line, reading as the same request fired over and over when
    they're genuinely distinct fetches. Rebuild it here, at the one wrapper every
    bookie routes through, so the fix lands everywhere at once. Only the
    logged/traced string is rebuilt; the real send still uses the caller's
    untouched `url` + `params`. A client that already put its own query string in
    `url` and passes no `params` is returned unchanged."""
    params = kwargs.get("params")
    if not params:
        return url
    try:
        query = urlencode(params, doseq=True)
    except (TypeError, ValueError):
        return url  # an exotic params shape: better the bare URL than a crash
    if not query:
        return url
    return f"{url}{'&' if '?' in url else '?'}{query}"


def _reserve_pace_slot(bookie: str, min_interval: float) -> float:
    """Claim this bookie's next send slot and return how long to wait for it.
    The wait happens in the caller, OUTSIDE the lock, so concurrent callers
    spread out instead of queueing on the lock itself."""
    with _pace_lock:
        now = time.monotonic()
        earliest = max(now, _next_send_at.get(bookie, 0.0))
        _next_send_at[bookie] = earliest + min_interval
        return earliest - now


class RateLimited(RuntimeError):
    """Raised in place of actually sending a request while a bookie is inside
    its post-429 cooldown. It surfaces at the same network boundary every real
    fetch error does (the poller/scanner/detail-fetch all catch Exception), so
    the bookie is reported failed and its last-good data stands in -- but
    crucially NO request leaves the process, so we stop feeding the very limit
    that parked us."""


def _record_and_rate(bookie: str, now: float) -> int:
    dq = _history.setdefault(bookie, deque())
    dq.append(now)
    cutoff = now - _WINDOW_SECONDS
    while dq and dq[0] < cutoff:
        dq.popleft()
    return len(dq)


def _retry_after_seconds(value: str | None) -> float | None:
    """A Retry-After header value as a number of seconds. The header is either
    a delta-seconds integer or an HTTP-date (RFC 9110); returns None if absent
    or unparseable, so the caller falls back to the default cooldown."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:  # a date without an offset is UTC per the spec
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())


def _enter_cooldown(
    bookie: str, retry_after: str | None, default_seconds: float, cap_seconds: float, now: float
) -> float:
    """Park `bookie` after a 429: honour Retry-After if present, else the
    default, clamped to [0, cap]. Returns the cooldown length actually applied
    (for the log line)."""
    stated = _retry_after_seconds(retry_after)
    base = stated if stated is not None else default_seconds
    seconds = max(0.0, min(base, cap_seconds))
    _cooldown_until[bookie] = now + seconds
    return seconds


def _fast_json(response) -> None:
    """Point `response.json()` at orjson (several times faster than the
    stdlib decoder, which holds the GIL for a whole multi-MB board: Ladbrokes'
    NCAAF event cards alone were 17% of the server's CPU, 2026-11-06). Same
    Python objects out; anything orjson refuses (NaN literals, ints past 64
    bits, odd encodings) or a call with decode options falls back to the
    original. Works for requests and curl_cffi responses alike.

    Never touch `response.content` here: on requests it's a property that
    READS THE WHOLE BODY, so `hasattr(response, "content")` on a streamed SSE
    response (bestbook's /slate and /events) blocked forever -- every bestbook
    stream hung in this wrapper and BestBook had 0 events in every sport
    (caught live 2026-11-07). Only `.json()` itself reads the body, lazily."""
    try:
        import orjson
    except ImportError:
        return
    original = getattr(response, "json", None)
    if original is None:
        return

    def json(**kwargs):
        if kwargs:
            return original(**kwargs)
        try:
            body = response.content
        except AttributeError:
            return original()
        try:
            return orjson.loads(body)
        except orjson.JSONDecodeError:
            return original()

    try:
        response.json = json
    except (AttributeError, TypeError):
        pass  # a response type that won't take the attribute: stdlib it is


def instrument_session(
    session: Any,
    bookie: str,
    *,
    cooldown_default: float = _DEFAULT_COOLDOWN_SECONDS,
    cooldown_cap: float = _COOLDOWN_CAP_SECONDS,
    cooldown_statuses: frozenset[int] = _COOLDOWN_STATUSES,
    min_interval: float = 0.0,
) -> None:
    """Patch `session.request` -- what .get/.post/etc call through to, in both
    requests.Session and curl_cffi.requests.Session -- to log every call this
    bookie client makes AND apply the reactive rate-limit cooldown. Call once,
    right after constructing the session.

    The cooldown knobs are keyword-only and default to the universal policy
    (see the module's cooldown section); a bookie whose limit is unusually
    generous or unusually strict overrides them at its own call site -- e.g.
    `instrument_session(sess, self.name, cooldown_cap=600)` to honour longer
    server-stated pauses, or `cooldown_statuses=frozenset()` to opt a book out
    of cooldown entirely. Nothing about the state is per-session: the cooldown
    is tracked by bookie name (shared across a book's tennis and mlb sessions),
    so every session for the same bookie should pass the same policy.

    `min_interval` opts the book into proactive pacing (see the pacer section):
    every request to it is spaced at least that many seconds from the last,
    across all its threads/sessions. Default 0.0 = off. Like the cooldown, this
    is per bookie NAME, so every session for the same bookie must pass the same
    value for the pacing to hold."""
    original_request = session.request

    def _request(method, url, *args, **kwargs):
        # What actually goes over the wire, for logging/tracing only -- the real
        # send below still uses the caller's untouched `url` + `params` kwarg.
        # Without this, every call routing its query through `params=` traces as
        # the bare endpoint, so distinct fetches read as one repeated request
        # (see _effective_url).
        logged_url = _effective_url(url, kwargs)

        # Parked after a recent 429? Short-circuit WITHOUT sending, so we stop
        # feeding the limit. Not counted in the rate deque (no request left the
        # process) and not logged at warning (the park was already announced).
        now = time.monotonic()
        until = _cooldown_until.get(bookie, 0.0)
        if now < until:
            remaining = until - now
            _log.debug(
                "%s: %s %s suppressed, %.0fs of rate-limit cooldown left",
                bookie, method, logged_url, remaining,
            )
            _record_trace(
                bookie, method, logged_url, status=None, outcome="suppressed",
                elapsed_ms=None, rate=None,
                detail=f"{remaining:.0f}s cooldown left",
            )
            raise RateLimited(f"{bookie} in rate-limit cooldown, {remaining:.0f}s left")

        # Proactive pacing: space this book's requests at least min_interval
        # apart across all its threads/sessions, so a burst (e.g. a detail
        # sheet's 40 per-market calls fired 8-wide) leaves as an even stream
        # instead of a storm that trips a burst limit. Reserved past the cooldown
        # check so a parked request never holds a slot. No-op when disabled.
        if min_interval > 0.0:
            wait = _reserve_pace_slot(bookie, min_interval)
            if wait > 0.0:
                time.sleep(wait)

        start = time.monotonic()
        try:
            response = original_request(method, url, *args, **kwargs)
        except Exception as exc:
            elapsed_ms = (time.monotonic() - start) * 1000
            rate = _record_and_rate(bookie, time.monotonic())
            _log.warning(
                "%s: %s %s raised %s after %.0fms (%d req/%.0fs)",
                bookie, method, logged_url, type(exc).__name__, elapsed_ms, rate, _WINDOW_SECONDS,
            )
            _record_trace(
                bookie, method, logged_url, status=None, outcome="error",
                elapsed_ms=elapsed_ms, rate=rate, detail=type(exc).__name__,
            )
            raise
        elapsed_ms = (time.monotonic() - start) * 1000
        rate = _record_and_rate(bookie, time.monotonic())
        status = response.status_code
        # Raw-body capture, when a handler has armed one for this bookie (the
        # [D] download). Membership is checked lock-free (worst case we build an
        # entry the capture just closed and drop it); the body is read outside
        # the lock since it can be large, then appended under it.
        if bookie in _captures:
            entry = _build_capture_entry(method, logged_url, response)
            with _capture_lock:
                bucket = _captures.get(bookie)
                if bucket is not None:
                    bucket.append(entry)
        if status in cooldown_statuses:
            retry_after = response.headers.get("Retry-After")
            parked = _enter_cooldown(
                bookie, retry_after, cooldown_default, cooldown_cap, time.monotonic()
            )
            _log.warning(
                "%s: %s %s -> %d after %.0fms (%d req/%.0fs)%s -- parking %.0fs",
                bookie, method, logged_url, status, elapsed_ms, rate, _WINDOW_SECONDS,
                f", Retry-After={retry_after}" if retry_after else "", parked,
            )
            _record_trace(
                bookie, method, logged_url, status=status, outcome="rate-limited",
                elapsed_ms=elapsed_ms, rate=rate,
                detail=f"parked {parked:.0f}s"
                + (f", Retry-After={retry_after}" if retry_after else ""),
            )
        elif status >= 500:
            retry_after = response.headers.get("Retry-After")
            _log.warning(
                "%s: %s %s -> %d after %.0fms (%d req/%.0fs)%s",
                bookie, method, logged_url, status, elapsed_ms, rate, _WINDOW_SECONDS,
                f", Retry-After={retry_after}" if retry_after else "",
            )
            _record_trace(
                bookie, method, logged_url, status=status, outcome="server-error",
                elapsed_ms=elapsed_ms, rate=rate,
                detail=f"Retry-After={retry_after}" if retry_after else "",
            )
        else:
            # A normal response means the server is serving us again -- if this
            # bookie was parked, the throttle has lifted, so clear it and say so.
            if _cooldown_until.pop(bookie, None) is not None:
                _log.info("%s: rate-limit cooldown cleared (request succeeded)", bookie)
            if _VERBOSE:
                _log.info(
                    "%s: %s %s -> %d (%.0fms, %d req/%.0fs)",
                    bookie, method, logged_url, status, elapsed_ms, rate, _WINDOW_SECONDS,
                )
            else:
                _log.debug(
                    "%s: %s %s -> %d (%.0fms, %d req/%.0fs)",
                    bookie, method, logged_url, status, elapsed_ms, rate, _WINDOW_SECONDS,
                )
            _record_trace(
                bookie, method, logged_url, status=status, outcome="ok",
                elapsed_ms=elapsed_ms, rate=rate,
            )
        _fast_json(response)
        return response

    session.request = _request

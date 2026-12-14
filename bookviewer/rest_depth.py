"""Order-book depth for the venues the tape can't stream: Kalshi and
Polymarket US, polled over REST (since 2026-11-06).

Why
---
Both are fair sources only (never bettable here), so their depth matters for
judging how much a fair leaned on a thin quote, not for sizing a stake. Their
board feeds carry at most a top size (Kalshi's listing) or none (Poly US),
and their websockets need an API key -- Poly US's an American KYC'd one. The
tape (ev_tape) logs Polymarket's books off its public websocket; this does the
same for these two, into the same `depth` table (bookie, token = our ref
"{market}|{side}", the outcome's bids and asks, top 3 levels, [probability,
shares], best first -- Polymarket's units, so one reader serves all three).

What is polled, and how often
-----------------------------
Every Kalshi / Poly US outcome on the tape (ev.tape_records' "refs") is
followed, in three tiers, each oldest-first: HOT = an OUTCOME with a +EV
row right now (re-read every HOT_REFRESH s), WARM = one being traced
(WARM_REFRESH), then everything else (COLD_REFRESH) on what budget is left
-- so a quiet market's book is known too, just less often. Tiers are per
outcome, not per (match, market): a player-prop market key spans every
player in the game, and keying on it made ~2000 Poly US slugs "hot" off a
handful of +EV props (2026-11-06). A row is written only when an outcome's
top 3 levels change, stamped with the time its book was READ (not a cycle
time).

* Kalshi: `GET /markets/orderbooks?tickers=A&tickers=B...` -- anonymous, up
  to 100 markets a request (101 is refused), repeated params (a comma list
  is read as ONE ticker). Verified live 2026-11-06. Arrays are each side's
  resting BIDS, ascending ([price $, contracts]); Yes's ask = 1 - best No
  bid. Through the "kalshi" request pacer and cooldown the board client
  uses: the user's predictfun app polls Kalshi from this IP too, and a 429
  here must park the board as well (the limit is per IP, not per caller).
  Kalshi already drew 25-50 429s an hour from that contention; one batch
  every 3s roughly doubled it (each parks the board 60s), so it's one every
  BASE_EVERY s (15), backing off like Poly US's.
* Poly US: `GET /v1/markets/{slug}/book` (the long instrument's bids and
  `offers`; the short side buys by hitting the long bids at 1 - px).
  Cloudflare-cached 30s, so HOT_REFRESH below that buys nothing. `/book`
  has its OWN tight origin limit (the board's endpoints never saw a 429):
  20 back-to-back reads of popular (CF-cached) slugs were fine, but at one
  a second on alt-line slugs it 429'd within ~10 reads (Retry-After 10),
  2026-11-06. And the 429 parked the board too, since the cooldown is per
  request_log NAME -- so this polls under its own name,
  "polymarket_us_book". Both venues adapt: one read every BASE_EVERY s,
  doubled on a 429 / cooldown (to MAX_EVERY) -- at most once per
  BACKOFF_GAP s, since every attempt inside one 60s Kalshi cooldown fails
  the same way and doubling on each pinned the interval at the cap off a
  single 429 -- and eased back 20% per EASE_AFTER s without one.

Writes go to the tape through `sink` (EvTape.write_depth), buffered and
flushed every FLUSH_EVERY seconds as one statement, never one per fetch.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from typing import Callable

_log = logging.getLogger(__name__)

KALSHI_API = "https://api.elections.kalshi.com/trade-api/v2"
POLYUS_GATEWAY = "https://gateway.polymarket.us"

KALSHI_BATCH = 100
BASE_EVERY = {"kalshi": 15.0, "polymarket_us": 5.0}
MAX_EVERY = {"kalshi": 120.0, "polymarket_us": 60.0}
EASE_AFTER = 120.0
BACKOFF_GAP = 60.0
HOT_REFRESH = {"kalshi": 15.0, "polymarket_us": 30.0}
WARM_REFRESH = {"kalshi": 30.0, "polymarket_us": 600.0}
COLD_REFRESH = {"kalshi": 120.0, "polymarket_us": 1800.0}
FLUSH_EVERY = 5.0
LEVELS = 3

Ident = tuple  # (match key, align_key, outcome)


def _f(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _top(levels: list[tuple[float, float]], descending: bool) -> list[list[float]]:
    """Top LEVELS of (probability, shares), best first, merged by price."""
    by_price: dict[float, float] = {}
    for p, q in levels:
        if p is None or q is None or not 0.0 < p < 1.0 or q <= 0:
            continue
        k = round(p, 4)
        by_price[k] = by_price.get(k, 0.0) + q
    ordered = sorted(by_price.items(), reverse=descending)[:LEVELS]
    return [[p, round(q, 2)] for p, q in ordered]


def kalshi_sides(orderbook_fp: dict) -> dict[str, tuple[list, list]]:
    """{"yes": (bids, asks), "no": (bids, asks)} off one Kalshi orderbook_fp
    ({"yes_dollars": [[px, qty], ...], "no_dollars": ...}, each a side's
    resting bids). Buying Yes at 1 - p hits a No bid at p, and vice versa."""
    yes = [(_f(p), _f(q)) for p, q in (orderbook_fp.get("yes_dollars") or ())]
    no = [(_f(p), _f(q)) for p, q in (orderbook_fp.get("no_dollars") or ())]
    flip = lambda lv: [(1.0 - p, q) for p, q in lv if p is not None]
    return {
        "yes": (_top(yes, True), _top(flip(no), False)),
        "no": (_top(no, True), _top(flip(yes), False)),
    }


def polyus_sides(market_data: dict) -> dict[str, tuple[list, list]]:
    """{"long": (bids, asks), "short": (bids, asks)} off one Poly US
    `/book` marketData (the long instrument's `bids` and `offers`)."""
    def lv(key):
        out = []
        for x in market_data.get(key) or ():
            out.append((_f((x.get("px") or {}).get("value")), _f(x.get("qty"))))
        return out
    bids, offers = lv("bids"), lv("offers")
    flip = lambda levels: [(1.0 - p, q) for p, q in levels if p is not None]
    return {
        "long": (_top(bids, True), _top(offers, False)),
        "short": (_top(flip(offers), True), _top(flip(bids), False)),
    }


class _Venue:
    """One venue's follow set, schedule and last-written books."""

    def __init__(self, bookie: str) -> None:
        self.bookie = bookie
        self.markets: dict[str, dict[str, Ident]] = {}  # market -> {side: ident}
        self.hot: set[str] = set()
        self.warm: set[str] = set()
        self.read_at: dict[str, float] = {}  # market -> monotonic time of its last read
        self.written: dict[str, str] = {}  # ref -> json of the (bids, asks) last written
        self.stats: dict = {"requests": 0, "errors": 0, "rows": 0, "last_ok": None, "last_error": None}

    def due(self, now: float, limit: int) -> list[str]:
        tiers: tuple[list, list, list] = ([], [], [])
        floors = (HOT_REFRESH[self.bookie], WARM_REFRESH[self.bookie], COLD_REFRESH[self.bookie])
        for m in self.markets:
            age = now - self.read_at.get(m, float("-inf"))
            tier = 0 if m in self.hot else 1 if m in self.warm else 2
            if age >= floors[tier]:
                tiers[tier].append((age, m))
        out: list[str] = []
        for t in tiers:
            t.sort(reverse=True)
            out.extend(m for _, m in t)
            if len(out) >= limit:
                break
        return out[:limit]


class RestDepth:
    """Background REST poller for Kalshi + Poly US books (module docstring).
    `follow` is called every recorder cycle; one thread per venue fetches."""

    def __init__(self, sink: Callable[[list[list]], None]) -> None:
        self._sink = sink
        self._lock = threading.Lock()
        self._venues = {b: _Venue(b) for b in ("kalshi", "polymarket_us")}
        self._buffer: list[list] = []
        self._flushed_at = time.monotonic()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._sessions: dict[str, object] = {}
        self._every = dict(BASE_EVERY)
        self._last_429 = {"kalshi": float("-inf"), "polymarket_us": float("-inf")}
        self._last_ease = {"kalshi": float("-inf"), "polymarket_us": float("-inf")}

    # -- control ------------------------------------------------------------

    def follow(self, refs: dict[tuple[str, str], Ident], hot: set[Ident],
               warm: set[Ident] = frozenset()) -> None:
        """refs: (bookie, "market|side") -> (match key, align_key, outcome),
        every REST-polled outcome on the tape; hot / warm: (match key,
        align_key, outcome) idents with a +EV row now / being traced. A
        venue market is hot/warm when either of its sides is."""
        by_venue: dict[str, dict[str, dict[str, Ident]]] = {b: {} for b in self._venues}
        hot_by_venue: dict[str, set[str]] = {b: set() for b in self._venues}
        warm_by_venue: dict[str, set[str]] = {b: set() for b in self._venues}
        for (bookie, ref), ident in refs.items():
            if bookie not in by_venue or "|" not in ref:
                continue
            market, side = ref.rsplit("|", 1)
            by_venue[bookie].setdefault(market, {})[side] = ident
            if ident in hot:
                hot_by_venue[bookie].add(market)
            elif ident in warm:
                warm_by_venue[bookie].add(market)
        with self._lock:
            for b, v in self._venues.items():
                v.markets = by_venue[b]
                v.hot = hot_by_venue[b]
                v.warm = warm_by_venue[b] - v.hot
                for m in [m for m in v.read_at if m not in v.markets]:
                    del v.read_at[m]
                live = {f"{m}|{s}" for m, sides in v.markets.items() for s in sides}
                for ref in [r for r in v.written if r not in live]:
                    del v.written[ref]
        if not self._threads:
            for b, fn in (("kalshi", self._kalshi_once), ("polymarket_us", self._polyus_once)):
                t = threading.Thread(target=self._loop, args=(b, fn), name=f"rest-depth-{b}", daemon=True)
                t.start()
                self._threads.append(t)

    def stop(self) -> None:
        self._stop.set()
        for t in self._threads:
            t.join(timeout=20)
        self._flush(force=True)

    def status(self) -> dict:
        now = time.monotonic()
        with self._lock:
            out = {}
            for b, v in self._venues.items():
                ages = [now - v.read_at[m] for m in v.markets if m in v.read_at]
                hot_ages = [now - v.read_at[m] for m in v.hot if m in v.read_at]
                out[b] = {
                    **v.stats,
                    "every_s": self._every[b],
                    "markets": len(v.markets), "hot": len(v.hot), "warm": len(v.warm),
                    "never_read": sum(1 for m in v.markets if m not in v.read_at),
                    "oldest_s": round(max(ages)) if ages else None,
                    "oldest_hot_s": round(max(hot_ages)) if hot_ages else None,
                }
            return out

    # -- fetching -----------------------------------------------------------

    def _loop(self, bookie: str, fn: Callable[[], bool]) -> None:
        while not self._stop.is_set():
            t0 = time.monotonic()
            try:
                fn()
                if (self._every[bookie] > BASE_EVERY[bookie] and t0 - self._last_429[bookie] > EASE_AFTER
                        and t0 - self._last_ease[bookie] > EASE_AFTER):
                    self._every[bookie] = max(BASE_EVERY[bookie], self._every[bookie] * 0.8)
                    self._last_ease[bookie] = t0  # one step per window
            except Exception as e:  # noqa: BLE001 -- depth is best-effort; keep polling
                v = self._venues[bookie]
                with self._lock:
                    v.stats["errors"] += 1
                    v.stats["last_error"] = f"{time.strftime('%H:%M:%S')} {type(e).__name__}: {e}"[:300]
                if ("429" in str(e) or "cooldown" in str(e)) and t0 - self._last_429[bookie] >= BACKOFF_GAP:
                    self._every[bookie] = min(MAX_EVERY[bookie], self._every[bookie] * 2)
                    self._last_429[bookie] = t0
                _log.debug("rest depth %s: %s", bookie, e)
            self._flush()
            self._stop.wait(max(0.2, self._every[bookie] - (time.monotonic() - t0)))

    def _session(self, bookie: str):
        s = self._sessions.get(bookie)
        if s is None:
            import requests

            from .request_log import instrument_session

            s = requests.Session()
            # The same pacer + cooldown policy as each venue's board client
            # (per bookie NAME, so it must match): the limit is per IP.
            if bookie == "kalshi":
                from .bookies.kalshi import _MIN_REQUEST_INTERVAL_SECONDS

                instrument_session(s, "kalshi", min_interval=_MIN_REQUEST_INTERVAL_SECONDS, cooldown_default=60.0)
            else:
                # Its own name: /book's limit is its own, and a 429 here must
                # never park the Poly US board (it did, 2026-11-06).
                instrument_session(s, "polymarket_us_book", cooldown_default=30.0)
            self._sessions[bookie] = s
        return s

    def _take(self, bookie: str, limit: int) -> list[str]:
        v = self._venues[bookie]
        with self._lock:
            return v.due(time.monotonic(), limit)

    def _kalshi_once(self) -> bool:
        tickers = self._take("kalshi", KALSHI_BATCH)
        if not tickers:
            return False
        resp = self._session("kalshi").get(
            f"{KALSHI_API}/markets/orderbooks", params=[("tickers", t) for t in tickers], timeout=15)
        resp.raise_for_status()
        read_ts, read_mono = time.time(), time.monotonic()
        books = {}
        for ob in resp.json().get("orderbooks") or ():
            if ob.get("ticker"):
                books[ob["ticker"]] = kalshi_sides(ob.get("orderbook_fp") or {})
        self._store("kalshi", tickers, books, read_ts, read_mono)
        return True

    def _polyus_once(self) -> bool:
        slugs = self._take("polymarket_us", 1)
        if not slugs:
            return False
        import requests

        slug = slugs[0]
        resp = self._session("polymarket_us").get(
            f"{POLYUS_GATEWAY}/v1/markets/{requests.utils.quote(slug, safe='')}/book", timeout=15)
        read_ts, read_mono = time.time(), time.monotonic()
        if resp.status_code == 404:
            self._store("polymarket_us", slugs, {}, read_ts, read_mono)  # gone: read, nothing to log
            return True
        resp.raise_for_status()
        md = resp.json().get("marketData") or {}
        self._store("polymarket_us", slugs, {slug: polyus_sides(md)}, read_ts, read_mono)
        return True

    def _store(self, bookie: str, asked: list[str], books: dict[str, dict], read_ts: float, read_mono: float) -> None:
        v = self._venues[bookie]
        rows = []
        with self._lock:
            v.stats["requests"] += 1
            v.stats["last_ok"] = read_ts
            for m in asked:
                v.read_at[m] = read_mono
                sides = books.get(m)
                if sides is None:
                    continue  # not returned: no claim either way
                for side, ident in (v.markets.get(m) or {}).items():
                    got = sides.get(side)
                    if got is None:
                        continue
                    ref = f"{m}|{side}"
                    key = json.dumps(got, separators=(",", ":"))
                    if v.written.get(ref) == key:
                        continue
                    v.written[ref] = key
                    rows.append([read_ts, bookie, ref, *ident,
                                 json.dumps(got[0], separators=(",", ":")), json.dumps(got[1], separators=(",", ":"))])
            v.stats["rows"] += len(rows)
            self._buffer.extend(rows)

    def _flush(self, force: bool = False) -> None:
        with self._lock:
            if not self._buffer or (not force and time.monotonic() - self._flushed_at < FLUSH_EVERY):
                return
            rows, self._buffer = self._buffer, []
            self._flushed_at = time.monotonic()
        try:
            self._sink(rows)
        except Exception:  # noqa: BLE001 -- a failed write loses these rows, never the poller
            _log.warning("rest depth: writing %d rows failed", len(rows), exc_info=True)
            with self._lock:
                for r in rows:  # so the next read rewrites them
                    self._venues[r[1]].written.pop(r[2], None)

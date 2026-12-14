"""Betfair Exchange Stream API (ESA): the racing board's Betfair prices PUSHED
as they change, instead of polled off ero every 1.5-5s.

Why, and what was verified live (2026-10-16/17, AU racing)
-----------------------------------------------------------
* The tier is set by the APP KEY, exactly as on ero (see bookies/betfair.py's
  module docstring). Our own delayed key authenticates but the subscription
  comes back `conflateMs: 180000` -- one update per 3 minutes -- with one
  connection allowed. The website's key (betfair.LIVE_FEED_APP_KEY) plus our
  logged-in session comes back `conflateMs: 0`, 49 connections allowed.
* It is live. Run side by side with ero (itself undelayed) polled every 0.5s
  over 4 markets for 3 minutes, every top-of-book change landed on both within
  a median +0.05s of each other (89% within +-1s), and the stream carried 530
  changes to ero's 297 -- polling misses ~45% of the moves.
* Sizes are GBP. ero is called with currencyCode=AUD, and its AUD sizes are the
  stream's times listCurrencyRates' GBP->AUD rate (1.9157 at the time); the
  account currency is AUD. So every size here is converted with `rate`.
* ero is called with rollupModel=STAKE & rollupLimit=25: its "best" price is
  the first ladder level at which the CUMULATIVE stake from the top reaches
  $25 (AUD), with that cumulative size -- not the raw top of book (seen: raw
  best lay 10.5 for $3, ero 14.0 for $43). `rollup` reproduces that on the
  stream's VIRTUAL ladder (EX_BEST_OFFERS_DISP, cross-matched prices -- what
  the website and ero show). Checked through the real client against a
  same-moment ero fetch of the whole board (80 win+place markets, 1,508 best
  back/lay sides, three rounds): 98.9% identical -- the raw ladder matched
  less well in an earlier check (93.9% vs 96.2%). The residual is on thin
  ladders below the top, where ero synthesises virtual levels the stream's
  virtual ladder doesn't carry (ero lay 11.0 and 24.0 where the stream had
  11.5 and 85; raw levels identical) -- Betfair computing cross-matched bets
  two ways, not something the stream's data can reproduce. So a streamed book
  means what a polled one did; only its freshness changes.
* At most 200 markets per subscription (SUBSCRIPTION_LIMIT_EXCEEDED). The
  racing board is RACING_MAX_RACES (40) races x win + place, well inside it.
* EX_MARKET_DEF pushes status changes (OPEN -> SUSPENDED -> CLOSED seen at a
  Mandurah jump), so the real off arrives the moment Betfair calls it.
* The site's OWN websocket (wss.betfair.com/fanout, socket.io) carries no
  prices -- only race status and Timeform; the site polls ero for prices.

What this module adds beyond prices
-----------------------------------
EX_TRADED is each runner's cumulative matched volume per price; a delta that
raises a price's volume is a trade at that price, logged as one (`trade`
events). Every change of a runner's rolled-up best back or lay PRICE is logged
too (`quote` events). Both feed racing history (bf_quotes / bf_trades): with
them an arb can be checked for whether Betfair's side was alive (trading,
moving) or a quote nobody had touched -- the stale-Betfair vs stale-bookie
question.

Structure: MarketCache is pure (apply a decoded ESA message, read books and
events back; unit-tested), BetfairStream owns the socket thread. A stream
that is down, stalled, conflated, or flagged stale by Betfair (status 503)
covers nothing, and the client prices those markets off ero as before.
"""
from __future__ import annotations

import json
import logging
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterable

_log = logging.getLogger(__name__)

STREAM_HOST = "stream-api.betfair.com"
STREAM_PORT = 443
# Ten is the API's maximum; the rollup needs depth to reach ROLLUP_LIMIT on a
# thin ladder (a place market's lay side can hold a few dollars per level).
LADDER_LEVELS = 10
MAX_MARKETS = 200
# Same figure ero is called with (betfair._live_fetch's rollupLimit), in AUD.
ROLLUP_LIMIT = 25.0
# ero drops a trailing remainder smaller than this (AUD) -- see rollup().
ROLLUP_MIN_REMAINDER = 1.0
FIELDS = ["EX_BEST_OFFERS_DISP", "EX_TRADED", "EX_TRADED_VOL", "EX_LTP", "EX_MARKET_DEF"]
HEARTBEAT_MS = 5000
# No message at all (the server heartbeats every HEARTBEAT_MS) for this long
# means the connection is dead even if the socket hasn't said so.
STALL_SECONDS = 15.0
RECV_TIMEOUT = 1.0
CONNECT_TIMEOUT = 15.0
BACKOFF_SECONDS = (1.0, 2.0, 5.0, 10.0, 30.0)
# Undrained events are capped so a consumer that stops draining can't grow
# memory without bound; the oldest are dropped (and counted).
EVENT_BUFFER_MAX = 200_000
_AUTH_ERRORS = {"NO_SESSION", "INVALID_SESSION_INFORMATION", "NOT_AUTHORIZED", "INVALID_APP_KEY"}


def rollup(levels: dict[int, tuple[float, float]], rate: float, limit: float = ROLLUP_LIMIT) -> list[tuple[float, float]]:
    """ero's STAKE rollup over one side of a ladder: walk the levels best
    first, summing size (GBP * rate -> AUD); each time the running sum reaches
    `limit`, emit (that level's price, the sum) and start again. What's left
    at the end is emitted at the last level's price when it is at least
    ROLLUP_MIN_REMAINDER, dropped when smaller. Derived from live ladders
    (2026-10-17, AUD from the raw all-offers ladder): ero showed lone
    remainders 1000 for $20.42, 600 for $7.15, 350 for $1.36 -- but no lay at
    all for a side holding $0.23 (890), and at rollupLimit 1 it dropped a
    $0.71 tail. `levels` is {ladder position: (price, size GBP)}, position 0
    the best.

    The stream's best-offers ladder is itself a GBP1 rollup of the raw ladder
    (EX_ALL_OFFERS 75/80/90 for GBP0.52/0.26/0.34 arrives as one level, 90 for
    GBP1.12), which a $25 rollup on top of it absorbs. See the module
    docstring for how closely the result tracks ero."""
    out: list[tuple[float, float]] = []
    cum = 0.0
    last_price = None
    for pos in sorted(levels):
        price, size = levels[pos]
        cum += size * rate
        last_price = price
        if cum >= limit:
            out.append((price, cum))
            cum = 0.0
    if cum >= ROLLUP_MIN_REMAINDER and last_price is not None:
        out.append((last_price, cum))
    return out


class _Runner:
    __slots__ = ("back", "lay", "traded", "ltp", "tv", "top", "seen")

    def __init__(self) -> None:
        self.back: dict[int, tuple[float, float]] = {}
        self.lay: dict[int, tuple[float, float]] = {}
        self.traded: dict[float, float] = {}  # price -> cumulative matched (GBP)
        self.ltp: float | None = None
        self.tv: float | None = None  # GBP
        # Rolled-up best (price, size AUD) per side, as last reported, for
        # spotting price changes ("b"/"l").
        self.top: dict[str, tuple[float, float] | None] = {"b": None, "l": None}
        self.seen: set[str] = set()  # sides that have reported a price (so "initial" is once)


class _Market:
    __slots__ = ("definition", "runners", "tv", "image_at", "updated_at")

    def __init__(self) -> None:
        self.definition: dict | None = None
        self.runners: dict[int, _Runner] = {}
        self.tv: float | None = None
        self.image_at: float | None = None
        self.updated_at: float | None = None


class MarketCache:
    """The streamed markets' current state, built from ESA `mcm` messages.

    Thread-safe: the stream thread applies, the board poller reads books and
    drains events. Events are tuples:
      ("quote", ts, market_id, selection_id, side "b"|"l", price|None, size AUD|None, initial)
      ("trade", ts, market_id, selection_id, price, size AUD)
    A quote event is a change of the rolled-up best PRICE (size-only changes
    aren't logged -- they'd be most of the traffic); price None = the side
    emptied; `initial` = the runner's first reported price since this process
    started streaming it (a baseline, not a move). Trades come from EX_TRADED deltas only, never from an image (an
    image restates the whole traded ladder; nothing new traded)."""

    def __init__(self, rate: float | None = None) -> None:
        self._lock = threading.Lock()
        self._markets: dict[str, _Market] = {}
        self.rate = rate
        self._events: list[tuple] = []
        self.dropped_events = 0
        self.quotes = 0
        self.trades = 0

    # -- writes ------------------------------------------------------------

    def apply(self, msg: dict, now: float | None = None) -> set[str]:
        """Fold one decoded `mcm` message in; returns the ids of the markets
        whose state changed (empty for a heartbeat)."""
        now = time.time() if now is None else now
        changed: set[str] = set()
        with self._lock:
            rate = self.rate or 1.0
            for mc in msg.get("mc") or []:
                mid = mc.get("id")
                if not mid:
                    continue
                image = bool(mc.get("img"))
                market = self._markets.get(mid)
                if image or market is None:
                    old = market
                    market = _Market()
                    market.image_at = now
                    if old is not None:  # keep the reported tops, so a re-image logs only real moves
                        for sel, r in old.runners.items():
                            kept = market.runners.setdefault(sel, _Runner())
                            kept.top, kept.seen = dict(r.top), set(r.seen)
                    self._markets[mid] = market
                market.updated_at = now
                if "marketDefinition" in mc:
                    market.definition = mc["marketDefinition"]
                if "tv" in mc:
                    market.tv = mc["tv"]
                for rc in mc.get("rc") or []:
                    sel = rc.get("id")
                    if sel is None:
                        continue
                    runner = market.runners.get(sel)
                    if runner is None:
                        runner = market.runners[sel] = _Runner()
                    if image:
                        runner.back, runner.lay, runner.traded = {}, {}, {}
                    for key, ladder in (("bdatb", runner.back), ("bdatl", runner.lay)):
                        for pos, price, size in rc.get(key) or []:
                            if size:
                                ladder[pos] = (price, size)
                            else:
                                ladder.pop(pos, None)
                    for price, volume in rc.get("trd") or []:
                        before = runner.traded.get(price, 0.0)
                        if volume:
                            runner.traded[price] = volume
                        else:
                            runner.traded.pop(price, None)
                        if not image and volume > before + 1e-9:
                            self._event(("trade", now, mid, sel, price, (volume - before) * rate))
                            self.trades += 1
                    if "ltp" in rc:
                        runner.ltp = rc["ltp"]
                    if "tv" in rc:
                        runner.tv = rc["tv"]
                    for side, ladder in (("b", runner.back), ("l", runner.lay)):
                        rolled = rollup(ladder, rate)
                        top = rolled[0] if rolled else None
                        prev = runner.top[side]
                        if (top[0] if top else None) != (prev[0] if prev else None):
                            self._event(("quote", now, mid, sel, side, top[0] if top else None,
                                         top[1] if top else None, prev is None and side not in runner.seen))
                            runner.seen.add(side)
                            self.quotes += 1
                        runner.top[side] = top
                changed.add(mid)
        return changed

    def _event(self, ev: tuple) -> None:
        self._events.append(ev)
        if len(self._events) > EVENT_BUFFER_MAX:
            drop = len(self._events) - EVENT_BUFFER_MAX
            del self._events[:drop]
            self.dropped_events += drop

    def retain(self, market_ids: Iterable[str]) -> None:
        """Forget every market not in `market_ids` (after a resubscription)."""
        keep = set(market_ids)
        with self._lock:
            for mid in [m for m in self._markets if m not in keep]:
                del self._markets[mid]

    # -- reads -------------------------------------------------------------

    def drain_events(self) -> list[tuple]:
        with self._lock:
            out, self._events = self._events, []
        return out

    def market_ids(self) -> set[str]:
        with self._lock:
            return {mid for mid, m in self._markets.items() if m.definition is not None}

    def book(self, market_id: str) -> dict | None:
        """One market in the listMarketBook shape the client already reads
        (the same keys betfair._book_from_market_node produces), sizes in AUD
        and ladders rolled up like ero's. None before its image (or without a
        rate, which every size depends on)."""
        with self._lock:
            market = self._markets.get(market_id)
            if market is None or market.definition is None or not self.rate:
                return None
            return self._book_locked(market_id, market, self.rate)

    @staticmethod
    def _book_locked(market_id: str, market: _Market, rate: float) -> dict:
        d = market.definition or {}
        runners = []
        for rd in d.get("runners") or []:
            sel = rd.get("id")
            r = market.runners.get(sel) or _Runner()
            runners.append(
                {
                    "selectionId": sel,
                    "handicap": rd.get("hc", 0.0),
                    "status": rd.get("status"),
                    "lastPriceTraded": r.ltp,
                    "totalMatched": r.tv * rate if r.tv is not None else None,
                    "ex": {
                        "availableToBack": [{"price": p, "size": s} for p, s in rollup(r.back, rate)],
                        "availableToLay": [{"price": p, "size": s} for p, s in rollup(r.lay, rate)],
                    },
                }
            )
        return {
            "marketId": market_id,
            "isMarketDataDelayed": False,
            "status": d.get("status"),
            "inplay": d.get("inPlay"),
            "betDelay": d.get("betDelay"),
            "numberOfWinners": d.get("numberOfWinners"),
            "bspReconciled": d.get("bspReconciled"),
            "totalMatched": market.tv * rate if market.tv is not None else None,
            "runners": runners,
            "source": "stream",
        }


class _AuthError(RuntimeError):
    pass


class BetfairStream:
    """One supervised ESA connection for the racing board's markets.

    `token()` returns the current Betfair session token (minting one if
    needed); `refresh(stale)` re-logs-in after the server rejected `stale`.
    `on_change(market_ids)` is called from the stream thread whenever pushed
    data changes a market (the client uses it to wake the racing poller).
    Call set_markets() with the wanted ids (soonest first); books() returns
    only the markets the stream currently covers -- live, subscribed, imaged."""

    def __init__(
        self,
        app_key: str,
        token: Callable[[], str | None],
        refresh: Callable[[str | None], None],
        on_change: Callable[[set[str]], None] | None = None,
    ) -> None:
        self._app_key = app_key
        self._token = token
        self._refresh = refresh
        self._on_change = on_change
        self.cache = MarketCache()
        self._lock = threading.Lock()
        self._wanted: tuple[str, ...] = ()
        self._subscribed: tuple[str, ...] = ()
        self._resubscribe = False
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        # Health, read by covers()/state().
        self._live = False            # authenticated + subscription imaged + not conflated
        self._stale_503 = False        # Betfair says it can't serve latest data
        self._conflate_ms: int | None = None
        self._last_msg = 0.0
        self._connected_at: float | None = None
        self._connection_id: str | None = None
        self._clk: str | None = None
        self._initial_clk: str | None = None
        self._clk_markets: tuple[str, ...] = ()
        self.messages = 0
        self.bytes = 0
        self.connects = 0
        self.last_error: str | None = None
        self._msg_id = 0

    # -- control -----------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="betfair-stream", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def set_rate(self, rate: float | None) -> None:
        if rate and rate != self.cache.rate:
            _log.info("betfair stream: GBP->AUD rate %.4f", rate)
            self.cache.rate = rate

    def set_markets(self, market_ids: Iterable[str]) -> None:
        """The markets to stream, soonest first; capped at MAX_MARKETS (the
        tail is left to ero). A changed set is resubscribed by the stream
        thread on its next loop."""
        wanted = tuple(dict.fromkeys(market_ids))
        if len(wanted) > MAX_MARKETS:
            _log.warning("betfair stream: %d markets wanted, streaming the first %d", len(wanted), MAX_MARKETS)
            wanted = wanted[:MAX_MARKETS]
        with self._lock:
            if set(wanted) != set(self._wanted):
                self._wanted = wanted
                self._resubscribe = True

    # -- reads -------------------------------------------------------------

    def healthy(self) -> bool:
        with self._lock:
            return (
                self._live
                and not self._stale_503
                and self._conflate_ms == 0
                and time.monotonic() - self._last_msg <= STALL_SECONDS
            )

    def books(self, market_ids: Iterable[str]) -> dict[str, dict]:
        """Streamed books for those of `market_ids` the stream covers right
        now; {} when it's down (the caller prices the rest off ero)."""
        if not self.healthy():
            return {}
        with self._lock:
            subscribed = set(self._subscribed)
        out = {}
        for mid in market_ids:
            if mid in subscribed:
                book = self.cache.book(mid)
                if book is not None:
                    out[mid] = book
        return out

    def state(self) -> dict:
        healthy = self.healthy()
        with self._lock:
            return {
                "healthy": healthy,
                "live": self._live,
                "conflate_ms": self._conflate_ms,
                "stale_503": self._stale_503,
                "markets": len(self._subscribed),
                "connection_id": self._connection_id,
                "connected_for": round(time.monotonic() - self._connected_at) if self._connected_at else None,
                "connects": self.connects,
                "messages": self.messages,
                "mbytes": round(self.bytes / 1e6, 1),
                "quotes": self.cache.quotes,
                "trades": self.cache.trades,
                "dropped_events": self.cache.dropped_events,
                "last_error": self.last_error,
            }

    def summary(self) -> str:
        s = self.state()
        return (
            f"{'live' if s['healthy'] else 'DOWN'} markets={s['markets']} connects={s['connects']} "
            f"msgs={s['messages']} {s['mbytes']}MB quotes={s['quotes']} trades={s['trades']}"
            + (f" dropped={s['dropped_events']}" if s["dropped_events"] else "")
            + (f" last_error={s['last_error']!r}" if s["last_error"] else "")
        )

    # -- the connection thread ----------------------------------------------

    def _run(self) -> None:
        failures = 0
        while not self._stop.is_set():
            with self._lock:
                wanted = self._wanted
            if not wanted:
                self._stop.wait(1.0)
                continue
            try:
                self._session()
                failures = 0
            except _AuthError as exc:
                self.last_error = str(exc)
                _log.warning("betfair stream: session rejected (%s); logging in again", exc)
                try:
                    self._refresh(self._token())
                except Exception as login_exc:  # noqa: BLE001 -- retry on the backoff
                    _log.warning("betfair stream: re-login failed: %s", login_exc)
                failures += 1
            except Exception as exc:  # noqa: BLE001 -- the stream thread must never die
                self.last_error = f"{type(exc).__name__}: {exc}"
                failures += 1
            with self._lock:
                was_live = self._live
                self._live = False
                self._connected_at = None
            if was_live:
                failures = 1  # a drop after a healthy stretch starts the backoff over
            if self._stop.is_set():
                break
            delay = BACKOFF_SECONDS[min(max(failures, 1), len(BACKOFF_SECONDS)) - 1]
            _log.warning(
                "betfair stream: disconnected (%s)%s; reconnecting in %.0fs",
                self.last_error or "closed",
                " -- racing falls back to ero polling meanwhile" if was_live else "",
                delay,
            )
            self._stop.wait(delay)

    def _next_id(self) -> int:
        self._msg_id += 1
        return self._msg_id

    def _session(self) -> None:
        raw = socket.create_connection((STREAM_HOST, STREAM_PORT), timeout=CONNECT_TIMEOUT)
        sock = ssl.create_default_context().wrap_socket(raw, server_hostname=STREAM_HOST)
        try:
            sock.settimeout(RECV_TIMEOUT)
            reader = _LineReader(sock, self._count)
            hello = self._read(reader, deadline=time.monotonic() + CONNECT_TIMEOUT)
            self._connection_id = hello.get("connectionId")
            token = self._token()
            self._send(sock, {"op": "authentication", "id": self._next_id(), "appKey": self._app_key, "session": token})
            status = self._read(reader, deadline=time.monotonic() + CONNECT_TIMEOUT)
            if status.get("statusCode") != "SUCCESS":
                code = status.get("errorCode")
                if code in _AUTH_ERRORS:
                    raise _AuthError(f"{code}: {status.get('errorMessage')}")
                raise RuntimeError(f"authentication failed: {code}: {status.get('errorMessage')}")
            self.connects += 1
            with self._lock:
                self._connected_at = time.monotonic()
                self._last_msg = time.monotonic()
            _log.info(
                "betfair stream: connected (%s, %s connections left)",
                self._connection_id, status.get("connectionsAvailable"),
            )
            self._subscribe(sock)
            while not self._stop.is_set():
                with self._lock:
                    resub = self._resubscribe
                if resub:
                    self._subscribe(sock)
                line = reader.readline()
                if line is None:
                    if time.monotonic() - self._last_msg > STALL_SECONDS:
                        raise RuntimeError(f"no message for {STALL_SECONDS:.0f}s (stalled)")
                    continue
                self._handle(json.loads(line))
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def _subscribe(self, sock) -> None:
        with self._lock:
            wanted = self._wanted
            self._resubscribe = False
            resume = wanted == self._clk_markets and self._initial_clk and self._clk
            added = len(set(wanted) - set(self._subscribed))
            removed = len(set(self._subscribed) - set(wanted))
        msg = {
            "op": "marketSubscription",
            "id": self._next_id(),
            "marketFilter": {"marketIds": list(wanted)},
            "marketDataFilter": {"fields": FIELDS, "ladderLevels": LADDER_LEVELS},
            "conflateMs": 0,
            "heartbeatMs": HEARTBEAT_MS,
        }
        if resume:
            msg["initialClk"], msg["clk"] = self._initial_clk, self._clk
        else:
            with self._lock:
                self._initial_clk = self._clk = None
                self._clk_markets = wanted
            self.cache.retain(wanted)
        self._send(sock, msg)
        with self._lock:
            first = not self._subscribed
            self._subscribed = wanted
        _log.info(
            "betfair stream: %s %d markets%s",
            "resuming" if resume else "subscribing to",
            len(wanted),
            "" if first or resume else f" (+{added} -{removed})",
        )

    def _handle(self, msg: dict) -> None:
        now = time.time()
        with self._lock:
            self._last_msg = time.monotonic()
        self.messages += 1
        op = msg.get("op")
        if op == "status":
            if msg.get("statusCode") != "SUCCESS":
                code = msg.get("errorCode")
                text = f"{code}: {msg.get('errorMessage')}"
                if code in _AUTH_ERRORS:
                    raise _AuthError(text)
                _log.warning("betfair stream: status FAILURE %s", text)
                if msg.get("connectionClosed"):
                    raise RuntimeError(text)
            return
        if op != "mcm":
            return
        if "conflateMs" in msg:
            conflate = int(msg["conflateMs"] or 0)
            with self._lock:
                previous = self._conflate_ms
                self._conflate_ms = conflate
            if conflate and previous != conflate:
                _log.warning(
                    "betfair stream: subscription is CONFLATED (%dms) -- the app key is on the delayed tier; "
                    "racing stays on ero polling", conflate,
                )
        status = msg.get("status")
        with self._lock:
            was_stale = self._stale_503
            self._stale_503 = status == 503
        if status == 503 and not was_stale:
            _log.warning("betfair stream: Betfair reports stale data (status 503); racing falls back to ero")
        elif was_stale and status != 503:
            _log.info("betfair stream: Betfair data current again")
        with self._lock:
            if msg.get("initialClk"):
                self._initial_clk = msg["initialClk"]
            if msg.get("clk"):
                self._clk = msg["clk"]
        ct = msg.get("ct")
        changed = self.cache.apply(msg, now) if msg.get("mc") else set()
        if ct in ("SUB_IMAGE", "RESUB_DELTA"):
            with self._lock:
                became_live = not self._live
                self._live = True
            if became_live:
                _log.info(
                    "betfair stream: live (%s, conflateMs=%s, %d markets imaged)",
                    ct, self._conflate_ms, len(self.cache.market_ids()),
                )
        if changed and self._on_change is not None:
            try:
                self._on_change(changed)
            except Exception:  # noqa: BLE001 -- a consumer bug must not drop the stream
                _log.warning("betfair stream: on_change callback failed", exc_info=True)

    def _send(self, sock, msg: dict) -> None:
        sock.sendall((json.dumps(msg) + "\r\n").encode())

    def _read(self, reader: "_LineReader", deadline: float) -> dict:
        while time.monotonic() < deadline and not self._stop.is_set():
            line = reader.readline()
            if line is not None:
                self.messages += 1
                return json.loads(line)
        raise RuntimeError("timed out waiting for the stream to answer")

    def _count(self, n: int) -> None:
        self.bytes += n


class _LineReader:
    """CRLF-delimited lines off a socket with a short timeout. Not a makefile:
    a buffered socket file can't be read again after one timeout, and the
    stream thread needs a timeout to notice stalls and pending resubscribes."""

    def __init__(self, sock, on_bytes: Callable[[int], None] | None = None) -> None:
        self._sock = sock
        self._buf = bytearray()
        self._on_bytes = on_bytes

    def readline(self) -> bytes | None:
        """The next complete line, or None when nothing arrived within the
        socket timeout. Raises ConnectionError when the server closed it."""
        while True:
            nl = self._buf.find(b"\n")
            if nl >= 0:
                line = bytes(self._buf[: nl + 1])
                del self._buf[: nl + 1]
                return line
            try:
                chunk = self._sock.recv(65536)
            except (socket.timeout, TimeoutError):
                return None
            except ssl.SSLWantReadError:
                return None
            if not chunk:
                raise ConnectionError("stream closed by Betfair")
            if self._on_bytes is not None:
                self._on_bytes(len(chunk))
            self._buf.extend(chunk)

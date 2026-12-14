"""Polymarket's live order books over its public CLOB market websocket, for
every Polymarket token on the US +EV board (since 2026-11-05).

Why: Polymarket's board feed (bookies/polymarket.py) carries a best bid/ask
and no sizes, and `POST /books` over REST can't keep ~9k tokens fresh. So
until now only +EV / traced Polymarket rows had depth (ev_history.PolyBooks),
and the market tape (ev_tape.py) had none at all. The user asked for every
book's liquidity logged; this streams them all.

Ported from the user's predictfun app (app/ws/polymarket.py, feed.py,
sharded.py), keeping what it learned live:

  * wss://ws-subscriptions-clob.polymarket.com/ws/market, no auth. The first
    frame on a connection is {"assets_ids": [...], "type": "market"}; later
    ones {"assets_ids": [...], "operation": "subscribe"|"unsubscribe"},
    <= SUB_BATCH ids a frame. A `book` message is a full snapshot of one token
    (sent on subscribe, and again after trades); `price_change` sets a level
    to an ABSOLUTE size (0 removes it), batched under `price_changes` or flat.
  * Keepalive is a literal "PING" TEXT frame every 10s (answered "PONG"), on
    top of protocol pings. Miss it and the venue drops the connection.
  * <= MAX_KEYS tokens a connection: predictfun's bench (2026-10-06) had one
    socket carry 2.5-4k cleanly but the whole ~7k board drop twice in 90s, so
    it shards at 1,000. Routing is sticky (a token stays on its shard until
    unwanted); a new shard opens when every one is full, up to MAX_SHARDS.
  * Silence is not death (a quiet book is a fine book), but drift is
    invisible from inside the stream, so a quiet shard is spot-checked
    against REST `/books` (PROBE_*): two strikes in a row = reconnect and
    resubscribe from scratch. PONGs count as life for the dead-air timer.

Books are kept in Polymarket's own units (price = probability of a $1
share, size = shares) on both sides. `books(tokens)` serves only books from a
live connection that are younger than MAX_AGE since last confirmed.
"""
from __future__ import annotations

import logging
import random
import threading
import time
from collections.abc import Iterable

try:
    import orjson as _orjson
except ImportError:  # pragma: no cover
    _orjson = None
import json

_log = logging.getLogger(__name__)

URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
SUB_BATCH = 500
MAX_KEYS = 1000
MAX_SHARDS = 16
KEEPALIVE = 10.0
DEAD_AIR = 60.0         # nothing at all (not even PONG) this long = reconnect
PROBE_QUIET = 30.0      # a shard with no book message this long gets probed
PROBE_EVERY = 60.0
PROBE_SAMPLE = 5
PROBE_TOL = 0.005
PROBE_STRIKES = 2
PRUNE_AFTER = 900.0     # a token nobody asked for this long is unsubscribed
MAX_AGE = 600.0         # a book not confirmed (snapshot/change/probe) this long isn't served
BACKOFF_MIN, BACKOFF_MAX = 1.0, 30.0


def _loads(raw):
    return _orjson.loads(raw) if _orjson is not None else json.loads(raw)


def _f(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


class Book:
    __slots__ = ("bids", "asks", "ts")

    def __init__(self) -> None:
        self.bids: dict[float, float] = {}
        self.asks: dict[float, float] = {}
        self.ts = 0.0  # wall clock of the last snapshot / change / probe agreement

    def top(self, n: int = 3) -> tuple[list, list]:
        """([[price, shares], ...] best first) for bids and asks."""
        # dict() copies in one C call, so the shard thread mutating a level
        # can't land mid-iteration of the sort.
        bids = sorted(dict(self.bids).items(), key=lambda kv: -kv[0])[:n]
        asks = sorted(dict(self.asks).items(), key=lambda kv: kv[0])[:n]
        return [list(x) for x in bids], [list(x) for x in asks]

    def best(self) -> tuple[float | None, float | None]:
        bids, asks = dict(self.bids), dict(self.asks)
        return (max(bids) if bids else None, min(asks) if asks else None)


def apply_message(books: dict[str, Book], msg: dict, now: float) -> int:
    """Apply one market-channel message to `books` (token -> Book), creating
    books for tokens in `books`' key space only when they're subscribed --
    the caller passes its own dict. Returns how many books it touched."""
    event = msg.get("event_type") or msg.get("type")
    if event == "book":
        tok = msg.get("asset_id")
        if not tok:
            return 0
        b = books.setdefault(tok, Book())
        b.bids = {p: s for lv in msg.get("bids") or () if (p := _f(lv.get("price"))) is not None
                  and (s := _f(lv.get("size"))) is not None and s > 0}
        b.asks = {p: s for lv in msg.get("asks") or () if (p := _f(lv.get("price"))) is not None
                  and (s := _f(lv.get("size"))) is not None and s > 0}
        b.ts = now
        return 1
    if event == "price_change":
        changes = msg.get("price_changes")
        if not isinstance(changes, list):
            changes = [msg]
        n = 0
        for ch in changes:
            if not isinstance(ch, dict):
                continue
            tok = ch.get("asset_id") or msg.get("asset_id")
            p, s = _f(ch.get("price")), _f(ch.get("size"))
            side = (ch.get("side") or "").upper()
            if not tok or p is None or s is None or side not in ("BUY", "SELL"):
                continue
            b = books.get(tok)
            if b is None:
                continue  # no snapshot yet: a lone level would be a wrong book
            lv = b.bids if side == "BUY" else b.asks
            if s > 0:
                lv[p] = s
            else:
                lv.pop(p, None)
            b.ts = now
            n += 1
        return n
    return 0


class _Shard(threading.Thread):
    def __init__(self, pool: "PolymarketBooks", idx: int) -> None:
        super().__init__(name=f"poly-ws-{idx}", daemon=True)
        self.pool = pool
        self.idx = idx
        self.tokens: set[str] = set()       # placed here (pool lock)
        self._subscribed: set[str] = set()  # sent on the live connection
        self._pending_unsub: set[str] = set()
        self.books: dict[str, Book] = {}
        self.connected = False
        self.last_msg = 0.0
        self.last_book = 0.0
        self._strikes = 0
        self._last_probe = 0.0
        self._force = None
        self.stats = {"connects": 0, "messages": 0, "probes": 0, "probe_fails": 0}

    # -- the connection ---------------------------------------------------
    def run(self) -> None:
        backoff = BACKOFF_MIN
        while not self.pool._stop.is_set():
            with self.pool._lock:
                idle = not self.tokens
            if idle:
                self.pool._stop.wait(2.0)
                continue
            started = time.monotonic()
            try:
                self._connect_once()
            except Exception as e:  # noqa: BLE001 -- reconnect on anything
                _log.info("polymarket ws[%d]: %s; reconnecting in %.0fs", self.idx, e, backoff)
            self.connected = False
            self._subscribed.clear()
            if time.monotonic() - started > 60:
                backoff = BACKOFF_MIN
            self.pool._stop.wait(backoff)
            backoff = min(backoff * 2, BACKOFF_MAX)

    def _connect_once(self) -> None:
        import websocket  # websocket-client

        ws = websocket.create_connection(URL, timeout=10, enable_multithread=True, skip_utf8_validation=True)
        try:
            ws.settimeout(1.0)
            self.connected = True
            self.stats["connects"] += 1
            self.last_msg = self.last_book = time.monotonic()
            self._strikes = 0
            self._force = None
            first = True
            last_ping = 0.0
            while not self.pool._stop.is_set():
                with self.pool._lock:
                    want = set(self.tokens)
                add = sorted(want - self._subscribed)
                drop = sorted(self._subscribed - want)
                for i in range(0, len(add), SUB_BATCH):
                    batch = add[i:i + SUB_BATCH]
                    frame = {"assets_ids": batch, "type": "market"} if first else \
                        {"assets_ids": batch, "operation": "subscribe"}
                    ws.send(json.dumps(frame))
                    first = False
                    self._subscribed.update(batch)
                for i in range(0, len(drop), SUB_BATCH):
                    batch = drop[i:i + SUB_BATCH]
                    ws.send(json.dumps({"assets_ids": batch, "operation": "unsubscribe"}))
                    self._subscribed.difference_update(batch)
                    for t in batch:
                        self.books.pop(t, None)
                now = time.monotonic()
                if now - last_ping >= KEEPALIVE:
                    ws.send("PING")
                    ws.ping()
                    last_ping = now
                if now - self.last_msg > DEAD_AIR:
                    raise ConnectionError(f"no traffic for {DEAD_AIR:.0f}s")
                if self._force:
                    raise ConnectionError(self._force)
                if now - self.last_book > PROBE_QUIET and now - self._last_probe > PROBE_EVERY:
                    self._last_probe = now
                    threading.Thread(target=self._probe, daemon=True, name=f"poly-ws-probe-{self.idx}").start()
                try:
                    raw = ws.recv()
                except websocket.WebSocketTimeoutException:
                    continue
                self.last_msg = time.monotonic()
                if not raw or (len(raw) <= 6 and raw.strip() in ("PONG", "PING", b"PONG", b"PING")):
                    continue
                try:
                    payload = _loads(raw)
                except ValueError:
                    continue
                wall = time.time()
                touched = 0
                for msg in payload if isinstance(payload, list) else (payload,):
                    if isinstance(msg, dict):
                        try:
                            touched += apply_message(self.books, msg, wall)
                        except Exception:  # noqa: BLE001 -- one bad message never kills the socket
                            pass
                if touched:
                    self.last_book = self.last_msg
                self.stats["messages"] += 1
        finally:
            try:
                ws.close()
            except Exception:  # noqa: BLE001
                pass

    def _probe(self) -> None:
        """REST spot-check of a few books (predictfun feed.py's watchdog):
        agreement refreshes their timestamp, disagreement twice running
        forces a reconnect."""
        sample = [t for t, b in list(self.books.items()) if b.bids or b.asks]
        if not sample:
            return
        sample = random.sample(sample, min(PROBE_SAMPLE, len(sample)))
        try:
            rest = self.pool._rest_books(sample)
        except Exception:  # noqa: BLE001 -- a REST failure says nothing about the socket
            return
        self.stats["probes"] += 1
        bad = 0
        for t in sample:
            b, r = self.books.get(t), rest.get(t)
            if b is None or r is None:
                continue
            (bb, ba), (rb, ra) = b.best(), r
            ok = all((x is None and y is None) or (x is not None and y is not None and abs(x - y) <= PROBE_TOL)
                     for x, y in ((bb, rb), (ba, ra)))
            if ok:
                b.ts = time.time()
            else:
                bad += 1
        if bad:
            self._strikes += 1
            self.stats["probe_fails"] += 1
            if self._strikes >= PROBE_STRIKES:
                self._force = f"REST disagreed on {bad}/{len(sample)} books twice running"
        else:
            self._strikes = 0


class PolymarketBooks:
    """The pool. `want(tokens)` each cycle (order irrelevant); `books(tokens)`
    -> {token: (bids, asks, ts)} for live, recent ones."""

    def __init__(self, max_keys: int = MAX_KEYS, max_shards: int = MAX_SHARDS) -> None:
        self.max_keys = max_keys
        self.max_shards = max_shards
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._shards: list[_Shard] = []
        self._where: dict[str, _Shard] = {}
        self._asked: dict[str, float] = {}
        self._session = None
        self.shed = 0

    def stop(self) -> None:
        self._stop.set()

    def want(self, tokens: Iterable[str], now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        with self._lock:
            for t in tokens:
                if not t:
                    continue
                self._asked[t] = now
                if t in self._where:
                    continue
                shard = min((s for s in self._shards if len(s.tokens) < self.max_keys),
                            key=lambda s: len(s.tokens), default=None)
                if shard is None:
                    if len(self._shards) >= self.max_shards:
                        self.shed += 1
                        continue
                    shard = _Shard(self, len(self._shards))
                    self._shards.append(shard)
                    shard.start()
                shard.tokens.add(t)
                self._where[t] = shard
            for t in [t for t, ts in self._asked.items() if now - ts > PRUNE_AFTER]:
                del self._asked[t]
                shard = self._where.pop(t, None)
                if shard is not None:
                    shard.tokens.discard(t)

    def books(self, tokens: Iterable[str], since: float | None = None) -> dict[str, tuple[list, list, float]]:
        """{token: (bids, asks, ts)}; with `since`, only books touched after
        it (the tape's per-cycle pass: ~14k books, most unchanged)."""
        now = time.time()
        out = {}
        for t in tokens:
            shard = self._where.get(t)
            if shard is None or not shard.connected:
                continue
            b = shard.books.get(t)
            if b is None or now - b.ts > MAX_AGE or (since is not None and b.ts <= since):
                continue
            bids, asks = b.top(3)
            out[t] = (bids, asks, b.ts)
        return out

    def status(self) -> dict:
        with self._lock:
            shards = list(self._shards)
        return {
            "shards": len(shards),
            "connected": sum(s.connected for s in shards),
            "tokens": sum(len(s.tokens) for s in shards),
            "books": sum(len(s.books) for s in shards),
            "shed": self.shed,
            "reconnects": sum(max(s.stats["connects"] - 1, 0) for s in shards),
            "probe_fails": sum(s.stats["probe_fails"] for s in shards),
        }

    def _rest_books(self, tokens: list[str]) -> dict[str, tuple[float | None, float | None]]:
        import requests

        from .polymarket_orderbook import CLOB_BASE
        from .request_log import instrument_session

        if self._session is None:
            self._session = requests.Session()
            instrument_session(self._session, "polymarket", cooldown_statuses=frozenset())
        resp = self._session.post(f"{CLOB_BASE}/books", json=[{"token_id": t} for t in tokens], timeout=15)
        resp.raise_for_status()
        out = {}
        for raw in resp.json() or ():
            tok = raw.get("asset_id")
            if not tok:
                continue
            bids = [p for lv in raw.get("bids") or () if (p := _f(lv.get("price"))) is not None and (_f(lv.get("size")) or 0) > 0]
            asks = [p for lv in raw.get("asks") or () if (p := _f(lv.get("price"))) is not None and (_f(lv.get("size")) or 0) > 0]
            out[tok] = (max(bids) if bids else None, min(asks) if asks else None)
        return out


_POOL: PolymarketBooks | None = None
_POOL_LOCK = threading.Lock()


def pool() -> PolymarketBooks:
    """The process's one pool (shared by the tape and PolyBooks)."""
    global _POOL
    with _POOL_LOCK:
        if _POOL is None:
            _POOL = PolymarketBooks()
        return _POOL


# -- the depth process -------------------------------------------------------
#
# The stream runs in its OWN process, not the server's. In-process, 14 shard
# threads parsing ~14k books competed with the board for the GIL: the tape's
# pass took 1-7s a cycle and the EV snapshot slowed with it (2026-11-06, the
# same GIL-short reader predictfun's feed.py warns about). The child owns the
# pool, writes `depth` rows to the tape database itself (changed books only,
# every WRITE_EVERY seconds), and the server only tells it which tokens to
# follow and as what outcome.

WRITE_EVERY = 2.0


# Most depth rows the child holds while the database stays locked (the
# newest kept). ~2k rows a pass at most, so this is many minutes of them.
PENDING_MAX = 200_000


def depth_process_main(conn, db_path: str) -> None:
    """Child entry point. `conn` (a Pipe end) receives ("set", {token:
    [match_key, align_key, outcome]}) / ("drop", [token]) / ("status", None)
    / ("stop", None), and answers each ("status", None) with ONE ("status",
    pool.status()) -- never unasked. Caught live 2026-11-06: the child used
    to push a status every 10s while the parent drained them only once per
    recorder cycle; when cycles stretched to ~15 minutes the pushes filled
    the pipe, the child blocked in send() and stopped reading, the parent
    blocked sending it the next token map, and the recorder (history + tape)
    sat deadlocked for 12 hours. With at most one small reply in flight the
    child's send can never fill the pipe."""
    import sqlite3

    books = PolymarketBooks()
    ident: dict[str, list] = {}
    written: dict[str, str] = {}
    # 120s busy timeout, as the tape's own writer: the Checkpointer's
    # TRUNCATE holds every writer off while it rewinds the WAL, and on the
    # HDD that takes 30-75s. Caught live 2026-11-07: with 30s here the
    # insert raised "database is locked", the child exited (code 1) right
    # after every long TRUNCATE -- ~40 restarts a night, each an ntfy alert
    # and a gap in the depth rows.
    db = sqlite3.connect(db_path, timeout=120)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    since = None
    rows_total = 0
    pending: list = []  # rows a locked write couldn't land yet; retried next pass
    status_wanted = False
    try:
        while True:
            deadline = time.monotonic() + WRITE_EVERY
            while True:
                left = deadline - time.monotonic()
                if left <= 0 or not conn.poll(left):
                    break
                kind, data = conn.recv()
                if kind == "stop":
                    return
                if kind == "status":
                    status_wanted = True
                elif kind == "set":
                    ident.update(data)
                elif kind == "drop":
                    for t in data:
                        ident.pop(t, None)
                        written.pop(t, None)
            tokens = list(ident)
            books.want(tokens)
            now = time.time()
            got = books.books(tokens, since=since - 1.0) if since is not None else books.books(tokens)
            new = [t for t in tokens if t not in written and t not in got]
            if new:
                got.update(books.books(new))
            since = now
            rows = []
            for tok, (bids, asks, _ts) in got.items():
                who = ident.get(tok)
                if who is None:
                    continue
                key = json.dumps([bids, asks], separators=(",", ":"))
                if written.get(tok) == key:
                    continue
                written[tok] = key
                rows.append([now, "polymarket", tok, *who, json.dumps(bids, separators=(",", ":")),
                             json.dumps(asks, separators=(",", ":"))])
            pending.extend(rows)
            if pending:
                try:
                    with db:
                        db.execute(
                            "INSERT INTO depth (ts, bookie, token, match_key, align_key, outcome, bids, asks)"
                            " SELECT j.value->>0, j.value->>1, j.value->>2, j.value->>3, j.value->>4,"
                            " j.value->>5, j.value->>6, j.value->>7 FROM json_each(?) AS j",
                            (json.dumps(pending, separators=(",", ":")),))
                except sqlite3.OperationalError:
                    # Still locked past the busy timeout: keep the rows (they
                    # carry their own read time) and retry next pass, rather
                    # than dying and losing them with the child's state.
                    _log.warning("depth child: write failed (%d rows kept for retry)", len(pending), exc_info=True)
                    del pending[:-PENDING_MAX]  # bounded: a database locked for good can't eat the RAM
                else:
                    rows_total += len(pending)
                    pending = []
            if status_wanted:
                status_wanted = False
                conn.send(("status", {**books.status(), "depth_rows": rows_total, "following": len(ident)}))
    except (EOFError, OSError, KeyboardInterrupt):
        return  # the server went away
    finally:
        books.stop()
        db.close()


class DepthProcess:
    """The server's handle on the child: `follow({token: ident})` each cycle
    with the full current map (only differences cross the pipe); restarts
    the child if it died, resending the whole map."""

    def __init__(self, db_path) -> None:
        self.db_path = str(db_path)
        self._proc = None
        self._conn = None
        self._sent: dict[str, tuple] = {}
        self._asked = False  # a ("status", None) is out, its reply not yet read
        self.status: dict = {}
        self.status_ts: float | None = None  # when the last reply came back
        self.started_ts: float | None = None
        self.restarts: list[float] = []  # when the child was found dead and restarted

    def _start(self) -> None:
        import multiprocessing as mp

        ctx = mp.get_context("spawn")
        parent, child = ctx.Pipe()
        proc = ctx.Process(target=depth_process_main, args=(child, self.db_path),
                           name="polymarket-depth", daemon=True)
        proc.start()
        child.close()
        self._proc, self._conn, self._sent, self._asked = proc, parent, {}, False
        self.started_ts, self.status_ts = time.time(), None
        _log.info("polymarket depth process started (pid %s)", proc.pid)

    def follow(self, idents: dict[str, tuple]) -> None:
        if self._proc is None or not self._proc.is_alive():
            if self._proc is not None:
                _log.warning("polymarket depth process exited (code %s); restarting", self._proc.exitcode)
                self.restarts = [t for t in self.restarts if t > time.time() - 3600] + [time.time()]
            self._start()
        add = {t: list(v) for t, v in idents.items() if self._sent.get(t) != v}
        drop = [t for t in self._sent if t not in idents]
        try:
            if add:
                self._conn.send(("set", add))
            if drop:
                self._conn.send(("drop", drop))
            while self._conn.poll():
                kind, data = self._conn.recv()
                if kind == "status":
                    self.status = data
                    self.status_ts = time.time()
                    self._asked = False
            if not self._asked:
                self._conn.send(("status", None))  # read on a later call
                self._asked = True
        except (EOFError, OSError, BrokenPipeError):
            self._proc = None  # restarted next call
            return
        self._sent = dict(idents)

    def health(self) -> dict:
        """For /api/ev/health: is the child up, and how long since it last
        answered a status request (it's asked once per recorder cycle)."""
        now = time.time()
        return {
            "alive": self._proc is not None and self._proc.is_alive(),
            "started_age": None if self.started_ts is None else now - self.started_ts,
            "status_age": None if self.status_ts is None else now - self.status_ts,
            "connected": self.status.get("connected"), "shards": self.status.get("shards"),
            "depth_rows": self.status.get("depth_rows"),
            "restarts_1h": sum(1 for t in self.restarts if t > now - 3600),
        }

    def stop(self) -> None:
        try:
            if self._conn is not None:
                self._conn.send(("stop", None))
        except (EOFError, OSError):
            pass

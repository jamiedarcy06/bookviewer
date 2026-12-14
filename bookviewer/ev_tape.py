"""The +EV market tape: every outcome of every market the EV model sees,
with every book's quote, on every change -- +EV or not (since 2026-11-05).

Why it exists
-------------
ev_history only keeps what was +EV under the model and settings live at the
time: a spell opens when a bettable price beats the fair, a closing line
exists only for spells that reached TRACE_EV, and the fair's inputs only from
2026-11-05. So no backtest could ask "what if the hold cutoff were 10c, not
5c?", "what was the closing line of a +1% bet?", or "what did a market look
like when nothing on it was +EV?" -- the rows were never written. The user
asked (2026-11-05) for everything a backtest could need to be logged; this is
the raw model input, from which any fair model / threshold / book set can be
replayed exactly, and the closing line of any market is its last state
before it left the view (EvTape.closing_line -- not simply "before the
start": the view can close a little before the stamped start).

What is recorded
----------------
* `tape` -- one row per (outcome, change): ts, sport, match key, align_key,
  outcome label, and `q`, the JSON of ev.tape_records (pairing identity, the
  complement label, and per book [executable price, headline/mid odds,
  executable odds, depth, top size, via]). Written only when an outcome's
  record differs from the last one written; `q` NULL = the outcome left the
  model's view (book(s) pulled it, its props aged out of EV_MAX_AGE, or the
  match started -- the board is pre-match only). The first cycle after a
  start writes every outcome (a keyframe), so no outcome's state ever
  depends on a previous process's memory.
* `matches` -- match key -> label, sport, start (kept current; books move
  starts), first/last seen.
* `depth` -- Polymarket's order book per outcome (bids/asks JSON, top 3
  levels best first, [price as probability, shares] -- Polymarket's own
  units), streamed for EVERY Polymarket token on the tape
  (polymarket_ws; its board feed carries no sizes), written when the top 3
  levels change, checked every 2s -- by a child process
  (polymarket_ws.DepthProcess), so 14 sockets' parsing never takes the
  server's GIL. A book the stream can't vouch for (shard
  down, not yet snapshotted, unconfirmed > MAX_AGE) writes nothing: no row
  is "unknown", an empty list is an empty book.
  Kalshi's and Poly US's books land in the same table (bookie "kalshi" /
  "polymarket_us", token = "{market}|{side}"), polled over REST by
  rest_depth.RestDepth: the markets around a +EV or traced row every
  10-30s, the rest swept slowly; each row is stamped with the time its book
  was read.
* `settings` -- every change of what the live model ran with (the fair hold
  cutoff, the bettable book set, the guard constants), so a spell can be
  read against the settings that produced it.
* `runs` -- one row per server process (since 2026-11-06): its start
  (`run_ts`), pid, a fingerprint of the code it ran (`code`: git HEAD + a
  hash of every bookviewer .py, since the tree is mostly uncommitted), and
  `stopped_ts`/`stop` when it shut down cleanly. NULL stopped_ts = killed or
  crashed: its last `cycles` row is the last moment anything was vouched for.
* `cycles` -- one row per recorder cycle per sport (since 2026-11-06): what
  tells a QUIET market from a DEAD recorder. The tape writes only changes,
  so "no row since t" means "unchanged" only while cycles kept coming: a
  gap in `cycles` longer than a cycle is an outage, and every outcome's
  state across it is unknown. Each row also carries `computed_ts` (when the
  EV compute behind it ran -- a stalled compute serves an older board) and
  `books`: {bookie: [moneyline last fetched, props last fetched, error]}
  (epoch seconds; error = the book's current failure, else null), so a book
  that was down, or not yet loaded after a restart, is told apart from one
  that pulled its prices.

Change detection is cheap: DataStore keeps each market's records tuple by
identity while the market is unchanged (its EV memo), so a cycle compares
only markets that moved, outcome by outcome on the JSON string.

Storage: G:\\bookviewer\\ev_tape.sqlite3 (BOOKVIEWER_EV_TAPE_DB overrides),
its own file so the history's hot tables stay small. WAL; one transaction a
cycle, every table written with ONE json_each statement (never one execute
per row -- see ev_history: sqlite3 drops the GIL on every row step).
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path

_log = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tape (
    ts REAL NOT NULL,
    sport TEXT NOT NULL,
    match_key TEXT NOT NULL,
    align_key TEXT NOT NULL,
    outcome TEXT NOT NULL,
    q TEXT
);
CREATE INDEX IF NOT EXISTS tape_market ON tape(match_key, align_key, ts);
CREATE INDEX IF NOT EXISTS tape_ts ON tape(ts);
CREATE TABLE IF NOT EXISTS matches (
    match_key TEXT PRIMARY KEY,
    sport TEXT NOT NULL,
    match TEXT NOT NULL,
    start_ts REAL,
    first_ts REAL NOT NULL,
    last_ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS matches_start ON matches(start_ts);
CREATE TABLE IF NOT EXISTS depth (
    ts REAL NOT NULL,
    bookie TEXT NOT NULL,
    token TEXT NOT NULL,
    match_key TEXT NOT NULL,
    align_key TEXT NOT NULL,
    outcome TEXT NOT NULL,
    bids TEXT,
    asks TEXT
);
CREATE INDEX IF NOT EXISTS depth_market ON depth(match_key, align_key, ts);
CREATE INDEX IF NOT EXISTS depth_token ON depth(token, ts);
CREATE TABLE IF NOT EXISTS settings (
    ts REAL NOT NULL,
    key TEXT NOT NULL,
    value TEXT
);
CREATE TABLE IF NOT EXISTS runs (
    run_ts REAL PRIMARY KEY,
    pid INTEGER,
    code TEXT,
    stopped_ts REAL,
    stop TEXT
);
CREATE TABLE IF NOT EXISTS cycles (
    ts REAL NOT NULL,
    run_ts REAL NOT NULL,
    sport TEXT NOT NULL,
    computed_ts REAL,
    markets INTEGER,
    outcomes INTEGER,
    books TEXT
);
CREATE INDEX IF NOT EXISTS cycles_ts ON cycles(sport, ts);
"""

# Matches' last_ts is refreshed at most this often (a row per match per
# cycle would be pointless churn); start/label changes write at once.
MATCH_TOUCH_SECONDS = 300.0


def default_tape_path() -> Path:
    override = os.environ.get("BOOKVIEWER_EV_TAPE_DB")
    if override:
        return Path(override)
    from .ev_history import default_db_path

    return default_db_path().with_name("ev_tape.sqlite3")


def _start_ts(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso).timestamp()
    except ValueError:
        return None


def model_settings() -> dict[str, str]:
    """What the live EV model is running with, as strings (the `settings`
    table logs every change)."""
    from . import ev

    return {
        "fair_max_spread": repr(ev.fair_max_spread()),
        "bettable": ",".join(sorted(ev.BETTABLE)),
        "source_weights": json.dumps(ev.SOURCE_WEIGHTS, sort_keys=True),
        "guards": json.dumps({
            "venue_cross_max": ev.VENUE_CROSS_MAX, "pinnacle_max_overround": ev.PINNACLE_MAX_OVERROUND,
            "exchange_pair_sum": ev.EXCHANGE_PAIR_SUM, "max_disagreement": ev.MAX_DISAGREEMENT,
            "min_price": ev.MIN_PRICE, "devig": ev.DEVIG_METHOD,
        }, sort_keys=True),
    }


def code_version() -> str:
    """git HEAD + a hash of every bookviewer .py file's bytes: the working
    tree is mostly uncommitted, so the commit alone says little about what
    ran. ~5MB read once at startup."""
    import hashlib
    import subprocess

    root = Path(__file__).resolve().parent
    h = hashlib.sha1()
    for f in sorted(root.rglob("*.py")):
        try:
            h.update(f.relative_to(root).as_posix().encode())
            h.update(f.read_bytes())
        except OSError:
            continue
    head = "nogit"
    try:
        head = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=root.parent, capture_output=True,
                              text=True, timeout=10).stdout.strip() or "nogit"
    except (OSError, subprocess.SubprocessError):
        pass
    return f"{head}+{h.hexdigest()[:12]}"


class EvTape:
    def __init__(self, path: Path | str | None = None, run_ts: float | None = None) -> None:
        self.path = Path(path) if path is not None else default_tape_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # 120s: the Checkpointer's TRUNCATE holds writers off (ev_history).
        self._conn = sqlite3.connect(self.path, check_same_thread=False, timeout=120)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        # Checkpoints run off-thread (ev_history.Checkpointer), never in a commit.
        self._conn.execute("PRAGMA wal_autocheckpoint=0")
        self._conn.execute("PRAGMA journal_size_limit=67108864")
        self._conn.executescript(_SCHEMA)
        self._lock = threading.Lock()
        # (match key, align_key) -> (records tuple last seen, {outcome: json written})
        self._markets: dict[tuple[str, str], tuple[tuple, dict[str, str]]] = {}
        self._sport_of: dict[tuple[str, str], str] = {}
        self._matches: dict[str, tuple[str, float | None, float]] = {}  # key -> (label, start, last written)
        self._settings: dict[str, str] = {}
        # Polymarket token -> (match key, align_key, outcome), from the records
        self._poly: dict[str, tuple[str, str, str]] = {}
        self._poly_of: dict[tuple[str, str, str], str] = {}
        self._depth_written: dict[str, str] = {}
        # (bookie, "market|side") -> (match key, align_key, outcome): the
        # Kalshi / Poly US outcomes on the tape, for rest_depth.RestDepth.
        self._rest: dict[tuple[str, str], tuple[str, str, str]] = {}
        self._rest_of: dict[tuple[str, str, str], list[tuple[str, str]]] = {}
        self.stats: dict = {"rows": 0, "cycles": 0}
        self.run_ts = time.time() if run_ts is None else run_ts
        try:
            code = code_version()
        except Exception:  # noqa: BLE001 -- never blocks taping
            code = None
        with self._conn:
            self._conn.execute("INSERT OR REPLACE INTO runs (run_ts, pid, code) VALUES (?, ?, ?)",
                               (self.run_ts, os.getpid(), code))
        self._closed = False

    def close(self, reason: str = "clean") -> None:
        """Mark this run stopped (runs.stopped_ts) and close. A run left
        with NULL stopped_ts was killed or crashed."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                with self._conn:
                    self._conn.execute("UPDATE runs SET stopped_ts = ?, stop = ? WHERE run_ts = ?",
                                       (time.time(), reason, self.run_ts))
            except sqlite3.Error:
                _log.warning("ev tape: couldn't mark the run stopped", exc_info=True)
            self._conn.close()

    def rest_refs(self) -> dict[tuple[str, str], tuple[str, str, str]]:
        """Every Kalshi / Poly US outcome ref on the tape (rest_depth)."""
        with self._lock:
            return dict(self._rest)

    def closing_idents(self, window: float, now: float | None = None) -> set[tuple[str, str, str]]:
        """REST-polled outcomes of the main markets (moneyline, line, total)
        of games starting within `window` seconds: rest_depth reads them
        ahead of the untouched rest so the book's depth AT THE CLOSE is on
        record (2026-11-07: ~93% of Kalshi / Poly US markets had never been
        read, near kickoff or not)."""
        now = time.time() if now is None else now
        out = set()
        with self._lock:
            idents = list(self._rest.values())
        for ident in idents:
            mk, ak, _ = ident
            known = self._matches.get(mk)
            start = known[1] if known is not None else None
            if start is None or not 0 <= start - now <= window:
                continue
            if ak == "match_winner" or ak.partition("_")[2] in ("line", "total_points"):
                out.add(ident)
        return out

    def write_depth(self, rows: list[list]) -> None:
        """rest_depth's rows: [ts, bookie, token, match key, align_key,
        outcome, bids json, asks json], one statement."""
        if rows and not self._closed:
            self._write([], [], [], rows)
            self.stats["rest_depth_rows"] = self.stats.get("rest_depth_rows", 0) + len(rows)

    def _track_rest(self, ident: tuple[str, str, str], q: str | None) -> None:
        for key in self._rest_of.pop(ident, ()):
            if self._rest.get(key) == ident:
                del self._rest[key]
        if q is None or '"refs"' not in q:
            return
        refs = json.loads(q).get("refs") or {}
        keys = [(b, r) for b, r in refs.items() if r]
        for key in keys:
            self._rest[key] = ident
        if keys:
            self._rest_of[ident] = keys

    def _track_token(self, ident: tuple[str, str, str], q: str | None) -> None:
        self._track_rest(ident, q)
        old = self._poly_of.pop(ident, None)
        if old is not None and self._poly.get(old) == ident:
            del self._poly[old]
        if q is None or '"poly_token"' not in q:
            return
        tok = json.loads(q).get("poly_token")
        if tok:
            self._poly_of[ident] = tok
            self._poly[tok] = ident

    def record(self, tapes: list[tuple[str, list[tuple]]], now: float | None = None,
               settings: dict[str, str] | None = None, books=None,
               health: dict[str, dict] | None = None) -> int:
        """One cycle: `tapes` = [(sport, DataStore.ev_tape() list)], every
        store; `books` = a polymarket_ws.PolymarketBooks to stream every
        Polymarket token on the tape through (None = no depth); `health` =
        {sport: {"computed_ts": epoch, "books": {bookie: [ml_ts, props_ts,
        error]}}} (DataStore.book_health) for the `cycles` row every sport
        in `tapes` gets. Returns the number of tape rows written."""
        t_start = time.perf_counter()
        now = time.time() if now is None else now
        rows: list[list] = []
        match_rows: list[list] = []
        seen: set[tuple[str, str]] = set()
        for sport, entries in tapes:
            for match_key, label, start_iso, align_key, records in entries:
                mk = (match_key, align_key)
                seen.add(mk)
                self._sport_of[mk] = sport
                start = _start_ts(start_iso)
                known = self._matches.get(match_key)
                if known is None or known[0] != label or known[1] != start or now - known[2] >= MATCH_TOUCH_SECONDS:
                    self._matches[match_key] = (label, start, now)
                    match_rows.append([match_key, sport, label, start, now])
                prev = self._markets.get(mk)
                if prev is not None and prev[0] is records:
                    continue  # unchanged market (same tuple object)
                written = prev[1] if prev is not None else {}
                current: dict[str, str] = {}
                for outcome, q in records:
                    current[outcome] = q
                    if written.get(outcome) != q:
                        rows.append([now, sport, match_key, align_key, outcome, q])
                        self._track_token((match_key, align_key, outcome), q)
                for outcome in written.keys() - current.keys():
                    rows.append([now, sport, match_key, align_key, outcome, None])
                    self._track_token((match_key, align_key, outcome), None)
                self._markets[mk] = (records, current)
        # Markets gone from the model's view entirely: every outcome ends.
        # Only for sports reported this cycle -- a store missing from one
        # cycle says nothing about its markets.
        sports = {s for s, _ in tapes}
        for mk in [k for k in self._markets if k not in seen and self._sport_of.get(k) in sports]:
            _, written = self._markets.pop(mk)
            sport = self._sport_of.pop(mk, "")
            rows.extend([now, sport, mk[0], mk[1], o, None] for o in written)
            for o in written:
                self._track_token((mk[0], mk[1], o), None)
        t_depth = time.perf_counter()
        depth_rows = []
        if books is not None and hasattr(books, "follow"):
            # polymarket_ws.DepthProcess: the stream lives in its own process
            # and writes `depth` itself; it only needs the token map.
            books.follow(self._poly)
            self.stats["poly_ws"] = books.status
            self.stats["poly_tokens"] = len(self._poly)
        elif books is not None:
            depth_rows = self._depth_rows(books, now)
        t_write = time.perf_counter()
        setting_rows = []
        for k, v in (settings or {}).items():
            if self._settings.get(k) != v:
                self._settings[k] = v
                setting_rows.append([now, k, v])
        cycle_rows = []
        for sport, entries in tapes:
            h = (health or {}).get(sport) or {}
            cycle_rows.append([now, self.run_ts, sport, h.get("computed_ts"), len(entries),
                               sum(len(e[4]) for e in entries),
                               json.dumps(h["books"], separators=(",", ":")) if h.get("books") is not None else None])
        self._write(rows, match_rows, setting_rows, depth_rows, cycle_rows)
        t_end = time.perf_counter()
        self.stats["diff_ms"] = round((t_depth - t_start) * 1000, 1)
        self.stats["depth_ms"] = round((t_write - t_depth) * 1000, 1)
        self.stats["sql_ms"] = round((t_end - t_write) * 1000, 1)
        self.stats["rows"] += len(rows)
        self.stats["depth_rows"] = self.stats.get("depth_rows", 0) + len(depth_rows)
        self.stats["poly_tokens"] = len(self._poly)
        self.stats["cycles"] += 1
        self.stats["last_rows"] = len(rows)
        self.stats["markets"] = len(self._markets)
        return len(rows)

    def _depth_rows(self, books, now: float) -> list[list]:
        tokens = list(self._poly)
        books.want(tokens)
        out = []
        # Only books touched since the last pass, plus tokens new to the tape
        # (their book may predate it): re-serialising ~14k unchanged books a
        # cycle cost ~5s of GIL (2026-11-06).
        since, self._depth_since = getattr(self, "_depth_since", None), time.time()
        new = [t for t in tokens if t not in self._depth_written]
        got = books.books(tokens, since=since - 1.0) if since is not None else books.books(tokens)
        if since is not None and new:
            got.update(books.books(new))
        for tok, (bids, asks, _ts) in got.items():
            ident = self._poly.get(tok)
            if ident is None:
                continue
            key = json.dumps([bids, asks], separators=(",", ":"))
            if self._depth_written.get(tok) == key:
                continue
            self._depth_written[tok] = key
            out.append([now, "polymarket", tok, *ident,
                        json.dumps(bids, separators=(",", ":")), json.dumps(asks, separators=(",", ":"))])
        for tok in [t for t in self._depth_written if t not in self._poly]:
            del self._depth_written[tok]
        if hasattr(books, "status"):
            self.stats["poly_ws"] = books.status()
        return out

    def _write(self, rows: list, match_rows: list, setting_rows: list, depth_rows: list = (),
               cycle_rows: list = ()) -> None:
        if not (rows or match_rows or setting_rows or depth_rows or cycle_rows):
            return
        with self._lock:
            if self._closed:
                return
            c = self._conn
            with c:
                if cycle_rows:
                    c.execute(
                        "INSERT INTO cycles (ts, run_ts, sport, computed_ts, markets, outcomes, books)"
                        " SELECT j.value->>0, j.value->>1, j.value->>2, j.value->>3, j.value->>4,"
                        " j.value->>5, j.value->>6 FROM json_each(?) AS j",
                        (json.dumps(cycle_rows, separators=(",", ":")),))
                if rows:
                    c.execute(
                        "INSERT INTO tape (ts, sport, match_key, align_key, outcome, q)"
                        " SELECT j.value->>0, j.value->>1, j.value->>2, j.value->>3, j.value->>4, j.value->>5"
                        " FROM json_each(?) AS j", (json.dumps(rows, separators=(",", ":")),))
                if match_rows:
                    c.execute(
                        "INSERT INTO matches (match_key, sport, match, start_ts, first_ts, last_ts)"
                        " SELECT j.value->>0, j.value->>1, j.value->>2, j.value->>3, j.value->>4, j.value->>4"
                        " FROM json_each(?) AS j WHERE true"
                        " ON CONFLICT(match_key) DO UPDATE SET match = excluded.match,"
                        " start_ts = excluded.start_ts, last_ts = excluded.last_ts",
                        (json.dumps(match_rows, separators=(",", ":")),))
                if depth_rows:
                    c.execute(
                        "INSERT INTO depth (ts, bookie, token, match_key, align_key, outcome, bids, asks)"
                        " SELECT j.value->>0, j.value->>1, j.value->>2, j.value->>3, j.value->>4,"
                        " j.value->>5, j.value->>6, j.value->>7 FROM json_each(?) AS j",
                        (json.dumps(depth_rows, separators=(",", ":")),))
                if setting_rows:
                    c.execute(
                        "INSERT INTO settings (ts, key, value)"
                        " SELECT j.value->>0, j.value->>1, j.value->>2 FROM json_each(?) AS j",
                        (json.dumps(setting_rows, separators=(",", ":")),))

    # -- reading (own connection each) ----------------------------------------

    def _reader(self) -> sqlite3.Connection:
        conn = sqlite3.connect(f"file:{self.path.as_posix()}?mode=ro", uri=True, timeout=10)
        return conn

    def market_at(self, match_key: str, align_key: str, ts: float) -> dict[str, dict]:
        """{outcome: decoded record} of one market as it stood at `ts` (the
        last record per outcome at or before it; outcomes ended by then are
        left out). NOT the closing line: a game can leave the model's view
        before its stamped start (see closing_line), and then this is empty."""
        conn = self._reader()
        try:
            (blob,) = conn.execute(
                "SELECT json_group_object(outcome, q) FROM ("
                " SELECT outcome, q, max(ts) FROM tape"
                " WHERE match_key = ? AND align_key = ? AND ts <= ? GROUP BY outcome)",
                (match_key, align_key, ts),
            ).fetchone()
        finally:
            conn.close()
        raw = json.loads(blob or "{}")
        return {o: json.loads(q) for o, q in raw.items() if q}


    def closing_line(self, match_key: str, align_key: str,
                     start: float | None = None) -> tuple[dict[str, dict], float | None]:
        """The market's closing line: ({outcome: decoded record}, left_ts).
        `start` defaults to the match's start_ts. left_ts is None when the
        market was still in view at the start; else the time it left the
        view, and the records are the market just before that -- check how
        far before the start it is (closing_state).

        Not market_at(start): a game leaves the view when the group's
        MEDIAN start passes, and that moves as books pull the game, so the
        close-out can come before the stamped start. Caught 2026-11-07:
        Virginia Tech v SMU closed out at 11:04:45 against an 11:05 start,
        and market_at(start) returned nothing for every one of its markets."""
        conn = self._reader()
        try:
            if start is None:
                row = conn.execute("SELECT start_ts FROM matches WHERE match_key = ?", (match_key,)).fetchone()
                start = row[0] if row else None
            if start is None:
                return {}, None
            (blob,) = conn.execute(
                "SELECT json_group_array(json_array(ts, outcome, q)) FROM ("
                " SELECT ts, outcome, q FROM tape"
                " WHERE match_key = ? AND align_key = ? AND ts <= ? ORDER BY ts)",
                (match_key, align_key, start),
            ).fetchone()
            runs = [r for (r,) in conn.execute("SELECT run_ts FROM runs WHERE run_ts <= ? ORDER BY run_ts", (start,))]
        finally:
            conn.close()
        state, left = closing_state(json.loads(blob or "[]"), runs)
        return {o: json.loads(q) for o, q in state.items()}, left


def closing_state(rows, resets=()) -> tuple[dict[str, str], float | None]:
    """Replay one market's tape rows ([ts, outcome, q], ts order, all at or
    before the start) to its closing state: ({outcome: q}, left_ts). While
    the market is in view at the end, its live outcomes and None; once every
    outcome has ended, the last non-empty state and the ts it emptied at.
    Outcomes that ended earlier (a line moved to a new label) stay out.

    `resets` = the runs' start times (runs.run_ts): the state empties at
    each, because a new process writes no end for an outcome that vanished
    while it was down (it never saw it) and its first cycle is a full
    keyframe of what's live. Without them, labels last written before a
    restart read as live forever (VT v SMU's line carried "SMU -15" from 2
    days earlier). Pure, for the tests."""
    state: dict[str, str] = {}
    last: dict[str, str] = {}
    left = None
    pending = sorted(resets)
    r = 0
    i, n = 0, len(rows)
    while i < n:
        ts = rows[i][0]
        while r < len(pending) and pending[r] <= ts:
            if state:
                state.clear()
                left = pending[r]
            r += 1
        while i < n and rows[i][0] == ts:  # one recorder cycle at a time
            _, outcome, q = rows[i]
            if q is None:
                state.pop(outcome, None)
            else:
                state[outcome] = q
            i += 1
        if state:
            last, left = dict(state), None
        elif last and left is None:
            left = ts
    if state and r < len(pending):  # a restart after the last row (all resets are <= the start)
        state.clear()
        left = pending[r]
    return (state, None) if state else (last, left)


def quotes_of(record: dict) -> dict[str, tuple]:
    """A tape record's per-book (headline/mid odds, executable odds) -- the
    OutcomeRow.quotes ev._source_inputs reads."""
    return {b: (v[1], v[2]) for b, v in (record.get("b") or {}).items()}


def replay_fair(record: dict, partner: dict, exclude: str | None = None,
                fair_max_spread: float | None = None):
    """The fair (ev.FairPair, prob_a = `record`'s outcome) the live model
    would have made from two tape records -- an outcome and its "pair" --
    with `exclude` (a fair-source book pricing its own bet) left out, under
    `fair_max_spread` (the settings table's value then; None = current).
    None when the model makes no fair, or it isn't `confident`."""
    from . import ev

    saved = ev.fair_max_spread()
    try:
        if fair_max_spread is not None:
            ev._fair_max_spread = fair_max_spread  # exact, unclamped, restored below
        fair = ev._source_probs(quotes_of(record), quotes_of(partner), exclude=exclude)
    finally:
        ev._fair_max_spread = saved
    return fair if fair is not None and ev.confident(fair.sources) else None

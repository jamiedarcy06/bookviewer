"""+EV history: every +EV price the US board showed, persisted -- the sports
counterpart of racing_history's arb spells.

What is recorded
----------------
* `spells` -- one row per continuous stretch a (match, market, outcome, book)
  price stayed +EV (EV > RECORD_MIN_EV): when it opened and closed, the price /
  fair / EV it opened at, its peak, and its last +EV reading. A price that dips
  out for less than SPELL_GRACE seconds (a recompute blip, one book's poll gap)
  stays the same spell; longer than that and a return opens a new one.
  `rises` (since 2026-11-05) is the spell's running maximum: JSON [[ts,
  price, net, fair, ev], ...], the open and then every reading whose EV beat
  every earlier one. The first time a spell reached any EV threshold T is
  exactly the first entry with ev >= T (that reading was, by definition, a
  new maximum) -- what the archive bets at under "Bet at EV >= T". Before
  `rises` it could only be read for T >= TRACE_EV (from the ticks).
* Spells that ever reach TRACE_EV (+3%, the user's line, 2026-11-04) are
  TRACED:
    - `ticks` -- the book's price, the fair, and every other book's price on
      the same outcome (`others`, JSON, written only when one of them moved;
      NULL = unchanged since the previous tick), on every change from the
      moment the spell first hit TRACE_EV until the match starts, whether or
      not it is still +EV (what happened next is the point; the user's call,
      2026-11-04 -- it used to stop after an hour). A pulled price ticks as
      price NULL.
    - `ticks.opp` -- every book's price on the COMPLEMENTARY outcome, when
      it moved (NULL = unchanged); `spells.open_opp` the same at open. With
      the outcome's own prices that says whether an arb existed (since
      2026-11-05; before then only complement spells open at the same moment show it).
    - `ticks.depth` -- every book's liquidity on the outcome (below), written
      when the traced book's own depth moved or anything else ticked; NULL =
      unchanged since the previous tick.
    - closing odds on the spell row itself, kept current until the match
      starts and then frozen: `close_price` is the book's last pre-match
      price (left at its last value if the book pulls the market), and
      `close_fair` the last pre-match fair. CLV = open_net * close_fair - 1:
      the EV of the price as first seen, measured against the closing fair.
      `close_price_ts` / `close_fair_ts` (when that value was last seen)
      are written when the value changes, every STAMP_EVERY seconds (an hour) while
      it doesn't, and at kickoff -- not every cycle: with ~14k traced spells
      that was 14k random row rewrites a cycle on the HDD, which grew the
      write to 800s a cycle and the WAL to 5.3GB (caught live 2026-11-06).
      So a restart can leave a stamp up to STAMP_EVERY old.

* Depth (since 2026-11-05; the first archive had none, so no backtest could
  size against liquidity): `spells.open_depth` and `ticks.depth` are JSON
  {bookie: {"l": [[odds, $ stakeable], ...] best first, <= 3 levels, "max":
  declared max stake}} for every book on the outcome that reports any (see
  ev.row_depth). Ladders: 4casters (order slices), Betfair (EX_BEST_OFFERS),
  Polymarket (its CLOB book, fetched here by PolyBooks for its +EV / traced
  rows -- the board carries no sizes); top-of-book only: Kalshi; declared
  limits: Pinnacle (maxRiskStake). Odds are raw (before fee/commission).

* The fair's calculation (since 2026-11-05): `spells.open_calc` is how the
  opening fair was reached (ev.fair_calc: every venue's quote on both legs,
  its mid, width, weight and share, the blended legs, the devig), and
  `close_calc` the same for the closing fair, rewritten whenever close_fair
  is. Before that only the fair and its source names were kept; the archive
  click-through rebuilds older ones from the recorded prices
  (ev.reconstruct_fair_calc, flagged approximate).

The closing fair comes from the traced book's own row while it has one (same
exclusions as the EV it was opened with -- ev.py drops a book from its own
fair); once the book has no row (pulled, or now > MAX_DISAGREEMENT from
fair), from any soft book's row on the same outcome -- a soft book is never a
fair source, so its fair is the full blend.

Storage
-------
On the machine's hard drive (G:, the 2TB Seagate), not the NVMe system SSD,
by the user's choice; BOOKVIEWER_EV_DB overrides, and with no G: it falls back
to %LOCALAPPDATA%\\bookviewer. Never in the repo: it sits in OneDrive (see
racing_history.default_db_path). SQLite in WAL mode, one transaction per
recorder cycle, one writer (the recorder thread); readers open their own
connection, so a history page never blocks recording.

Identity: a row is (sport, match key, align_key, outcome label, book). Match
keys are inherited across re-matches (matching.py), and the outcome label is
the board's own, so the same bet keeps one identity for its whole life.
"""
from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .ev import DEVIG_SOURCES, EXCHANGES, fair_calc

_log = logging.getLogger(__name__)

HDD_ROOT = Path("G:/")
# Strictly above this is "+EV" and opens a spell.
RECORD_MIN_EV = 0.0
TRACE_EV = 0.03
SPELL_GRACE = 15.0
CYCLE_SECONDS = 3.0
HEARTBEAT_SECONDS = 600
# An unchanged closing value's "still seen at" stamp goes to disk this often
# (and at kickoff), never every cycle -- see the module docstring.
STAMP_EVERY = 3600.0
# The WAL file is cut back to this once a checkpoint resets it (without a
# limit it stays at its high-water mark -- 5.3GB on 2026-11-06).
WAL_LIMIT_BYTES = 64 * 1024 * 1024
# The writer never checkpoints (wal_autocheckpoint=0): a Checkpointer thread
# with its own connection runs PASSIVE checkpoints this often. Inline, the
# checkpoint ran inside the recorder's commit and copied ~100MB of WAL into
# the 2GB file as random HDD writes every cycle -- 130-190s of the cycle
# (caught live 2026-11-06, after the stamp fix). A passive checkpoint never
# blocks the writer, so the recorder's cycle no longer waits on the disk.
CHECKPOINT_EVERY = 20.0
# PASSIVE alone never shrinks the WAL when the writer commits faster than a
# checkpoint takes: sqlite only rewinds the log when a write starts with every
# frame already backfilled, and a ~15s HDD checkpoint against a 3s recorder
# cycle never sees that moment -- the WAL grew unbounded to 2.9GB with every
# checkpoint "complete" (2026-11-07). So once a passive pass has caught up and
# the file is past this, a TRUNCATE checkpoint holds the writer off just long
# enough to copy the few seconds of frames since and reset the file.
TRUNCATE_ABOVE_BYTES = 256 * 1024 * 1024
# Games starting within this many seconds have their main markets' Kalshi /
# Poly US books read in rest_depth's warm tier (EvTape.closing_idents).
CLOSING_DEPTH_WINDOW = 20 * 60
# Traced spells' ticks and closing-value updates are buffered and written
# every TRACE_FLUSH seconds (and at once when a traced game kicks off, so the
# archive's materialize -- SETTLE_MARGIN after kickoff -- always sees them),
# not every cycle. `ticks` is keyed (spell_id, ts), so one cycle's ~10k
# traced ticks dirtied ~10k pages scattered through the file: ~100MB of WAL a
# cycle and more random HDD writes to checkpoint than the disk could do, so
# the WAL grew ~2GB/hour and cycles took 100s+ (caught live 2026-11-06).
# Buffered, one page write carries a spell's ~5 ticks. Every tick keeps its
# own timestamp; the cost is that a hard kill loses up to TRACE_FLUSH of
# buffered ticks / closing updates (spell opens/closes still write each cycle).
TRACE_FLUSH = 300.0
WRITER_CACHE_KIB = 1024 * 1024  # 1GB page cache for the writer (see __init__)
# Fair changes smaller than this (probability) don't tick.
FAIR_EPS = 0.0005
# A traced tick fires only when the traced book's OWN state moves: its price,
# its fair by >= TICK_FAIR_EPS from the last ticked fair, or its own depth
# (2 s.f.) -- user's call 2026-11-06 ("we need not record EVERY tick"). Other
# books' prices, the complement's prices and other books' depth ride along on
# each tick (when they changed since the last one) but no longer trigger one:
# measured live, 46% of ticks were "another book moved, nothing about this
# bet did", and every book's every move is on the tape (ev_tape.py) anyway.
TICK_FAIR_EPS = 0.001
FAIR_SOURCES = frozenset((*DEVIG_SOURCES, *EXCHANGES))


def default_db_path() -> Path:
    override = os.environ.get("BOOKVIEWER_EV_DB")
    if override:
        return Path(override)
    if HDD_ROOT.exists():
        return HDD_ROOT / "bookviewer" / "ev_history.sqlite3"
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "bookviewer" / "ev_history.sqlite3"


_SCHEMA = """
CREATE TABLE IF NOT EXISTS spells (
    id INTEGER PRIMARY KEY,
    sport TEXT NOT NULL,
    match_key TEXT NOT NULL,
    match TEXT NOT NULL,
    start_ts REAL,
    align_key TEXT NOT NULL,
    market TEXT NOT NULL,
    outcome TEXT NOT NULL,
    bookie TEXT NOT NULL,
    url TEXT,
    opened_ts REAL NOT NULL,
    last_ts REAL NOT NULL,
    closed_ts REAL,
    obs INTEGER NOT NULL DEFAULT 1,
    open_price REAL, open_net REAL, open_fair REAL, open_ev REAL,
    open_sources TEXT, open_others TEXT, open_depth TEXT, open_opp TEXT,
    peak_ev REAL, peak_price REAL, peak_fair REAL, peak_ts REAL,
    last_price REAL, last_fair REAL, last_ev REAL,
    trace_ts REAL, rises TEXT,
    close_price REAL, close_net REAL, close_price_ts REAL,
    close_fair REAL, close_fair_ts REAL, close_sources TEXT, close_others TEXT,
    open_calc TEXT, close_calc TEXT
);
CREATE INDEX IF NOT EXISTS spells_opened ON spells(opened_ts);
CREATE INDEX IF NOT EXISTS spells_peak ON spells(peak_ev, opened_ts);
CREATE INDEX IF NOT EXISTS spells_match ON spells(match_key);
CREATE INDEX IF NOT EXISTS spells_traced ON spells(trace_ts) WHERE trace_ts IS NOT NULL;
CREATE TABLE IF NOT EXISTS ticks (
    spell_id INTEGER NOT NULL,
    ts REAL NOT NULL,
    price REAL, net REAL, fair REAL, ev REAL, sources TEXT, others TEXT, depth TEXT, opp TEXT,
    PRIMARY KEY (spell_id, ts)
) WITHOUT ROWID;
"""

Ident = tuple[str, str, str, str, str]  # sport, match key, align_key, outcome, book

# A cycle's writes are buffered and sent as one statement per table (rows
# passed as a JSON array through json_each), never one execute per row. Each
# execute releases the GIL around sqlite and must win it back from the
# fetch/compute threads: caught live 2026-11-04, ~5k single-row statements a
# cycle (2.3k traced spells touching their closing columns) took 300s per
# cycle in the server against 0.2s standalone -- so closing odds were up to
# 5 minutes stale at tip-off. Batched, a cycle is a handful of executes.
_INSERT_COLS = (
    "id", "sport", "match_key", "match", "start_ts", "align_key", "market", "outcome", "bookie", "url",
    "opened_ts", "last_ts", "open_price", "open_net", "open_fair", "open_ev", "open_sources", "open_others",
    "peak_ev", "peak_price", "peak_fair", "peak_ts", "last_price", "last_fair", "last_ev", "open_depth", "open_opp", "rises",
    "open_calc",
)
_UPDATE_COLS = (
    "last_ts", "obs", "last_price", "last_fair", "last_ev", "start_ts", "peak_ev", "peak_price", "peak_fair",
    "peak_ts", "trace_ts", "closed_ts", "close_price", "close_net", "close_price_ts", "close_others",
    "close_fair", "close_fair_ts", "close_sources", "rises", "close_calc",
)
_TICK_COLS = ("spell_id", "ts", "price", "net", "fair", "ev", "sources", "others", "depth", "opp")
_INSERT_SQL = (
    f"INSERT INTO spells ({', '.join(_INSERT_COLS)}) SELECT "
    + ", ".join(f"json_extract(value, '$[{i}]')" for i in range(len(_INSERT_COLS)))
    + " FROM json_each(?)"
)
# A column absent from a row's object keeps its value (json_type is NULL for
# a missing key; a present JSON null does write NULL).
_UPDATE_SQL = (
    "UPDATE spells SET "
    + ", ".join(
        f"{c} = CASE WHEN json_type(u.v, '$.{c}') IS NULL THEN spells.{c} ELSE json_extract(u.v, '$.{c}') END"
        for c in _UPDATE_COLS
    )
    + " FROM (SELECT json_extract(value, '$.id') AS id, value AS v FROM json_each(?)) AS u WHERE spells.id = u.id"
)
_TICK_SQL = (
    f"INSERT OR REPLACE INTO ticks ({', '.join(_TICK_COLS)}) SELECT "
    + ", ".join(f"json_extract(value, '$[{i}]')" for i in range(len(_TICK_COLS)))
    + " FROM json_each(?)"
)


def _finite(v):
    """JSON (and sqlite's json1) has no NaN/inf; those are stored as NULL."""
    return None if isinstance(v, float) and not math.isfinite(v) else v


def _ident(r: dict) -> Ident:
    return (r["sport"], r["key"], r.get("align_key") or r["market"], r["outcome"], r["bookie"])


def _start_ts(r: dict) -> float | None:
    try:
        return datetime.fromisoformat(r["start"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return None


@dataclass
class _Open:
    id: int
    start_ts: float | None
    last_pos: float
    peak: float
    trace_ts: float | None
    obs: int = 1
    rises: list = field(default_factory=list)  # [[ts, price, net, fair, ev], ...]: running max
    fields: dict = field(default_factory=dict)  # pending column updates


@dataclass
class _Trace:
    spell_id: int
    trace_ts: float
    start_ts: float | None
    last_tick: tuple | None = None
    last_price: tuple | None = None
    last_fair: tuple | None = None
    last_depth: str | None = None
    # What the last tick stored (the ride-along columns are written only when
    # they changed since then) and the fair it ticked at.
    last_others: tuple | None = None
    last_opp: tuple | None = None
    tick_fair: float | None = None
    # In-memory "still seen at" stamps (close_price_ts / close_fair_ts) and
    # when they last went to disk (STAMP_EVERY).
    price_seen: float | None = None
    fair_seen: float | None = None
    stamped: float = 0.0


def _depth_json(depth: dict | None) -> str | None:
    return json.dumps(depth, separators=(",", ":")) if depth else None


def _opp_json(opp: dict | None) -> str | None:
    return json.dumps({b: _finite(p) for b, p in opp.items()}, separators=(",", ":")) if opp else None


def _calc_json(r: dict | None) -> str | None:
    """The row's fair calculation (ev.fair_calc of its `fair_pair`), JSON."""
    pair = (r or {}).get("fair_pair")
    if pair is None:
        return None
    calc = fair_calc(pair)
    return json.dumps(calc, separators=(",", ":")) if calc else None


def _depth_key(d: dict | None) -> tuple | None:
    """The traced book's own depth, coarsened (2 significant figures of each
    level's stake) so a size wobbling by cents doesn't tick."""
    if not d:
        return None
    lv = tuple((o, float(f"{st:.2g}")) for o, st in (d.get("l") or ()))
    return lv, d.get("max")


class EvHistory:
    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path is not None else default_db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # 120s busy timeout: the Checkpointer's TRUNCATE holds writers off
        # while it copies the frames since its passive pass (~16s on the HDD,
        # 2026-11-07); waiting is fine, a "database is locked" cycle is not.
        self._conn = sqlite3.connect(self.path, check_same_thread=False, timeout=120)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute(f"PRAGMA journal_size_limit={WAL_LIMIT_BYTES}")
        self._conn.execute("PRAGMA wal_autocheckpoint=0")  # Checkpointer does it
        # A big page cache on the one writer: each traced spell's ticks append
        # to the same leaf page and its closing updates hit the same row, so
        # the working set is small (~10k spells x a page) but scattered over
        # the 2GB file -- with sqlite's default 2MB cache every one of a
        # flush's ~15k writes first read its page off the HDD (~10ms each: a
        # 200s flush, 2026-11-06). Only this connection writes, so the cache
        # stays valid across transactions. A cap, not an allocation.
        self._conn.execute(f"PRAGMA cache_size=-{WRITER_CACHE_KIB}")
        self._conn.executescript(_SCHEMA)
        # Covering index for the history page (spells(light=True)): its read
        # touches only these compact index pages, never the 2GB of scattered
        # spell rows (a 6h page took 77s cold off the HDD, 2026-11-06). Built
        # once (a full scan, at the first start that lacks it).
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS spells_page ON spells(opened_ts, peak_ev, "
            + ", ".join(c for c in self.LIGHT_COLS if c not in ("opened_ts", "peak_ev")) + ")")
        tick_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(ticks)")}
        if "others" not in tick_cols:
            self._conn.execute("ALTER TABLE ticks ADD COLUMN others TEXT")  # added 2026-11-04
        if "depth" not in tick_cols:
            self._conn.execute("ALTER TABLE ticks ADD COLUMN depth TEXT")  # added 2026-11-05
        if "opp" not in tick_cols:
            self._conn.execute("ALTER TABLE ticks ADD COLUMN opp TEXT")  # added 2026-11-05
        spell_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(spells)")}
        for c in ("open_depth", "open_opp", "rises", "open_calc", "close_calc"):  # added 2026-11-05
            if c not in spell_cols:
                self._conn.execute(f"ALTER TABLE spells ADD COLUMN {c} TEXT")
        self._lock = threading.Lock()  # record() is single-writer, but tests/close may race
        self._open: dict[Ident, _Open] = {}
        self._watched: dict[Ident, list[_Trace]] = {}
        # One writer (this object), so ids are allocated here and a cycle's
        # inserts go in as one statement.
        self._next_id = (self._conn.execute("SELECT max(id) FROM spells").fetchone()[0] or 0) + 1
        self._ins: list[list] = []
        self._upd: dict[int, dict] = {}
        self._ticks: list[list] = []
        # Buffered trace writes (TRACE_FLUSH): {spell id: closing cols}, ticks.
        self._tr_upd: dict[int, dict] = {}
        self._tr_ticks: list[list] = []
        self._tr_flushed = time.time()
        self._kicked = False  # a traced game kicked off this cycle: flush now
        self._recover(time.time())
        self.stats = {"rows": 0, "cycle_ms": 0.0}

    # -- startup -------------------------------------------------------------

    def _recover(self, now: float) -> None:
        """A spell open when the last process stopped ends at its last
        sighting (it can't be known to have continued). A traced spell whose
        match hasn't started is watched again, so its closing odds still
        land. Its closing price/fair as stored are its starting "last seen"
        values, so the first cycle after a restart doesn't rewrite every
        traced row (~10k random writes on the HDD) to the same values."""
        with self._conn:
            self._conn.execute("UPDATE spells SET closed_ts = last_ts WHERE closed_ts IS NULL")
        # ONE row back (json_group_array), never one per spell: sqlite3 drops
        # the GIL on every row step, and with the bookie workers already
        # running each step waits to win it back -- 23k traced spells kept
        # the server from serving for 10+ minutes on 2026-11-06.
        (blob,) = self._conn.execute(
            "SELECT json_group_array(json_array(id, sport, match_key, align_key, outcome, bookie,"
            " trace_ts, start_ts, close_price, close_net, close_fair, close_sources)) FROM spells"
            " WHERE trace_ts IS NOT NULL AND (start_ts IS NULL OR start_ts > ?)",
            (now,),
        ).fetchone()
        rows = json.loads(blob or "[]")
        for sid, sport, key, ak, outcome, bookie, trace_ts, start, cp, cn, cf, cs in rows:
            if start is None and now - trace_ts > 7 * 86400:
                continue
            t = _Trace(sid, trace_ts, start)
            if cp is not None:
                t.last_price = (cp, cn)
                # And its last tick, so the first cycle after a restart ticks
                # only traces whose own state really moved: unseeded, all
                # ~12k ticked at once and that flush took 80s+, starving every
                # HDD reader (the history page took 84s, 2026-11-06). A book
                # with recorded depth still ticks once (its depth isn't kept
                # on the row), which is a handful.
                t.last_tick = (cp, cn, None)
            if cf is not None:
                t.last_fair = (round(cf, 4), cs or "")
                t.tick_fair = cf
            self._watched.setdefault((sport, key, ak, outcome, bookie), []).append(t)

    # -- recording -----------------------------------------------------------

    def record(self, rows: Iterable[dict], now: float | None = None) -> None:
        """One recorder cycle over every row the board computed (DataStore.
        ev_snapshot(min_ev=-1): every bettable price that passed ev.py's
        guards, +EV or not)."""
        now = time.time() if now is None else now
        by_ident: dict[Ident, dict] = {}
        fair_by_outcome: dict[tuple, dict] = {}
        for r in rows:
            ident = _ident(r)
            by_ident.setdefault(ident, r)
            if r["bookie"] not in FAIR_SOURCES:
                fair_by_outcome.setdefault(ident[:4], r)
        with self._lock:
            self._ins, self._upd, self._ticks = [], {}, []
            self._kicked = False
            next_id = self._next_id
            try:
                self._update_spells(by_ident, now)
                self._update_traces(by_ident, fair_by_outcome, now)
                flush = self._kicked or now - self._tr_flushed >= TRACE_FLUSH
                self.stats.update(ins=len(self._ins), upd=len(self._upd), tr_upd=len(self._tr_upd),
                                  tr_ticks=len(self._tr_ticks), flushed=flush)
                with self._conn:
                    self._write(flush)
                if flush:
                    self._tr_upd, self._tr_ticks, self._tr_flushed = {}, [], now
            except BaseException:
                # This cycle's trace writes for spells it opened go too (the
                # rest stay buffered for the next flush).
                self._tr_upd = {k: v for k, v in self._tr_upd.items() if k < next_id}
                self._tr_ticks = [t for t in self._tr_ticks if t[0] < next_id]
                # Nothing of this cycle reached the database: forget the
                # spells it opened so the next cycle opens them afresh.
                self._next_id = next_id
                for ident, sp in list(self._open.items()):
                    if sp.id >= next_id:
                        del self._open[ident]
                for ident, traces in list(self._watched.items()):
                    kept = [t for t in traces if t.spell_id < next_id]
                    if kept:
                        self._watched[ident] = kept
                    else:
                        del self._watched[ident]
                raise
        self.stats["rows"] = len(by_ident)

    def _write(self, flush: bool = True) -> None:
        c = self._conn
        if self._ins:
            c.execute(_INSERT_SQL, (json.dumps([[_finite(v) for v in row] for row in self._ins]),))
        for upd in (self._upd, self._tr_upd if flush else None):
            if upd:
                payload = [{"id": sid, **{k: _finite(v) for k, v in f.items()}} for sid, f in upd.items()]
                c.execute(_UPDATE_SQL, (json.dumps(payload),))
        ticks = self._ticks + (self._tr_ticks if flush else [])
        if ticks:
            c.execute(_TICK_SQL, (json.dumps([[_finite(v) for v in row] for row in ticks]),))

    def _set(self, spell_id: int, **cols) -> None:
        self._upd.setdefault(spell_id, {}).update(cols)

    def _tset(self, spell_id: int, **cols) -> None:
        """A trace's closing-value update: buffered until the next flush."""
        self._tr_upd.setdefault(spell_id, {}).update(cols)

    def _update_spells(self, by_ident: dict[Ident, dict], now: float) -> None:
        positive = set()
        for ident, r in by_ident.items():
            ev = r["ev"]
            if ev <= RECORD_MIN_EV:
                continue
            positive.add(ident)
            start = _start_ts(r)
            sp = self._open.get(ident)
            if sp is None:
                sid = self._next_id
                self._next_id += 1
                rise = [now, r["price"], r["net_price"], r["fair_prob"], ev]
                self._ins.append([
                    sid, ident[0], ident[1], r["match"], start, ident[2], r["market"], ident[3], ident[4], r.get("url"),
                    now, now, r["price"], r["net_price"], r["fair_prob"], ev,
                    ",".join(r.get("sources") or ()), json.dumps(r.get("other_prices") or {}),
                    ev, r["price"], r["fair_prob"], now, r["price"], r["fair_prob"], ev,
                    _depth_json(r.get("depth")),
                    _opp_json(r.get("opp_prices")),
                    json.dumps([[_finite(v) for v in rise]], separators=(",", ":")),
                    _calc_json(r),
                ])
                sp = _Open(sid, start, now, ev, None, rises=[rise])
                self._open[ident] = sp
            else:
                sp.obs += 1
                sp.last_pos = now
                sp.start_ts = start or sp.start_ts
                f = sp.fields
                f.update(last_ts=now, obs=sp.obs, last_price=r["price"], last_fair=r["fair_prob"], last_ev=ev, start_ts=sp.start_ts)
                if ev > sp.peak:
                    sp.peak = ev
                    f.update(peak_ev=ev, peak_price=r["price"], peak_fair=r["fair_prob"], peak_ts=now)
                    sp.rises.append([now, r["price"], r["net_price"], r["fair_prob"], ev])
                    f["rises"] = json.dumps([[_finite(v) for v in x] for x in sp.rises], separators=(",", ":"))
            if ev >= TRACE_EV and sp.trace_ts is None:
                sp.trace_ts = now
                sp.fields["trace_ts"] = now
                self._watched.setdefault(ident, []).append(_Trace(sp.id, now, start))
        for ident, sp in list(self._open.items()):
            started = sp.start_ts is not None and sp.start_ts <= now
            if ident in positive and not started:
                continue
            if started or now - sp.last_pos > SPELL_GRACE:
                sp.fields["closed_ts"] = sp.last_pos
                self._flush(sp)
                del self._open[ident]
        for sp in self._open.values():
            self._flush(sp)

    def _flush(self, sp: _Open) -> None:
        if not sp.fields:
            return
        self._set(sp.id, **sp.fields)
        sp.fields = {}

    def _update_traces(self, by_ident: dict[Ident, dict], fair_by_outcome: dict, now: float) -> None:
        for ident, traces in list(self._watched.items()):
            r = by_ident.get(ident)
            fr = r if r is not None else fair_by_outcome.get(ident[:4])
            start = _start_ts(fr) if fr is not None else None
            live = []
            for t in traces:
                t.start_ts = start or t.start_ts
                if (t.start_ts is not None and t.start_ts <= now) or (
                        t.start_ts is None and now - t.trace_ts > 7 * 86400):
                    self._stamp(t, now)  # kicked off: closing values are final
                    self._kicked = True
                    continue
                live.append(t)
                if r is not None:
                    price = (r["price"], r["net_price"])
                    if price != t.last_price:
                        self._tset(
                            t.spell_id, close_price=r["price"], close_net=r["net_price"], close_price_ts=now,
                            close_others=json.dumps(r.get("other_prices") or {}),
                        )
                        t.last_price = price
                    t.price_seen = now
                if fr is not None:
                    fair = (round(fr["fair_prob"], 4), ",".join(fr.get("sources") or ()))
                    if t.last_fair is None or abs(fair[0] - t.last_fair[0]) >= FAIR_EPS or fair[1] != t.last_fair[1]:
                        self._tset(t.spell_id, close_fair=fr["fair_prob"], close_fair_ts=now, close_sources=fair[1],
                                  close_calc=_calc_json(fr))
                        t.last_fair = fair
                    t.fair_seen = now
                if not t.stamped:
                    # Staggered, so ~14k traces don't all flush in one cycle.
                    t.stamped = now - (t.spell_id * 7919 % int(STAMP_EVERY))
                if now - t.stamped >= STAMP_EVERY:
                    self._stamp(t, now)
                # Traced until kickoff (the loop above drops it then).
                price = r["price"] if r is not None else None
                net = r["net_price"] if r is not None else None
                fair_p = fr["fair_prob"] if fr is not None else None
                if r is not None:
                    others = dict(r.get("other_prices") or {})
                elif fr is not None:
                    # Book pulled: the fallback row's own price is one of the "others" too.
                    others = {**(fr.get("other_prices") or {}), fr["bookie"]: fr["price"]}
                else:
                    others = {}
                others_key = tuple(sorted(others.items()))
                depth = (r if r is not None else fr or {}).get("depth") or {}
                opp = (r if r is not None else fr or {}).get("opp_prices") or {}
                opp_key = tuple(sorted(opp.items()))
                # Own state only (TICK_FAIR_EPS): price, fair, own depth.
                key = (price, net, _depth_key(depth.get(ident[4])))
                fair_moved = (fair_p is None) != (t.tick_fair is None) or (
                    fair_p is not None and abs(fair_p - t.tick_fair) >= TICK_FAIR_EPS)
                if t.last_tick is None or key != t.last_tick or fair_moved:
                    ev = net * fair_p - 1.0 if net is not None and fair_p is not None else None
                    # Ride-along columns only when they moved (NULL = as the previous tick).
                    depth_s = _depth_json(depth)
                    self._tr_ticks.append([
                        t.spell_id, now, price, net, fair_p, ev,
                        ",".join(fr.get("sources") or ()) if fr else None,
                        json.dumps({b: _finite(p) for b, p in others.items()})
                        if t.last_tick is None or others_key != t.last_others else None,
                        depth_s if depth_s != t.last_depth else None,
                        _opp_json(opp) if t.last_tick is None or opp_key != t.last_opp else None,
                    ])
                    t.last_tick = key
                    t.tick_fair = fair_p
                    t.last_depth = depth_s
                    t.last_others = others_key
                    t.last_opp = opp_key
            if live:
                self._watched[ident] = live
            else:
                del self._watched[ident]

    def _stamp(self, t: _Trace, now: float) -> None:
        """Write a trace's in-memory "still seen at" stamps (if any)."""
        cols = {}
        if t.price_seen is not None:
            cols["close_price_ts"] = t.price_seen
        if t.fair_seen is not None:
            cols["close_fair_ts"] = t.fair_seen
        if cols:
            self._tset(t.spell_id, **cols)
        t.price_seen = t.fair_seen = None
        t.stamped = now

    def close(self) -> None:
        with self._lock:
            try:
                self._ins, self._upd, self._ticks = [], {}, []
                with self._conn:
                    self._write(flush=True)  # buffered trace writes
                self._tr_upd, self._tr_ticks = {}, []
            except sqlite3.Error:
                _log.warning("ev history: final trace flush failed", exc_info=True)
            self._conn.close()

    # -- reading (request threads: own connection each) ----------------------

    def _reader(self) -> sqlite3.Connection:
        conn = sqlite3.connect(f"file:{self.path.as_posix()}?mode=ro", uri=True, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    # What the history page shows (static/ev_history.js); the heavy JSON
    # columns (open_others / open_calc / ...) stay on disk.
    LIGHT_COLS = (
        "id", "sport", "match_key", "match", "start_ts", "market", "outcome", "bookie", "url", "opened_ts",
        "closed_ts", "trace_ts", "open_price", "open_net", "open_fair", "open_ev", "peak_ev", "peak_price",
        "close_price", "close_fair",
    )
    _ALL_COLS: tuple[str, ...] | None = None

    def spells(
        self, since: float | None = None, min_peak: float = 0.0, sport: str | None = None,
        traced_only: bool = False, limit: int = 1000, before: float | None = None, light: bool = False,
    ) -> list[dict]:
        """Spells newest first (opened_ts), `before` = only those opened
        earlier than it (the page's "load more"). One JSON row back, never one
        row per spell: in the server each sqlite row step waits to win the GIL
        back from the fetch threads, and the per-row version of this read sat
        for 5+ minutes per request (caught live 2026-11-06, four page
        reloads stacked behind each other)."""
        where, args = ["peak_ev >= ?"], [min_peak]
        if since is not None:
            where.append("opened_ts >= ?")
            args.append(since)
        if before is not None:
            where.append("opened_ts < ?")
            args.append(before)
        if sport:
            where.append("sport = ?")
            args.append(sport)
        if traced_only:
            where.append("trace_ts IS NOT NULL")
        conn = self._reader()
        try:
            if light:
                cols = self.LIGHT_COLS
                index = " INDEXED BY spells_page"
            else:
                if EvHistory._ALL_COLS is None:
                    EvHistory._ALL_COLS = tuple(r[1] for r in conn.execute("PRAGMA table_info(spells)"))
                cols = EvHistory._ALL_COLS
                index = ""
            obj = ", ".join(f"'{c}', {c}" for c in cols)
            (blob,) = conn.execute(
                f"SELECT json_group_array(json_object({obj})) FROM (SELECT {', '.join(cols)} FROM spells{index}"
                f" WHERE {' AND '.join(where)} ORDER BY opened_ts DESC LIMIT ?)",
                (*args, limit),
            ).fetchone()
        finally:
            conn.close()
        out = json.loads(blob or "[]")
        now = time.time()
        for d in out:
            if not light:
                d["open_others"] = json.loads(d["open_others"] or "{}")
                d["close_others"] = json.loads(d["close_others"]) if d.get("close_others") else None
                d["open_depth"] = json.loads(d["open_depth"]) if d.get("open_depth") else None
                d["open_opp"] = json.loads(d["open_opp"]) if d.get("open_opp") else None
            d["clv"] = d["open_net"] * d["close_fair"] - 1.0 if d["close_fair"] and d["open_net"] else None
            d["started"] = d["start_ts"] is not None and d["start_ts"] <= now
        return out

    def spell(self, spell_id: int) -> dict | None:
        """One spell by id (a primary-key read -- cheap even on the HDD)."""
        conn = self._reader()
        try:
            row = conn.execute("SELECT * FROM spells WHERE id = ?", (spell_id,)).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        d = dict(row)
        for k in ("open_others", "close_others", "open_depth", "open_opp", "open_calc", "close_calc"):
            d[k] = json.loads(d[k]) if d.get(k) else None
        return d

    def market_spells(self, match_key: str, align_key: str) -> list[dict]:
        """Every spell of one game's market, light columns only (via the
        spells_match index; one json_group_array row back -- see ticks())."""
        cols = ("id", "outcome", "bookie", "opened_ts", "last_ts", "trace_ts", "open_price", "open_others")
        obj = ", ".join(f"'{c}', {c}" for c in cols)
        conn = self._reader()
        try:
            (blob,) = conn.execute(
                f"SELECT json_group_array(json_object({obj})) FROM spells WHERE match_key = ? AND align_key = ?",
                (match_key, align_key),
            ).fetchone()
        finally:
            conn.close()
        out = json.loads(blob or "[]")
        for d in out:
            d["open_others"] = json.loads(d["open_others"]) if d.get("open_others") else {}
        return out

    def ticks(self, spell_id: int) -> list[dict]:
        # One row back (a JSON array of every tick), never one row per tick:
        # sqlite3 releases the GIL on every row step, and inside the server
        # each step waits to win it back from the fetch threads -- caught live
        # 2026-11-05, a 357-tick spell took 64s in the server against 3ms
        # standalone. Same reason the recorder writes through json_each.
        cols = ", ".join(f"'{c}', {c}" for c in _TICK_COLS)
        conn = self._reader()
        try:
            (blob,) = conn.execute(
                f"SELECT json_group_array(json_object({cols})) FROM"
                " (SELECT * FROM ticks WHERE spell_id = ? ORDER BY ts)", (spell_id,),
            ).fetchone()
        finally:
            conn.close()
        out = json.loads(blob or "[]")
        for d in out:
            d["others"] = json.loads(d["others"]) if d.get("others") else None
            d["depth"] = json.loads(d["depth"]) if d.get("depth") else None
            d["opp"] = json.loads(d["opp"]) if d.get("opp") else None
        return out

    def summary(self) -> dict:
        return {"open": len(self._open), "watched": sum(len(v) for v in self._watched.values()), **self.stats}


class PolyBooks:
    """Polymarket's CLOB books for the recorder: its board carries no sizes,
    so the +EV (and traced) Polymarket rows' tokens are fetched in batches
    (POST /books, one request per BATCH tokens, verified live 2026-11-05),
    each token at most every REFRESH seconds. A failed fetch backs off
    BACKOFF seconds and the rows simply go without Polymarket depth.

    With `background` (the recorder's), levels() never waits on the network:
    it returns what's cached and a thread of its own fetches the stale
    tokens, so a row's depth is at most one fetch behind. Inline, the POST
    sat inside every recorder cycle (counted in its snapshot time; 2026-11-06)."""

    BATCH = 100
    REFRESH = 6.0
    BACKOFF = 60.0

    def __init__(self, background: bool = False) -> None:
        self._cache: dict[str, tuple[float, list]] = {}  # token -> (fetched at, levels)
        self._down_until = 0.0
        self._session = None
        self._background = background
        self._pending: set[str] = set()
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    def levels(self, tokens: Iterable[str], now: float) -> dict[str, list]:
        want = {t for t in tokens if t}
        with self._lock:
            stale = [t for t in want if now - self._cache.get(t, (0.0, None))[0] > self.REFRESH]
        if stale and self._background:
            with self._lock:
                self._pending.update(stale)
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="poly-books", daemon=True)
                self._thread.start()
            self._wake.set()
        elif stale and now >= self._down_until:
            self._fetch_safely(stale, now)
        with self._lock:
            for t in [t for t, (ts, _) in self._cache.items() if now - ts > 120]:
                del self._cache[t]
            return {t: self._cache[t][1] for t in want if t in self._cache}

    def _fetch_safely(self, tokens: list[str], now: float) -> None:
        try:
            self._fetch(tokens, now)
        except Exception as e:  # noqa: BLE001 -- depth is best-effort
            _log.warning("ev history: polymarket books failed (%s); backing off %ss", e, self.BACKOFF)
            self._down_until = now + self.BACKOFF

    def _run(self) -> None:
        while True:
            self._wake.wait()
            self._wake.clear()
            with self._lock:
                todo, self._pending = list(self._pending), set()
            now = time.time()
            if todo and now >= self._down_until:
                self._fetch_safely(todo, now)

    def _fetch(self, tokens: list[str], now: float) -> None:
        import requests

        from .polymarket_orderbook import CLOB_BASE, parse_book
        from .request_log import instrument_session

        if self._session is None:
            self._session = requests.Session()
            instrument_session(self._session, "polymarket", cooldown_statuses=frozenset())
        for i in range(0, len(tokens), self.BATCH):
            chunk = tokens[i:i + self.BATCH]
            resp = self._session.post(f"{CLOB_BASE}/books", json=[{"token_id": t} for t in chunk], timeout=15)
            resp.raise_for_status()
            got = set()
            for raw in resp.json() or ():
                tok = raw.get("asset_id")
                if not tok:
                    continue
                book = parse_book(raw)
                # (decimal odds, $ stake) per ask level: a $1 share at p costs p.
                lv = [[round(1.0 / a.price, 4), round(a.size * a.price, 2)]
                      for a in book.asks[:3] if 0.0 < a.price < 1.0 and a.size > 0]
                with self._lock:
                    self._cache[tok] = (now, lv)
                got.add(tok)
            with self._lock:
                for tok in chunk:
                    if tok not in got:
                        self._cache[tok] = (now, [])


def attach_poly_depth(rows: list[dict], books: PolyBooks, watched: set, now: float) -> list[dict]:
    """Rows with Polymarket's live ladder put into `depth` on every row of an
    outcome Polymarket quotes, for its +EV rows and any outcome being traced.
    Rows are copied, never mutated: they're the board's cached dicts."""
    want: dict[tuple, str] = {}
    for r in rows:
        if r["bookie"] == "polymarket" and r.get("poly_token"):
            ident = _ident(r)
            if r["ev"] > RECORD_MIN_EV or ident[:4] in watched:
                want[ident[:4]] = r["poly_token"]
    if not want:
        return rows
    got = books.levels(want.values(), now)
    by_outcome = {k: got[t] for k, t in want.items() if t in got}
    if not by_outcome:
        return rows
    out = []
    for r in rows:
        lv = by_outcome.get(_ident(r)[:4])
        if lv is not None:
            r = {**r, "depth": {**(r.get("depth") or {}), "polymarket": {"l": lv or None, "max": None}}}
        out.append(r)
    return out


class Checkpointer(threading.Thread):
    """PASSIVE WAL checkpoints on their own connection (see CHECKPOINT_EVERY),
    so neither the writer nor any reader ever runs one, plus a TRUNCATE once
    a passive pass has caught up and the WAL is past TRUNCATE_ABOVE_BYTES
    (the only way it ever rewinds under a fast writer). Started by the
    EvRecorder for the history (and the tape)."""

    def __init__(self, path: Path, name: str) -> None:
        super().__init__(name=f"checkpoint-{name}", daemon=True)
        self.path = Path(path)
        self._halt = threading.Event()
        self.stats: dict = {"last_ts": None, "last_ms": None, "wal_bytes": None}

    def stop(self) -> None:
        self._halt.set()

    def run(self) -> None:
        conn = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        conn.execute(f"PRAGMA journal_size_limit={WAL_LIMIT_BYTES}")
        try:
            while not self._halt.wait(CHECKPOINT_EVERY):
                t = time.monotonic()
                wal = self.path.with_name(self.path.name + "-wal")
                truncated = False
                try:
                    busy, _log_frames, _done = conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                    # See TRUNCATE_ABOVE_BYTES: rewinding needs a blocking mode.
                    if not busy and wal.exists() and wal.stat().st_size > TRUNCATE_ABOVE_BYTES:
                        tt = time.monotonic()
                        busy, _, _ = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                        truncated = not busy
                        _log.info("checkpoint %s: TRUNCATE %s in %.1fs", self.path.name,
                                  "ok" if truncated else "busy", time.monotonic() - tt)
                except sqlite3.Error:
                    _log.warning("checkpoint %s failed", self.path.name, exc_info=True)
                    continue
                self.stats.update(last_ts=time.time(), last_ms=round((time.monotonic() - t) * 1000),
                                  wal_bytes=wal.stat().st_size if wal.exists() else 0,
                                  truncates=self.stats.get("truncates", 0) + truncated)
        finally:
            conn.close()


class EvRecorder(threading.Thread):
    """Feeds EvHistory from the live stores every CYCLE_SECONDS, whether or
    not the +EV page is open. Shares DataStore's EV cache with the page, so a
    cycle while the page is polling costs nothing extra."""

    def __init__(self, history: EvHistory, stores: Callable[[], list], tape=None) -> None:
        super().__init__(name="ev-history", daemon=True)
        self.history = history
        self.tape = tape  # ev_tape.EvTape: every market the model saw, +EV or not
        self._stores = stores
        self._halt = threading.Event()
        self._poly = PolyBooks(background=True)
        self.checkpointers = [Checkpointer(history.path, "history")]
        if tape is not None and getattr(tape, "path", None) is not None:
            self.checkpointers.append(Checkpointer(tape.path, "tape"))
        # Kalshi + Poly US books over REST, into the tape's `depth` table
        # (rest_depth.py); started on the first cycle that has refs.
        self.rest = None
        if tape is not None and hasattr(tape, "write_depth"):
            from .rest_depth import RestDepth

            self.rest = RestDepth(tape.write_depth)
        # When the last cycle finished (any outcome) and the last one that
        # wrote -- /api/ev/health and scripts/ev_watchdog.py read these.
        self.last_cycle_ts: float | None = None
        self.last_ok_ts: float | None = None
        self.started_ts = time.time()

    def stop(self) -> None:
        self._halt.set()
        for c in self.checkpointers:
            c.stop()

    def shutdown(self, timeout: float = 120.0, reason: str = "clean") -> None:
        """Stop recording and write out everything buffered: the history's
        traced ticks (up to TRACE_FLUSH of them -- lost on a hard kill), the
        REST depth buffer, and the tape's run row (runs.stopped_ts). Waits
        up to `timeout` for a cycle in flight to finish first; the history's
        own lock keeps a late cycle from interleaving with the flush."""
        self.stop()
        if self.is_alive() and threading.current_thread() is not self:
            self.join(timeout)
        if self.rest is not None:
            try:
                self.rest.stop()
            except Exception:  # noqa: BLE001
                _log.warning("ev history: rest depth stop failed", exc_info=True)
        proc = getattr(self.tape, "depth_proc", None) if self.tape is not None else None
        if proc is not None:
            try:
                proc.stop()  # the Polymarket depth child writes its own rows; let it finish
            except Exception:  # noqa: BLE001
                pass
        t = time.monotonic()
        self.history.close()
        _log.info("ev history: closed (final flush %.1fs)", time.monotonic() - t)
        if self.tape is not None:
            try:
                self.tape.close(reason)
            except Exception:  # noqa: BLE001
                _log.warning("ev tape: close failed", exc_info=True)

    def health(self) -> dict:
        """Cheap (no database reads): for /api/ev/health."""
        now = time.time()
        proc = getattr(self.tape, "depth_proc", None) if self.tape is not None else None
        return {
            "now": now,
            "recorder_alive": self.is_alive(),
            "started_ts": self.started_ts,
            "last_cycle_age": None if self.last_cycle_ts is None else now - self.last_cycle_ts,
            "last_ok_age": None if self.last_ok_ts is None else now - self.last_ok_ts,
            "cycle": {k: self.history.stats.get(k) for k in ("cycle_ms", "snapshot_ms", "write_ms", "tape_ms", "rows",
                                                              "ev_ms", "compute_ms", "poly_ms")},
            "checkpoints": {c.name: {**c.stats, "alive": c.is_alive()} for c in self.checkpointers},
            "depth": None if proc is None else proc.health(),
            "rest_depth": None if self.rest is None else self.rest.status(),
        }

    def run(self) -> None:
        _log.info("ev history: recording to %s", self.history.path)
        for c in self.checkpointers:
            c.start()
        last_beat = 0.0
        while not self._halt.is_set():
            t0 = time.monotonic()
            try:
                rows: list[dict] = []
                tapes = []
                health: dict[str, dict] = {}
                ev_ms: dict[str, float] = {}  # wall time per sport (incl. waiting for the GIL)
                for store in self._stores():
                    ts = time.monotonic()
                    store_rows, store_tape = store.ev_snapshot_and_tape(min_ev=-1.0)
                    ev_ms[store_tape[0]] = round((time.monotonic() - ts) * 1000)
                    rows.extend(store_rows)
                    tapes.append(store_tape)
                    if hasattr(store, "book_health"):
                        try:
                            health[store_tape[0]] = store.book_health()
                        except Exception:  # noqa: BLE001 -- health is best-effort
                            _log.warning("ev history: book health failed", exc_info=True)
                tape_ms = None
                if self.tape is not None:
                    tt = time.monotonic()
                    try:
                        from .ev_tape import model_settings

                        self.tape.record(tapes, settings=model_settings(),
                                         books=getattr(self.tape, "depth_proc", None), health=health)
                    except Exception:  # noqa: BLE001 -- the tape never costs the history
                        _log.warning("ev tape: cycle failed", exc_info=True)
                    tape_ms = round((time.monotonic() - tt) * 1000, 1)
                    if self.rest is not None:
                        try:
                            # Hot = outcomes with a +EV row now; warm = traced ones.
                            hot = {(r["key"], r.get("align_key") or r["market"], r["outcome"]) for r in rows
                                   if r["ev"] > RECORD_MIN_EV}
                            warm = {(i[1], i[2], i[3]) for i in list(self.history._watched)}
                            # ...and the main markets of games about to start:
                            # their depth at the close (rest_depth's warm tier).
                            if hasattr(self.tape, "closing_idents"):
                                warm |= self.tape.closing_idents(CLOSING_DEPTH_WINDOW)
                            self.rest.follow(self.tape.rest_refs(), hot, warm)
                        except Exception:  # noqa: BLE001
                            _log.warning("ev history: rest depth follow failed", exc_info=True)
                tp = time.monotonic()
                watched = {ident[:4] for ident in list(self.history._watched)}
                rows = attach_poly_depth(rows, self._poly, watched, time.time())
                t1 = time.monotonic()
                poly_ms = round((t1 - tp) * 1000, 1)
                self.history.record(rows)
                t2 = time.monotonic()
                self.history.stats.update(
                    cycle_ms=round((t2 - t0) * 1000, 1),
                    snapshot_ms=round((t1 - t0) * 1000, 1),
                    write_ms=round((t2 - t1) * 1000, 1),
                    tape_ms=tape_ms,
                    ev_ms=ev_ms,
                    # Each store's last _compute_ev itself (CPU + GIL waits inside it).
                    compute_ms={s.sport: getattr(s, "ev_compute_ms", None) for s in self._stores()},
                    poly_ms=poly_ms,
                    tape={k: v for k, v in (self.tape.stats if self.tape is not None else {}).items()
                          if k.endswith("_ms") or k in ("last_rows", "poly_ws")},
                )
                self.last_ok_ts = time.time()
            except Exception:  # noqa: BLE001 -- keep recording through one bad cycle
                _log.warning("ev history: cycle failed", exc_info=True)
            self.last_cycle_ts = time.time()
            if t0 - last_beat >= HEARTBEAT_SECONDS:
                last_beat = t0
                _log.info("ev history heartbeat: %s", self.history.summary())
                if self.tape is not None:
                    _log.info("ev tape heartbeat: %s", self.tape.stats)
            self._halt.wait(max(0.5, CYCLE_SECONDS - (time.monotonic() - t0)))

"""Persistent racing history: what every book priced each race at, every arb
the board showed, and how the race finished -- kept across server restarts in a
small SQLite file next to the bet log (logs/racing_history.sqlite3), and pruned
to the last RETENTION_DAYS so it never grows without bound.

Three feeds write here, all from racing_store's background threads:

  * record_board(book, races) -- after every successful board poll. Only
    CHANGED prices are written (an in-memory last-value cache per series), so an
    unchanged board costs nothing. Every market's latest value lands in
    `closing` (one row per race/book/runner/market, overwritten in place -- by
    the jump it IS the closing price; once Betfair reports the race off it
    stops moving, so a book still quoting after the jump can't overwrite its
    own closing price), and every market also appends a point
    to `ticks` (the movement chart) -- at most one per TICK_MIN_INTERVAL per
    series, which bounds the file while still drawing a usable fluctuation
    chart (racing odds can tick every poll near the jump). The throttle is
    trailing-edge: a move held back by it is written once the interval is up,
    stamped with when the price changed, so the series is always right about
    what the price was -- only intermediate values inside one interval drop.
  * record_groups(groups) -- every few seconds from the store's recorder:
    each matched race's metadata, plus every back/lay arb currently on the
    board, upserted into `arbs` with when it was first/last seen and its best
    edge. Uses the SAME racing.runner_back_lay / runner_place_back_lay the sheet
    renders, so a logged arb is exactly one the screen showed.
  * record_results(results) -- official placings + dividends from a tote
    (TAB) once a race has been run.
  * record_board also logs each book's OWN betting state (RaceEvent.book_open,
    its API's open/closed flag) into `book_close`: the last poll the book said
    open and the first after that it said closed. Against Betfair's off
    (races.jump_ts) that is how long each book kept taking bets after the
    jump -- the close-lag report (close_lag()).
  * record_bsp(bsp) -- Betfair's actual Starting Price for every runner, win
    and place, once the race's Betfair markets have settled (minutes after
    the off). Kept on the race row like the dividends: it's a settled fact about
    the race, not a quote that moves.
  * record_arb_check(live) -- every live-arb pass of the store's alert loop
    (each time a poll changes a board, at most every 0.5s): one `arb_spells`
    row per continuous stretch an arb stayed open, timed to the check that
    first saw it and the first that didn't (ArbSpellTracker). `arbs` above only
    has first/last sighting on the 10s recorder, merged across re-openings;
    spells are how long an arb actually lasts. Each spell also carries the
    stale-quote evidence at the moment it opened -- how long since the back
    book's price and Betfair's lay last moved, the lay's size, what Betfair
    matched on the runner in the last minute and its last trade -- and, when
    it closes, which side moved to close it (`close_moved`): the back book
    (it was the stale quote) or Betfair's lay (Betfair was), or both.
  * record_betfair_stream(events) -- Betfair's streamed board
    (betfair_stream.py): every change of a runner's best back/lay PRICE
    (`bf_quotes`) and every trade (`bf_trades`, matched volume per price),
    at full resolution -- the record behind the evidence above.

Readers (the History screens) open their own short-lived connection; WAL mode
lets them read while the recorder writes.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import threading
import time
from collections.abc import Iterable
from pathlib import Path

from .models import RaceEvent, RaceResult
from .racing import (
    BETFAIR,
    USABLE_BOOKIES,
    normalize_horse,
    EXTRA_MARKET_KEYS,
    RaceGroup,
    align_runners,
    confirmed_place_positions,
    group_betfair_commission,
    make_race_key,
    race_key,
    runner_back_lay,
    runner_place_back_lay,
    runner_post_off_back_lay,
)

_log = logging.getLogger(__name__)

# Where the history lives. NOT in the repo's logs/ folder: the repo sits inside
# OneDrive, and a database rewritten every few seconds (plus its -wal/-shm
# sidecars) is exactly what a sync client fights over -- churn at best, a
# locked or torn file at worst over a week-long run. Defaults to the machine's
# local app-data folder; BOOKVIEWER_RACING_DB overrides it.
_LEGACY_DB_PATH = Path(__file__).resolve().parent.parent / "logs" / "racing_history.sqlite3"


def default_db_path() -> Path:
    override = os.environ.get("BOOKVIEWER_RACING_DB")
    if override:
        return Path(override)
    base = os.environ.get("LOCALAPPDATA")
    return Path(base) / "bookviewer" / "racing_history.sqlite3" if base else _LEGACY_DB_PATH


def _adopt_legacy_db(path: Path) -> None:
    """One-off: if the history still lives at the old logs/ location and the new
    location is empty, move it (and its WAL sidecars) across so nothing recorded
    so far is lost. Only runs while no process has the old file open."""
    if path == _LEGACY_DB_PATH or path.exists() or not _LEGACY_DB_PATH.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        src = Path(str(_LEGACY_DB_PATH) + suffix)
        if src.exists():
            shutil.move(str(src), str(path) + suffix)
    _log.info("racing history: moved %s -> %s", _LEGACY_DB_PATH, path)


DB_PATH = default_db_path()
# How long a race is kept, counted from its jump time. None = forever (the
# user's choice, 2026-10-15) -- prune() then deletes nothing.
RETENTION_DAYS: int | None = None
# Every market runner_prices() yields gets a time series in `ticks` -- win,
# place, Betfair's lays, the Top-N extras, the headline tote and every per-
# product tote column -- so anything on the sheet can be charted. Until
# 2026-10-16 only win/lay/tote_win ticked (place and the rest were closing-only);
# the user asked for everything. Measured beforehand: ~22k -> ~75k ticks/hour
# on a busy board, roughly +80MB/day, kept forever.
# At most one tick per series per this many seconds -- TICK_MIN_INTERVAL in the
# NEAR_JUMP window before the off (where the moves are), TICK_FAR_INTERVAL
# before that. A change inside the window still updates `closing` straight
# away; its chart point waits for the interval to be up (then lands at the
# time it changed -- record_board's trailing-edge throttle). (Measured 2026-10-15 on a busy
# evening board: ~1,400 ticks/min at a flat 30s with place included, ~200MB/day;
# this keeps the 3-day file to tens of MB.)
TICK_MIN_INTERVAL = 30
TICK_FAR_INTERVAL = 120
NEAR_JUMP = 600
# Inside the last HOT_JUMP seconds before the scheduled start (and on past it
# while a late race is still pre-off) every change ticks, at most one per
# TICK_HOT_INTERVAL per series -- the poll's own resolution. The user's choice,
# 2026-10-17: the arb log showed arbs seen within ~2 min of the off beat BSP on
# the back leg by ~+15% while earlier ones didn't, so the last five minutes are
# where the price path is worth having in full.
TICK_HOT_INTERVAL = 1
HOT_JUMP = 300
# Once a race is off (Betfair: RaceEvent.off) every book's changes tick this
# often, for the after-the-off record: which books keep a price up (or keep
# moving it) after the jump, against Betfair's in-running ip_back/ip_lay. Only
# post-off -- corporates mostly freeze then, so the cost is Betfair's in-running
# ladder (~15 runners x 2 x one per poll for a few minutes, ~20MB/day).
TICK_POST_OFF_INTERVAL = 5
PRUNE_EVERY_SECONDS = 3600
# While a book says a race is open, its last-open time is rewritten every poll
# only from this close to the scheduled start (or once Betfair has it off) --
# that is where the close happens; further out, only open/closed changes are
# written, which keeps the table to a couple of writes per race per book.
BOOK_CLOSE_WATCH = 120

_SCHEMA = """
CREATE TABLE IF NOT EXISTS races (
    key TEXT PRIMARY KEY,
    race_type TEXT NOT NULL,
    venue TEXT NOT NULL,
    race_number INTEGER NOT NULL,
    country TEXT,
    start_ts INTEGER NOT NULL,
    first_seen INTEGER NOT NULL,
    last_seen INTEGER NOT NULL,
    books TEXT NOT NULL DEFAULT '[]',
    runners TEXT NOT NULL DEFAULT '[]',
    products TEXT NOT NULL DEFAULT '{}',
    pools TEXT NOT NULL DEFAULT '[]',
    form_base TEXT,
    result_status TEXT,
    placings TEXT,
    dividends TEXT,
    result_ts INTEGER,
    bsp TEXT,
    jump_ts INTEGER,
    jump_after INTEGER
);
CREATE INDEX IF NOT EXISTS races_start ON races(start_ts);
CREATE TABLE IF NOT EXISTS ticks (
    race TEXT NOT NULL,
    book TEXT NOT NULL,
    number INTEGER NOT NULL,
    market TEXT NOT NULL,
    ts INTEGER NOT NULL,
    price REAL
);
CREATE INDEX IF NOT EXISTS ticks_race ON ticks(race, market);
CREATE TABLE IF NOT EXISTS closing (
    race TEXT NOT NULL,
    book TEXT NOT NULL,
    number INTEGER NOT NULL,
    market TEXT NOT NULL,
    ts INTEGER NOT NULL,
    price REAL,
    scratched INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (race, book, number, market)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS arbs (
    race TEXT NOT NULL,
    number INTEGER NOT NULL,
    market TEXT NOT NULL,
    back_book TEXT NOT NULL,
    runner TEXT,
    first_ts INTEGER NOT NULL,
    last_ts INTEGER NOT NULL,
    best_edge REAL NOT NULL,
    best_back REAL,
    best_lay REAL,
    last_edge REAL,
    back_age REAL,
    PRIMARY KEY (race, number, market, back_book)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS book_close (
    race TEXT NOT NULL,
    book TEXT NOT NULL,
    last_open_ts INTEGER,
    open_status TEXT,
    closed_ts INTEGER,
    closed_status TEXT,
    PRIMARY KEY (race, book)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS arb_spells (
    race TEXT NOT NULL,
    number INTEGER NOT NULL,
    market TEXT NOT NULL,
    runner TEXT,
    venue TEXT,
    race_number INTEGER,
    back_book TEXT NOT NULL,
    back_books TEXT NOT NULL DEFAULT '[]',
    open_ts REAL NOT NULL,
    last_ts REAL NOT NULL,
    close_ts REAL,
    open_censored INTEGER NOT NULL DEFAULT 0,
    open_gap REAL,
    close_gap REAL,
    open_edge REAL NOT NULL,
    peak_edge REAL NOT NULL,
    last_edge REAL,
    back REAL,
    lay REAL,
    max_back_age REAL,
    back_moved_age REAL,
    lay_moved_age REAL,
    lay_size REAL,
    bf_matched_60s REAL,
    bf_last_trade_age REAL,
    bf_last_trade_price REAL,
    close_moved TEXT
);
CREATE INDEX IF NOT EXISTS arb_spells_open ON arb_spells(open_ts);
CREATE INDEX IF NOT EXISTS arb_spells_race ON arb_spells(race);
CREATE TABLE IF NOT EXISTS bf_quotes (
    race TEXT NOT NULL,
    number INTEGER NOT NULL,
    market TEXT NOT NULL,
    side TEXT NOT NULL,
    ts REAL NOT NULL,
    price REAL,
    size REAL,
    initial INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS bf_quotes_race ON bf_quotes(race, number);
CREATE TABLE IF NOT EXISTS bf_trades (
    race TEXT NOT NULL,
    number INTEGER NOT NULL,
    market TEXT NOT NULL,
    ts REAL NOT NULL,
    price REAL NOT NULL,
    size REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS bf_trades_race ON bf_trades(race, number);
"""
# Columns added to arb_spells after files were first created (migrated in
# RacingHistory.__init__), with their types.
_SPELL_EVIDENCE_COLUMNS = {
    "back_moved_age": "REAL", "lay_moved_age": "REAL", "lay_size": "REAL", "bf_matched_60s": "REAL",
    "bf_last_trade_age": "REAL", "bf_last_trade_price": "REAL", "close_moved": "TEXT",
}
# Arb market -> (the back book's price series, Betfair's lay series) in the
# history's last-value cache: what the stale-quote evidence compares.
_EVIDENCE_SERIES = {"win": ("win", "lay"), "place": ("place", "place_lay")}
# How much recent Betfair trade history is kept in memory per runner/market
# (for bf_matched_60s / bf_last_trade_*), and the window the evidence sums.
BF_TRADE_MEMORY_SECONDS = 600.0
BF_MATCHED_WINDOW = 60.0
# Open spells' last_ts/peak are written back at most this often (and on every
# open/close), so a crash loses at most this much of a still-open spell.
SPELL_FLUSH_SECONDS = 10.0


class ArbSpellTracker:
    """Turns the stream of live-arb passes into spells: one per continuous
    stretch a runner's arb stayed open. Pure -- the caller (RacingHistory.
    record_arb_check) writes what update() returns.

    A spell is keyed by (race, runner number, market), NOT by back book:
    group_arbs reports only the BEST back book per runner, so when the best
    book changes mid-arb (two corporates both beating Betfair's lay) the
    opportunity hasn't closed -- it's one spell, `back_books` listing every
    book that led it, `back_book` the one that opened it.

    Timing: open_ts is the first check that saw it, close_ts the first that
    didn't, so close_ts - open_ts is how long it stood on OUR board. The checks
    run within ~0.5s of a poll landing, so the real error is the books' poll
    cadence -- `open_gap`/`close_gap` record it: the longer of the back book's
    and Betfair's last poll interval at that moment (~1.5-5s on a watched
    board near a jump, 60s when nobody has the racing page open). An arb that
    may have opened before we could see it is `open_censored`: live at the
    very first check, or -- when poll_gaps are given -- first seen on the back
    book's or Betfair's FIRST poll since a (re)start (no gap yet). The latter
    is the common case: the first check after a restart runs on an empty
    board, and every arb already standing then "opens" as the books' first
    polls land (caught live 2026-10-16 on the first restart)."""

    def __init__(self) -> None:
        self._open: dict[tuple[str, int, str], dict] = {}
        self._checked = False

    @property
    def open_spells(self) -> list[dict]:
        return list(self._open.values())

    def update(
        self, live: Iterable[dict], now: float, poll_gaps: dict[str, float] | None = None
    ) -> tuple[list[dict], list[dict]]:
        """Fold one check's live arbs (group_arbs dicts) in. Returns (opened,
        closed) spells; every still-open spell is updated in place."""
        gaps = poll_gaps or {}

        def gap(book: str) -> float | None:
            vals = [g for g in (gaps.get(book), gaps.get(BETFAIR)) if g is not None]
            return max(vals) if vals else None

        opened: list[dict] = []
        seen: set[tuple[str, int, str]] = set()
        for a in live:
            key = (a["race"], a["number"], a["market"])
            if key in seen:  # one row per runner/market per pass, but be safe
                continue
            seen.add(key)
            spell = self._open.get(key)
            if spell is None:
                spell = {
                    "race": a["race"], "number": a["number"], "market": a["market"],
                    "runner": a.get("runner"), "venue": a.get("venue"),
                    "race_number": a.get("race_number"), "back_book": a["back_book"],
                    "back_books": [a["back_book"]], "open_ts": now, "last_ts": now,
                    "close_ts": None,
                    "open_censored": not self._checked
                    or (poll_gaps is not None and (a["back_book"] not in gaps or BETFAIR not in gaps)),
                    "open_gap": gap(a["back_book"]), "close_gap": None,
                    "open_edge": a["edge"], "peak_edge": a["edge"], "last_edge": a["edge"],
                    "back": a.get("back"), "lay": a.get("lay"),
                    "last_back": a.get("back"), "last_lay": a.get("lay"),
                    "lay_size": a.get("lay_size"),
                    "max_back_age": a.get("back_age"), "rowid": None,
                }
                self._open[key] = spell
                opened.append(spell)
                continue
            spell["last_ts"] = now
            spell["last_edge"] = a["edge"]
            spell["last_back"], spell["last_lay"] = a.get("back"), a.get("lay")
            spell["peak_edge"] = max(spell["peak_edge"], a["edge"])
            if a["back_book"] not in spell["back_books"]:
                spell["back_books"].append(a["back_book"])
            age = a.get("back_age")
            if age is not None and (spell["max_back_age"] is None or age > spell["max_back_age"]):
                spell["max_back_age"] = age
        closed: list[dict] = []
        for key in [k for k in self._open if k not in seen]:
            spell = self._open.pop(key)
            spell["close_ts"] = now
            spell["close_gap"] = gap(spell["back_books"][-1])
            closed.append(spell)
        self._checked = True
        return opened, closed


def group_arbs(
    group: RaceGroup,
    aligned: list | None = None,
    book_ages: dict[str, float] | None = None,
    prefer: dict[tuple[str, int, str], str] | None = None,
) -> list[dict]:
    """Every back/lay arb on one matched race right now: win, place, and the
    post-off sighting (win_post_off). Pure -- no database -- so the instant
    desktop-alert check (RacingStore._alert_loop) runs it on every board
    change while record_groups stores the same rows on its slower cadence.
    `aligned` is align_runners(group) when the caller already has it;
    `book_ages` is seconds since each book's board last refreshed.

    `prefer` maps (race, number, market) to the back book that arb was last
    shown against: while that book is still tied for the best back price it
    stays the back book, rather than whichever tied book max() meets first.
    Caught live 2026-10-17: Sportsbet 4.00 came in to 3.80, level with Betr
    and Playup, and the arb's back book hopped to Betr then Playup -- the
    overlay card's link and line jumped books on a tie, not a better price."""
    if len(group.bookies) < 2:
        return []
    ages = book_ages or {}
    prefer = prefer or {}
    rep = group.representative()
    commission = group_betfair_commission(group)
    places = confirmed_place_positions(group)
    out = []
    for ar in aligned if aligned is not None else align_runners(group):
        bf = ar.runners.get(BETFAIR)
        for market, arb in (
            ("win", runner_back_lay(ar, commission)),
            ("place", runner_place_back_lay(ar, commission, places)),
            # A corporate still showing a price against Betfair's in-running
            # lay -- logged to see which books don't close, never a live arb
            # (racing.runner_post_off_back_lay).
            ("win_post_off", runner_post_off_back_lay(ar, commission)),
        ):
            if arb is None:
                continue
            want = prefer.get((group.key, ar.number, market))
            if want is not None and want != arb.back_bookie and want in USABLE_BOOKIES:
                only = frozenset({want})
                same = (
                    runner_back_lay(ar, commission, only) if market == "win"
                    else runner_place_back_lay(ar, commission, places, only) if market == "place"
                    else None
                )
                if same is not None and same.back_price >= arb.back_price:
                    arb = same
            out.append(
                {
                    "race": group.key, "venue": rep.venue, "race_number": rep.race_number,
                    "number": ar.number, "runner": ar.name, "market": market,
                    "back_book": arb.back_bookie, "edge": arb.edge, "back": arb.back_price,
                    "lay": arb.lay_price, "back_age": ages.get(arb.back_bookie),
                    "lay_size": (bf.place_lay_size if market == "place" else bf.lay_size) if bf else None,
                }
            )
    return out


def close_moved(spell: dict, groups: dict[str, RaceGroup] | None) -> str | None:
    """Which side moved to close an arb spell, read off the board the closing
    pass ran on against the back/lay the spell last stood at: "back" (the back
    book's price came in -- it was the stale quote), "lay" (Betfair's lay
    moved -- Betfair was), "both", "off" (Betfair has the race off), "gone"
    (the race left the board), or "neither" (both still quote what they did:
    the edge went some other way, e.g. a third book or commission). None
    when there's no board to read (`groups` None) or for the after-the-off
    market, which isn't a live arb."""
    series = _EVIDENCE_SERIES.get(spell["market"])
    if series is None or groups is None:
        return None
    group = groups.get(spell["race"])
    if group is None:
        return "gone"
    bf_race = group.races.get(BETFAIR)
    if bf_race is not None and bf_race.off:
        return "off"
    book = spell["back_books"][-1]
    ar = next((a for a in align_runners(group) if a.number == spell["number"]), None)
    back_r = ar.runners.get(book) if ar is not None else None
    lay_r = ar.runners.get(BETFAIR) if ar is not None else None
    back_now = (back_r.win_odds if series[0] == "win" else back_r.place_odds) if back_r else None
    lay_now = (lay_r.lay_odds if series[1] == "lay" else lay_r.place_lay_odds) if lay_r else None
    back_moved = back_now != spell.get("last_back")
    lay_moved = lay_now != spell.get("last_lay")
    if back_moved and lay_moved:
        return "both"
    if back_moved:
        return "back"
    if lay_moved:
        return "lay"
    return "neither"


def live_arbs(
    groups: Iterable[RaceGroup],
    book_ages: dict[str, float] | None = None,
    prefer: dict[tuple[str, int, str], str] | None = None,
) -> list[dict]:
    """group_arbs over a whole matched board (`prefer`: see group_arbs)."""
    return [a for g in groups for a in group_arbs(g, book_ages=book_ages, prefer=prefer)]


def runner_prices(runner) -> dict[str, float | None]:
    """Every market price one book quotes for one runner, keyed by the history's
    market names: the fixed win/place, Betfair's win/place lays, and the extras
    vocabulary. A market the book doesn't quote is absent (None for the core
    four, so a price that DISAPPEARS -- suspended at the off, scratched -- is
    seen as a change: it breaks the charted line in `ticks` and updates the
    scratched flag, while `closing` keeps the last real quote, which is what
    "closing price" means. Caught live 2026-10-15: Betfair stops quoting at the
    jump, and overwriting closing with "no price" blanked its whole column)."""
    out: dict[str, float | None] = {
        "win": runner.win_odds,
        "place": runner.place_odds,
    }
    if (
        runner.lay_odds is not None
        or runner.place_lay_odds is not None
        or runner.ip_back is not None
        or runner.ip_lay is not None
    ):
        # Betfair: when the race turns in play, lay/place_lay going None is a
        # change (it breaks the line) and ip_* start; when in-play ends the
        # whole group disappears together.
        out["lay"] = runner.lay_odds
        out["place_lay"] = runner.place_lay_odds
        out["ip_back"] = runner.ip_back
        out["ip_lay"] = runner.ip_lay
    for key in EXTRA_MARKET_KEYS:
        out[key] = runner.extras.get(key)
    # Every tote product the book sells (one sheet column each), closing value
    # only -- "tote:<product>:win" / ":place".
    for product, (win, place) in runner.totes.items():
        out[f"tote:{product}:win"] = win
        out[f"tote:{product}:place"] = place
    return out


class RacingHistory:
    def __init__(self, path: Path | str | None = None) -> None:
        if path is None:
            path = default_db_path()
            _adopt_legacy_db(path)
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = self._connect()
        with self._lock:
            self._conn.executescript(_SCHEMA)
            # Columns added after a file was first created.
            cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(arbs)")}
            if "back_age" not in cols:
                self._conn.execute("ALTER TABLE arbs ADD COLUMN back_age REAL")
            cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(races)")}
            if "form_base" not in cols:
                self._conn.execute("ALTER TABLE races ADD COLUMN form_base TEXT")
            if "bsp" not in cols:
                self._conn.execute("ALTER TABLE races ADD COLUMN bsp TEXT")
            for col in ("jump_ts", "jump_after"):
                if col not in cols:
                    self._conn.execute(f"ALTER TABLE races ADD COLUMN {col} INTEGER")
            cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(arb_spells)")}
            for col, kind in _SPELL_EVIDENCE_COLUMNS.items():
                if col not in cols:
                    self._conn.execute(f"ALTER TABLE arb_spells ADD COLUMN {col} {kind}")
            self._conn.commit()
        # (race, book, number, market) -> [last price, last tick ts, scratched,
        # when the price last changed (epoch float; None = unchanged since this
        # process first saw it), the price last written to `ticks`] -- the
        # changed-at is the "when did this side last move" half of the
        # arb-spell evidence; the ticked price is what the trailing-edge tick
        # throttle (record_board) compares against.
        self._last: dict[tuple[str, str, int, str], list] = {}
        # Betfair's stream (record_betfair_stream): (race, number, market, side)
        # -> when its best price last changed; (race, number, market) -> recent
        # trades [(ts, price, size)]; and when any stream event last arrived
        # (a stream that's silent says nothing about trading volume).
        self._bf_quote_at: dict[tuple[str, int, str, str], float] = {}
        self._bf_trades: dict[tuple[str, int, str], list[tuple[float, float, float]]] = {}
        self._bf_event_at: float | None = None
        # race key -> start_ts, for evicting the cache once a race is long gone
        self._race_start: dict[str, int] = {}
        # race key -> last poll that saw it NOT in play / keys already seen in
        # play, for the real-jump-time window (see record_board).
        self._pre_play: dict[str, int] = {}
        # Seeded with races already recorded off in the last few hours: across a
        # restart, a corporate's first poll can land before Betfair's first
        # one, and without this it would overwrite closing prices of a race
        # that had already gone (caught live 2026-10-16, Gatton R4).
        with self._lock:
            self._jumped: set[str] = {
                r["key"]
                for r in self._conn.execute(
                    "SELECT key FROM races WHERE jump_ts IS NOT NULL AND start_ts > ?",
                    (int(time.time()) - 6 * 3600,),
                )
            }
        # (race, book) -> whether the book last said open, for book_close
        # (only transitions -- and, near the off, open refreshes -- are written).
        self._book_open: dict[tuple[str, str], bool] = {}
        self._last_prune = 0.0
        self._spells = ArbSpellTracker()
        self._spells_flushed = 0.0

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- writes -------------------------------------------------------------

    def record_board(self, book: str, races: Iterable[RaceEvent], now: float | None = None) -> int:
        """Write one book's freshly polled board: changed prices only (see the
        module docstring). Returns how many price rows changed."""
        now_f = now if now is not None else time.time()
        now_i = int(now_f)
        closing_rows: list[tuple] = []
        tick_rows: list[tuple] = []
        race_rows: list[tuple] = []
        jump_rows: list[tuple] = []
        open_rows: list[tuple] = []
        shut_rows: list[tuple] = []
        for race in races:
            key = race_key(race)
            start = int(race.start_time.timestamp())
            # The real off, from a book that reports it (Betfair: RaceEvent.off).
            # It went between the last poll that saw the race open (jump_after)
            # and the first that saw it off (jump_ts) -- one poll's width, ~5s
            # near the jump but up to POLL_IDLE_SECONDS on an unwatched board,
            # so both ends are kept rather than claiming precision. The LATEST
            # open->off transition wins: a pre-race suspension (a late
            # scratching) that reopens is superseded by the real off. A race
            # first seen already off keeps whatever an earlier poll recorded
            # (jump_after NULL only when no open poll was ever seen this run).
            if race.off is False:
                self._pre_play[key] = now_i
                self._jumped.discard(key)
            elif race.off and key not in self._jumped:
                self._jumped.add(key)
                pre = self._pre_play.get(key)
                if pre is not None or not self._has_jump(key):
                    jump_rows.append((now_i, pre, key))
            # Off (as Betfair last reported it): `closing` is frozen for every
            # book -- by definition the price at the jump -- while ticks carry
            # on at TICK_POST_OFF_INTERVAL for the after-the-off record.
            is_off = key in self._jumped
            if is_off:
                interval = TICK_POST_OFF_INTERVAL
            else:
                to_go = start - now_i
                if to_go <= HOT_JUMP:
                    interval = TICK_HOT_INTERVAL
                elif to_go <= NEAR_JUMP:
                    interval = TICK_MIN_INTERVAL
                else:
                    interval = TICK_FAR_INTERVAL
            race_rows.append(
                (key, race.race_type, race.venue, race.race_number, race.country, start, now_i, now_i)
            )
            self._race_start[key] = start
            # The book's own open/closed flag (RaceEvent.book_open). The latest
            # open sighting wins -- a pre-race suspension that reopens is
            # superseded -- and `closed_ts` is the first closed poll after it,
            # so the close sits between the two (one poll's width).
            # Stamped with when the book's API returned the status
            # (book_status_at), not when this board finished: a poll is a
            # listing plus a detail call per race and can run for seconds.
            if race.book_open is not None:
                bk = (key, book)
                was = self._book_open.get(bk)
                seen = int(round(race.book_status_at)) if race.book_status_at is not None else now_i
                if race.book_open:
                    if was is not True or is_off or start - now_i <= BOOK_CLOSE_WATCH:
                        open_rows.append((key, book, seen, race.book_status))
                elif was is not False:
                    shut_rows.append((key, book, seen, race.book_status))
                self._book_open[bk] = race.book_open
            for runner in race.runners:
                for market, price in runner_prices(runner).items():
                    ck = (key, book, runner.number, market)
                    prev = self._last.get(ck)
                    scratched = int(runner.scratched)
                    if prev is None and price is None:
                        continue  # never quoted -- nothing to record
                    price_moved = prev is None or prev[0] != price
                    if (price_moved or prev[2] != scratched) and not is_off:
                        closing_rows.append((key, book, runner.number, market, now_i, price, scratched))
                    last_tick = prev[1] if prev is not None else 0
                    ticked = prev[4] if prev is not None else None
                    changed_at = now_f if prev is not None and price_moved else (prev[3] if prev is not None else None)
                    # Trailing-edge throttle: the series' current price differs
                    # from its last tick (it moved now, or moved inside the
                    # interval and has held since) -> tick once the interval is
                    # up, stamped with when the price actually changed. Before
                    # 2026-10-18 only a poll that itself saw a move could tick,
                    # so a move inside the interval that then HELD was never
                    # written: the chart (and any CLV/value backtest reading
                    # ticks) showed the old price until the next move -- up to
                    # half an hour of a wrong price, far out.
                    if price != ticked and now_i - last_tick >= interval:
                        ts = int(changed_at) if changed_at is not None else now_i
                        tick_rows.append((key, book, runner.number, market, ts, price))
                        last_tick = now_i
                        ticked = price
                    self._last[ck] = [price, last_tick, scratched, changed_at, ticked]
        with self._lock:
            cur = self._conn
            cur.executemany(
                """INSERT INTO races (key, race_type, venue, race_number, country, start_ts, first_seen, last_seen)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET last_seen = excluded.last_seen""",
                race_rows,
            )
            if closing_rows:
                cur.executemany(
                    """INSERT INTO closing (race, book, number, market, ts, price, scratched)
                       VALUES (?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(race, book, number, market) DO UPDATE SET
                         ts = CASE WHEN excluded.price IS NULL THEN closing.ts ELSE excluded.ts END,
                         price = COALESCE(excluded.price, closing.price),
                         scratched = excluded.scratched""",
                    closing_rows,
                )
            if tick_rows:
                cur.executemany(
                    "INSERT INTO ticks (race, book, number, market, ts, price) VALUES (?, ?, ?, ?, ?, ?)",
                    tick_rows,
                )
            if jump_rows:
                cur.executemany(
                    "UPDATE races SET jump_ts = ?, jump_after = ? WHERE key = ?",
                    jump_rows,
                )
            if open_rows:
                cur.executemany(
                    """INSERT INTO book_close (race, book, last_open_ts, open_status) VALUES (?, ?, ?, ?)
                       ON CONFLICT(race, book) DO UPDATE SET
                         last_open_ts = excluded.last_open_ts, open_status = excluded.open_status,
                         closed_ts = NULL, closed_status = NULL""",
                    open_rows,
                )
            if shut_rows:
                cur.executemany(
                    """INSERT INTO book_close (race, book, closed_ts, closed_status) VALUES (?, ?, ?, ?)
                       ON CONFLICT(race, book) DO UPDATE SET
                         closed_ts = COALESCE(book_close.closed_ts, excluded.closed_ts),
                         closed_status = COALESCE(book_close.closed_status, excluded.closed_status)""",
                    shut_rows,
                )
            cur.commit()
        self._maybe_prune(now_i)
        return len(closing_rows)

    def record_groups(
        self,
        groups: Iterable[RaceGroup],
        now: float | None = None,
        book_ages: dict[str, float] | None = None,
    ) -> list[dict]:
        """Upsert each matched race's metadata and every arb on it right now.
        `book_ages` is seconds since each book's board last refreshed: the back
        book's age is kept with the arb's peak, because a book whose poller is
        failing (rate-limited) keeps its last-good prices on the board, and an
        arb against a minutes-old price is usually the market having moved, not
        an edge. Returns the arbs live right now (dicts: race key, venue,
        race_number, number, runner, market, back_book, edge, back, lay,
        back_age; see group_arbs)."""
        ages = book_ages or {}
        now_i = int(now if now is not None else time.time())
        meta_rows: list[tuple] = []
        arb_rows: list[tuple] = []
        live: list[dict] = []
        for group in groups:
            rep = group.representative()
            aligned = align_runners(group)
            runners = [
                {
                    "number": ar.number,
                    "name": ar.name,
                    "barrier": next((r.barrier for r in ar.runners.values() if r.barrier), None),
                    "scratched": ar.majority_scratched
                    or all(r.scratched for r in ar.runners.values()),
                }
                for ar in aligned
            ]
            products = {
                b: {"tote": r.tote_product, "top_n": r.top_n_product}
                for b, r in group.races.items()
                if r.tote_product or r.top_n_product
            }
            pools = next(
                (
                    [{"product": p.product, "label": p.label, "total": p.total} for p in r.pools]
                    for r in group.races.values()
                    if r.pools
                ),
                [],
            )
            meta_rows.append(
                (
                    group.key, rep.race_type, rep.venue, rep.race_number, rep.country,
                    int(rep.start_time.timestamp()), now_i, now_i,
                    json.dumps(sorted(group.bookies)), json.dumps(runners),
                    json.dumps(products), json.dumps(pools),
                    next((r.detail_url for r in group.races.values() if r.detail_url), None),
                )
            )
            for a in group_arbs(group, aligned, ages):
                live.append(a)
                arb_rows.append(
                    (group.key, a["number"], a["market"], a["back_book"], a["runner"], now_i, now_i,
                     a["edge"], a["back"], a["lay"], a["edge"], a["back_age"])
                )
        with self._lock:
            cur = self._conn
            cur.executemany(
                """INSERT INTO races (key, race_type, venue, race_number, country, start_ts, first_seen,
                                      last_seen, books, runners, products, pools, form_base)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET
                     venue = excluded.venue, country = COALESCE(excluded.country, races.country),
                     start_ts = excluded.start_ts, last_seen = excluded.last_seen,
                     books = excluded.books, runners = excluded.runners,
                     products = excluded.products,
                     pools = CASE WHEN excluded.pools = '[]' THEN races.pools ELSE excluded.pools END,
                     form_base = COALESCE(excluded.form_base, races.form_base)""",
                meta_rows,
            )
            # best_* track the arb's peak; last_edge what it was most recently.
            cur.executemany(
                """INSERT INTO arbs (race, number, market, back_book, runner, first_ts, last_ts,
                                     best_edge, best_back, best_lay, last_edge, back_age)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(race, number, market, back_book) DO UPDATE SET
                     last_ts = excluded.last_ts, last_edge = excluded.last_edge,
                     best_back = CASE WHEN excluded.best_edge > arbs.best_edge THEN excluded.best_back ELSE arbs.best_back END,
                     best_lay = CASE WHEN excluded.best_edge > arbs.best_edge THEN excluded.best_lay ELSE arbs.best_lay END,
                     back_age = CASE WHEN excluded.best_edge > arbs.best_edge THEN excluded.back_age ELSE arbs.back_age END,
                     best_edge = MAX(arbs.best_edge, excluded.best_edge)""",
                arb_rows,
            )
            cur.commit()
        return live

    def record_arb_check(
        self,
        live: Iterable[dict],
        now: float | None = None,
        poll_gaps: dict[str, float] | None = None,
        groups: Iterable[RaceGroup] | None = None,
    ) -> None:
        """One live-arb pass (live_arbs output) -> arb_spells: a row inserted
        when a spell opens, finished when it closes, and still-open spells'
        last_ts/peak written back every SPELL_FLUSH_SECONDS. `poll_gaps` is
        each book's last poll interval in seconds (ArbSpellTracker). `groups`
        is the matched board the pass ran on; with it a closing spell records
        which side moved (close_moved)."""
        now = now if now is not None else time.time()
        opened, closed = self._spells.update(live, now, poll_gaps)
        for spell in opened:
            spell.update(self._spell_evidence(spell, now))
        if closed:
            by_key = {g.key: g for g in groups} if groups is not None else None
            for spell in closed:
                spell["close_moved"] = close_moved(spell, by_key)
        flush = now - self._spells_flushed >= SPELL_FLUSH_SECONDS
        if opened or closed or flush:
            self._write_spells(opened, closed + (self._spells.open_spells if flush else []))
        if flush:
            self._spells_flushed = now

    def flush_arb_spells(self) -> None:
        """Write still-open spells' progress now (on shutdown). They stay
        close_ts NULL: never seen closing."""
        self._write_spells([], self._spells.open_spells)

    def _write_spells(self, opened: list[dict], updated: list[dict]) -> None:
        with self._lock:
            cur = self._conn
            for s in opened:
                s["rowid"] = cur.execute(
                    """INSERT INTO arb_spells (race, number, market, runner, venue, race_number, back_book,
                                               back_books, open_ts, last_ts, open_censored, open_gap,
                                               open_edge, peak_edge, last_edge, back, lay, max_back_age)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (s["race"], s["number"], s["market"], s["runner"], s["venue"], s["race_number"],
                     s["back_book"], json.dumps(s["back_books"]), s["open_ts"], s["last_ts"],
                     int(s["open_censored"]), s["open_gap"], s["open_edge"], s["peak_edge"],
                     s["last_edge"], s["back"], s["lay"], s["max_back_age"]),
                ).lastrowid
                cur.execute(
                    """UPDATE arb_spells SET back_moved_age = ?, lay_moved_age = ?, lay_size = ?,
                                             bf_matched_60s = ?, bf_last_trade_age = ?, bf_last_trade_price = ?
                       WHERE rowid = ?""",
                    (s.get("back_moved_age"), s.get("lay_moved_age"), s.get("lay_size"),
                     s.get("bf_matched_60s"), s.get("bf_last_trade_age"), s.get("bf_last_trade_price"),
                     s["rowid"]),
                )
            for s in updated:
                if s["rowid"] is None:
                    continue
                cur.execute(
                    """UPDATE arb_spells SET last_ts = ?, close_ts = ?, close_gap = ?, peak_edge = ?,
                                             last_edge = ?, back_books = ?, max_back_age = ?,
                                             close_moved = COALESCE(?, close_moved)
                       WHERE rowid = ?""",
                    (s["last_ts"], s["close_ts"], s["close_gap"], s["peak_edge"], s["last_edge"],
                     json.dumps(s["back_books"]), s["max_back_age"], s.get("close_moved"), s["rowid"]),
                )
            cur.commit()

    def _moved_at(self, race: str, book: str, number: int, series: str) -> float | None:
        entry = self._last.get((race, book, number, series))
        return entry[3] if entry is not None and len(entry) > 3 else None

    def _spell_evidence(self, spell: dict, now: float) -> dict:
        """The stale-quote evidence for an arb spell, as of `now` (its open):
        seconds since the back book's price and Betfair's lay last moved
        (Betfair's from the stream's exact change time when it's streaming,
        else from the poll that saw the change; None = hasn't moved since the
        server started), the lay's size (from the arb dict), and Betfair's
        matched volume on the runner in the last BF_MATCHED_WINDOW and its
        last trade (None when the stream hasn't been delivering -- no stream
        says nothing about whether anything traded). Win and place only."""
        series = _EVIDENCE_SERIES.get(spell["market"])
        if series is None:
            return {}
        race, number, market = spell["race"], spell["number"], spell["market"]
        back_at = self._moved_at(race, spell["back_book"], number, series[0])
        lay_at = self._bf_quote_at.get((race, number, market, "l")) or self._moved_at(race, BETFAIR, number, series[1])
        streaming = self._bf_event_at is not None and now - self._bf_event_at <= BF_MATCHED_WINDOW
        trades = self._bf_trades.get((race, number, market)) or []
        last = trades[-1] if trades else None
        return {
            "back_moved_age": round(now - back_at, 2) if back_at is not None else None,
            "lay_moved_age": round(now - lay_at, 2) if lay_at is not None else None,
            "bf_matched_60s": (
                round(sum(size for ts, _p, size in trades if now - ts <= BF_MATCHED_WINDOW), 2)
                if streaming else None
            ),
            "bf_last_trade_age": round(now - last[0], 2) if last else None,
            "bf_last_trade_price": last[1] if last else None,
        }

    def record_betfair_stream(self, events: Iterable[dict]) -> int:
        """Betfair's streamed price changes and trades (BetfairClient.
        drain_racing_stream) -> bf_quotes / bf_trades, plus the in-memory
        state the arb-spell evidence reads. Returns rows written."""
        quote_rows: list[tuple] = []
        trade_rows: list[tuple] = []
        for e in events:
            race, number, market, ts = e["race"], e["number"], e["market"], e["ts"]
            if e["kind"] == "quote":
                quote_rows.append((race, number, market, e["side"], ts, e["price"], e["size"], int(bool(e.get("initial")))))
                if not e.get("initial"):  # a baseline isn't a move
                    self._bf_quote_at[(race, number, market, e["side"])] = ts
            elif e["kind"] == "trade":
                trade_rows.append((race, number, market, ts, e["price"], e["size"]))
                recent = self._bf_trades.setdefault((race, number, market), [])
                recent.append((ts, e["price"], e["size"]))
                if recent[0][0] < ts - BF_TRADE_MEMORY_SECONDS:
                    recent[:] = [tr for tr in recent if tr[0] >= ts - BF_TRADE_MEMORY_SECONDS]
            self._bf_event_at = max(self._bf_event_at or 0.0, ts)
        if not (quote_rows or trade_rows):
            return 0
        with self._lock:
            cur = self._conn
            if quote_rows:
                cur.executemany(
                    "INSERT INTO bf_quotes (race, number, market, side, ts, price, size, initial) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    quote_rows,
                )
            if trade_rows:
                cur.executemany(
                    "INSERT INTO bf_trades (race, number, market, ts, price, size) VALUES (?, ?, ?, ?, ?, ?)",
                    trade_rows,
                )
            cur.commit()
        return len(quote_rows) + len(trade_rows)

    def _has_jump(self, key: str) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT jump_ts FROM races WHERE key = ?", (key,)).fetchone()
        return row is not None and row["jump_ts"] is not None

    def record_results(self, results: Iterable[RaceResult], now: float | None = None) -> int:
        """Attach official results to their history races. A result for a race
        the history never saw is ignored (nothing to attach it to). An interim
        result never overwrites a final one."""
        now_i = int(now if now is not None else time.time())
        rows = [
            (
                r.status,
                json.dumps([list(p) for p in r.placings]),
                json.dumps([[prod, list(sel), amt] for prod, sel, amt in r.dividends]),
                now_i,
                make_race_key(r.race_type, r.venue, r.race_number, r.start_time),
            )
            for r in results
        ]
        with self._lock:
            cur = self._conn.executemany(
                """UPDATE races SET result_status = ?, placings = ?, dividends = ?, result_ts = ?
                   WHERE key = ? AND COALESCE(result_status, '') != 'final'""",
                rows,
            )
            self._conn.commit()
            return cur.rowcount

    def record_bsp(self, bsp: dict[str, dict[str, dict[int, float]]]) -> int:
        """Attach Betfair Starting Prices to their history races:
        {race key: {"win": {number: bsp}, "place": {number: bsp}}}. Only ever
        handed a race whose Betfair markets have settled, so the first write
        is final and a later one for the same race is ignored."""
        rows = [
            (json.dumps({side: {str(n): p for n, p in by_n.items()} for side, by_n in sides.items()}), key)
            for key, sides in bsp.items()
            if sides.get("win")
        ]
        with self._lock:
            cur = self._conn.executemany("UPDATE races SET bsp = ? WHERE key = ? AND bsp IS NULL", rows)
            self._conn.commit()
            return cur.rowcount

    def races_awaiting_bsp(self, now: float | None = None, min_age: int = 30, max_age: int = 6 * 3600) -> set[str]:
        """Keys of races that jumped between max_age and min_age seconds ago
        with no BSP recorded yet -- what the BSP sweep asks Betfair for. Betfair
        settles a race's markets several minutes after the off; max_age stops
        asking about a race it never priced (or one it voided)."""
        now_i = int(now if now is not None else time.time())
        conn = self._read_conn()
        try:
            rows = conn.execute(
                "SELECT key FROM races WHERE start_ts BETWEEN ? AND ? AND bsp IS NULL",
                (now_i - max_age, now_i - min_age),
            ).fetchall()
        finally:
            conn.close()
        return {r["key"] for r in rows}

    def races_awaiting_result(self, now: float | None = None, min_age: int = 120, max_age: int = 12 * 3600) -> set[str]:
        """Keys of races that jumped between max_age and min_age seconds ago and
        have no final result yet -- what the results sweep asks the tote for.
        After max_age a race that never resulted (abandoned unreported, a book
        mislabel) stops being asked about."""
        now_i = int(now if now is not None else time.time())
        conn = self._read_conn()
        try:
            rows = conn.execute(
                """SELECT key FROM races WHERE start_ts BETWEEN ? AND ?
                   AND COALESCE(result_status, '') NOT IN ('final', 'abandoned')""",
                (now_i - max_age, now_i - min_age),
            ).fetchall()
        finally:
            conn.close()
        return {r["key"] for r in rows}

    def _maybe_prune(self, now_i: int) -> None:
        if now_i - self._last_prune < PRUNE_EVERY_SECONDS:
            return
        self._last_prune = now_i
        self._evict_cache(now_i)
        self.prune(now_i)

    def _evict_cache(self, now_i: int) -> None:
        """Forget cached last-values for races well past the jump: they can't
        change any more, and over a multi-day run the cache would otherwise grow
        without bound. Runs whether or not anything is pruned from disk."""
        stale = {k for k, start in self._race_start.items() if start < now_i - 6 * 3600}
        if stale:
            self._last = {ck: v for ck, v in self._last.items() if ck[0] not in stale}
            self._book_open = {bk: v for bk, v in self._book_open.items() if bk[0] not in stale}
            self._bf_quote_at = {k: v for k, v in self._bf_quote_at.items() if k[0] not in stale}
            self._bf_trades = {k: v for k, v in self._bf_trades.items() if k[0] not in stale}
            for k in stale:
                self._race_start.pop(k, None)
                self._pre_play.pop(k, None)
                self._jumped.discard(k)

    def prune(self, now: float | None = None) -> int:
        """Drop every race (and its prices/arbs) that jumped more than
        RETENTION_DAYS ago. Returns how many races went."""
        now_i = int(now if now is not None else time.time())
        if RETENTION_DAYS is None:
            return 0
        cutoff = now_i - RETENTION_DAYS * 86400
        with self._lock:
            conn = self._conn
            old = "SELECT key FROM races WHERE start_ts < ?"
            for table, col in (("ticks", "race"), ("closing", "race"), ("arbs", "race"), ("book_close", "race"),
                               ("arb_spells", "race"), ("bf_quotes", "race"), ("bf_trades", "race")):
                conn.execute(f"DELETE FROM {table} WHERE {col} IN ({old})", (cutoff,))
            n = conn.execute("DELETE FROM races WHERE start_ts < ?", (cutoff,)).rowcount
            conn.commit()
        if n:
            _log.info("racing history: pruned %d races older than %d days", n, RETENTION_DAYS)
        return n

    # -- reads --------------------------------------------------------------

    def _read_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

    def list_races(self, since_ts: int, until_ts: int, limit: int = 2000) -> list[dict]:
        """History races that jumped in [since_ts, until_ts], newest first, each
        with its arb summary (count + best edge, win and place together)."""
        conn = self._read_conn()
        try:
            rows = conn.execute(
                """SELECT r.*, COUNT(a.race) AS arb_count, MAX(a.best_edge) AS best_edge
                   FROM races r LEFT JOIN arbs a ON a.race = r.key AND a.market != 'win_post_off'
                   WHERE r.start_ts BETWEEN ? AND ?
                   GROUP BY r.key ORDER BY r.start_ts DESC LIMIT ?""",
                (since_ts, until_ts, limit),
            ).fetchall()
            winners = self._winner_prices(conn, [r["key"] for r in rows])
        finally:
            conn.close()
        out = []
        for r in rows:
            d = _race_row(r)
            d["arb_count"] = r["arb_count"]
            d["best_edge"] = r["best_edge"]
            d["winner_prices"] = winners.get(r["key"], {})
            out.append(d)
        return out

    @staticmethod
    def _winner_prices(conn, keys: list[str]) -> dict[str, dict]:
        """For each resulted race, the best closing fixed win price and the
        closing tote win anywhere for its winner(s) -- the at-a-glance "what did
        the winner pay" figure on the history list."""
        if not keys:
            return {}
        out: dict[str, dict] = {}
        placings = {
            row["key"]: json.loads(row["placings"])
            for row in conn.execute(
                f"SELECT key, placings FROM races WHERE placings IS NOT NULL AND key IN ({','.join('?' * len(keys))})",
                keys,
            )
        }
        for key, pl in placings.items():
            if not pl:
                continue
            winners = pl[0]
            best = conn.execute(
                f"""SELECT market, MAX(price) AS p FROM closing
                    WHERE race = ? AND market IN ('win', 'tote_win') AND scratched = 0
                    AND number IN ({','.join('?' * len(winners))}) GROUP BY market""",
                [key, *winners],
            ).fetchall()
            out[key] = {row["market"]: row["p"] for row in best}
        return out

    def horse_races(self, name: str, race_type: str) -> list[dict]:
        """Every recorded race (newest first) the named runner was in, matched by
        racing.normalize_horse on the race's matched field and the same racing
        code -- each with that runner's saddlecloth number, finish, and its
        best closing fixed/tote win and Betfair lay there. A few thousand races
        at most over the retention window, so this filters in Python."""
        target = normalize_horse(name)
        if not target:
            return []
        conn = self._read_conn()
        try:
            rows = conn.execute(
                "SELECT * FROM races WHERE race_type = ? ORDER BY start_ts DESC", (race_type,)
            ).fetchall()
            out = []
            for r in rows:
                runners = json.loads(r["runners"] or "[]")
                me = next((x for x in runners if normalize_horse(x.get("name", "")) == target), None)
                if me is None:
                    continue
                d = _race_row(r)
                n = me["number"]
                d["number"] = n
                d["scratched"] = bool(me.get("scratched"))
                d["finish"] = next(
                    (i + 1 for i, pos in enumerate(d["placings"] or []) if n in pos), None
                )
                prices = conn.execute(
                    """SELECT book, market, price FROM closing
                       WHERE race = ? AND number = ? AND market IN ('win', 'tote_win', 'lay')
                       AND price IS NOT NULL AND scratched = 0""",
                    (r["key"], n),
                ).fetchall()
                fixed = [p["price"] for p in prices if p["market"] == "win" and p["book"] != "betfair"]
                d["best_fixed"] = max(fixed) if fixed else None
                d["best_tote"] = max((p["price"] for p in prices if p["market"] == "tote_win"), default=None)
                d["betfair_lay"] = next((p["price"] for p in prices if p["market"] == "lay"), None)
                d["arbs"] = [
                    dict(a)
                    for a in conn.execute(
                        "SELECT * FROM arbs WHERE race = ? AND number = ? AND market != 'win_post_off' "
                        "ORDER BY best_edge DESC",
                        (r["key"], n),
                    )
                ]
                out.append(d)
        finally:
            conn.close()
        return out

    def race(self, key: str) -> dict | None:
        """Everything kept for one race: metadata + result, the closing price of
        every market at every book, every arb seen, and the charted ticks."""
        conn = self._read_conn()
        try:
            row = conn.execute("SELECT * FROM races WHERE key = ?", (key,)).fetchone()
            if row is None:
                return None
            closing = conn.execute(
                "SELECT book, number, market, ts, price, scratched FROM closing WHERE race = ?", (key,)
            ).fetchall()
            arbs = conn.execute(
                "SELECT * FROM arbs WHERE race = ? ORDER BY best_edge DESC", (key,)
            ).fetchall()
            ticks = conn.execute(
                "SELECT book, number, market, ts, price FROM ticks WHERE race = ? ORDER BY ts", (key,)
            ).fetchall()
            book_close = conn.execute("SELECT * FROM book_close WHERE race = ?", (key,)).fetchall()
        finally:
            conn.close()
        out = _race_row(row)
        out["closing"] = [dict(r) for r in closing]
        out["arbs"] = [dict(r) for r in arbs]
        out["ticks"] = [dict(r) for r in ticks]
        out["book_close"] = [dict(r) for r in book_close]
        return out

    def race_arbs(self, key: str) -> dict | None:
        """One race's metadata + every arb seen on it, without the closing grid
        or ticks -- the live race sheet's "Past arbs" panel polls this."""
        conn = self._read_conn()
        try:
            row = conn.execute("SELECT * FROM races WHERE key = ?", (key,)).fetchone()
            if row is None:
                return None
            arbs = conn.execute(
                "SELECT * FROM arbs WHERE race = ? ORDER BY best_edge DESC", (key,)
            ).fetchall()
        finally:
            conn.close()
        out = _race_row(row)
        out["arbs"] = [dict(r) for r in arbs]
        return out

    def close_lag(self, since_ts: int, until_ts: int) -> list[dict]:
        """Every book's open/closed record (book_close) on races with a recorded
        off (Betfair's jump) in [since_ts, until_ts] -- the close-lag report's
        raw rows, one per race per book, with the race's metadata and jump
        window alongside."""
        conn = self._read_conn()
        try:
            rows = conn.execute(
                """SELECT b.*, r.venue, r.race_number, r.race_type, r.start_ts, r.jump_ts, r.jump_after
                   FROM book_close b JOIN races r ON r.key = b.race
                   WHERE r.jump_ts IS NOT NULL AND r.start_ts BETWEEN ? AND ?
                   ORDER BY r.start_ts DESC""",
                (since_ts, until_ts),
            ).fetchall()
        finally:
            conn.close()
        return [dict(r) for r in rows]

    def arb_spells(self, since_ts: float, until_ts: float) -> list[dict]:
        """Every arb spell opened in [since_ts, until_ts], newest first, with
        its race's code and recorded off (jump_ts, NULL before the race row or
        off is known) alongside -- the arb-durations report's raw rows."""
        conn = self._read_conn()
        try:
            rows = conn.execute(
                """SELECT s.*, r.race_type, r.jump_ts
                   FROM arb_spells s LEFT JOIN races r ON r.key = s.race
                   WHERE s.open_ts BETWEEN ? AND ?
                   ORDER BY s.open_ts DESC""",
                (since_ts, until_ts),
            ).fetchall()
        finally:
            conn.close()
        out = []
        for r in rows:
            d = dict(r)
            d["back_books"] = json.loads(d["back_books"] or "[]")
            out.append(d)
        return out


def _race_row(r) -> dict:
    return {
        "key": r["key"],
        "race_type": r["race_type"],
        "venue": r["venue"],
        "race_number": r["race_number"],
        "country": r["country"],
        "start_ts": r["start_ts"],
        "first_seen": r["first_seen"],
        "last_seen": r["last_seen"],
        "books": json.loads(r["books"] or "[]"),
        "runners": json.loads(r["runners"] or "[]"),
        "products": json.loads(r["products"] or "{}"),
        "pools": json.loads(r["pools"] or "[]"),
        "form_base": r["form_base"] if "form_base" in r.keys() else None,
        "result_status": r["result_status"],
        "placings": json.loads(r["placings"]) if r["placings"] else None,
        "dividends": json.loads(r["dividends"]) if r["dividends"] else None,
        "bsp": _bsp(r["bsp"]) if "bsp" in r.keys() else None,
        "jump_ts": r["jump_ts"] if "jump_ts" in r.keys() else None,
        "jump_after": r["jump_after"] if "jump_after" in r.keys() else None,
    }


def _bsp(raw: str | None) -> dict[str, dict[int, float]] | None:
    """The stored BSP JSON back to {side: {number: price}} (JSON object keys
    are strings; the history speaks saddlecloth numbers as ints)."""
    if not raw:
        return None
    return {side: {int(n): p for n, p in by_n.items()} for side, by_n in json.loads(raw).items()}

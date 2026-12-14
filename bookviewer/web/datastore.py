"""The background data engine behind the web UI.

It polls/fetches every bookie -> matches the board -> counts arbs across every
market, exposing a thread-safe snapshot API the Flask request handlers read.

Bookies fall into two fetch tiers, by how cheaply they serve their whole board:

  * Bulk bookies (Pinnacle/Polymarket/Kalshi/TAB/Betfair/CrownBet/Palmerbet --
    those overriding fetch_all_props) get one unified fetch loop, _BulkFetcher:
    a single fetch_board() per tick yields the moneyline overview AND every
    match's props together, so all their markets' arbs are detected the instant
    the board lands, from one download. No separate moneyline poll, no rotation.

  * Per-match bookies (one request per match) keep the cheap frequent moneyline
    _Poller plus the rotating market _Scanner (CHUNK per tick), because fetching
    every match's props at once would get them rate-limited.

Design points, all deliberate:

  * No GUI thread means no GIL-starvation to design around, so there's no
    odds-only-vs-structural split: the coordinator just re-runs matching
    whenever any poll changed data. A full board matches in tens of ms and
    polls arrive seconds apart, so this is cheap, and it keeps the matched
    groups holding fresh event objects for the Arb cell.

  * Request handlers never compute on the shared state under the lock: they
    copy the references out and format outside it, so a slow render can't block
    the coordinator and vice versa.

The USABLE_BOOKIES / after-fee arb tiers and the dead-scan-state eviction are
core behaviour, unchanged.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import defaultdict
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from ..bookies import _exchange as _ex_horizons
from ..arb_scan import MONEYLINE_ALIGN_KEY, ArbCounts, ArbSummary, count_and_describe_batch
from ..bookies import ALL_CLIENTS
from ..bookies.base import BookieClient, supports_afl, supports_mlb, supports_nba, supports_nfl, supports_nrl, supports_sport
from ..matching import MatchedEvent, match_events_only, stabilize_keys
from ..models import NormalizedEvent
from ..props import PropCategory, build_outcome_rows
from ..request_log import RateLimited
from ..us_player_props import normalize_categories as normalize_player_props

_log = logging.getLogger(__name__)


def _log_fetch_exception(bookie: str, verb: str, exc: Exception) -> None:
    """Log a poller/scanner fetch failure. RateLimited is a deliberately
    raised control-flow signal for a cooldown request_log.py already
    announced at WARNING when the 429 landed (see its module docstring: "not
    logged at warning [again], the park was already announced") -- every
    request suppressed while parked re-raises it, so at a 15s poll cadence
    re-logging it here at WARNING+traceback would re-dump the same cooldown
    every tick for as long as it lasts, reading as a crash when it's the
    designed backoff working. Drops to DEBUG instead; every other exception
    (a real network/parse failure) still gets the full WARNING+traceback."""
    if isinstance(exc, RateLimited):
        _log.debug("%s %s: %s", bookie, verb, exc)
    else:
        _log.warning("%s %s: %s", bookie, verb, exc, exc_info=True)


# Scan cadence: one tick every TICK_SECONDS, sweeping CHUNK matches per tick.
TICK_SECONDS = 15.0
CHUNK = 20

# Idle-sport suspension. Each sport runs its own DataStore, and once started the
# workers used to poll/sweep every bookie FOREVER -- even for a sport nobody is
# looking at -- which is pure wasted request volume (and, for rate-limited books
# like palmerbet, the difference between "under the limit" and "storming it": a
# browser only loads the page you're on, and this makes the app do the same).
# A read request for a sport (see DataStore.touch, called from the web routes)
# marks it active; a store whose sport hasn't been read in this many seconds
# stops fetching until the next read wakes it. Comfortably above the frontend's
# few-second overview poll so a momentary gap never suspends the sport you're
# actually watching.
IDLE_SUSPEND_SECONDS = 30.0
# The +EV sports never suspend: finding an edge is the point, whether or not a
# page is open (they're also the only engines started at launch -- web.py).
ALWAYS_ACTIVE_SPORTS = frozenset({"nba", "nfl", "ncaab", "ncaaf"})

# How long a bookie's last-good detail props keep standing in for a failed live
# fetch before being dropped. Deliberately generous (60 min): a stale cell keeps
# showing with its age badge ("[4m 12s]") rather than blanking, because that
# visible age is the warning -- the user reads it and, if they judge the price
# has moved, double-clicks to dismiss the cell (see DataStore._removed_cells),
# which removes it from display AND from all arb math. So trust is a per-cell
# manual decision here, not a blunt time cutoff; a genuinely dead book's markets
# simply age out at this bound.
DETAIL_STALE_SECONDS = 3600.0

# Default background-scan horizon: a match starting further out than this
# isn't background-scanned by the rotating per-match _Scanner (see
# _within_scan_horizon / _push_scan_targets) -- only its cheap moneyline poll
# still runs. Firing ~40 per-match market requests a day out at a fixture
# nobody could plausibly be betting on yet is needless load, and reads as
# automated scraping rather than a person actually watching a board. User-
# configurable (see DataStore.set_scan_horizon, wired to the Overview's
# control); this is only the default before it's touched. Deliberately does
# NOT gate the on-demand detail-sheet fetch (web/app.py::_trigger_detail_fetch),
# which always fetches live regardless of horizon the moment the user opens
# a match, nor bulk bookies' board fetch (Pinnacle/Kalshi/Betfair/etc.), which
# has no per-match granularity to skip -- see _push_scan_targets' docstring.
DEFAULT_SCAN_HORIZON_HOURS = 36.0

# "High priority only" for the US leagues: a fixture starting further out than
# this is dropped at the door (_on_events_ready) -- never matched, never
# props-scanned, never EV-scanned -- so the books' far-future slates (Polymarket
# lists NBA games a month out, Betfair the Christmas games) cost nothing. Same
# windows the exchange clients price to (bookies/_exchange.HORIZON_BY_SPORT).
# Games that started more than LIVE_KEEP ago are dropped too (finished games
# linger on some exchanges for hours).
# The windows themselves are bookies/_exchange.HORIZON_BY_SPORT (one
# setting: 24h by default, BOOKVIEWER_EVENT_HORIZON_HOURS to widen).
EVENT_HORIZON_BY_SPORT = dict(_ex_horizons.HORIZON_BY_SPORT)
LIVE_KEEP = timedelta(hours=4)
# Scan horizon for those leagues defaults to the whole event window.
# College is scanned closer in than it's listed: the slates are big and the
# per-game books (PlayUp at one request per 2.2s, shared across sports) would
# otherwise spend minutes a sweep on games days away -- whose props the +EV
# board ignores once older than EV_MAX_AGE anyway -- at the NBA/NFL's
# expense. Games further out still list, and opening one still fetches it
# live (the detail fetch ignores the scan horizon).
SCAN_HORIZON_HOURS_BY_SPORT = {
    s: min(h, EVENT_HORIZON_BY_SPORT[s].total_seconds() / 3600.0)
    for s, h in {"nba": 72.0, "nfl": 168.0, "ncaab": 24.0, "ncaaf": 48.0}.items()
}
# EV ignores a book's props older than this (a stale cell is not an edge).
EV_MAX_AGE = timedelta(minutes=5)


def _tape_only_key(align_key: str) -> bool:
    """A market the EV model doesn't price but the market tape still
    records, every price to the close: every hand-aligned key (1H/2H/quarter
    lines and totals, team totals, odd/even, OT, touchdowns, scorer lists,
    ...), never a `{bookie}_only:` one (unpaired, one book, nothing to set it
    against). Until 2026-11-07 the tape held only the EV keys (moneyline,
    main line/total, player props), so no other market has a closing line
    before then -- the user wants every closing line kept for backtests."""
    return "_only:" not in align_key
# Sports whose swept arb count (the /sports grid's Arb column) is computed only
# while that grid is open -- see DataStore._counts_wanted.
COUNT_ON_VIEW_SPORTS = frozenset({"nba", "nfl", "ncaab", "ncaaf"})
GRID_VIEW_SECONDS = 60.0
EV_CACHE_SECONDS = 2.0
# A page read (ev_snapshot(background=True)) kicks a refresh only past this:
# the EvRecorder recomputes every few seconds anyway, and at EV_CACHE_SECONDS
# every +EV page poll started a second whole-board compute alongside the
# recorder's -- 30% of the server's CPU (2026-11-06). This only matters when
# the recorder isn't running (or has stalled): at 20s a long recorder cycle
# (it refreshes the four sports in turn) still let an open +EV tab start
# duplicate computes -- 18% of the CPU on its own.
EV_PAGE_STALE_SECONDS = 120.0


def _team_display(sport: str, name: str) -> str:
    from .. import us_teams

    code = us_teams.resolve(sport, name)
    return us_teams.full_name(sport, code) if code else name


def _within_scan_horizon(group: MatchedEvent, horizon_hours: float) -> bool:
    """Whether `group` starts soon enough (or has already started) to be worth
    background-scanning its markets. A match already underway or within
    `horizon_hours` of its start is eligible; further out, it's excluded from
    the rotating scanner's targets until real time carries it inside the
    window (a match's start_time is fixed, so this only ever flips one way,
    modulo the user widening/narrowing the horizon itself)."""
    start = next(iter(group.events.values())).start_time
    now = datetime.now(timezone.utc) if start.tzinfo else datetime.now()
    return start - now <= timedelta(hours=horizon_hours)


# Which of a client's method names to call for each sport -- tennis keeps its
# original (unparametrized) method family from before MLB existed; mlb is the
# additive family bookies/base.py defines (see its module docstring for why
# it's a parallel family rather than fetch_tennis_events growing a `sport`
# argument). DataStore is single-sport (see its docstring) and resolves these
# once at construction time into bound methods, so every worker thread below
# just calls the callable it was handed -- none of them need to know which
# sport they're running.
_SPORT_METHODS = {
    "tennis": {
        "events": "fetch_tennis_events",
        "match_props": "fetch_match_props",
        "all_props": "fetch_all_props",
        "board": "fetch_board",
    },
    "mlb": {
        "events": "fetch_mlb_events",
        "match_props": "fetch_mlb_match_props",
        "all_props": "fetch_mlb_all_props",
        "board": "fetch_mlb_board",
    },
    "afl": {
        "events": "fetch_afl_events",
        "match_props": "fetch_afl_match_props",
        "all_props": "fetch_afl_all_props",
        "board": "fetch_afl_board",
    },
    "nrl": {
        "events": "fetch_nrl_events",
        "match_props": "fetch_nrl_match_props",
        "all_props": "fetch_nrl_all_props",
        "board": "fetch_nrl_board",
    },
    "nfl": {
        "events": "fetch_nfl_events",
        "match_props": "fetch_nfl_match_props",
        "all_props": "fetch_nfl_all_props",
        "board": "fetch_nfl_board",
    },
    "nba": {
        "events": "fetch_nba_events",
        "match_props": "fetch_nba_match_props",
        "all_props": "fetch_nba_all_props",
        "board": "fetch_nba_board",
    },
    "ncaab": {
        "events": "fetch_ncaab_events",
        "match_props": "fetch_ncaab_match_props",
        "all_props": "fetch_ncaab_all_props",
        "board": "fetch_ncaab_board",
    },
    "ncaaf": {
        "events": "fetch_ncaaf_events",
        "match_props": "fetch_ncaaf_match_props",
        "all_props": "fetch_ncaaf_all_props",
        "board": "fetch_ncaaf_board",
    },
}

SUPPORTED_SPORTS = tuple(_SPORT_METHODS)


def match_props_method_name(sport: str) -> str:
    """The fetch_match_props method name this sport uses -- for the
    web/app.py on-demand detail-sheet fetch, the one caller outside this
    module that needs to call a single-match props fetch directly rather
    than through a worker thread (see _SPORT_METHODS)."""
    return _SPORT_METHODS[sport]["match_props"]


def _is_bulk_client(client: BookieClient, sport: str) -> bool:
    """Whether the bookie overrides this sport's all_props method (serves
    many matches in far fewer requests than one-per-match), generalized off a
    single hardcoded name to whichever method name this sport uses (see
    _SPORT_METHODS)."""
    name = _SPORT_METHODS[sport]["all_props"]
    return getattr(type(client), name) is not getattr(BookieClient, name)


class _Poller(threading.Thread):
    """One bookie's moneyline poll loop. Fetches immediately, then every
    poll_interval_seconds, until stopped."""

    def __init__(
        self,
        client: BookieClient,
        store: "DataStore",
        fetch_events: Callable[[], list[NormalizedEvent]],
    ) -> None:
        # Sport in the name (poll-<sport>-<book>) so the request-log trace can
        # attribute each request to a sport too -- request_log._current_reason
        # parses it back out. Neither sport nor bookie names contain a dash, so
        # it splits unambiguously.
        super().__init__(daemon=True, name=f"poll-{store.sport}-{client.name}")
        self._client = client
        self._store = store
        self._fetch_events = fetch_events
        self._stop = threading.Event()

    def run(self) -> None:
        while not self._stop.is_set():
            if self._store._sport_active():  # skip while nobody's viewing this sport
                try:
                    events = self._fetch_events()
                except Exception as exc:  # network/parse boundary -- report, don't die
                    if self._store._on_fetch_failed(self._client.name, str(exc)):
                        _log_fetch_exception(self._client.name, "fetch failed", exc)
                else:
                    self._store._on_events_ready(self._client.name, events)
            self._stop.wait(self._client.poll_interval_seconds)

    def stop(self) -> None:
        self._stop.set()


class _Scanner(threading.Thread):
    """One bookie's background market sweep, with the two-tier bulk/rotation
    logic and the arbing-matches-swept-every-tick priority."""

    def __init__(
        self,
        client: BookieClient,
        store: "DataStore",
        fetch_all_props: Callable[[list[str]], dict[str, list[PropCategory]]],
        bulk: bool,
    ) -> None:
        super().__init__(daemon=True, name=f"scan-{store.sport}-{client.name}")
        self._client = client
        self._store = store
        self._fetch_all_props = fetch_all_props
        self._bulk = bulk
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._targets: list[str] = []
        self._priority: set[str] = set()
        self._cursor: str | None = None

    def set_targets(self, event_ids: list[str], priority: set[str]) -> None:
        with self._lock:
            self._targets = event_ids
            self._priority = priority

    def _next_batch(self) -> list[str]:
        with self._lock:
            targets = list(self._targets)
            priority = set(self._priority)
            cursor = self._cursor
        if self._bulk or len(targets) <= CHUNK:
            return targets

        start = 0
        if cursor is not None and cursor in targets:
            start = targets.index(cursor) + 1
        rotation = targets[start:] + targets[:start]
        batch = rotation[:CHUNK]
        with self._lock:
            self._cursor = batch[-1] if batch else None
        priority_ids = [eid for eid in targets if eid in priority]
        return list(dict.fromkeys(priority_ids + batch))

    def run(self) -> None:
        # First tick fires after one interval: targets aren't known until the
        # first match/count has run anyway.
        while not self._stop.wait(TICK_SECONDS):
            if not self._store._sport_active():  # skip while nobody's viewing this sport
                continue
            batch = self._next_batch()
            if not batch:
                continue
            try:
                props = self._fetch_all_props(batch)
            except Exception as exc:
                if self._store._on_scan_failed(self._client.name, str(exc)):
                    _log_fetch_exception(self._client.name, "market scan failed", exc)
                continue
            now = datetime.now()
            # Stamped against what was asked for, not what came back: a match
            # with no markets was still freshly checked.
            self._store._on_props_ready(self._client.name, props, {eid: now for eid in batch})

    def stop(self) -> None:
        self._stop.set()


class _BulkFetcher(threading.Thread):
    """A bulk bookie's single unified fetch loop, replacing the separate
    _Poller + _Scanner pair.

    A bulk bookie serves its whole board -- moneyline and every match's props --
    from one cheap fetch (it overrides fetch_all_props, and, for the ones whose
    two feeds share a response, fetch_board too). So there's no reason to poll
    the moneyline on one cadence and rotate a market scan on another: each tick
    this calls fetch_board() once and feeds BOTH the grid (_on_events_ready) and
    the arb counts (_on_props_ready) from the same snapshot. Its non-moneyline
    arbs are then detected the instant the board is fetched, as fresh as the
    moneyline, from one download instead of two overlapping ones.

    Ticks at poll_interval_seconds -- the bookie's own moneyline cadence, now
    the cadence for everything it fetches. Fetches immediately, like _Poller."""

    def __init__(
        self,
        client: BookieClient,
        store: "DataStore",
        fetch_board: Callable[[], tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]],
    ) -> None:
        super().__init__(daemon=True, name=f"bulk-{store.sport}-{client.name}")
        self._client = client
        self._store = store
        self._fetch_board = fetch_board
        self._stop = threading.Event()

    def run(self) -> None:
        while not self._stop.is_set():
            if not self._store._sport_active():  # skip while nobody's viewing this sport
                self._stop.wait(self._client.poll_interval_seconds)
                continue
            try:
                events, props = self._fetch_board()
            except Exception as exc:  # network/parse boundary -- report, don't die
                if self._store._on_fetch_failed(self._client.name, str(exc)):
                    _log_fetch_exception(self._client.name, "fetch failed", exc)
            else:
                self._store._on_events_ready(self._client.name, events)
                # Stamp the whole board as swept now, keyed on the events asked
                # for rather than only the matches that returned props: a match
                # this book lists a moneyline but no extra markets for was still
                # freshly checked, and must not read as stale (same rule the
                # rotational _Scanner applies to its batch).
                now = datetime.now()
                self._store._on_props_ready(
                    self._client.name, props, {e.event_id: now for e in events}
                )
            self._stop.wait(self._client.poll_interval_seconds)

    def stop(self) -> None:
        self._stop.set()


class _Coordinator(threading.Thread):
    """The single worker that runs matching and arb-counting off the request
    path, coalescing bursts of polls/sweeps via dirty flags. Wakes on a
    condition; a request handler never triggers it."""

    def __init__(self, store: "DataStore") -> None:
        super().__init__(daemon=True, name="coordinator")
        self._store = store
        self._stop = threading.Event()

    def run(self) -> None:
        store = self._store
        while not self._stop.is_set():
            with store._wake:
                if not (store._match_dirty or store._count_dirty):
                    store._wake.wait(timeout=1.0)
                do_match = store._match_dirty
                do_count = bool(store._count_dirty) or do_match
                store._match_dirty = False
            if self._stop.is_set():
                break
            if do_match:
                store._recompute_match()
            if do_count:
                store._recompute_counts()

    def stop(self) -> None:
        self._stop.set()


class DataStore:
    """Owns every background worker and the shared board state, and exposes a
    thread-safe snapshot API to the Flask app. One instance per (process,
    sport): web/app.py's get_store() keeps one DataStore per sport rather
    than threading a sport dimension through every method here. That keeps
    every method below -- and the careful lock/coalescing/eviction/staleness
    invariants they document -- completely unchanged and shared by both
    sports; the only sport-specific thing is which bound client methods the
    worker threads were constructed with (see _SPORT_METHODS)."""

    def __init__(self, sport: str = "tennis", disabled: set[str] | None = None) -> None:
        # `disabled` names bookies to leave out of this run entirely (no poll,
        # no scan, no column) while keeping their client code registered in
        # ALL_CLIENTS -- the toggle web.py uses to park a book like goldenbet.
        if sport not in _SPORT_METHODS:
            raise ValueError(f"unknown sport {sport!r}")
        disabled = disabled or set()
        self._sport = sport
        # Monotonic time this sport was last read by a web request (see touch /
        # _sport_active). Seeded to "now" so the freshly-started workers fetch
        # immediately -- the store is only ever built in response to a request
        # for its sport, so it starts active.
        self._last_access = time.monotonic()
        methods = _SPORT_METHODS[sport]
        all_clients = [cls() for cls in ALL_CLIENTS if cls.name not in disabled]
        # For any sport past tennis, only start workers for bookies that
        # actually declare support for it (see bookies/base.py's
        # supports_mlb) -- tennis is exempt because fetch_tennis_events is
        # abstract (every registered client already implements it). A third
        # sport later adds its own supports_<sport> the same way and one
        # more branch here.
        if sport == "tennis":
            self._clients: list[BookieClient] = all_clients
        elif sport == "mlb":
            self._clients = [c for c in all_clients if supports_mlb(c)]
        elif sport == "afl":
            self._clients = [c for c in all_clients if supports_afl(c)]
        elif sport == "nrl":
            self._clients = [c for c in all_clients if supports_nrl(c)]
        elif sport == "nfl":
            self._clients = [c for c in all_clients if supports_nfl(c)]
        elif sport == "nba":
            self._clients = [c for c in all_clients if supports_nba(c)]
        elif sport in ("ncaab", "ncaaf"):
            self._clients = [c for c in all_clients if supports_sport(c, sport)]
        else:
            raise AssertionError(f"no capability check wired up for sport {sport!r}")
        self._clients_by_name = {c.name: c for c in self._clients}
        self._bookie_order = [c.name for c in self._clients]

        self._lock = threading.Lock()  # guards all board state below
        self._latest_events: dict[str, list[NormalizedEvent]] = {n: [] for n in self._bookie_order}
        self._last_update: dict[str, datetime] = {}
        self._last_change: dict[str, datetime] = {}
        # Per-bookie live error state for the Overview's bottom bar. `_book_errors`
        # maps each currently-failing book to its last fetch/scan error; the bar
        # turns that book's name red (the raw error itself never reaches the UI --
        # it goes to the log file + stdout instead). A book's next successful
        # fetch/scan clears its entry, so a transient blip stops flagging the book
        # the moment it recovers rather than sticking forever. `_acked_errors`
        # records errors the user has double-clicked to acknowledge: the book
        # stays red while it keeps failing, but the repeated failure is no longer
        # re-announced to the log/stdout. A changed error message, or the book
        # recovering, resets the acknowledgement.
        self._book_errors: dict[str, str] = {}
        self._acked_errors: dict[str, str] = {}

        self._matched: list[MatchedEvent] = []
        self._matched_by_key: dict[str, MatchedEvent] = {}
        # Previous cycle's (bookie, event_id) -> match key, used by
        # stabilize_keys to carry a match's identity forward across recomputes
        # so an open detail tab's key doesn't drift out from under it (see
        # matching.stabilize_keys). Touched only by the coordinator thread
        # (_recompute_match), so it needs no lock of its own.
        self._key_by_node: dict[tuple[str, str], str] = {}

        # Background-scan horizon (see DEFAULT_SCAN_HORIZON_HOURS / set_scan_horizon
        # / _within_scan_horizon). `_scan_disabled` is the set of match keys
        # _push_scan_targets last excluded from the rotating scanner on this
        # basis -- exposed via board_snapshot so the Overview can grey a match's
        # title to signal it isn't being actively swept.
        self._scan_horizon_hours = SCAN_HORIZON_HOURS_BY_SPORT.get(sport, DEFAULT_SCAN_HORIZON_HOURS)
        self._scan_horizon_enabled = True
        self._scan_disabled: set[str] = set()

        # Which bookies currently have an in-flight on-demand detail fetch for
        # which match (web/app.py::_run_one_detail_fetch marks a bookie in on
        # submit, out in a finally). Each bookie's fetch runs detached from
        # the request that triggered it (see web/app.py::_trigger_detail_fetch)
        # and writes straight into _detail_props the instant it lands, so a
        # slow/rate-limited bookie no longer holds up every other bookie's
        # already-fresh data -- this set is what lets the detail sheet's
        # status bar show "fetching..." for exactly the ones still in flight.
        # Match key -> set of bookie names.
        self._fetching: dict[str, set[str]] = {}

        # Last time (time.monotonic()) a background detail-fetch round was
        # triggered for a match (see should_trigger_detail_fetch). Separate
        # from _fetching's per-bookie in-flight tracking: this gates how often
        # a NEW round starts at all, so a detail sheet's frequent status poll
        # (which now also asks web/app.py to trigger a round on every read --
        # see _trigger_detail_fetch) can't turn into a fetch storm just
        # because the page keeps asking. Match key -> monotonic time.
        self._detail_fetch_at: dict[str, float] = {}

        # Background market scan cache.
        self._props: dict[str, dict[str, list[PropCategory]]] = {n: {} for n in self._bookie_order}
        self._scanned: dict[tuple[str, str], datetime] = {}
        self._arb_counts: dict[str, ArbCounts] = {}
        self._arb_summaries: dict[str, ArbSummary] = {}  # match key -> best non-moneyline arb, if any
        self._scanned_at: dict[str, datetime] = {}  # match key -> oldest sweep behind its count

        # Last-good per-match detail props, cached per CATEGORY rather than per
        # bookie: match key -> (bookie, align_key) -> (category, when it was
        # last confirmed). The /match sheet fetches every bookie live on each
        # 15s refresh; a bookie's fetch can succeed overall yet still omit one
        # of its categories that cycle (e.g. PlayUp's fetch_match_props skips a
        # market group that failed to load but returns everything else it did
        # get -- see that docstring). Caching per-category instead of treating
        # a bookie's whole category list as one atomic blob means a cycle like
        # that only leaves the one omitted category standing on its last-good
        # data (surfaced stale in the sheet -- see merge_detail_props) instead
        # of the omission being indistinguishable from "gone" and wiping a
        # category that's still very much offered.
        self._detail_props: dict[str, dict[tuple[str, str], tuple[PropCategory, datetime]]] = {}

        # Cells the user has dismissed on a detail sheet (double-clicking a
        # stale price they judge has moved): match key -> {(align_key,
        # row_label, bookie)}. A dismissed cell is dropped from display AND from
        # every arb path -- the detail sheet, the swept Overview count
        # (_recompute_counts), and the live moneyline (render._arb_cell) all
        # consult this. Removals auto-clear the moment that (bookie, market)
        # fetches successfully again (see _clear_removals, called from the fetch
        # callbacks), so a removal only persists while that book stays stale --
        # exactly when the user wanted it gone. Guarded by self._lock.
        self._removed_cells: dict[str, set[tuple[str, str, str]]] = {}

        # Coordinator wake-up + coalescing flags.
        self._wake = threading.Condition()
        self._match_dirty = False
        self._count_dirty: set[str] = set()
        # Matches whose arb recount is waiting for the grid to be viewed (see
        # _counts_wanted), and when that grid was last polled.
        self._count_deferred: set[str] = set()
        # match key -> count_and_describe's per-market memo (coordinator-only).
        self._count_memo: dict[str, dict] = {}
        self._grid_viewed_at = float("-inf")

        # Bulk bookies (whole board in a few requests) run one unified fetch
        # loop -- moneyline and props from the same tick (see _BulkFetcher).
        # Per-match bookies keep the cheap frequent moneyline poll plus the
        # rotating market scan, since fetching every match's props at once
        # would get them rate-limited. Each worker is handed this sport's
        # bound client methods (see _SPORT_METHODS) so the workers themselves
        # stay sport-agnostic.
        self._bulk_fetchers = {
            c.name: _BulkFetcher(c, self, getattr(c, methods["board"]))
            for c in self._clients
            if _is_bulk_client(c, sport)
        }
        per_match = [c for c in self._clients if not _is_bulk_client(c, sport)]
        self._pollers = [_Poller(c, self, getattr(c, methods["events"])) for c in per_match]
        self._scanners = {
            c.name: _Scanner(c, self, getattr(c, methods["all_props"]), bulk=False) for c in per_match
        }
        self._coordinator = _Coordinator(self)
        self._started = False
        self._ev_lock = threading.Lock()
        self._ev_cache: tuple[float, list[dict]] | None = None
        # detail_id -> builds that outcome's ev.explain dict (the +EV board's
        # click-through), from the same compute as _ev_cache.
        self._ev_explainers: dict[str, Callable[[], dict]] = {}
        # Held by whichever thread is recomputing the EV snapshot; readers
        # that find it taken serve the previous snapshot (see ev_snapshot).
        self._ev_compute_lock = threading.Lock()
        # (match key, align_key) -> (signature, EvRows, the categories behind
        # them) -- last cycle's per-market EV results (see _compute_ev), and
        # (bookie, event_id) -> (event, its moneyline category).
        self._ev_memo: dict[tuple[str, str], tuple] = {}
        # bookie -> event id -> (raw categories, normalised) -- see _on_props_ready.
        self._raw_props: dict[str, dict[str, tuple]] = {}
        # The last EV compute's market tape (ev_tape.EvTape): one
        # (match key, match label, start iso, align_key, records) per market
        # the EV model saw -- every outcome, every book, +EV or not.
        self._ev_tape: list[tuple] = []
        self._ev_tape_pending: list[tuple] = []  # _compute_ev's, published with _ev_cache
        self._ev_ml_cache: dict[tuple[str, str], tuple] = {}
        # Match keys holding at least one +EV price as of the last compute --
        # the scan priority for sports whose arb count is deferred.
        self._ev_positive: set[str] = set()

    # -- lifecycle -----------------------------------------------------------

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._coordinator.start()
        for fetcher in self._bulk_fetchers.values():
            fetcher.start()
        for poller in self._pollers:
            poller.start()
        for scanner in self._scanners.values():
            scanner.start()

    def stop(self) -> None:
        for fetcher in self._bulk_fetchers.values():
            fetcher.stop()
        for poller in self._pollers:
            poller.stop()
        for scanner in self._scanners.values():
            scanner.stop()
        self._coordinator.stop()
        with self._wake:
            self._wake.notify_all()

    # -- worker callbacks (run on the workers' own threads) ------------------

    def _on_events_ready(self, bookie: str, events: list[NormalizedEvent]) -> None:
        window = EVENT_HORIZON_BY_SPORT.get(self._sport)
        if window is not None:
            utcnow = datetime.now(timezone.utc)
            events = [
                e for e in events
                if e.start_time.tzinfo is None
                or (-LIVE_KEEP <= e.start_time - utcnow <= window)
            ]
        now = datetime.now()
        with self._lock:
            changed = self._events_differ(self._latest_events.get(bookie, []), events)
            if changed:
                self._last_change[bookie] = now
            self._latest_events[bookie] = events
            self._last_update[bookie] = now
            self._clear_status_error(bookie)
            # This bookie's whole moneyline board just refreshed, so any
            # moneyline cell the user had dismissed for it is current again --
            # bring those back (see _removed_cells). The Overview's live
            # moneyline reads _removed_cells at render time, so no recount is
            # needed for this to take effect.
            self._clear_removals(None, bookie, {MONEYLINE_ALIGN_KEY})
        if changed:
            with self._wake:
                self._match_dirty = True
                self._wake.notify()

    @staticmethod
    def _events_differ(old: list[NormalizedEvent], new: list[NormalizedEvent]) -> bool:
        by_id = lambda evs: {e.event_id: e for e in evs}
        return by_id(old) != by_id(new)

    def _clear_status_error(self, bookie: str) -> None:
        """Caller must hold self._lock. Drops the bookie's red-in-the-bar error
        flag (and any acknowledgement of it) once it has fetched/scanned
        successfully again -- see the fields' docstring by their declaration."""
        self._book_errors.pop(bookie, None)
        self._acked_errors.pop(bookie, None)

    def _clear_removals(
        self, key: str | None, bookie: str, align_keys: set[str] | None
    ) -> None:
        """Un-dismiss the user's removed cells for `bookie` in market(s)
        `align_keys` (None = every market) within match `key` (None = every
        match), because a successful fetch means those prices are current
        again. Caller must hold self._lock. This is the "comes back on fresh
        price" half of _removed_cells: a removal only outlives the next
        successful fetch of its own (bookie, market), i.e. only while that book
        stays stale."""
        target_keys = [key] if key is not None else list(self._removed_cells)
        for k in target_keys:
            cells = self._removed_cells.get(k)
            if not cells:
                continue
            remaining = {
                (ak, label, b)
                for (ak, label, b) in cells
                if not (b == bookie and (align_keys is None or ak in align_keys))
            }
            if remaining:
                self._removed_cells[k] = remaining
            else:
                self._removed_cells.pop(k, None)

    def _note_error(self, bookie: str, message: str) -> bool:
        """Record a bookie's fetch/scan failure. Caller must hold self._lock.
        Returns True when this failure warrants a full log line -- its first
        occurrence, or the message changed since last time. Repeated identical
        failures, and any the user has acknowledged, return False so the same
        error isn't re-dumped to the terminal every poll cycle."""
        previous = self._book_errors.get(bookie)
        self._book_errors[bookie] = message
        if self._acked_errors.get(bookie) == message:
            return False  # acknowledged and unchanged -- stay quiet, keep it red
        # A different message supersedes any prior acknowledgement.
        self._acked_errors.pop(bookie, None)
        return previous != message

    def _on_fetch_failed(self, bookie: str, message: str) -> bool:
        with self._lock:
            return self._note_error(bookie, message)

    def _on_props_ready(
        self,
        bookie: str,
        props: dict[str, list[PropCategory]],
        scanned_at: dict[str, datetime],
    ) -> None:
        # Player props onto the shared vocabulary (NFL only; a no-op
        # elsewhere) -- outside the lock, it's pure per-book work. Memoised
        # per match on the RAW delivery: a bulk book re-delivers a mostly
        # unchanged board every tick, and re-normalising all of it was ~20%
        # of the server's CPU (caught live 2026-11-06). Identity first (a
        # client that caches its build hands back the same lists), else
        # equality -- far cheaper than the conversion it skips.
        raw = self._raw_props.setdefault(bookie, {})
        if len(raw) > 20000:
            raw.clear()
        normalized: dict[str, list[PropCategory]] = {}
        for eid, cats in props.items():
            hit = raw.get(eid)
            if hit is not None and (hit[0] is cats or hit[0] == cats):
                normalized[eid] = hit[1]
                continue
            n = normalize_player_props(bookie, self._sport, cats)
            raw[eid] = (cats, n)
            normalized[eid] = n
        props = normalized
        with self._lock:
            cache = self._props[bookie]
            # Only a match whose props actually CHANGED needs a recount. A bulk
            # bookie re-delivers its whole board every tick, and most of it is
            # identical to last tick; dirtying every swept match (as this used
            # to) kept the coordinator recounting the entire board near-
            # continuously -- caught live 2026-10-15 at ~2s per tennis recount
            # under GIL contention, back to back.
            changed = {eid for eid, cats in props.items() if cache.get(eid) != cats}
            # Keep the cached OBJECTS for whatever didn't change -- the whole
            # list for an unchanged match, each unchanged category within a
            # changed one. The EV pass memoises each market on its categories'
            # identity (see _compute_ev), so replacing an equal category with
            # a fresh copy would make it re-cluster a market nothing moved in.
            for eid in changed:
                old = {}
                for c in cache.get(eid, ()):
                    old.setdefault(c.align_key, []).append(c)
                cache[eid] = [
                    next((o for o in old.get(c.align_key, ()) if o == c), c) for c in props[eid]
                ]
            self._scanned.update({(bookie, eid): when for eid, when in scanned_at.items()})
            self._clear_status_error(bookie)
            swept = set(scanned_at)
            dirty: set[str] = set()
            unchanged: dict[str, MatchedEvent] = {}
            for g in self._matched:
                ev = g.events.get(bookie)
                if ev is None or ev.event_id not in swept:
                    continue
                # A market this bookie just returned prices for is current
                # again, so un-dismiss any of its cells the user had removed
                # (see _clear_removals). Scoped to exactly the align_keys that
                # came back for each match, so a still-stale market's removal
                # survives. A cleared removal changes the count too.
                removed_before = self._removed_cells.get(g.key)
                if ev.event_id in props:
                    fresh_keys = {c.align_key for c in props[ev.event_id]}
                    if fresh_keys:
                        self._clear_removals(g.key, bookie, fresh_keys)
                if ev.event_id in changed or self._removed_cells.get(g.key) != removed_before:
                    dirty.add(g.key)
                else:
                    unchanged[g.key] = g
            # Unchanged matches skip the recount but were still freshly swept,
            # so advance the scan age their count is shown with (what
            # _recompute_counts would have stamped).
            self._scanned_at.update(
                (k, w) for k, w in self._scan_ages(unchanged).items() if k in self._scanned_at
            )
        with self._wake:
            self._count_dirty.update(dirty)
            self._wake.notify()

    def _on_scan_failed(self, bookie: str, message: str) -> bool:
        with self._lock:
            return self._note_error(bookie, message)

    def acknowledge_error(self, bookie: str) -> bool:
        """Acknowledge a book's current error for this session (the user
        double-clicked its red name in the status bar). The book stays red
        while it keeps failing, but the failure stops being re-logged -- a
        single acknowledgement line is written to stdout/logs instead. No-op
        (returns False) if the book isn't currently failing, or its current
        error was already acknowledged."""
        with self._lock:
            message = self._book_errors.get(bookie)
            if message is None or self._acked_errors.get(bookie) == message:
                return False
            self._acked_errors[bookie] = message
        _log.warning(
            "%s error acknowledged by user (still shown red, no longer re-logged): %s",
            bookie,
            message,
        )
        return True

    # -- coordinator work ----------------------------------------------------

    def _recompute_match(self) -> None:
        with self._lock:
            snapshot = dict(self._latest_events)
        matched = match_events_only(snapshot)
        # Carry each group's key forward from last cycle by event-id continuity
        # (mutates group.key in place) BEFORE anything downstream reads a key,
        # so the by_key map, scan targets, recount set and removed-cell lookups
        # all see the stable identity. match_key on its own drifts as group
        # composition changes -- that drift is exactly what orphaned open
        # detail tabs ("no longer on the board"); see matching.stabilize_keys.
        self._key_by_node = stabilize_keys(matched, self._key_by_node)
        # match_key is deliberately name-tokens-only, no date/time (see its
        # docstring -- it has to stay stable for the same real match across
        # poll cycles, or an open detail tab loses its identity on refresh).
        # That means two GENUINELY DIFFERENT real-world fixtures between
        # similarly-named players -- e.g. a stale/rescheduled contract on
        # one bookie for a different day, still sitting on that bookie's
        # board, colliding with today's real match everyone else has --
        # can produce two groups with the identical key. A plain
        # {g.key: g for g in matched} dict comprehension lets whichever one
        # happens to iterate last silently win, with no preference for
        # which is the "real" one -- caught live: a lone-bookie leftover
        # group (Kalshi only, a different day's ticker) was overwriting a
        # group every other bookie including bet365 had correctly matched
        # into, so /api/match?key=... (which reads this dict, not the
        # rendered row list) served the sparse, wrong group -- the Overview
        # grid looked right (built from the full `matched` list, not this
        # dict) but clicking into it opened the wrong match's almost-empty
        # sheet. On a collision, keep whichever group has more bookies --
        # the richer match is overwhelmingly more likely to be the one the
        # user actually clicked on than a sparse leftover.
        by_key: dict[str, MatchedEvent] = {}
        for g in matched:
            existing = by_key.get(g.key)
            if existing is None or len(g.bookies) > len(existing.bookies):
                by_key[g.key] = g
        with self._lock:
            previous_nodes = {
                g.key: frozenset((b, ev.event_id) for b, ev in g.events.items()) for g in self._matched
            }
            self._matched = matched
            self._matched_by_key = by_key
            self._evict_dead_scan_state(matched)
        self._push_scan_targets()
        # A match needs a recount only if its GROUP changed (new key, or a book
        # joined/left/swapped event): the count reads props + group membership,
        # never the moneyline events' prices, and re-matching runs on every
        # moneyline price move. Recounting every match each time (as this
        # used to) re-did the whole board's arb scan per price tick.
        with self._lock:
            recount = {
                g.key
                for g in matched
                if previous_nodes.get(g.key) != frozenset((b, ev.event_id) for b, ev in g.events.items())
                and any(ev.event_id in self._props.get(b, {}) for b, ev in g.events.items())
            }
        with self._wake:
            self._count_dirty.update(recount)

    def _evict_dead_scan_state(self, matched: list[MatchedEvent]) -> None:
        """Drop cached scan state for anything no longer on the board, to avoid
        unbounded growth as finished fixtures roll off. Caller holds the
        lock."""
        live_ids: dict[str, set[str]] = {n: set() for n in self._bookie_order}
        for group in matched:
            for bookie, event in group.events.items():
                live_ids[bookie].add(event.event_id)
        live_keys = {g.key for g in matched}
        for bookie, cache in self._props.items():
            live = live_ids.get(bookie, set())
            for eid in [e for e in cache if e not in live]:
                del cache[eid]
        self._scanned = {
            (b, e): w for (b, e), w in self._scanned.items() if e in live_ids.get(b, set())
        }
        self._arb_counts = {k: c for k, c in self._arb_counts.items() if k in live_keys}
        for k in [k for k in self._count_memo if k not in live_keys]:
            self._count_memo.pop(k, None)
        self._arb_summaries = {k: s for k, s in self._arb_summaries.items() if k in live_keys}
        self._scanned_at = {k: w for k, w in self._scanned_at.items() if k in live_keys}
        self._detail_props = {k: v for k, v in self._detail_props.items() if k in live_keys}
        self._removed_cells = {k: v for k, v in self._removed_cells.items() if k in live_keys}
        self._detail_fetch_at = {k: v for k, v in self._detail_fetch_at.items() if k in live_keys}

    def _merged_count_props(
        self, key: str, group: MatchedEvent
    ) -> dict[str, list[PropCategory]]:
        """This match's props for arb counting: the rotating scanner's cache
        (self._props) and the on-demand detail-sheet fetch's cache
        (self._detail_props) combined per (bookie, align_key), taking whichever
        source last confirmed each category more recently.

        Which cache leads depends on the bookie, so neither can be a blanket
        winner: for a bulk bookie the board sweep refreshes self._props every
        tick, so it's almost always the fresher; for a per-match bookie the
        rotating scanner reaches only occasionally, so the last detail-sheet
        open is fresher.

          * When only one source has the category, use it -- this is what folds
            in a per-match bookie the rotating scanner hasn't reached yet for
            this match (its rotation hasn't cycled to it, or the scan horizon
            excludes it from scanning entirely -- see _push_scan_targets),
            which self._props alone would leave invisible to the swept count.
            Caught live: Overview stuck at a stale [0/0/1] while the just-opened
            detail sheet showed [5/0/2], because a bookie only the detail fetch
            had was missing from every later recompute.
          * When both have it, keep the fresher (by timestamp). This used to
            unconditionally prefer the detail cache, which silently reverted a
            correct swept count: a detail open leaves a now-stale price in
            self._detail_props, and a bulk bookie's much fresher self._props
            price for the same market got overridden by it. Caught live:
            Overview stuck red [0/0/1] on a Total Runs line that had since
            ticked back into a usable (yellow) arb, while also hiding a green
            Stolen Bases arb whose per-match books the sweep had since
            refreshed -- both because a stale detail category was winning over
            fresh scan data.

        Detail entries older than DETAIL_STALE_SECONDS are already pruned from
        self._detail_props (see merge_detail_props), so this only ever chooses
        between a scan price and a still-recent detail one. Caller holds
        self._lock."""
        detail_cache = self._detail_props.get(key, {})
        detail_by_bookie: dict[str, dict[str, tuple[PropCategory, datetime]]] = {}
        for (bookie, align_key), (category, ts) in detail_cache.items():
            detail_by_bookie.setdefault(bookie, {})[align_key] = (category, ts)
        merged: dict[str, list[PropCategory]] = {}
        for bookie, ev in group.events.items():
            # self._props carries no per-category timestamp -- a bookie's whole
            # board-sweep result for this match lands at one _scanned stamp, so
            # every scan category shares it. datetime.min if somehow unstamped,
            # so a real detail timestamp always beats it (the old detail-wins
            # behaviour, only now for the genuinely-unknown-scan-age case).
            scan_at = self._scanned.get((bookie, ev.event_id), datetime.min)
            by_align: dict[str, PropCategory] = {}
            for c in self._props.get(bookie, {}).get(ev.event_id, []):
                by_align[c.align_key] = c
            for align_key, (category, ts) in detail_by_bookie.get(bookie, {}).items():
                # Detail wins when the scan has no such category, or confirmed it
                # no more recently than the detail fetch did (ts >= scan_at).
                if align_key not in by_align or ts >= scan_at:
                    by_align[align_key] = category
            if by_align:
                merged[bookie] = list(by_align.values())
        return merged

    def _counts_wanted(self) -> bool:
        """Whether the swept arb count is worth computing right now. The US
        leagues' only home is the +EV board, which never reads it -- just their
        /sports grid's Arb column does -- and with player props on the board
        recounting every changed match took ~44% of the process's one usable
        core (caught live 2026-11-04, starving the EV compute). So for those
        sports it runs only while the grid has been polled in the last
        GRID_VIEW_SECONDS; matches dirtied meanwhile wait in _count_deferred
        and are recounted the moment the grid opens (touch_grid)."""
        if self._sport not in COUNT_ON_VIEW_SPORTS:
            return True
        return time.monotonic() - self._grid_viewed_at < GRID_VIEW_SECONDS

    def touch_grid(self) -> None:
        """The /sports grid for this sport was just polled (api_overview)."""
        self._grid_viewed_at = time.monotonic()
        if self._count_deferred:
            with self._wake:
                self._count_dirty |= self._count_deferred
                self._count_deferred = set()
                self._wake.notify()

    def _recompute_counts(self) -> None:
        with self._wake:
            dirty = self._count_dirty
            self._count_dirty = set()
            if not self._counts_wanted():
                self._count_deferred |= dirty
                return
        with self._lock:
            groups = {g.key: g for g in self._matched}
            batch = {k: groups[k] for k in dirty if k in groups}
            props_by_match = {
                key: self._merged_count_props(key, group) for key, group in batch.items()
            }
            ages = self._scan_ages(batch)
            # Feed the user's dismissed cells into the swept count so the
            # Overview's [g/y/r] honours the same removals the detail sheet
            # does (frozen for the off-lock call below). match_winner removals
            # are ignored here -- the moneyline is owned by the live poll (see
            # count_and_describe / MONEYLINE_ALIGN_KEY) and applied at render.
            removed_by_match = {
                key: frozenset(self._removed_cells.get(key, ()))
                for key in batch
                if self._removed_cells.get(key)
            }
        if not props_by_match:
            return
        described = count_and_describe_batch(
            props_by_match, self._bookie_order, removed_by_match, self._sport, memos=self._count_memo
        )
        with self._lock:
            for key, (counts, summary) in described.items():
                self._arb_counts[key] = counts
                if summary is not None:
                    self._arb_summaries[key] = summary
                else:
                    self._arb_summaries.pop(key, None)
            self._scanned_at.update(ages)
        self._push_scan_targets()

    def _scan_ages(self, groups: dict[str, MatchedEvent]) -> dict[str, datetime]:
        """Oldest sweep among a match's swept bookies -- a count is only as
        fresh as its stalest input. Caller holds the lock."""
        ages: dict[str, datetime] = {}
        for key, group in groups.items():
            stamps = [
                s
                for b, ev in group.events.items()
                if (s := self._scanned.get((b, ev.event_id))) is not None
            ]
            if stamps:
                ages[key] = min(stamps)
        return ages

    def _push_scan_targets(self) -> None:
        """Recompute each per-match bookie's rotating scanner targets (and,
        alongside that, which matches the scan horizon currently excludes --
        see _scan_disabled).

        The horizon filter only ever applies here, i.e. only to per-match
        bookies' rotating _Scanner -- the one place an out-of-horizon match's
        exclusion actually saves a real request. Bulk bookies (_BulkFetcher)
        fetch every match's props in the same single board call as the
        moneyline, every tick, with no per-match granularity to skip, so
        their props keep arriving for a far-off match regardless; the
        Overview still greys that match's title (scan_disabled is keyed by
        match, not by bookie) to signal "not being deliberately swept",
        even though a bulk bookie's column may still be fresh for free."""
        with self._lock:
            arbing = {k for k, c in self._arb_counts.items() if c.any}
            if self._sport in COUNT_ON_VIEW_SPORTS:
                # Their arb count is deferred while the grid is closed (see
                # _counts_wanted), so prioritise what the +EV board shows.
                arbing |= self._ev_positive
            horizon_enabled = self._scan_horizon_enabled
            horizon_hours = self._scan_horizon_hours
            all_comparable = [g for g in self._matched if len(g.bookies) >= 2]
            if horizon_enabled:
                comparable = [g for g in all_comparable if _within_scan_horizon(g, horizon_hours)]
            else:
                comparable = all_comparable
            comparable_keys = {g.key for g in comparable}
            self._scan_disabled = {g.key for g in all_comparable if g.key not in comparable_keys}
            per_bookie: dict[str, tuple[list[str], set[str]]] = {
                n: ([], set()) for n in self._bookie_order
            }
            for group in comparable:
                for bookie in self._bookie_order:
                    event = group.events.get(bookie)
                    if event is None:
                        continue
                    ids, prio = per_bookie[bookie]
                    ids.append(event.event_id)
                    if group.key in arbing:
                        prio.add(event.event_id)
        for bookie, (ids, prio) in per_bookie.items():
            scanner = self._scanners.get(bookie)
            if scanner is not None:  # bulk bookies have no rotating scanner (see _BulkFetcher)
                scanner.set_targets(ids, prio)

    def set_scan_horizon(self, hours: float, enabled: bool) -> None:
        """Update the background-scan horizon (see DEFAULT_SCAN_HORIZON_HOURS),
        called on every Overview poll with the browser's current control
        state (see web/app.py::api_overview). Recomputes scan targets
        immediately on a real change, rather than waiting for the next
        natural match/count recompute, so tightening or widening the window
        (or toggling it off) takes effect on the very next scanner tick."""
        hours = max(0.0, hours)
        with self._lock:
            changed = hours != self._scan_horizon_hours or enabled != self._scan_horizon_enabled
            self._scan_horizon_hours = hours
            self._scan_horizon_enabled = enabled
        if changed:
            self._push_scan_targets()

    # -- idle-sport suspension -----------------------------------------------

    def touch(self) -> None:
        """Mark this sport as being actively viewed (called by the web routes on
        every read of its board/detail). Cheap and lock-free: a bare float write
        is atomic under the GIL, and a slightly racy read in _sport_active only
        ever means one extra (or one skipped) fetch, never a crash."""
        self._last_access = time.monotonic()

    def _sport_active(self) -> bool:
        """Whether this sport has been read recently enough to keep fetching.
        The workers gate every fetch on this so a sport nobody is viewing stops
        generating request volume (see IDLE_SUSPEND_SECONDS)."""
        if self._sport in ALWAYS_ACTIVE_SPORTS:
            return True
        return (time.monotonic() - self._last_access) < IDLE_SUSPEND_SECONDS

    def detail_ages(self, key: str) -> dict[str, float]:
        """Seconds since each bookie's detail props for this match were last
        freshly fetched (the freshest cached category's stamp per bookie). Lets
        the detail route throttle a bookie whose per-market fetch is expensive
        (palmerbet's ~40 calls) -- serving its still-recent cache instead of
        re-fanning every 15s. Absent bookie = no cached detail yet (fetch it)."""
        now = datetime.now()
        with self._lock:
            cache = self._detail_props.get(key, {})
            ages: dict[str, float] = {}
            for (bookie, _ak), (_cat, ts) in cache.items():
                age = (now - ts).total_seconds()
                if bookie not in ages or age < ages[bookie]:
                    ages[bookie] = age
        return ages

    # -- in-flight on-demand detail fetch tracking ---------------------------

    def mark_fetch_started(self, key: str, bookie: str) -> None:
        with self._lock:
            self._fetching.setdefault(key, set()).add(bookie)

    def mark_fetch_done(self, key: str, bookie: str) -> None:
        with self._lock:
            bookies = self._fetching.get(key)
            if bookies:
                bookies.discard(bookie)
                if not bookies:
                    self._fetching.pop(key, None)

    def fetching_for(self, key: str) -> frozenset[str]:
        """Bookies with an on-demand detail fetch for `key` in flight right
        now (see mark_fetch_started/_done, called from
        web/app.py::_run_one_detail_fetch)."""
        with self._lock:
            return frozenset(self._fetching.get(key, ()))

    def should_trigger_detail_fetch(self, key: str, min_interval: float) -> bool:
        """Whether it's time to start another background detail-fetch round
        for `key` (see web/app.py::_trigger_detail_fetch), rate-limited to
        one round per `min_interval` seconds per match. Marks the attempt
        immediately (before the caller has actually submitted anything) so
        two overlapping callers -- the sheet's live poll and its status poll
        both ask on every tick -- can't both see "yes" for the same round;
        the loser's bookies simply ride the round the winner just started."""
        now = time.monotonic()
        with self._lock:
            last = self._detail_fetch_at.get(key, 0.0)
            if now - last < min_interval:
                return False
            self._detail_fetch_at[key] = now
            return True

    def last_update_for(self, bookie: str) -> datetime | None:
        """When this bookie's moneyline last refreshed (poller/bulk fetch),
        for _bookie_status_list to fall back on as an "as of" age when the
        detail-props cache has no stamp of its own for this bookie -- e.g. a
        bookie only showing up via the moneyline fallback (see
        props.moneyline_category_from_event), which is never written into
        the detail cache/stamps at all."""
        with self._lock:
            return self._last_update.get(bookie)

    # -- snapshot API for the request handlers -------------------------------

    @property
    def sport(self) -> str:
        return self._sport

    @property
    def bookie_order(self) -> list[str]:
        return list(self._bookie_order)

    @property
    def clients_by_name(self) -> dict[str, BookieClient]:
        return dict(self._clients_by_name)

    def board_snapshot(self) -> dict:
        """A consistent read of everything the overview needs: the matched
        groups plus their counts/sweep-ages, copied out under the lock so the
        caller can format at leisure without blocking the coordinator."""
        with self._lock:
            return {
                "matched": list(self._matched),
                "arb_counts": dict(self._arb_counts),
                "arb_summaries": dict(self._arb_summaries),
                "scanned_at": dict(self._scanned_at),
                "last_update": dict(self._last_update),
                "last_change": dict(self._last_change),
                "event_counts": {b: len(evs) for b, evs in self._latest_events.items()},
                "book_errors": dict(self._book_errors),
                "acked_errors": dict(self._acked_errors),
                # Per-match dismissed cells, frozen for the off-lock render --
                # the Overview's live moneyline arb reads these (see
                # render._arb_cell); the swept non-moneyline count already had
                # them applied in _recompute_counts.
                "removed_cells": {k: frozenset(v) for k, v in self._removed_cells.items()},
                # Match keys the background scan horizon currently excludes from
                # the rotating scanner (see _push_scan_targets) -- the Overview
                # greys these matches' titles to signal they aren't being
                # actively swept. Opening the match still fetches live regardless.
                "scan_disabled": set(self._scan_disabled),
            }

    def ev_snapshot(self, min_ev: float = 0.0, background: bool = False) -> list[dict]:
        """Every +EV price on this sport's board (see bookviewer/ev.py), one
        dict per (match, outcome, book). Computed at most every EV_CACHE_SECONDS
        (the EV page polls every few seconds, possibly from several tabs) and
        filtered to `min_ev` per caller.

        A reader never waits on someone else's compute: once a snapshot
        exists, a caller that finds it stale while another thread is already
        recomputing gets the previous one straight back. Caught live
        2026-11-04: the compute used to run under _ev_lock, so with the
        recorder recomputing back to back every /api/ev and /api/ev/detail
        queued behind a whole-board pass (10-40s page loads, popups timing
        out). Only the very first snapshot blocks, since there is nothing to
        serve yet.

        `background` (the +EV page's request): a stale snapshot is served as
        it is and the recompute runs on a thread of its own, so the request
        never pays for a whole-board pass (14-140s live) -- caught 2026-11-06,
        with the recorder (the usual refresher) stalled every page load
        computed the board itself, 20s+ a load."""
        self._refresh_ev(background=background)
        cache = self._ev_cache
        rows = cache[1] if cache is not None else []
        return [r for r in rows if r["ev"] >= min_ev]

    def ev_snapshot_and_tape(self, min_ev: float = 0.0) -> tuple[list[dict], tuple[str, list[tuple]]]:
        """ev_snapshot plus (sport, market tape) FROM THE SAME COMPUTE (see
        _compute_ev): read separately, another thread's recompute could land
        between the two and the tape would be newer than the rows."""
        self._refresh_ev()
        with self._ev_lock:
            cache, tape = self._ev_cache, self._ev_tape
        rows = cache[1] if cache is not None else []
        return [r for r in rows if r["ev"] >= min_ev], (self._sport, tape)

    def book_health(self) -> dict:
        """For the tape's `cycles` row (ev_tape): when the EV compute behind
        the published snapshot ran (epoch; None before the first), and per
        book [moneyline last fetched, props last fetched (its newest
        delivered match), current error or None], epoch seconds rounded to
        0.1. What tells a book that was down, or not yet loaded after a
        restart, from one that pulled its prices."""
        now_wall, now_mono = time.time(), time.monotonic()
        with self._lock:
            last_update = dict(self._last_update)
            errors = dict(self._book_errors)
            newest: dict[str, datetime] = {}
            for (bookie, _eid), when in self._scanned.items():
                if bookie not in newest or when > newest[bookie]:
                    newest[bookie] = when
        with self._ev_lock:
            cache = self._ev_cache
        computed = None
        if cache is not None and cache[0] != float("-inf"):
            computed = round(now_wall - (now_mono - cache[0]), 1)
        ts = lambda d: round(d.timestamp(), 1) if d is not None else None  # naive = local, as stamped
        return {
            "computed_ts": computed,
            "books": {
                b: [ts(last_update.get(b)), ts(newest.get(b)), errors.get(b)]
                for b in self._bookie_order
            },
        }

    def ev_tape(self) -> tuple[str, list[tuple]]:
        """(sport, the published EV compute's market tape) -- see _compute_ev."""
        with self._ev_lock:
            return self._sport, self._ev_tape

    def invalidate_ev(self) -> None:
        """Make the next ev_snapshot recompute now (e.g. the fair hold cutoff
        changed) instead of serving the cached one for EV_CACHE_SECONDS."""
        cache = self._ev_cache
        if cache is not None:
            self._ev_cache = (float("-inf"), cache[1])

    def _refresh_ev(self, background: bool = False) -> None:
        cache = self._ev_cache
        if cache is not None and time.monotonic() - cache[0] <= EV_CACHE_SECONDS:
            return
        if background and cache is not None:
            if time.monotonic() - cache[0] <= EV_PAGE_STALE_SECONDS:
                return  # the recorder keeps it fresh; serve it as it is
            if not self._ev_compute_lock.locked():
                threading.Thread(target=self._refresh_ev, name=f"ev-refresh-{self._sport}", daemon=True).start()
            return
        if not self._ev_compute_lock.acquire(blocking=cache is None):
            return  # another thread is recomputing: serve the previous snapshot
        try:
            cache = self._ev_cache
            if cache is not None and time.monotonic() - cache[0] <= EV_CACHE_SECONDS:
                return  # refreshed while we waited for the first one
            started = time.monotonic()
            rows, explainers = self._compute_ev(-1.0)
            self.ev_compute_ms = round((time.monotonic() - started) * 1000)
            with self._ev_lock:
                # Stamped when the compute STARTED: the rows are as of then.
                self._ev_cache = (started, rows)
                self._ev_tape = self._ev_tape_pending
                self._ev_explainers = explainers
        finally:
            self._ev_compute_lock.release()

    def ev_detail(self, detail_id: str) -> dict | None:
        """One +EV row's breakdown (ev.explain: every source's input and
        weight, every book's price/hold/EV), from the latest EV compute. It
        never triggers one itself: the board's own polls and the EV recorder
        keep that fresh, and a popup polling this every few seconds mustn't
        add whole-board recomputes. None if that outcome isn't on the board."""
        if self._ev_cache is None:
            self._refresh_ev()
        with self._ev_lock:
            build = self._ev_explainers.get(detail_id)
        return build() if build is not None else None

    def _compute_ev(self, min_ev: float) -> tuple[list[dict], dict[str, Callable[[], dict]]]:
        """Copies references out under the lock and computes outside it, like
        board_snapshot. Pre-match only, and only props fresher than EV_MAX_AGE
        (a stale cell is not an edge).

        Incremental per (match, market): a market's EV rows are a pure
        function of the PropCategory objects each book contributes to it (the
        maths reads no clock -- the age/pre-match gates are applied here,
        before), and those objects are frozen and keep their identity while a
        book re-delivers the same prices (_on_props_ready keeps the old object
        for an unchanged category; _ev_moneyline keeps one per unchanged
        event). So a market whose (book, category ids) tuple is unchanged
        reuses last cycle's rows, and only markets that actually moved -- or
        whose books aged in or out of EV_MAX_AGE -- are re-clustered. Caught
        live 2026-11-04: with player props on the board, rebuilding every
        market of every match each cycle took 3-4 minutes. The memo entry
        holds the category objects themselves, so an id in its signature can't
        be recycled by a different object while the entry lives."""
        from .. import ev as ev_mod

        now_local = datetime.now()
        utcnow = datetime.now(timezone.utc)
        with self._lock:
            matched = [g for g in self._matched if len(g.bookies) >= 2]
            props = {b: dict(c) for b, c in self._props.items()}
            scanned = dict(self._scanned)
            order = list(self._bookie_order)
        ev_keys = ev_mod.ev_align_keys(self._sport)
        ev_key_set = set(ev_keys)
        old_memo = self._ev_memo
        memo: dict[tuple[str, str], tuple] = {}
        old_ml = self._ev_ml_cache
        ml_cache: dict[tuple[str, str], tuple] = {}
        out: list[dict] = []
        explainers: dict[str, Callable[[], dict]] = {}
        positive: set[str] = set()
        tape: list[tuple] = []
        for group in matched:
            rep = next(iter(group.events.values()))
            # The group's start is the MEDIAN of its books' stamps (lower
            # median for an even count, i.e. the earlier), not whichever book
            # happens to be listed first: Kalshi's college-football stamps can
            # be hours or a day off (bookies/kalshi.py _US_SERIES), and the
            # pre-match gate below must not let in-play prices through on one
            # book's wrong clock.
            stamps = sorted(e.start_time for e in group.events.values() if e.start_time.tzinfo is not None)
            start = stamps[(len(stamps) - 1) // 2] if stamps else rep.start_time
            if start.tzinfo is not None and start <= utcnow:
                continue  # pre-match only
            if not (set(group.bookies) & ev_mod.BETTABLE):
                continue
            # {align_key: {bookie: [category]}}, only the EV markets, in the
            # group's book order (what ev.lines_by_category_for_match built).
            cats_by_key: dict[str, dict[str, list[PropCategory]]] = {}
            for bookie, event in group.events.items():
                when = scanned.get((bookie, event.event_id))
                if when is not None and now_local - when <= EV_MAX_AGE:
                    for c in props.get(bookie, {}).get(event.event_id, []):
                        if c.align_key != MONEYLINE_ALIGN_KEY and (c.align_key in ev_key_set
                                                                   or _tape_only_key(c.align_key)):
                            cats_by_key.setdefault(c.align_key, {}).setdefault(bookie, []).append(c)
                ml = self._ev_moneyline(bookie, event, old_ml, ml_cache)
                if ml is not None:
                    cats_by_key.setdefault(ml.align_key, {}).setdefault(bookie, []).append(ml)
            match_label = f"{_team_display(self._sport, rep.side_a)} v {_team_display(self._sport, rep.side_b)}"
            start_iso = start.isoformat()
            # What a row dict carries beyond its EvRow: the match's label and
            # start, and each book's link (a function of its event).
            ctx = (match_label, start_iso, tuple((b, e.event_id) for b, e in group.events.items()))
            urls: dict[str, str | None] = {}
            tape_only = sorted(k for k in cats_by_key if k not in ev_key_set)
            for align_key in (*ev_keys, *tape_only):
                cats_by_bookie = cats_by_key.get(align_key)
                if not cats_by_bookie:
                    continue
                memo_key = (group.key, align_key)
                # The fair hold cutoff is in the key: changing it on the +EV
                # page re-prices every market on the next compute.
                sig = (min_ev, ev_mod.fair_max_spread(), tuple((b, tuple(map(id, cs))) for b, cs in cats_by_bookie.items()))
                hit = old_memo.get(memo_key)
                if hit is not None and hit[0] == sig and hit[3] == ctx:
                    entry = hit  # unchanged market: last cycle's dicts as they were
                else:
                    if hit is not None and hit[0] == sig:
                        ev_rows, market_tape = hit[1], hit[7]
                    elif align_key not in ev_key_set:
                        # Tape only: no EV model on this market, but its every
                        # price is recorded (closing lines for backtests).
                        lines_by_bookie = {b: [ln for c in cs for ln in c.lines] for b, cs in cats_by_bookie.items()}
                        rows_ = build_outcome_rows(lines_by_bookie, order, align_key, format_cells=False,
                                                   sport=self._sport)
                        ev_rows, market_tape = [], ev_mod.tape_records(rows_, align_key)
                    else:
                        lines_by_bookie = {b: [ln for c in cs for ln in c.lines] for b, cs in cats_by_bookie.items()}
                        tape_out: list = []
                        ev_rows = ev_mod.find_ev({align_key: lines_by_bookie}, order, self._sport,
                                                 min_ev=min_ev, tape=tape_out)
                        market_tape = tape_out[0][1] if tape_out else ()
                    dicts: list[dict] = []
                    expl: dict[str, Callable[[], dict]] = {}
                    for row in ev_rows:
                        self._ev_row_dict(group, row, match_label, start_iso, urls, dicts, expl)
                    entry = (sig, ev_rows, cats_by_bookie, ctx, dicts, expl, any(r.ev > 0 for r in ev_rows),
                             market_tape)
                memo[memo_key] = entry
                # Same tuple object while the market is unchanged: ev_tape
                # skips it on identity.
                tape.append((group.key, match_label, start_iso, align_key, entry[7]))
                out.extend(entry[4])
                for detail_id, build in entry[5].items():
                    explainers.setdefault(detail_id, build)
                if entry[6]:
                    positive.add(group.key)
        self._ev_memo = memo
        self._ev_ml_cache = ml_cache
        self._ev_positive = positive
        self._ev_tape_pending = tape
        out.sort(key=lambda r: -r["ev"])
        return out, explainers

    def _ev_moneyline(self, bookie: str, event: NormalizedEvent, old: dict, new: dict) -> PropCategory | None:
        """The event's moneyline as a PropCategory, keeping last cycle's object
        while the event's prices are unchanged so the EV memo sees the same id
        (a moneyline poll hands back fresh, equal events every tick)."""
        from ..props import moneyline_category_from_event

        k = (bookie, event.event_id)
        hit = old.get(k)
        if hit is not None and (hit[0] is event or hit[0] == event):
            new[k] = hit
            return hit[1]
        ml = moneyline_category_from_event(event)
        new[k] = (event, ml)
        return ml

    def _ev_row_dict(self, group, row, match_label, start_iso, urls, out, explainers) -> None:
        detail_id = f"{group.key}|{row.align_key}|{row.outcome}"
        if row.explain is not None:
            explainers.setdefault(detail_id, row.explain)
        if row.bookie not in urls:
            urls[row.bookie] = self._safe_url(row.bookie, group.events.get(row.bookie))
        out.append({
            "detail_id": detail_id,
            "sport": self._sport,
            "key": group.key,
            "match": match_label,
            "start": start_iso,
            "align_key": row.align_key,
            "market": row.market,
            "outcome": row.outcome,
            "bookie": row.bookie,
            "price": row.price,
            "net_price": row.net_price,
            "fair_price": row.fair_price,
            "fair_prob": row.fair_prob,
            "ev": row.ev,
            "sources": list(row.sources),
            "other_prices": row.other_prices,
            "depth": row.depth,
            "opp_prices": row.opp_prices,
            "poly_token": row.poly_token,
            "url": urls[row.bookie],
            # Not JSON: the recorder's (ev_history), stripped from /api/ev.
            "fair_pair": row.fair_pair,
        })

    def _safe_url(self, bookie: str, event: NormalizedEvent | None) -> str | None:
        client = self._clients_by_name.get(bookie)
        if client is None or event is None:
            return None
        try:
            return client.match_url(event)
        except Exception:  # noqa: BLE001 -- a link is optional
            return None

    def group_for(self, key: str) -> MatchedEvent | None:
        with self._lock:
            return self._matched_by_key.get(key)

    def match_info(self, key: str) -> tuple[str, str] | None:
        """(label, start ISO) of a matched game, as the +EV rows carry them
        (_compute_ev: median start of its books' stamps). For the mock-bet
        log, whose detail-sheet clicks don't know the start."""
        group = self.group_for(key)
        if group is None:
            return None
        rep = next(iter(group.events.values()))
        stamps = sorted(e.start_time for e in group.events.values() if e.start_time.tzinfo is not None)
        start = stamps[(len(stamps) - 1) // 2] if stamps else rep.start_time
        label = f"{_team_display(self._sport, rep.side_a)} v {_team_display(self._sport, rep.side_b)}"
        return label, start.isoformat()

    def removed_cells_for(self, key: str) -> frozenset[tuple[str, str, str]]:
        """This match's dismissed (align_key, row_label, bookie) cells, for the
        detail render to exclude from display and arb."""
        with self._lock:
            return frozenset(self._removed_cells.get(key, ()))

    def remove_cell(self, key: str, align_key: str, label: str, bookie: str) -> None:
        """Dismiss one cell (the user double-clicked a stale price they judge
        has moved). Recorded per match and honoured by every arb path until the
        cell's own (bookie, market) fetches successfully again (see
        _clear_removals). Marks the match for a recount so the Overview's swept
        [g/y/r] drops the price too."""
        with self._lock:
            self._removed_cells.setdefault(key, set()).add((align_key, label, bookie))
        with self._wake:
            self._count_dirty.add(key)
            self._wake.notify()

    def restore_cell(self, key: str, align_key: str, label: str, bookie: str) -> None:
        """Undo a single removal (the user changed their mind)."""
        with self._lock:
            cells = self._removed_cells.get(key)
            if cells:
                cells.discard((align_key, label, bookie))
                if not cells:
                    self._removed_cells.pop(key, None)
        with self._wake:
            self._count_dirty.add(key)
            self._wake.notify()

    def restore_all(self, key: str) -> None:
        """Clear every removal on a match (the sheet's "restore" control) -- the
        escape hatch for a mis-click on a dead book that will never auto-clear."""
        with self._lock:
            had = self._removed_cells.pop(key, None)
        if had:
            with self._wake:
                self._count_dirty.add(key)
                self._wake.notify()

    def merge_detail_props(
        self,
        key: str,
        fresh: dict[str, list[PropCategory] | None],
        group_events: dict[str, NormalizedEvent],
    ) -> tuple[dict[str, list[PropCategory]], dict[str, datetime], dict[tuple[str, str], float]]:
        """Fold a live per-match fetch into the last-good detail cache and read
        the merged view back out.

        `fresh` maps each of the match's bookies to the categories its fetch
        returned, or None if that fetch errored/timed out entirely. Merging
        happens per (bookie, align_key), NOT per bookie: a successful fetch
        refreshes the stamp of exactly the categories it actually returned,
        and every other previously-cached category -- for that bookie or any
        other -- is left untouched. This is deliberate and is what lets a
        partial fetch (a bookie whose call succeeded but happened to omit one
        of its categories that cycle, e.g. PlayUp skipping one dead market
        group -- see bookies/playup.py's fetch_match_props) show that one
        category as stale instead of silently dropping it: there's no way to
        tell "genuinely withdrawn" from "omitted this cycle" from the return
        value alone, so this never guesses -- it just keeps serving the
        last-good data for anything not reconfirmed, aged, until either the
        category reappears or DETAIL_STALE_SECONDS passes with no update at
        all, at which point it's dropped for real. The cache is also pruned to
        `group_events`'s bookies so a book that has since left the match
        doesn't linger.

        `group_events` (bookie -> its NormalizedEvent) doubles as a fallback
        source: a bookie with NO prior entry in this match's detail cache at
        all (the very first time this match's sheet is opened) and a `fresh`
        result of None -- fetch timed out or errored this cycle -- is seeded
        from the background scanner's own board-sweep cache instead of
        showing blank. Caught live: under combined tennis+MLB load several
        bookies (Sportsbet, Palmerbet) were hitting real rate limits/
        connection resets on the on-demand per-match fetch (see request_log's
        warnings) despite the scanner having already swept perfectly good,
        recent prices for that exact match -- the detail sheet was showing a
        "matched" bookie with every cell blank purely because this cache
        hadn't been primed by a previous live fetch yet, not because the
        bookie had no data. Only fires on a cold cache entry, so a bookie
        that has already succeeded here once keeps using the existing
        reconfirm/age-out rules below untouched.

        Returns:
          bookie -> categories -- every bookie with any usable cached
            category, for the rendered sheet (a category not reconfirmed this
            call is still included; the caller marks it via `stale_ages`).
          bookie -> its freshest cached category's timestamp -- the "how long
            since each book last gave us anything" status bar.
          (bookie, align_key) -> age in seconds, for every category NOT
            reconfirmed by this exact call -- i.e. carried over from a
            previous cycle. Absent entries are fresh as of this call."""
        now = datetime.now()
        current_bookies = set(group_events)
        with self._lock:
            cache = self._detail_props.setdefault(key, {})
            touched: set[tuple[str, str]] = set()
            for bookie, categories in fresh.items():
                if categories is None:
                    if not any(k[0] == bookie for k in cache):
                        event = group_events.get(bookie)
                        scanned = self._props.get(bookie, {}).get(event.event_id) if event else None
                        if scanned:
                            scanned_at = self._scanned.get((bookie, event.event_id), now)
                            for category in scanned:
                                cache[(bookie, category.align_key)] = (category, scanned_at)
                    continue
                for category in categories:
                    cache_key = (bookie, category.align_key)
                    cache[cache_key] = (category, now)
                    touched.add(cache_key)
            # A category this live fetch actually reconfirmed is current again,
            # so un-dismiss any of its cells the user had removed (see
            # _clear_removals). Only `touched` (bookie, align_key) pairs count --
            # a category served stale from cache this cycle keeps its removal.
            for bookie in {b for b, _ in touched}:
                self._clear_removals(key, bookie, {ak for b, ak in touched if b == bookie})
            # Drop books that left the match, plus any category whose last
            # good fetch is now too old to keep standing in for a live one.
            for cache_key in [
                k
                for k, (_c, ts) in cache.items()
                if k[0] not in current_bookies or (now - ts).total_seconds() > DETAIL_STALE_SECONDS
            ]:
                del cache[cache_key]
            props: dict[str, list[PropCategory]] = defaultdict(list)
            bookie_stamps: dict[str, datetime] = {}
            stale_ages: dict[tuple[str, str], float] = {}
            for cache_key, (category, ts) in cache.items():
                bookie = cache_key[0]
                props[bookie].append(category)
                if ts > bookie_stamps.get(bookie, datetime.min):
                    bookie_stamps[bookie] = ts
                if cache_key not in touched:
                    stale_ages[cache_key] = (now - ts).total_seconds()
        return dict(props), bookie_stamps, stale_ages

    def reconcile_counts(self, key: str, counts: ArbCounts, summary: ArbSummary | None) -> None:
        """Overwrite a match's cached arb count and best-arb breadcrumb with
        ones the detail route just computed from a live per-match fetch,
        stamped now.

        The Overview's [n/m] comes from the background scanner's periodic bulk
        sweep, so it can lag the live board -- an arb that has moved off since
        the last sweep keeps painting green until the match is re-swept, and
        opening the detail then shows nothing (the fresh fetch correctly finds
        no arb). Writing the fresh count back here lets the grid self-heal on
        its next refresh instead of showing a phantom arb. Only reconciles a
        match still on the board; the next scan tick re-asserts from bulk data
        as usual, so this just closes the staleness window at view time."""
        now = datetime.now()
        with self._lock:
            if key not in self._matched_by_key:
                return  # rolled off the board between fetch and write-back
            self._arb_counts[key] = counts
            if summary is not None:
                self._arb_summaries[key] = summary
            else:
                self._arb_summaries.pop(key, None)
            self._scanned_at[key] = now

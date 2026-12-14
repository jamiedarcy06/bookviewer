"""Contract every bookie client must satisfy.

To add a new bookie: subclass BookieClient, implement fetch_tennis_events()
(the moneyline overview used by the main grid) and fetch_match_props() (the
full market breakdown used by a match's detail tab), returning odds already
converted to decimal and align_keys from bookviewer.props where the market
is known to correspond to one there. Register the class in
bookies/__init__.py. Nothing in matching.py, web/datastore.py, or the UI needs
to change.

Optionally also override fetch_all_props() -- see its docstring -- if the
bookie can return every match's markets in fewer calls than one per match.
That's what keeps the background arb scanner's whole-board sweep from
costing hundreds of requests a cycle.

A bulk bookie (one that overrides fetch_all_props) whose moneyline and props
come from the *same* board response should also override fetch_board() to
fetch that response once and build both from it -- the web DataStore drives
bulk bookies through fetch_board(), so this collapses their old separate
moneyline poll and market scan into one download. See fetch_board().

Adding a second sport (MLB, see fetch_mlb_events below) intentionally
follows this same additive-override shape rather than turning
fetch_tennis_events into a generic fetch_events(sport): the tennis methods
stay untouched (zero regression risk to the sport already live), and a
bookie that doesn't carry a given sport at all just never overrides that
sport's methods -- exactly like a bookie that doesn't bother overriding
fetch_all_props. web/datastore.py checks which sport-specific methods a
client actually overrides (see its _supports_mlb) to decide which workers to
start for it. A third sport later repeats this same pattern once more, one
new method family, not a rewrite of this contract.
"""
from __future__ import annotations

import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable

from ..models import ExoticApproximates, NormalizedEvent, RaceEvent, RaceResult, RunnerForm
from ..props import PropCategory


# How long a per-match detail payload keeps standing in for a transiently-failed
# re-fetch of the SAME match (see BookieClient._detail_or_last_good).
#
# Some bookies' match LISTING carries no prices at all (pointsbet/tab
# MLB/AFL/NRL: the fixtures endpoint lists names only, so both the moneyline and
# the props come from a per-match detail call), so they build their whole events
# board out of those per-match calls. When one such detail call fails
# transiently -- a 503/reset/rate-limit on that one match while the listing
# itself still succeeds -- the old behaviour dropped just that match from the
# board, and because DataStore._on_events_ready replaces a bookie's board
# wholesale (unlike props, which merge, so an omitted match keeps its old
# props), the dropped match's moneyline BLANKED off the overview until the next
# good fetch. This standin instead re-serves the last-good detail for such a
# match (re-parsed by the current logic, so only the odds are stale) for as long
# as the book still LISTS it -- i.e. only while the failure is transient; a match
# the book genuinely delists stops being iterated and is pruned, dropping for
# real. Bounded in time as well, so a match that stays listed but whose detail
# is permanently broken can't keep driving arbs off frozen odds indefinitely.
LAST_GOOD_DETAIL_SECONDS = 1800.0


class AttemptTally:
    """Tracks a "skip the bad item" fetch loop so a TOTAL failure still raises.

    Many clients fetch a board as a loop of independent pieces (each date's
    racing card, each race's detail, each tournament's fixtures) and skip any
    piece that fails, so one bad piece can't sink the rest. But when EVERY
    piece fails -- the book is down, or blocking us outright -- that skip
    turned into a silent empty board reported as a healthy fetch: caught live
    2026-10-15 with Sportsbet behind an Akamai 403 showing "ok, 0 races" on
    the racing status bar, while the DataStore would have published an empty
    board over the last good one. Call attempt() before each piece, fail(exc)
    in its except, and raise_if_all_failed() after the loop: a partial failure
    still skips quietly, a total one raises like any other fetch error (so the
    status bar goes red and the last good board stays up)."""

    def __init__(self) -> None:
        self.attempts = 0
        self.failures = 0
        self.last_error: Exception | None = None

    def attempt(self) -> None:
        self.attempts += 1

    def fail(self, exc: Exception) -> None:
        self.failures += 1
        self.last_error = exc

    def raise_if_all_failed(self, what: str) -> None:
        if self.attempts and self.failures == self.attempts:
            raise RuntimeError(
                f"every {what} fetch failed ({self.failures}/{self.attempts}); last: "
                f"{type(self.last_error).__name__}: {self.last_error}"
            ) from self.last_error


class BookieClient(ABC):
    name: str
    poll_interval_seconds: float
    # Minimum seconds between live per-match detail fetches for the SAME match on
    # the detail sheet. 0 (the default) = refetch on every sheet refresh, which
    # is what almost every bookie wants (one or a few requests per match). A
    # bookie whose detail fetch is a heavy fan-out (palmerbet fires ~40 per-market
    # calls) sets this higher so the detail route serves its still-recent cache
    # between refreshes instead of re-storming its rate limit -- see
    # web/app.py::_trigger_detail_fetch and DataStore.detail_ages.
    detail_refresh_min_seconds: float = 0.0
    # Racing: this book's own fast poll cadence near a jump (and just after),
    # kept even when nobody is viewing the board. None = the store's shared
    # tiers. Only a book whose near-jump poll is cheap should set it -- Betfair
    # does (web/racing_store.py::_poll_once), since its off/in-play state is
    # what dates the jump and the after-the-off record.
    racing_jump_poll_seconds: float | None = None
    # Racing: a flat poll cadence (while watched) for a book that tiers its own
    # per-race refreshes inside fetch_racing_board, repricing only the races
    # that are due each call (Ladbrokes). None = the store's board-level tiers.
    racing_poll_seconds: float | None = None
    # Racing: event ids of this book's races where it is the back leg of a live
    # arb, set by the store after every arb pass (RacingStore._alert_loop). A
    # book that tiers its own refreshes reprices these on every call however
    # far out they are, so an arb's back price is never one tier stale.
    racing_priority: frozenset[str] = frozenset()
    # Racing: a book whose prices are PUSHED (Betfair's stream) sets this
    # event whenever its board changed; the store's poller then rebuilds the
    # board right away instead of waiting out its interval -- at most once per
    # racing_wake_min_gap, so a burst of pushes costs one rebuild. A pushed
    # rebuild costs no request, which is why the poller skips its idle
    # slow-down while racing_push_live() says the push feed is up.
    racing_wake: threading.Event | None = None
    racing_wake_min_gap: float = 0.5

    def racing_push_live(self) -> bool:
        return False

    @abstractmethod
    def fetch_tennis_events(self) -> list[NormalizedEvent]:
        """Return current tennis events with markets. Raises on network/parse
        failure -- the poller is responsible for catching and reporting."""
        raise NotImplementedError

    @abstractmethod
    def fetch_match_props(self, event_id: str) -> list[PropCategory]:
        """Return every market this bookie currently offers for one match
        (event_id is this bookie's own NormalizedEvent.event_id). Raises on
        network/parse failure -- callers (the detail tab) are responsible
        for catching and reporting."""
        raise NotImplementedError

    def fetch_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        """One tick's worth of everything, in a single logical fetch: the
        moneyline overview (fetch_tennis_events) AND every match's full markets
        (fetch_all_props), returned together as (events, props_by_event_id).

        This is what the web DataStore drives *bulk* bookies through -- those
        that serve the whole board cheaply (they override fetch_all_props) --
        instead of a separate moneyline poll plus a rotating market scan. So a
        bulk book's whole board, moneyline and props alike, refreshes together
        every tick and its arbs are detected the instant the data lands, not
        when a rotation comes round.

        The default honestly composes the two existing calls (no worse than the
        old separate poll + scan). A bulk client whose moneyline and props come
        from the *same* underlying board response should override this to fetch
        that response once and build both sides from it -- which is what removes
        the redundant second download of the same bytes. props_by_event_id need
        not cover every event (a match with a moneyline but no extra markets is
        simply absent), the same contract as fetch_all_props."""
        events = self.fetch_tennis_events()
        return events, self.fetch_all_props([e.event_id for e in events])

    def fetch_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        """Every market for each of `event_ids`, keyed by event id -- the
        whole-board sweep the background arb scanner runs, as opposed to
        fetch_match_props' single open detail tab.

        The default is the honest one-request-per-match loop. Override it
        wherever the bookie can serve the whole board in far fewer calls
        than one per match: several here already download every market for
        every tennis event in the same request their fetch_tennis_events
        makes (Pinnacle's league-wide markets/straight, Polymarket's
        /events, TAB's per-tournament call, Kalshi's nested-markets
        listing), and Betfair's JSON-RPC takes a list of event ids. Without
        those overrides a sweep of a busy board is hundreds of requests
        every cycle, which is what gets an IP rate-limited.

        Contract for overrides: a failure fetching one *match* omits that
        key from the result (the scanner keeps the previous counts for it)
        rather than losing the whole sweep; a failure of the underlying
        bulk call itself propagates, so the scanner can report the bookie
        as failed instead of silently showing every match as arb-free.
        """
        results: dict[str, list[PropCategory]] = {}
        for event_id in event_ids:
            try:
                results[event_id] = self.fetch_match_props(event_id)
            except Exception:  # noqa: BLE001 -- one bad match must not lose the whole sweep
                continue
        return results

    # -- last-good detail standin (for per-match-built event boards) --------

    def _detail_or_last_good(
        self,
        key: str,
        fetch: Callable[[], dict],
        max_age_seconds: float = LAST_GOOD_DETAIL_SECONDS,
    ) -> dict | None:
        """Fetch one match's raw detail payload, falling back to its last-good
        payload when this fetch raises (see LAST_GOOD_DETAIL_SECONDS). Used by
        the bookies whose events board is built per-match (pointsbet/tab
        MLB/AFL/NRL) so a transient detail failure standins the previous odds
        rather than blanking the match off the overview.

        Returns None -- so the caller skips the match exactly as the old bare
        try/except `continue` did -- only when the fetch fails AND there's no
        fresh-enough standin. On success the payload is cached (keyed by this
        bookie's own event id) and returned.

        Thread notes: the standin cache lives on the client instance, and
        web/app.py::get_store builds a SEPARATE client instance per sport, so
        tennis and MLB never share one; within a store, a bulk bookie's board is
        fetched by a single _BulkFetcher thread, the only caller here. The lock
        is kept anyway (cheap, and matches the per-client cache convention the
        rate-limited clients already follow)."""
        cache: dict[str, tuple[dict, float]] = self.__dict__.setdefault("_last_good_detail", {})
        lock: threading.Lock = self.__dict__.setdefault("_last_good_detail_lock", threading.Lock())
        try:
            detail = fetch()
        except Exception:  # noqa: BLE001 -- reported by the caller; here we just try the standin
            with lock:
                entry = cache.get(key)
                if entry is not None and time.monotonic() - entry[1] > max_age_seconds:
                    del cache[key]  # too old to keep standing in
                    entry = None
            return entry[0] if entry is not None else None
        with lock:
            cache[key] = (detail, time.monotonic())
        return detail

    def _prune_last_good_detail(self, live_keys: set[str]) -> None:
        """Drop standin detail payloads for matches no longer in the listing,
        so the cache can't grow unbounded as fixtures roll off (a PointsBet
        event body alone is ~100KB). Called at the end of a per-match-built
        board fetch with the event ids the listing actually returned this
        tick; a match still listed but whose detail failed this tick is in
        `live_keys` and so keeps its standin, while a genuinely delisted one is
        dropped. Cheap no-op until the standin cache has actually been used."""
        cache = self.__dict__.get("_last_good_detail")
        if not cache:
            return
        with self.__dict__["_last_good_detail_lock"]:
            for key in [k for k in cache if k not in live_keys]:
                del cache[key]

    def match_url(self, event: NormalizedEvent) -> str | None:
        """A deep link to this match on the bookie's own site, if one can
        be built reliably. None (the default) means "no verified link" --
        callers must treat that as absent, not render a guessed URL. Only
        override this once you've actually confirmed the URL pattern
        against real pages; a wrong link is worse than none. Sport-specific
        URL templates (see e.g. betr.py) branch on event.sport internally --
        the signature doesn't need to change per sport."""
        return None

    def race_url(self, race: RaceEvent) -> str | None:
        """This race's page on the bookie's own website -- where the user
        places the bet (the arb overlay's Shift+Tab opens it). Same rule as
        match_url: None unless the pattern has been confirmed against the
        live site for every code the book carries (see the "race page" note in
        docs/{book}_racing.txt). The default reads RaceEvent.page_url, for the
        books that have to build it at fetch time."""
        return race.page_url

    # -- MLB (optional -- override only what this bookie actually carries) --

    def fetch_mlb_events(self) -> list[NormalizedEvent]:
        """Return current MLB events with markets. Same contract as
        fetch_tennis_events (decimal odds, raises on network/parse failure).
        The default raises NotImplementedError -- a bookie that doesn't
        (yet) have MLB support simply never overrides this, and
        web/datastore.py's capability check (_supports_mlb) never calls it,
        so this default is never actually reached in normal operation; it
        exists only to make an accidental call from anywhere else fail
        loudly rather than silently return an empty board."""
        raise NotImplementedError(f"{self.name} has no MLB support")

    def fetch_mlb_match_props(self, event_id: str) -> list[PropCategory]:
        """MLB twin of fetch_match_props -- every market this bookie
        currently offers for one MLB match. Same contract and same "not
        implemented means never called" note as fetch_mlb_events."""
        raise NotImplementedError(f"{self.name} has no MLB support")

    def fetch_mlb_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        """MLB twin of fetch_board. The default honestly composes
        fetch_mlb_events + fetch_mlb_all_props, same as fetch_board does for
        tennis; override together with fetch_mlb_all_props if this bookie's
        MLB moneyline and props share one underlying response."""
        events = self.fetch_mlb_events()
        return events, self.fetch_mlb_all_props([e.event_id for e in events])

    def fetch_mlb_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        """MLB twin of fetch_all_props -- same one-request-per-match default
        and the same override contract (a failure fetching one match omits
        that key; a failure of the bulk call itself propagates)."""
        results: dict[str, list[PropCategory]] = {}
        for event_id in event_ids:
            try:
                results[event_id] = self.fetch_mlb_match_props(event_id)
            except Exception:  # noqa: BLE001 -- one bad match must not lose the whole sweep
                continue
        return results

    # -- AFL (Australian rules) -- same additive-override shape as MLB above.
    # Polymarket and Kalshi carry no AFL, so they simply never override these
    # and supports_afl() filters them out of the AFL DataStore's workers.

    def fetch_afl_events(self) -> list[NormalizedEvent]:
        """AFL twin of fetch_mlb_events (decimal odds, raises on failure).
        Default raises so an accidental call from outside the capability
        check fails loudly rather than returning an empty board."""
        raise NotImplementedError(f"{self.name} has no AFL support")

    def fetch_afl_match_props(self, event_id: str) -> list[PropCategory]:
        """AFL twin of fetch_mlb_match_props."""
        raise NotImplementedError(f"{self.name} has no AFL support")

    def fetch_afl_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        """AFL twin of fetch_mlb_board -- default composes events + all_props."""
        events = self.fetch_afl_events()
        return events, self.fetch_afl_all_props([e.event_id for e in events])

    def fetch_afl_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        """AFL twin of fetch_mlb_all_props -- same per-match omit-on-failure
        default and bulk-propagation contract."""
        results: dict[str, list[PropCategory]] = {}
        for event_id in event_ids:
            try:
                results[event_id] = self.fetch_afl_match_props(event_id)
            except Exception:  # noqa: BLE001 -- one bad match must not lose the whole sweep
                continue
        return results

    # -- NRL (rugby league) -- same additive-override shape. NRL is the
    # Australian rugby-league competition; a bookie that also lists Super
    # League etc. filters to its own NRL slate inside its client, the way
    # Sportsbet's MLB path filters baseball to "Major League Baseball".

    def fetch_nrl_events(self) -> list[NormalizedEvent]:
        """NRL twin of fetch_mlb_events."""
        raise NotImplementedError(f"{self.name} has no NRL support")

    def fetch_nrl_match_props(self, event_id: str) -> list[PropCategory]:
        """NRL twin of fetch_mlb_match_props."""
        raise NotImplementedError(f"{self.name} has no NRL support")

    def fetch_nrl_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        """NRL twin of fetch_mlb_board."""
        events = self.fetch_nrl_events()
        return events, self.fetch_nrl_all_props([e.event_id for e in events])

    def fetch_nrl_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        """NRL twin of fetch_mlb_all_props."""
        results: dict[str, list[PropCategory]] = {}
        for event_id in event_ids:
            try:
                results[event_id] = self.fetch_nrl_match_props(event_id)
            except Exception:  # noqa: BLE001 -- one bad match must not lose the whole sweep
                continue
        return results

    # -- NFL (American football) -- same additive-override shape. NFL is the
    # US National Football League; a bookie that also lists College Football,
    # CFL, preseason etc. filters to its own NFL slate inside its client, the
    # way Sportsbet's MLB path filters baseball to "Major League Baseball" and
    # its NFL path filters American football to the "NFL"/"NFL Preseason
    # Matches" competitions.

    def fetch_nfl_events(self) -> list[NormalizedEvent]:
        """NFL twin of fetch_mlb_events."""
        raise NotImplementedError(f"{self.name} has no NFL support")

    def fetch_nfl_match_props(self, event_id: str) -> list[PropCategory]:
        """NFL twin of fetch_mlb_match_props."""
        raise NotImplementedError(f"{self.name} has no NFL support")

    def fetch_nfl_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        """NFL twin of fetch_mlb_board."""
        events = self.fetch_nfl_events()
        return events, self.fetch_nfl_all_props([e.event_id for e in events])

    def fetch_nfl_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        """NFL twin of fetch_mlb_all_props."""
        results: dict[str, list[PropCategory]] = {}
        for event_id in event_ids:
            try:
                results[event_id] = self.fetch_nfl_match_props(event_id)
            except Exception:  # noqa: BLE001 -- one bad match must not lose the whole sweep
                continue
        return results

    # -- NBA (basketball) -- same additive-override shape as NFL. A bookie that
    # also lists WNBA/NCAAB/NBL/EuroLeague etc. filters to its own NBA slate
    # inside its client. Only the whole-game moneyline / point spread / total
    # are mapped to shared keys (match_winner / nba_line / nba_total_points);
    # everything else stays namespaced until hand-verified.

    def fetch_nba_events(self) -> list[NormalizedEvent]:
        """NBA twin of fetch_mlb_events."""
        raise NotImplementedError(f"{self.name} has no NBA support")

    def fetch_nba_match_props(self, event_id: str) -> list[PropCategory]:
        """NBA twin of fetch_mlb_match_props."""
        raise NotImplementedError(f"{self.name} has no NBA support")

    def fetch_nba_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        """NBA twin of fetch_mlb_board."""
        events = self.fetch_nba_events()
        return events, self.fetch_nba_all_props([e.event_id for e in events])

    def fetch_nba_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        """NBA twin of fetch_mlb_all_props."""
        results: dict[str, list[PropCategory]] = {}
        for event_id in event_ids:
            try:
                results[event_id] = self.fetch_nba_match_props(event_id)
            except Exception:  # noqa: BLE001 -- one bad match must not lose the whole sweep
                continue
        return results

    # -- College (NCAA) -- ncaab = Division I men's basketball, ncaaf = FBS +
    # FCS football. Same additive-override shape. A book's college slate is
    # usually its NBA/NFL slate's sibling competition with the same market
    # names, so most clients implement these by running their NBA (ncaab) or
    # NFL (ncaaf) path against the college competition; each client's own
    # filter excludes women's basketball, D2/NAIA and futures. Team identity
    # is the school (us_teams' college rules).

    def fetch_ncaab_events(self) -> list[NormalizedEvent]:
        """NCAAB twin of fetch_nba_events."""
        raise NotImplementedError(f"{self.name} has no NCAAB support")

    def fetch_ncaab_match_props(self, event_id: str) -> list[PropCategory]:
        raise NotImplementedError(f"{self.name} has no NCAAB support")

    def fetch_ncaab_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        events = self.fetch_ncaab_events()
        return events, self.fetch_ncaab_all_props([e.event_id for e in events])

    def fetch_ncaab_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        results: dict[str, list[PropCategory]] = {}
        for event_id in event_ids:
            try:
                results[event_id] = self.fetch_ncaab_match_props(event_id)
            except Exception:  # noqa: BLE001 -- one bad match must not lose the whole sweep
                continue
        return results

    def fetch_ncaaf_events(self) -> list[NormalizedEvent]:
        """NCAAF twin of fetch_nfl_events."""
        raise NotImplementedError(f"{self.name} has no NCAAF support")

    def fetch_ncaaf_match_props(self, event_id: str) -> list[PropCategory]:
        raise NotImplementedError(f"{self.name} has no NCAAF support")

    def fetch_ncaaf_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        events = self.fetch_ncaaf_events()
        return events, self.fetch_ncaaf_all_props([e.event_id for e in events])

    def fetch_ncaaf_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        results: dict[str, list[PropCategory]] = {}
        for event_id in event_ids:
            try:
                results[event_id] = self.fetch_ncaaf_match_props(event_id)
            except Exception:  # noqa: BLE001 -- one bad match must not lose the whole sweep
                continue
        return results

    # -- Horse racing (thoroughbred) -- a DIFFERENT shape from the other
    # sports. Racing is an N-runner field, not a two-sided fixture, so a
    # racing-capable client returns RaceEvents (each carrying its whole field
    # of RaceRunners with win/place odds), NOT NormalizedEvents, and the racing
    # engine matches them with racing.match_races rather than the two-sided
    # matcher. There is only ONE method: a book's entire racing board (every
    # meeting's every race, with runners+prices) comes from one bulk feed --
    # there's no per-match detail tab to fetch, since a race's full field is
    # already on the board. Offshore books (polymarket/kalshi/pinnacle) carry
    # no AU racing and simply never override this.

    def fetch_racing_board(self) -> list[RaceEvent]:
        """Return every thoroughbred race this bookie currently lists, each
        with its full field of runners and their decimal win/place odds.
        Raises on network/parse failure -- the racing engine catches and
        reports per bookie, exactly like the other sports' pollers. The
        default raises NotImplementedError; a bookie with no racing support
        never overrides it and supports_racing() filters it out of the racing
        engine's workers."""
        raise NotImplementedError(f"{self.name} has no racing support")

    # Two optional racing extras, both only meaningful for a TOTE (TAB is the
    # one that serves them): live exotic approximates for the race sheet's
    # Exotics panel, and official results/dividends for the racing history.
    # Neither runs on the board poll -- exotics are fetched on demand while a
    # race sheet is open, results by the history recorder after the jump.

    def fetch_racing_exotics(self, race: RaceEvent) -> list[ExoticApproximates]:
        """Live approximate dividends for `race`'s two-runner exotic pools
        (quinella/exacta/duet), read off the pools this book reported on the
        RaceEvent. Default: not supported."""
        raise NotImplementedError(f"{self.name} has no racing exotics")

    def fetch_racing_results(self, wanted: set[str]) -> list[RaceResult]:
        """Official results (+ dividends) for the races whose racing.race_key
        is in `wanted` and that have been run. Races not yet resulted are simply
        absent. Default: not supported."""
        raise NotImplementedError(f"{self.name} has no racing results")

    def fetch_racing_bsp(self, wanted: set[str]) -> dict[str, dict[str, dict[int, float]]]:
        """Final exchange Starting Prices for the races whose racing.race_key is
        in `wanted`: {race key: {"win": {number: price}, "place": {...}}}, only
        for races whose markets have settled (so the prices are final). Default: not supported (Betfair
        is the one book with a BSP)."""
        raise NotImplementedError(f"{self.name} has no starting price")

    def fetch_racing_form(self, detail_url: str, number: int, race_type: str) -> RunnerForm | None:
        """Runner `number`'s form (career summary + past starts) for the race at
        `detail_url` (a RaceEvent.detail_url this book set). None when the book
        has no form for that runner. Default: not supported."""
        raise NotImplementedError(f"{self.name} has no racing form")


def supports_racing_form(client: BookieClient) -> bool:
    return type(client).fetch_racing_form is not BookieClient.fetch_racing_form


def supports_racing(client: BookieClient) -> bool:
    """Whether `client` actually overrides fetch_racing_board (real racing
    support). Same override test as supports_mlb."""
    return type(client).fetch_racing_board is not BookieClient.fetch_racing_board


def supports_racing_exotics(client: BookieClient) -> bool:
    return type(client).fetch_racing_exotics is not BookieClient.fetch_racing_exotics


def supports_racing_results(client: BookieClient) -> bool:
    return type(client).fetch_racing_results is not BookieClient.fetch_racing_results


def supports_racing_bsp(client: BookieClient) -> bool:
    return type(client).fetch_racing_bsp is not BookieClient.fetch_racing_bsp


def supports_mlb(client: BookieClient) -> bool:
    """Whether `client` actually overrides fetch_mlb_events -- i.e. this
    bookie has real MLB support, as opposed to inheriting BookieClient's
    NotImplementedError default. Same "does it override the base default"
    test web/datastore.py already uses for _is_bulk_client (fetch_all_props),
    applied to the sport-capability methods instead of the bulk-fetch ones."""
    return type(client).fetch_mlb_events is not BookieClient.fetch_mlb_events


def supports_afl(client: BookieClient) -> bool:
    """Whether `client` actually overrides fetch_afl_events (real AFL
    support). Same override test as supports_mlb."""
    return type(client).fetch_afl_events is not BookieClient.fetch_afl_events


def supports_nrl(client: BookieClient) -> bool:
    """Whether `client` actually overrides fetch_nrl_events (real NRL
    support). Same override test as supports_mlb."""
    return type(client).fetch_nrl_events is not BookieClient.fetch_nrl_events


def supports_nfl(client: BookieClient) -> bool:
    """Whether `client` actually overrides fetch_nfl_events (real NFL
    support). Same override test as supports_mlb."""
    return type(client).fetch_nfl_events is not BookieClient.fetch_nfl_events


def supports_nba(client: BookieClient) -> bool:
    """Whether `client` actually overrides fetch_nba_events (real NBA
    support). Same override test as supports_mlb."""
    return type(client).fetch_nba_events is not BookieClient.fetch_nba_events


def supports_ncaab(client: BookieClient) -> bool:
    return type(client).fetch_ncaab_events is not BookieClient.fetch_ncaab_events


def supports_ncaaf(client: BookieClient) -> bool:
    return type(client).fetch_ncaaf_events is not BookieClient.fetch_ncaaf_events


def supports_sport(client: BookieClient, sport: str) -> bool:
    """Whether `client` really implements `sport` (tennis: always)."""
    if sport == "tennis":
        return True
    return getattr(type(client), f"fetch_{sport}_events") is not getattr(BookieClient, f"fetch_{sport}_events")

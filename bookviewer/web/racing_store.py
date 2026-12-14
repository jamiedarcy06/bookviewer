"""Background engine behind the Racing screens.

Deliberately a SEPARATE, leaner engine from web/datastore.py rather than a
racing mode bolted onto it. DataStore is built entirely around the two-sided
NormalizedEvent + match_events + moneyline/arb-count pipeline; racing is an
N-runner field matched by racing.match_races and dutched with racing's own
arb. Threading racing through DataStore would mean generalising that verified
two-sided machinery and risking every existing sport for no gain -- so racing
gets its own store, and DataStore is untouched.

History: when given a RacingHistory, every successful board poll is written
to it (changed prices only), a recorder thread logs each matched race and every
arb on the board, a results thread asks the tote (TAB) for placings and
dividends once races have run, and a BSP thread asks Betfair for each race's
actual Starting Prices once its markets settle -- see racing_history.py.
Because history is only as good as the polling behind it, an unwatched store
no longer stops polling: it drops to POLL_IDLE_SECONDS instead, so the record
keeps filling while nobody has the Racing screen open -- and within
NEAR_JUMP_WINDOW of a jump it doesn't slow down at all.

Racing is also operationally simpler, which is why this is short: every
racing book serves its whole imminent board (all meetings' fields + prices)
from ONE bulk fetch (BookieClient.fetch_racing_board), so there's no separate
moneyline poll vs market scan and no per-match detail tab. One poller thread
per book refreshes that book's board on an interval; matching + dutching are
cheap (a few dozen races) and run on demand when a screen asks, so there's no
coordinator thread to keep in sync either. Workers write raw per-book race
lists under a lock; readers copy the reference out and match/format outside
the lock, the same discipline DataStore uses.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from ..bookies import ALL_CLIENTS
from ..bookies.base import (
    BookieClient,
    supports_racing,
    supports_racing_exotics,
    supports_racing_bsp,
    supports_racing_form,
    supports_racing_results,
)
from ..models import ExoticApproximates, RaceEvent, RunnerForm
from ..notify import AlertTracker
from ..notify import closed_unexplained as notify_closed_unexplained
from ..notify import enabled as notify_enabled
from ..notify import set_change as set_alert_change
from ..racing import (
    RACING_JUMP_GRACE,
    RACING_POST_OFF_KEEP,
    RACING_UNREPORTED_GRACE,
    RaceGroup,
    is_au_race,
    match_races,
    race_key,
    suspect_splits,
)
from ..racing_history import RacingHistory, live_arbs
from ..request_log import reason as request_reason

_log = logging.getLogger(__name__)

# How often each book's board is refreshed while the screen is being viewed,
# TIERED by how imminent that book's soonest race is. Racing odds move fast in
# the minutes before a jump and barely at all hours out, so a flat interval is
# the wrong trade either way -- too slow near the off (stale prices, the "odds
# out of date" complaint) or wastefully fast when nothing's near. A whole-board
# fetch is one bulk call per book (it can't be narrowed to just the imminent
# race), so the only lever is cadence: poll hard only while a race is close.
#   <= NEAR_JUMP_WINDOW to the off  -> POLL_FAST_SECONDS
#   <= SOON_JUMP_WINDOW             -> POLL_MID_SECONDS
#   otherwise                       -> POLL_SLOW_SECONDS
POLL_FAST_SECONDS = 5.0
POLL_MID_SECONDS = 10.0
POLL_SLOW_SECONDS = 20.0
# Five minutes, not three, since 2026-10-17: the arb log showed the arbs worth
# having cluster in the last couple of minutes, so the fast tier now covers the
# whole run-in (racing_history.HOT_JUMP ticks every change in the same window).
NEAR_JUMP_WINDOW = timedelta(minutes=5)
SOON_JUMP_WINDOW = timedelta(minutes=10)
# After this long with nobody viewing the Racing screen, pollers drop to the
# slow POLL_IDLE_SECONDS cadence -- an unwatched Racing tab shouldn't hammer
# every book at near-jump speed, but the history (racing_history.py) still needs
# the board refreshed to record prices, arbs and closing odds. The arb overlay
# polling /api/alerts counts as viewing while alerts are on (web/app.py), since
# its cards are only as fresh as the board behind them.
IDLE_SUSPEND_SECONDS = 180.0
POLL_IDLE_SECONDS = 60.0
# Desktop arb alerts are checked the moment a book's poll lands with changed
# prices (_alert_loop, woken by _board_changed), not on the recorder's 10s
# cadence: a full re-match + arb pass is ~20ms, so polls arriving together are
# folded into one check at most every ALERT_MIN_GAP_SECONDS, and with no poll
# change it still re-checks every ALERT_FALLBACK_SECONDS.
ALERT_MIN_GAP_SECONDS = 0.5
ALERT_FALLBACK_SECONDS = 10.0
# How often the recorder logs the matched board (races + live arbs) to history,
# and how often the results sweep asks the tote for newly run races.
HISTORY_RECORD_SECONDS = 10.0
RESULTS_SWEEP_SECONDS = 120.0
# How often the BSP sweep asks Betfair for just-run races' Starting Prices
# (recorded once each race's markets settle, several minutes after the off).
BSP_SWEEP_SECONDS = 60.0
# An hourly one-line health summary in the log (per-book state + history size),
# so a multi-day unattended run can be checked from web.log alone.
HEARTBEAT_SECONDS = 3600.0
# A failing book logs its full traceback on the first failure of a streak, then
# a one-line reminder every this-many consecutive failures -- a book that's down
# overnight would otherwise write a traceback every few seconds.
FAILURE_LOG_EVERY = 60
# How long one race's exotic approximates are reused before re-fetching -- the
# race sheet polls every few seconds, and each fetch is a call per pool.
EXOTICS_CACHE_SECONDS = 20.0
# A runner's form (past starts) doesn't change during a race day; one fetch per
# horse per this long serves every view of its page.
FORM_CACHE_SECONDS = 600.0


def _on_board(
    race: RaceEvent, off_since: dict[str, datetime], now: datetime, reported: set[str] | None = None
) -> bool:
    """Whether a race still belongs on the board: until RACING_POST_OFF_KEEP
    after it actually went off (off_since, from Betfair), never past
    RACING_JUMP_GRACE after its scheduled time, and -- when no book currently
    reports its off state (`reported`: keys some book lists with RaceEvent.off
    set) -- only RACING_UNREPORTED_GRACE past it, since nothing can tell a late
    race from a gone one then. A late race Betfair still shows open stays."""
    if race.start_time is None:
        return True
    if race.start_time < now - RACING_JUMP_GRACE:
        return False
    key = race_key(race)
    went = off_since.get(key)
    if went is not None:
        return now - went <= RACING_POST_OFF_KEEP
    if reported is not None and key not in reported:
        return race.start_time >= now - RACING_UNREPORTED_GRACE
    return True


def _near_jump(
    races: list[RaceEvent], off_since: dict[str, datetime], now: datetime, reported: set[str] | None = None
) -> timedelta | None:
    """Time to the soonest race still to be watched closely -- not yet off
    (a late one counts as due now), or off within RACING_POST_OFF_KEEP (zero:
    keep polling hard to record what books do after the jump). None when the
    board has nothing on it."""
    deltas = [
        max(r.start_time - now, timedelta(0))
        for r in races
        if r.start_time is not None and _on_board(r, off_since, now, reported)
    ]
    return min(deltas) if deltas else None


def _poll_interval(
    races: list[RaceEvent],
    off_since: dict[str, datetime] | None = None,
    now: datetime | None = None,
    fast: float = POLL_FAST_SECONDS,
    reported: set[str] | None = None,
) -> float:
    """How long this book should wait before its next board fetch, from how soon
    its nearest race-to-watch jumps (see the tier constants and _near_jump): a
    late race that hasn't gone yet, or one that went off within
    RACING_POST_OFF_KEEP, keeps the fast cadence. `fast` is the book's own fast
    tier (BookieClient.racing_jump_poll_seconds). No race at all -> slow."""
    now = now or datetime.now(timezone.utc)
    delta = _near_jump(races, off_since or {}, now, reported)
    if delta is None:
        return POLL_SLOW_SECONDS
    if delta <= NEAR_JUMP_WINDOW:
        return fast
    if delta <= SOON_JUMP_WINDOW:
        return POLL_MID_SECONDS
    return POLL_SLOW_SECONDS


@dataclass
class BookieRacingStatus:
    """Last known health of one book's racing poller, for the status bar."""

    ok: bool = False
    races: int = 0
    error: str | None = None
    last_ok_monotonic: float | None = None
    # The successful poll before that -- last minus this is the book's current
    # poll interval, the resolution of an arb's open/close time (arb_spells).
    prev_ok_monotonic: float | None = None


@dataclass
class _BookState:
    races: list[RaceEvent] = field(default_factory=list)
    status: BookieRacingStatus = field(default_factory=BookieRacingStatus)
    failures: int = 0  # consecutive failed fetches (for log throttling)


class RacingStore:
    def __init__(
        self, clients: list[BookieClient] | None = None, history: RacingHistory | None = None
    ) -> None:
        source = clients if clients is not None else [cls() for cls in ALL_CLIENTS]
        self._clients = [c for c in source if supports_racing(c)]
        self._lock = threading.Lock()
        self._state: dict[str, _BookState] = {c.name: _BookState() for c in self._clients}
        self._threads: list[threading.Thread] = []
        self._stop = threading.Event()
        self._last_touch = time.monotonic()
        self._started = False
        self.history = history
        # Which arbs were live at the last alert check, so only new ones toast;
        # _board_changed wakes _alert_loop the moment a poll changes a board.
        self._alerts = AlertTracker("racing")
        # Each live arb's back book at the last alert pass, kept on a price
        # tie (racing_history.group_arbs' `prefer`).
        self._arb_back_books: dict[tuple[str, int, str], str] = {}
        self._board_changed = threading.Event()
        # race key -> (monotonic fetched-at, approximates) for exotics_for
        self._exotics_cache: dict[str, tuple[float, list[ExoticApproximates]]] = {}
        self._exotics_lock = threading.Lock()
        # (detail_url, number) -> (monotonic fetched-at, form) for form_for
        self._form_cache: dict[tuple[str, int], tuple[float, RunnerForm | None]] = {}
        # race key -> when a book reporting it (Betfair) first saw it off, for
        # the board's lifetime and cadence (_on_board / _near_jump). Cleared if
        # the race reopens (a pre-race suspension); kept apart from the board
        # so it survives the race leaving that book's listing.
        self._off_since: dict[str, datetime] = {}

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        for client in self._clients:
            t = threading.Thread(
                target=self._poll_loop, args=(client,), name=f"racing-{client.name}", daemon=True
            )
            t.start()
            self._threads.append(t)
        if self.history is not None:
            for target, name in (
                (self._record_loop, "racing-history"),
                (self._results_loop, "racing-results"),
                (self._bsp_loop, "racing-bsp"),
            ):
                t = threading.Thread(target=target, name=name, daemon=True)
                t.start()
                self._threads.append(t)
        t = threading.Thread(target=self._alert_loop, name="racing-alerts", daemon=True)
        t.start()
        self._threads.append(t)

    def touch(self) -> None:
        with self._lock:
            self._last_touch = time.monotonic()

    def _idle(self) -> bool:
        with self._lock:
            return time.monotonic() - self._last_touch > IDLE_SUSPEND_SECONDS

    def stop(self) -> None:
        self._stop.set()

    def _poll_loop(self, client: BookieClient) -> None:
        # Stagger startup a touch so N books don't all fire at once.
        self._stop.wait(0.1 * self._clients.index(client))
        last_fetch = 0.0
        while not self._stop.is_set():
            try:
                last_fetch = self._poll_once(client, last_fetch)
            except Exception:  # noqa: BLE001 -- a poller thread must never die
                _log.exception("racing %s poller: unexpected error (continuing)", client.name)
                self._stop.wait(10.0)

    def _poll_once(self, client: BookieClient, last_fetch: float) -> float:
        """One iteration of a book's poll loop; returns the new last-fetch time."""
        # Unwatched: keep polling, but only every POLL_IDLE_SECONDS (for the
        # history), checking back often so a returning viewer gets the fast
        # cadence straight away rather than after a full idle wait -- except
        # inside NEAR_JUMP_WINDOW of a jump, where every book keeps its watched
        # cadence anyway: the run-in is what the history is for (arb spells,
        # every-change ticks), so it is recorded at full rate watched or not.
        # (Betfair's own racing_jump_poll_seconds is its watched fast tier.)
        jump_poll = getattr(client, "racing_jump_poll_seconds", None)
        with self._lock:
            board = list(self._state[client.name].races)
            off_since = dict(self._off_since)
            reported = self._reported_locked()
        near = _near_jump(board, off_since, datetime.now(timezone.utc), reported)
        keep_fast = near is not None and near <= NEAR_JUMP_WINDOW
        # A pushed board (Betfair's stream) costs no request to rebuild, so it
        # isn't slowed down while unwatched -- the history gets every push.
        push_live = getattr(client, "racing_push_live", None)
        if keep_fast or (push_live is not None and push_live()):
            pass
        elif self._idle() and time.monotonic() - last_fetch < POLL_IDLE_SECONDS:
            self._stop.wait(2.0)
            return last_fetch
        last_fetch = time.monotonic()
        try:
            with request_reason("racing board", client.name):
                races = client.fetch_racing_board()
            # Belt-and-suspenders: never show international races (the user's
            # rule). Each client already filters to AU, so this only bites a
            # future regression -- an international race that slipped a book's
            # own filter is dropped here before it can reach the board.
            races = [ev for ev in races if is_au_race(ev.country)]
            now = datetime.now(timezone.utc)
            with self._lock:
                for ev in races:
                    if ev.off is True:
                        self._off_since.setdefault(race_key(ev), now)
                    elif ev.off is False:
                        self._off_since.pop(race_key(ev), None)
                for k in [k for k, t in self._off_since.items() if now - t > timedelta(hours=1)]:
                    del self._off_since[k]
                st = self._state[client.name]
                if st.failures:
                    _log.info("racing %s recovered after %d failed fetches", client.name, st.failures)
                st.failures = 0
                changed = races != st.races
                st.races = races
                st.status = BookieRacingStatus(
                    ok=True, races=len(races), error=None, last_ok_monotonic=time.monotonic(),
                    prev_ok_monotonic=st.status.last_ok_monotonic,
                )
            # History BEFORE waking the arb check: a spell's stale-quote
            # evidence (when each side last moved) is read off the history's
            # cache, which must already hold this poll's prices.
            if self.history is not None:
                try:
                    self.history.record_board(client.name, races)
                except Exception:  # noqa: BLE001 -- history must never break the board
                    _log.warning("racing history: recording %s failed", client.name, exc_info=True)
                drain = getattr(client, "drain_racing_stream", None)
                if drain is not None:
                    try:
                        self.history.record_betfair_stream(drain())
                    except Exception:  # noqa: BLE001
                        _log.warning("racing history: recording %s stream events failed", client.name, exc_info=True)
            if changed:
                self._board_changed.set()
        except Exception as exc:  # noqa: BLE001 -- one book failing must not kill its poller
            with self._lock:
                st = self._state[client.name]
                st.failures += 1
                failures = st.failures
            if failures == 1:
                _log.warning("racing %s board fetch failed: %s", client.name, exc, exc_info=True)
            elif failures % FAILURE_LOG_EVERY == 0:
                _log.warning("racing %s still failing (%d in a row): %s", client.name, failures, exc)
            with self._lock:
                st = self._state[client.name]
                st.status = BookieRacingStatus(
                    ok=False, races=len(st.races), error=str(exc) or type(exc).__name__,
                    last_ok_monotonic=st.status.last_ok_monotonic,
                    prev_ok_monotonic=st.status.prev_ok_monotonic,
                )
                # Keep the last-good races standing (don't blank the book on a
                # transient failure) -- they age out only when the book is
                # genuinely gone, same principle as the sports side.
        # Cadence tiers on the book's CURRENT board (fresh on success, the
        # last-good races on failure), so a book near a jump keeps polling
        # fast even while it's transiently erroring.
        # A book that tiers its own per-race refreshes (racing_poll_seconds)
        # is just called on its flat cadence instead.
        flat = getattr(client, "racing_poll_seconds", None)
        if flat is not None:
            self._wait_next(client, last_fetch, flat)
            return last_fetch
        with self._lock:
            current = list(self._state[client.name].races)
            off_since = dict(self._off_since)
            reported = self._reported_locked()
        self._wait_next(
            client, last_fetch,
            _poll_interval(current, off_since, fast=jump_poll or POLL_FAST_SECONDS, reported=reported),
        )
        return last_fetch

    def _wait_next(self, client: BookieClient, last_fetch: float, interval: float) -> None:
        """Sleep until the next board fetch is due -- or, for a pushed book
        (client.racing_wake), until its feed reports a change, then out to
        racing_wake_min_gap after the last fetch so a burst of pushes is one
        rebuild. The wake is cleared only after that gap, so the rebuild
        carries everything pushed during it."""
        wake = getattr(client, "racing_wake", None)
        if wake is None:
            self._stop.wait(interval)
            return
        deadline = last_fetch + interval
        while not self._stop.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            if wake.wait(min(remaining, 1.0)):
                self._stop.wait(max(0.0, last_fetch + getattr(client, "racing_wake_min_gap", 0.5) - time.monotonic()))
                wake.clear()
                return

    # -- reads -------------------------------------------------------------

    @property
    def client_names(self) -> list[str]:
        return [c.name for c in self._clients]

    def raw_snapshot(self) -> dict[str, list[RaceEvent]]:
        """Each book's current races, minus any that are done (_on_board: off
        for longer than RACING_POST_OFF_KEEP, or past RACING_JUMP_GRACE after
        their scheduled time) -- even if the book's last poll was hours ago: a
        failing book keeps its last-good board standing, and without this its
        jumped races (and their stale prices) would linger indefinitely."""
        now = datetime.now(timezone.utc)
        with self._lock:
            reported = self._reported_locked()
            return {
                name: [r for r in st.races if _on_board(r, self._off_since, now, reported)]
                for name, st in self._state.items()
            }

    def _reported_locked(self) -> set[str]:
        """Keys of races some book currently lists WITH an off state (Betfair),
        so _on_board knows which late races it can still tell apart from gone
        ones. Caller holds self._lock."""
        return {race_key(r) for st in self._state.values() for r in st.races if r.off is not None}

    def statuses(self) -> dict[str, BookieRacingStatus]:
        with self._lock:
            return {name: st.status for name, st in self._state.items()}

    def matched(self) -> list[RaceGroup]:
        """Every real-world race grouped across books, sorted by jump time.
        Includes singletons (one book only); callers wanting cross-book arb
        filter to len(group.bookies) >= 2."""
        snapshot = self.raw_snapshot()
        groups = match_races(snapshot)
        groups.sort(key=lambda g: g.representative().start_time)
        return groups

    def group_for(self, key: str) -> RaceGroup | None:
        for group in self.matched():
            if group.key == key:
                return group
        return None

    def exotics_for(self, group: RaceGroup) -> tuple[str | None, list[ExoticApproximates]]:
        """(source book, live exotic approximates) for a matched race, from the
        first book in it that serves them (TAB) -- fetched on demand and reused
        for EXOTICS_CACHE_SECONDS, so an open race sheet polling every few
        seconds costs one call per pool per window, not per poll. (None, []) when
        no book in the race carries exotics or the fetch fails."""
        for client in self._clients:
            race = group.races.get(client.name)
            if race is None or not race.pools or not supports_racing_exotics(client):
                continue
            with self._exotics_lock:
                cached = self._exotics_cache.get(group.key)
            if cached is not None and time.monotonic() - cached[0] < EXOTICS_CACHE_SECONDS:
                return client.name, cached[1]
            try:
                with request_reason("racing exotics", client.name):
                    approx = client.fetch_racing_exotics(race)
            except Exception as exc:  # noqa: BLE001 -- the panel just shows pools only
                _log.warning("racing exotics %s failed: %s", client.name, exc)
                approx = cached[1] if cached is not None else []
            with self._exotics_lock:
                self._exotics_cache[group.key] = (time.monotonic(), approx)
                if len(self._exotics_cache) > 200:  # races come and go; keep it small
                    oldest = sorted(self._exotics_cache.items(), key=lambda kv: kv[1][0])[:100]
                    for k, _ in oldest:
                        self._exotics_cache.pop(k, None)
            return client.name, approx
        return None, []

    def form_for(self, detail_url: str | None, number: int, race_type: str) -> RunnerForm | None:
        """A runner's form from the book that serves it (TAB), via the race's
        RaceEvent.detail_url -- fetched on demand for the horse page and cached
        FORM_CACHE_SECONDS. None when there's no handle, no form-capable book, or
        the fetch fails."""
        if not detail_url:
            return None
        key = (detail_url, int(number))
        with self._exotics_lock:
            cached = self._form_cache.get(key)
        if cached is not None and time.monotonic() - cached[0] < FORM_CACHE_SECONDS:
            return cached[1]
        source = next((c for c in self._clients if supports_racing_form(c)), None)
        if source is None:
            return None
        try:
            with request_reason("racing form", source.name):
                form = source.fetch_racing_form(detail_url, number, race_type)
        except Exception as exc:  # noqa: BLE001 -- the page just shows no form
            _log.warning("racing form %s failed: %s", source.name, exc)
            return cached[1] if cached is not None else None
        with self._exotics_lock:
            self._form_cache[key] = (time.monotonic(), form)
            if len(self._form_cache) > 500:
                for k, _ in sorted(self._form_cache.items(), key=lambda kv: kv[1][0])[:250]:
                    self._form_cache.pop(k, None)
        return form

    # -- history ------------------------------------------------------------

    def _record_loop(self) -> None:
        """Log the matched board (race metadata + every live arb) to history
        every HISTORY_RECORD_SECONDS. Board polls already wrote the prices. Also
        writes the hourly heartbeat and flags suspected venue-name splits."""
        last_beat = time.monotonic()
        warned_splits: set[tuple[str, str]] = set()
        while not self._stop.wait(HISTORY_RECORD_SECONDS):
            if time.monotonic() - last_beat >= HEARTBEAT_SECONDS:
                last_beat = time.monotonic()
                self._heartbeat()
            try:
                groups = match_races(self.raw_snapshot())
                # A race one book files under a different venue name than the
                # others (picklebet "Sandown" vs "Sandown Park") shows up as a
                # singleton with the same code/number/time/FIELD as a matched
                # race -- logged once per pair so the run can be audited.
                for single, other in suspect_splits(groups):
                    pair = (single.key, other.key)
                    if pair not in warned_splits:
                        warned_splits.add(pair)
                        _log.warning(
                            "racing: suspected venue split -- %s %r looks like %r (same field, number and "
                            "jump); add a racing._VENUE_ALIASES entry if confirmed",
                            next(iter(single.bookies)), single.representative().venue,
                            other.representative().venue,
                        )
                if groups:
                    self.history.record_groups(groups, book_ages=self._book_ages())
            except Exception:  # noqa: BLE001 -- keep recording through a bad cycle
                _log.warning("racing history: recording the board failed", exc_info=True)

    def _book_ages(self) -> dict[str, float]:
        """Seconds since each book's board last refreshed."""
        now = time.monotonic()
        return {
            name: now - st.last_ok_monotonic
            for name, st in self.statuses().items()
            if st.last_ok_monotonic is not None
        }

    def _attach_links(self, live: list[dict], groups: dict[str, RaceGroup]) -> None:
        """Give each live arb `links`: the race's page on the BACK book (its
        client's race_url()) -- what the overlay's Shift+Tab opens to place the
        bet. Only the back book, by the user's choice: the Betfair lay stays
        wherever they already have it open. Empty when the book has no
        verified URL or the race is no longer matched."""
        clients = {c.name: c for c in self._clients}
        for a in live:
            group = groups.get(a["race"])
            client = clients.get(a["back_book"])
            race = group.races.get(a["back_book"]) if group else None
            url = client.race_url(race) if client is not None and race is not None else None
            a["links"] = [url] if url else []

    def _poll_gaps(self) -> dict[str, float]:
        """Each book's current poll interval (seconds between its last two
        successful polls) -- how precisely an arb's open/close is timed."""
        return {
            name: st.last_ok_monotonic - st.prev_ok_monotonic
            for name, st in self.statuses().items()
            if st.last_ok_monotonic is not None and st.prev_ok_monotonic is not None
        }

    def _alert_loop(self) -> None:
        """The live-arb pass, run as soon as any book's poll changes its board:
        re-match and recompute every back/lay arb (the same
        racing_history.group_arbs the recorder stores). Feeds the history's
        arb spells (how long each arb stays open, timed to this pass rather
        than the 10s recorder) and, while alerts are on, the desktop alerts
        (notify.py) -- the green arbs that weren't live at the last check."""
        from .racing_render import arb_alerts, arb_close_change  # racing_render imports this module

        while not self._stop.is_set():
            self._board_changed.wait(ALERT_FALLBACK_SECONDS)
            if self._stop.is_set():
                break
            self._board_changed.clear()
            alerts_on = notify_enabled()
            if alerts_on or self.history is not None:
                try:
                    groups = match_races(self.raw_snapshot())
                    live = live_arbs(groups, self._book_ages(), prefer=self._arb_back_books)
                    self._arb_back_books = {(a["race"], a["number"], a["market"]): a["back_book"] for a in live}
                    self._set_racing_priority(live, groups)
                    if self.history is not None:
                        try:
                            self.history.record_arb_check(live, poll_gaps=self._poll_gaps(), groups=groups)
                        except Exception:  # noqa: BLE001 -- history must never stop the alerts
                            _log.warning("racing history: recording arb spells failed", exc_info=True)
                    if alerts_on:
                        by_key = {g.key: g for g in groups}
                        self._attach_links(live, by_key)
                        self._alerts.update(arb_alerts(live), "Racing")
                        ages = self._book_ages()
                        for card_id, key, detail in notify_closed_unexplained(self._alerts.source):
                            set_alert_change(card_id, arb_close_change(key, detail, by_key, ages))
                except Exception:  # noqa: BLE001 -- an alert must never kill the thread
                    _log.warning("racing arb alerts: check failed", exc_info=True)
            self._stop.wait(ALERT_MIN_GAP_SECONDS)
        if self.history is not None:
            try:
                self.history.flush_arb_spells()
            except Exception:  # noqa: BLE001
                _log.warning("racing history: flushing arb spells failed", exc_info=True)

    def _set_racing_priority(self, live: list[dict], groups: list[RaceGroup]) -> None:
        """Tell each book which of its races it is backing a live arb on
        (BookieClient.racing_priority), so a book that tiers its own refreshes
        (Ladbrokes) reprices those every call. Caught live 2026-10-17: an alert
        card showed Ladbrokes at 51 while its site said 46, the race ~20 min
        out and so on the 20s tier."""
        by_key = {g.key: g for g in groups}
        wanted: dict[str, set[str]] = {}
        for a in live:
            if a["market"] == "win_post_off":
                continue  # logged only, never a live arb
            group = by_key.get(a["race"])
            race = group.races.get(a["back_book"]) if group is not None else None
            if race is not None:
                wanted.setdefault(a["back_book"], set()).add(race.event_id)
        for client in self._clients:
            client.racing_priority = frozenset(wanted.get(client.name, ()))

    def _heartbeat(self) -> None:
        try:
            books = ", ".join(
                f"{n}={'ok' if st.ok else 'ERR'}:{st.races}" for n, st in sorted(self.statuses().items())
            )
            size = self.history.path.stat().st_size / 1e6 if self.history.path.exists() else 0.0
            _log.info("racing heartbeat: %s | history %.0f MB at %s", books, size, self.history.path)
            for client in self._clients:
                summary = getattr(client, "racing_stream_summary", None)
                line = summary() if summary is not None else None
                if line:
                    _log.info("racing heartbeat: %s stream %s", client.name, line)
        except Exception:  # noqa: BLE001
            _log.warning("racing heartbeat failed", exc_info=True)

    def _results_loop(self) -> None:
        """Every RESULTS_SWEEP_SECONDS, ask the results-capable book (TAB) for
        the placings/dividends of history races that have jumped."""
        sources = [c for c in self._clients if supports_racing_results(c)]
        if not sources:
            return
        self._stop.wait(15.0)  # let the boards land first
        while not self._stop.is_set():
            try:
                wanted = self.history.races_awaiting_result()
                if wanted:
                    with request_reason("racing results", sources[0].name):
                        results = sources[0].fetch_racing_results(wanted)
                    if results:
                        self.history.record_results(results)
            except Exception:  # noqa: BLE001 -- try again next sweep
                _log.warning("racing results sweep failed", exc_info=True)
            self._stop.wait(RESULTS_SWEEP_SECONDS)

    def _bsp_loop(self) -> None:
        """Every BSP_SWEEP_SECONDS, ask the BSP-capable book (Betfair) for the
        Starting Prices of history races that have jumped and have none yet.
        Costs no request while nothing's waiting on one the book has priced."""
        sources = [c for c in self._clients if supports_racing_bsp(c)]
        if not sources:
            return
        self._stop.wait(20.0)  # let the boards land first
        while not self._stop.is_set():
            try:
                wanted = self.history.races_awaiting_bsp()
                if wanted:
                    with request_reason("racing BSP", sources[0].name):
                        bsp = sources[0].fetch_racing_bsp(wanted)
                    if bsp:
                        self.history.record_bsp(bsp)
            except Exception:  # noqa: BLE001 -- try again next sweep
                _log.warning("racing BSP sweep failed", exc_info=True)
            self._stop.wait(BSP_SWEEP_SECONDS)

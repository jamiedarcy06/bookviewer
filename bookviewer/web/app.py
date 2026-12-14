"""Flask app: the two screens of the UI as web pages.

  GET /                 Overview grid (auto-refreshes via /api/overview)
  GET /api/overview     JSON board snapshot for the grid
  GET /match            One match's detail sheet (fills via /api/match)
  GET /api/match        JSON of every market for one match

The heavy lifting (polling, matching, sweeping, counting) runs in background
threads owned by a single DataStore; request handlers only read cached
snapshots or do an on-demand prop fetch for the opened match.
"""
from __future__ import annotations

import csv
import io
import json
import logging
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import Flask, Response, abort, jsonify, redirect, render_template, request, url_for

from .. import arb, arb_plan, bet_log, notify
from ..arb_scan import MONEYLINE_ALIGN_KEY, _removed_for_align_key
from ..bookies.bet365 import inbox as bet365_inbox
from ..bookies.goldenbet import inbox as goldenbet_inbox
from ..models import NormalizedEvent
from ..props import (
    PropCategory,
    build_outcome_rows,
    canonical_subject_names,
    format_price_number,
    label_for,
    moneyline_category_from_event,
)
from ..request_log import (
    RateLimited,
    capture_responses,
    reason as request_reason,
    recent_requests,
    request_stats,
)
from ..text_normalize import names_match
from ..us_player_props import normalize_categories as normalize_player_props
from . import book_api
from .datastore import DEFAULT_SCAN_HORIZON_HOURS, SUPPORTED_SPORTS, DataStore, match_props_method_name
from ..racing import align_runners as racing_align_runners
from ..racing_history import RETENTION_DAYS as RACING_HISTORY_DAYS
from ..racing_history import RacingHistory
from .. import ev as ev_mod
from ..ev import ladder_depth as ev_ladder_depth
from ..ev_history import TRACE_EV as EV_TRACE_EV
from ..ev_history import EvHistory, EvRecorder
from ..ev_results import ArchiveCache, ResultsFetcher, archive_db_path
from ..ev_results import bet_detail as ev_results_bet_detail
from .racing_render import (
    exotics_payload as racing_exotics_payload,
    arb_spell_rows,
    close_lag_rows,
    history_list_rows as racing_history_rows,
    history_arb_rows as racing_history_arb_rows,
    history_race_payload as racing_history_race,
    horse_payload as racing_horse_payload,
    detail_status_list as racing_detail_status_list,
    overview_rows as racing_overview_rows,
    race_detail as racing_race_detail,
    status_rows as racing_status_rows,
)
from .racing_store import RacingStore
from .render import (
    bookie_display_name,
    bookie_status,
    build_detail,
    detail_bookie_label,
    overview_rows,
)

_log = logging.getLogger(__name__)

DEFAULT_SPORT = "nba"
# Sports the +EV board scans (bookviewer/ev.py). NBA first: the priority.
EV_SPORTS = ("nba", "nfl", "ncaab", "ncaaf")

# One store per (process, sport). Created lazily so importing this module
# (e.g. for tests) doesn't spin up every bookie's network threads, and so a
# sport with nobody currently viewing it never starts polling at all.
#
# `_stores_lock` guards the lazy creation: opening a sport's page fires
# GET /?sport=X and GET /api/overview?sport=X almost simultaneously, and with
# the threaded dev server each runs on its own thread. Without the lock both
# can see `_stores.get(X) is None`, and each builds AND starts a full DataStore
# -- ~18 bookie poll/scan threads. The loser's store is dropped from the dict
# but its daemon threads keep polling forever, doubling that sport's network
# load (and pushing shared-by-name rate limits like PlayUp's toward 429 faster
# -- see request_log's cooldown, keyed by bookie name across every store).
_stores: dict[str, DataStore] = {}
_stores_lock = threading.Lock()
# Bookies every sport's DataStore leaves out (web.py::DISABLED_BOOKIES), set once
# at startup. Sport stores are created lazily by whichever request first needs
# them, so the set lives here rather than being threaded through each call.
_default_disabled: set[str] = set()


def set_disabled_bookies(names: set[str]) -> None:
    _default_disabled.clear()
    _default_disabled.update(names)


def get_store(sport: str = DEFAULT_SPORT, disabled: set[str] | None = None) -> DataStore:
    if sport not in SUPPORTED_SPORTS:
        raise ValueError(f"unknown sport {sport!r}")
    # Double-checked: the common case (store already exists) stays lock-free,
    # and only the one-time creation serializes so a racing request waits for
    # the winner's store rather than building a second, orphaned one.
    store = _stores.get(sport)
    if store is None:
        with _stores_lock:
            store = _stores.get(sport)
            if store is None:
                store = DataStore(sport=sport, disabled=disabled if disabled is not None else _default_disabled)
                store.start()
                _stores[sport] = store
    # Every route reaches its store through here, and every such call IS a live
    # request for this sport's board/detail -- so this is the one place that
    # marks the sport actively viewed, keeping its workers polling. A sport that
    # stops being requested falls idle and its workers suspend (see
    # DataStore.touch / IDLE_SUSPEND_SECONDS).
    store.touch()
    return store


# The +EV history (ev_history.py): one database + recorder thread per
# process, started by web.py after the US stores. Routes read it through
# get_ev_history(); None until started (e.g. under tests).
_ev_history: EvHistory | None = None
_ev_recorder: EvRecorder | None = None
_ev_results: ResultsFetcher | None = None
_ev_archive: ArchiveCache | None = None


def start_ev_recorder() -> EvHistory | None:
    global _ev_history, _ev_recorder
    if _ev_recorder is not None:
        return _ev_history
    try:
        _ev_history = EvHistory()
    except Exception:  # noqa: BLE001 -- the board must run even with the HDD missing
        _log.warning("ev history: couldn't open the database; not recording", exc_info=True)
        return None
    tape = None
    try:
        from ..ev_tape import EvTape

        tape = EvTape(_ev_history.path.with_name("ev_tape.sqlite3")
                      if not os.environ.get("BOOKVIEWER_EV_TAPE_DB") else None)
        from ..polymarket_ws import DepthProcess

        tape.depth_proc = DepthProcess(tape.path)  # Polymarket depth, its own process
    except Exception:  # noqa: BLE001 -- the history still records without it
        _log.warning("ev tape: couldn't open the database; not taping", exc_info=True)
    _ev_recorder = EvRecorder(_ev_history, lambda: [_stores[s] for s in EV_SPORTS if s in _stores], tape=tape)
    _ev_recorder.start()
    # Results for the archive (ev_results.py): ESPN finals + box scores of
    # every past game with a recorded spell, into the same database.
    global _ev_results, _ev_archive
    _ev_archive = ArchiveCache(archive_db_path(_ev_history.path))
    _ev_results = ResultsFetcher(_ev_history.path, on_stored=_ev_archive.warm)
    _ev_results.start()
    return _ev_history


def stop_ev_recorder(reason: str = "clean") -> None:
    """Flush and close the +EV recording (EvRecorder.shutdown): the
    history's buffered traced ticks, the REST depth buffer and the tape's
    run row. Called by /api/admin/shutdown (scripts/racing.ps1's restart and
    stop) and when web.py exits. Idempotent."""
    global _ev_recorder
    rec, _ev_recorder = _ev_recorder, None
    if rec is None:
        return
    _log.info("ev history: shutting down (%s)", reason)
    try:
        rec.shutdown(reason=reason)
    except Exception:  # noqa: BLE001 -- shutting down regardless
        _log.warning("ev history: shutdown failed", exc_info=True)


def get_ev_history() -> EvHistory | None:
    return _ev_history


_mock_bets = None
_mock_bets_lock = threading.Lock()


def get_mock_bets():
    """The mock-bet log (mock_bets.py), opened on first use next to the +EV
    history."""
    global _mock_bets
    with _mock_bets_lock:
        if _mock_bets is None:
            from ..mock_bets import MockBets, default_path

            _mock_bets = MockBets(default_path(_ev_history.path if _ev_history else None))
        return _mock_bets


def _requested_sport() -> str:
    """The ?sport= query param, defaulted and validated -- shared by every
    route below so an unrecognised value fails the same way everywhere
    rather than quietly starting a DataStore for a typo'd sport name."""
    sport = request.args.get("sport", DEFAULT_SPORT)
    if sport not in SUPPORTED_SPORTS:
        sport = DEFAULT_SPORT
    return sport


# Racing runs on its own engine (RacingStore), NOT a DataStore -- it's an
# N-runner field, not the two-sided grid (see racing_store.py). One instance
# per process, created and started lazily on first Racing request, guarded like
# the sport stores so two simultaneous racing requests can't build two engines.
_racing_store: RacingStore | None = None
_racing_store_lock = threading.Lock()


def get_racing_store() -> RacingStore:
    global _racing_store
    if _racing_store is None:
        with _racing_store_lock:
            if _racing_store is None:
                # The store owns the persistent racing history (prices, arbs,
                # results across restarts -- racing_history.py).
                store = RacingStore(history=RacingHistory())
                store.start()
                _racing_store = store
    _racing_store.touch()
    return _racing_store


def _fetch_one_props(method, event_id, sport, match_label):
    """Run one bookie's per-match props fetch, tagged so the analytics trace
    attributes its requests to the detail sheet (with the sport and the specific
    match). Runs on a ThreadPoolExecutor worker, so the reason() tag has to be
    entered here, inside the pool thread -- the pool doesn't inherit the
    request thread's context."""
    with request_reason(f"detail sheet ({sport})", match_label):
        categories = method(event_id)
    bookie = getattr(getattr(method, "__self__", None), "name", "")
    return normalize_player_props(bookie, sport, categories) if categories else categories


# Background pool for on-demand detail-sheet fetches (see _trigger_detail_fetch
# / _run_one_detail_fetch), shared by every match/sport and decoupled from the
# request that submits into it. Used to be one `with ThreadPoolExecutor(...)`
# per /api/match call, sized to that match's bookie count and joined (blocked
# on) before the route could respond -- so a single slow/rate-limited bookie
# (PlayUp's adaptive backoff under combined multi-sport load, confirmed live:
# 55s+ for one match while every other bookie had already answered in under
# 5s) held the ENTIRE sheet's repaint hostage, even though nothing was wrong
# with the other 16 bookies' already-fresh data. Now every bookie's fetch runs
# here, writes its own result into the shared cache the instant it lands (see
# _run_one_detail_fetch), and the route never waits on it at all -- see
# _trigger_detail_fetch. Sized well past any one match's bookie count since
# multiple open sheets (and multiple sports) share this one pool.
_DETAIL_FETCH_POOL = ThreadPoolExecutor(max_workers=64, thread_name_prefix="detail-fetch")

# Floor between background detail-fetch rounds for the same match (see
# DataStore.should_trigger_detail_fetch), independent of how often the sheet's
# own poll asks for one. Matches the old fixed auto-refresh cadence so this
# change doesn't alter how often bookies actually get hit -- only how long the
# UI waits to see what they returned.
DETAIL_FETCH_MIN_INTERVAL_SECONDS = 15.0


def _run_one_detail_fetch(store: DataStore, key: str, bookie: str, method, event_id, sport, match_label) -> None:
    """One bookie's background detail-props fetch: runs on _DETAIL_FETCH_POOL,
    detached from whichever request's _trigger_detail_fetch call submitted it,
    and writes its own result into the shared detail cache (merge_detail_props)
    the moment it lands -- not batched with any other bookie's. That's what
    lets a fast bookie's fresh data reach the next render poll in seconds even
    while a slow/rate-limited one (PlayUp, under load) is still going.

    mark_fetch_started/_done bracket the actual network call (not the cache
    write) so /api/match's "fetching..." status reflects exactly how long the
    fetch itself is in flight."""
    store.mark_fetch_started(key, bookie)
    try:
        categories = _fetch_one_props(method, event_id, sport, match_label)
    except Exception as exc:  # one bookie failing must not lose the whole sheet
        # RateLimited is a deliberate cooldown signal request_log.py already
        # announced at WARNING when the 429 landed; re-logging it here at
        # WARNING+traceback on every round while parked would re-dump the same
        # cooldown for as long as it lasts.
        if isinstance(exc, RateLimited):
            _log.debug("%s match-props fetch failed: %s", bookie, exc)
        else:
            _log.warning("%s match-props fetch failed: %s", bookie, exc, exc_info=True)
        categories = None
    finally:
        store.mark_fetch_done(key, bookie)
    # Re-read the group rather than trusting the caller's snapshot: this fetch
    # can take a long while (PlayUp), during which the match could have rolled
    # off the board (or, rarer, this bookie could have dropped out of it) --
    # merge_detail_props prunes by exactly the bookies passed here, so a stale
    # snapshot could evict cache entries it shouldn't. A vanished match/bookie
    # just means this result has nowhere to land; drop it.
    group = store.group_for(key)
    if group is None or bookie not in group.events:
        return
    store.merge_detail_props(key, {bookie: categories}, group.events)


def _trigger_detail_fetch(store: DataStore, group) -> None:
    """Kick off this match's per-bookie live props fetch in the background
    (see _run_one_detail_fetch) without waiting for any of it -- the caller
    (typically /api/match, on every poll) reads whatever's already cached
    right after calling this, so the sheet always responds instantly and
    fills in incrementally as each bookie's own fetch completes, rather than
    the whole render blocking on the slowest one.

    Rate-limited to one round per DETAIL_FETCH_MIN_INTERVAL_SECONDS per match
    (see DataStore.should_trigger_detail_fetch) so a frequent render poll
    doesn't turn into a fetch storm; within a round, a bookie already mid-fetch
    for this match (DataStore.fetching_for) is skipped rather than
    double-submitted, and one that sets detail_refresh_min_seconds (palmerbet,
    ~40 calls a sheet) is skipped while its cached detail is still that fresh."""
    if not store.should_trigger_detail_fetch(group.key, DETAIL_FETCH_MIN_INTERVAL_SECONDS):
        return
    clients = store.clients_by_name
    method_name = match_props_method_name(store.sport)
    ages = store.detail_ages(group.key)
    in_flight = store.fetching_for(group.key)
    rep = next(iter(group.events.values()))
    match_label = f"{rep.side_a} v {rep.side_b}"
    for bookie, ev in group.events.items():
        if bookie in in_flight:
            continue
        min_refresh = clients[bookie].detail_refresh_min_seconds
        age = ages.get(bookie)
        if min_refresh and age is not None and age < min_refresh:
            continue
        _DETAIL_FETCH_POOL.submit(
            _run_one_detail_fetch, store, group.key, bookie,
            getattr(clients[bookie], method_name), ev.event_id, store.sport, match_label,
        )


def _with_moneyline_fallback(
    props_by_bookie: dict[str, list[PropCategory]],
    group_events: dict[str, NormalizedEvent],
) -> dict[str, list[PropCategory]]:
    """Guarantee every bookie in the match shows a Match Winner row, using the
    live-polled moneyline (see props.moneyline_category_from_event) for any
    bookie whose per-match props fetch didn't supply its own match_winner
    category this cycle -- fetch failed, hasn't been swept yet for a
    just-matched fixture, or (its background fetch runs detached from the
    render -- see _trigger_detail_fetch) simply hasn't landed yet. That price
    is already sitting in memory from the
    much cheaper/faster moneyline poll or bulk fetch feeding the Overview, so
    there's no reason the sheet's head-to-head row should ever be blank."""
    out = {b: list(cats) for b, cats in props_by_bookie.items()}
    for bookie, event in group_events.items():
        if any(c.align_key == MONEYLINE_ALIGN_KEY for c in out.get(bookie, [])):
            continue
        synthetic = moneyline_category_from_event(event)
        if synthetic is not None:
            out.setdefault(bookie, []).append(synthetic)
    return out


def _with_polymarket_sizes(
    sizes_per_leg: list[dict[str, float]],
    prices_per_leg: list[dict[str, float]],
    poly_token_per_leg: list[str | None],
) -> list[dict[str, float]]:
    """Overlay each Polymarket leg's live CLOB top-of-book depth onto
    `sizes_per_leg`, so arb_plan caps a Polymarket leg at what its order book
    can actually fill -- the same liquidity ceiling Betfair reports at fetch
    time, but pulled on demand here because Polymarket's board feed carries no
    depth (see book_api.back_sizes). `poly_token_per_leg[i]` is that leg's
    Polymarket outcome token id (None where the leg has none). Returns a fresh
    list of dicts -- the inputs may be shared cache objects, so they're never
    mutated. A leg keeps its existing size when Polymarket doesn't price it, has
    no token, or its book has no ask side (no known ceiling)."""
    sizes_by_token = book_api.back_sizes([t for t in poly_token_per_leg if t])
    out: list[dict[str, float]] = []
    for i, sizes in enumerate(sizes_per_leg):
        merged = dict(sizes)
        token = poly_token_per_leg[i]
        if token is not None and token in sizes_by_token and "polymarket" in prices_per_leg[i]:
            merged["polymarket"] = sizes_by_token[token]
        out.append(merged)
    return out


def _assemble_categories(
    props_by_bookie: dict[str, list[PropCategory]],
) -> tuple[dict, dict]:
    """Flatten per-bookie category lists into the per-align_key structure
    build_detail wants: (lines_by_category, category_labels)."""
    lines_by_category: dict[str, dict[str, list]] = {}
    category_labels: dict[str, str] = {}
    for bookie, categories in props_by_bookie.items():
        for category in categories:
            category_labels.setdefault(category.align_key, category.label)
            lines_by_category.setdefault(category.align_key, {})[bookie] = category.lines
    return lines_by_category, category_labels


def _bookie_status_list(
    store: DataStore,
    group,
    props_by_bookie: dict[str, list[PropCategory]],
    stamps: dict,
) -> list[dict]:
    """Every bookie in store.bookie_order for the detail sheet's bottom bar --
    not just ones with cached data, so four genuinely different situations
    read differently instead of all looking like a blank gap:

      not_listed -- this bookie simply doesn't have the fixture at all (not in
        group.events). Common for a niche/doubles match only a couple of
        books carry.
      fetching   -- it DOES have the fixture and an on-demand props fetch for
        it is in flight right now (see DataStore.fetching_for) -- its own
        background fetch (see _trigger_detail_fetch), which can take a while
        for a slow/rate-limited book without holding up anything else.
      no_data    -- it has the fixture, isn't currently being fetched, but has
        nothing to show at all: either its fetch has genuinely come back
        empty every time (the bookie itself has posted no markets yet -- a
        real, unremarkable state, not a bug) or it hasn't been reached yet.
      ok         -- has something to show.

    `props_by_bookie` -- NOT `stamps` -- decides ok vs no_data. Caught live:
    a bookie whose own per-match props fetch keeps coming back empty but
    whose moneyline poll succeeds still shows a Match Winner row via the
    live-moneyline fallback (props.moneyline_category_from_event, folded in
    by _with_moneyline_fallback) -- that row is real, on-screen data, but it
    is never written into the detail-props cache `stamps` is built from, so
    checking `stamps` alone reported it as "no data" while the sheet visibly
    showed a price for it. `props_by_bookie` must be the post-fallback dict
    (what actually got rendered), so "has something to show" and "shows
    something" can't disagree.

    `updated`, when present, is `stamps[bookie]` if the detail-props cache
    has a stamp for it, else this bookie's last moneyline poll (see
    DataStore.last_update_for) -- the "as of" time for a fallback-only row,
    since the cache itself has no stamp of its own to offer. Included for
    fetching/no_data too (not just ok) so "fetching... (last: Xs)" and a
    swept-but-empty "no data" can both show how stale that is."""
    listed = set(group.events)
    fetching = store.fetching_for(group.key)
    out = []
    for bookie in store.bookie_order:
        name = detail_bookie_label(bookie)
        if bookie not in listed:
            out.append({"id": bookie, "name": name, "state": "not_listed"})
            continue
        if bookie in fetching:
            state = "fetching"
        elif props_by_bookie.get(bookie):
            state = "ok"
        else:
            state = "no_data"
        entry = {"id": bookie, "name": name, "state": state}
        updated = stamps.get(bookie) or store.last_update_for(bookie)
        if updated is not None:
            entry["updated"] = updated.timestamp()
        out.append(entry)
    return out


# -- closing-line capture ----------------------------------------------------
# Runs unattended in the background (started once from create_app, see
# _ensure_closing_line_worker) so an arb-leg bet's closing price gets filled
# in on its own ~2 minutes before kickoff, without the user having to
# remember to come back and type it in. Manual bets never get one -- they
# have no live match reference (match_key) to re-locate a price from.

_CLOSING_LINE_POLL_SECONDS = 30
_CLOSING_LINE_LEAD = timedelta(minutes=2)
# If a price still can't be fetched this long after kickoff (match dropped
# off the board, server was down over the window, etc.), stop retrying and
# mark it missed rather than polling that bet forever.
_CLOSING_LINE_GRACE = timedelta(minutes=15)


def _fetch_match_props_blocking(store: DataStore, group) -> dict[str, list[PropCategory] | None]:
    """Fetch every bookie in `group` live, right now, waiting for all of them
    to answer (or fail) before returning -- unlike the detail sheet's
    _trigger_detail_fetch (which never blocks and lets each bookie's result
    land whenever it lands), this is for the closing-line capture worker
    below, which needs the actual kickoff-time field rather than whatever
    happens to be cached yet. A one-off ThreadPoolExecutor per call, exactly
    as the detail sheet's own fetch used to work -- fine here since this only
    runs once per bet, ~2 minutes out from its match's kickoff, never on a
    user-facing request path.

    Returns bookie -> its categories, or None if that bookie's fetch errored."""
    clients = store.clients_by_name
    method_name = match_props_method_name(store.sport)
    targets = [(b, ev.event_id) for b, ev in group.events.items()]
    results: dict[str, list[PropCategory] | None] = {b: None for b, _ in targets}
    if not targets:
        return results
    rep = next(iter(group.events.values()))
    match_label = f"{rep.side_a} v {rep.side_b}"
    with ThreadPoolExecutor(max_workers=len(targets)) as pool:
        futures = {
            pool.submit(
                _fetch_one_props, getattr(clients[bookie], method_name), event_id, store.sport, match_label,
            ): bookie
            for bookie, event_id in targets
        }
        for future, bookie in futures.items():
            try:
                results[bookie] = future.result()
            except Exception as exc:  # one bookie failing must not lose the whole close
                if isinstance(exc, RateLimited):
                    _log.debug("%s match-props fetch failed: %s", bookie, exc)
                else:
                    _log.warning("%s match-props fetch failed: %s", bookie, exc, exc_info=True)
                results[bookie] = None
    return results


def _current_leg_prices_all(
    store: DataStore, group, key: str, align_key: str, arb_market_id: int | None, selection: str
) -> dict[str, float]:
    """Every bookie's live price for one specific outcome right now, keyed by
    bookie -- the whole market's close the closing-line job stamps onto a bet
    (the leg's own book becomes closing_price; the full dict becomes
    closing_prices_all, so CLV can be judged against the rest of the field,
    not just the one book the bet was placed on). Deliberately kept as its
    own small lookup, parallel to (not shared with) api_arb_plan's: that
    route is a hot, well-exercised path, and a bug in this one -- which runs
    unattended -- should never risk it.

    match_winner reads the same always-fresh live group api_arb_plan reads
    (arb.moneyline_alignment) -- no fetch needed, the poller keeps it warm.
    Any other align_key is a prop market: this forces a live per-match fetch
    (unlike api_arb_plan's own prop branch, which deliberately reads the
    detail cache without fetching) since accuracy right at kickoff matters
    more here than the cost of one extra fetch for one match. Returns {} if
    the outcome can't be located on the live board."""
    if align_key == MONEYLINE_ALIGN_KEY:
        aligned = arb.moneyline_alignment(group)
        if aligned is None:
            return {}
        rep, side_a, side_b = aligned
        side = side_a if selection == rep.side_a else side_b if selection == rep.side_b else None
        if side is None:
            return {}
        out: dict[str, float] = {}
        for bookie, (p, ex, _sz) in side.items():
            price = ex if ex is not None else p
            if price is not None:
                out[bookie] = price
        return out

    fresh = _fetch_match_props_blocking(store, group)
    props_by_bookie, _stamps, _stale_ages = store.merge_detail_props(key, fresh, group.events)
    props_by_bookie = _with_moneyline_fallback(props_by_bookie, group.events)
    lines_by_category, _category_labels = _assemble_categories(props_by_bookie)
    lines_by_bookie = lines_by_category.get(align_key)
    if not lines_by_bookie:
        return {}
    canonical_subjects = canonical_subject_names(lines_by_category, store.bookie_order)
    removed = _removed_for_align_key(store.removed_cells_for(key), align_key)
    rows = build_outcome_rows(
        lines_by_bookie, store.bookie_order, align_key, format_cells=False,
        removed_cells=removed, canonical_subjects=canonical_subjects, sport=store.sport,
    )
    for row in rows:
        if row.arb_market_id == arb_market_id and row.label == selection:
            return {bk: pr for bk, pr in row.prices.items() if pr is not None}
    return {}


def _closing_line_tick() -> None:
    now = datetime.now(timezone.utc)
    for bet in bet_log.snapshot()["bets"]:
        if bet["source"] != "arb_leg":
            continue
        # Already handled -- an auto capture, a "missed", or a hand-typed
        # manual close -- so never re-fetch and never clobber it. (Gating on
        # closing_source rather than closing_price also covers the rare case
        # where the leg's own book had pulled its price at capture time but
        # the rest of the field was still recorded into closing_prices_all.)
        if bet.get("closing_source") or bet["closing_price"] is not None:
            continue
        if not bet.get("kickoff_at") or not bet.get("match_key"):
            continue
        try:
            kickoff = datetime.fromisoformat(bet["kickoff_at"])
        except ValueError:
            continue
        if now < kickoff - _CLOSING_LINE_LEAD:
            continue  # not due yet
        if now > kickoff + _CLOSING_LINE_GRACE:
            # Precise capture window is gone. Fall back to the last periodic
            # line-history snapshot before kickoff if there is one -- coarser
            # than a real close, but far better than recording nothing (which
            # is what "missed" used to mean, and the gap the user hit).
            snap = bet_log.latest_line_snapshot(bet["id"])
            if snap is not None:
                captured_at, prices = snap
                bet_log.update_bet(
                    bet["id"],
                    closing_price=prices.get(bet["bookie"]),
                    closing_prices_all=json.dumps(prices, sort_keys=True),
                    closing_captured_at=captured_at,
                    closing_source="history",
                )
            else:
                bet_log.update_bet(bet["id"], closing_source="missed")
            continue
        prices: dict[str, float] = {}
        try:
            store = get_store(bet["sport"])
            group = store.group_for(bet["match_key"])
            if group is not None:
                prices = _current_leg_prices_all(
                    store, group, bet["match_key"], bet["align_key"],
                    bet.get("arb_market_id"), bet["selection"],
                )
        except Exception:
            _log.warning("closing-line fetch failed for bet %s", bet["id"], exc_info=True)
        # Store the whole market's close in one shot: the leg's own book as
        # closing_price (may be None if only other books still priced it),
        # and every book as closing_prices_all for CLV against the field.
        if prices:
            bet_log.update_bet(
                bet["id"],
                closing_price=prices.get(bet["bookie"]),
                closing_prices_all=json.dumps(prices, sort_keys=True),
                closing_captured_at=datetime.now(timezone.utc).isoformat(),
                closing_source="auto",
            )


def _closing_line_worker() -> None:
    while True:
        try:
            _closing_line_tick()
        except Exception:
            _log.warning("closing-line worker tick failed", exc_info=True)
        time.sleep(_CLOSING_LINE_POLL_SECONDS)


_closing_line_started = False
_closing_line_lock = threading.Lock()


def _ensure_closing_line_worker() -> None:
    """Starts the background bet-log threads at most once per process --
    called from create_app(), never at import time, so importing this module
    (e.g. pytest collecting it) never spins up a thread that fetches live
    odds. Covers both the precise closing-line capture and the periodic
    line-movement history."""
    global _closing_line_started
    with _closing_line_lock:
        if _closing_line_started:
            return
        _closing_line_started = True
        threading.Thread(target=_closing_line_worker, name="closing-line", daemon=True).start()
        threading.Thread(target=_line_history_worker, name="line-history", daemon=True).start()


# -- periodic line-movement history ------------------------------------------
# Every ~10 minutes, snapshot the whole field's price for each still-open
# arb-leg bet's outcome, from placement up to kickoff, appending each to
# line_history.csv (see bet_log.append_line_snapshot). This is the record the
# user uses to see line drift -- and whether their own stake moved a book --
# and it doubles as the source _closing_line_tick falls back to when the
# precise ~2-min-before capture is missed. Reuses _current_leg_prices_all, the
# exact lookup the closing job uses, so a snapshot and a close are the same
# measurement taken at different times.

_LINE_HISTORY_POLL_SECONDS = 600  # 10 minutes


def _line_history_tick() -> None:
    now = datetime.now(timezone.utc)
    for bet in bet_log.snapshot()["bets"]:
        # Only arb-leg bets carry the live-board context (match_key/align_key)
        # needed to re-locate the outcome; a settled bet's line no longer
        # matters; and after kickoff the market is gone from the board anyway.
        if bet["source"] != "arb_leg" or bet["status"] != "open":
            continue
        if not bet.get("kickoff_at") or not bet.get("match_key") or not bet.get("align_key"):
            continue
        try:
            kickoff = datetime.fromisoformat(bet["kickoff_at"])
        except ValueError:
            continue
        if now > kickoff:
            continue
        prices: dict[str, float] = {}
        try:
            store = get_store(bet["sport"])
            group = store.group_for(bet["match_key"])
            if group is not None:
                prices = _current_leg_prices_all(
                    store, group, bet["match_key"], bet["align_key"],
                    bet.get("arb_market_id"), bet["selection"],
                )
        except Exception:
            _log.warning("line-history fetch failed for bet %s", bet["id"], exc_info=True)
        if prices:
            bet_log.append_line_snapshot(bet["id"], now.isoformat(), prices)


def _line_history_worker() -> None:
    while True:
        try:
            _line_history_tick()
        except Exception:
            _log.warning("line-history worker tick failed", exc_info=True)
        time.sleep(_LINE_HISTORY_POLL_SECONDS)


def _leg_odds_snapshot(labels, prices_per_leg, fair_per_leg):
    """A lightweight per-leg current-odds view for an arb-plan error response
    where the market is still on the board but no longer arbs (or moved off
    since the window was opened): enough for the arb window to keep showing
    live, flashing prices instead of a bare "it moved" message. Mirrors the
    `all_prices` / headline `price` shape of the full plan's legs (see
    api_arb_plan's legs serialisation), minus all the staking math -- there's
    no plan to stake, just the current board to keep an eye on. Headline
    `price`/`bookie` is the best USABLE book (the one a plan would have backed
    if it still arbed); null when no usable book prices that leg."""
    snapshot = []
    for i, label in enumerate(labels):
        prices = prices_per_leg[i]
        usable = {b: p for b, p in prices.items() if b in arb.USABLE_BOOKIES}
        best_bookie = max(usable, key=usable.get) if usable else None
        fair = fair_per_leg[i] if i < len(fair_per_leg) else None
        snapshot.append(
            {
                "label": label,
                "bookie": best_bookie,
                "bookie_name": bookie_display_name(best_bookie) if best_bookie else None,
                "price": usable[best_bookie] if best_bookie else None,
                "fair_price": fair[0] if fair else None,
                "all_prices": [
                    {
                        "bookie": b,
                        "bookie_name": bookie_display_name(b),
                        "price": p,
                        "display": format_price_number(b, p),
                        "is_backed": b == best_bookie,
                        "usable": b in arb.USABLE_BOOKIES,
                    }
                    for b, p in sorted(prices.items(), key=lambda kv: -kv[1])
                ],
            }
        )
    return snapshot


_SUPERVISOR_PID = Path(__file__).resolve().parents[2] / "logs" / "supervisor.pid"


def _supervisor_alive() -> bool:
    """Is scripts/racing.ps1's supervisor (which relaunches web.py when it
    exits) running? Same test as the script's Get-Live: the pid in
    logs/supervisor.pid is alive AND still a powershell (a stale file can name
    a reused pid). Windows-only, like the script; os.kill(pid, 0) is no probe
    there -- it would TerminateProcess the target."""
    if sys.platform != "win32":
        return False
    try:
        pid = int(_SUPERVISOR_PID.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return False
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != 259:  # STILL_ACTIVE
            return False
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return False
        return Path(buf.value).name.lower().startswith("powershell")
    finally:
        kernel32.CloseHandle(handle)


# The +EV page's saved settings (settings.json via notify.get_setting): two
# display filters on /api/ev, and the fair hold cutoff, which changes the EV
# maths itself (ev.set_fair_max_spread -- so the history recorder and US
# detail sheets use it too). None = filter off.
def _ev_settings() -> dict:
    return {
        "max_hours": notify.get_setting("ev_max_hours"),
        "max_odds": notify.get_setting("ev_max_odds"),
        "fair_max_spread_c": round(ev_mod.fair_max_spread() * 100, 2),
    }


def _positive_or_none(value) -> float | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if v > 0 and v == v else None


def create_app() -> Flask:
    app = Flask(__name__)
    # Before any store computes: the saved fair hold cutoff (cents).
    saved = _positive_or_none(notify.get_setting("ev_fair_max_spread_c"))
    if saved is not None:
        ev_mod.set_fair_max_spread(saved / 100.0)

    @app.route("/")
    def index():
        """The +EV board (US leagues) is the home screen; the two-sided sports
        grid lives at /sports, racing at /racing. An old /?sport=... link still
        lands on that sport's grid."""
        if "sport" in request.args:
            return redirect(url_for("overview", sport=_requested_sport()))
        return redirect(url_for("ev_board"))

    @app.route("/ev")
    def ev_board():
        return render_template("ev.html", sports=SUPPORTED_SPORTS, ev_sports=EV_SPORTS)

    @app.route("/api/ev")
    def api_ev():
        """Every +EV price across the US leagues. Reading this keeps those
        sports' stores active (get_store touches them), so the EV page alone
        is enough to keep NBA/NFL polling -- no grid needs to be open."""
        try:
            min_ev = float(request.args.get("min_ev", "0"))
        except ValueError:
            min_ev = 0.0
        wanted = [s for s in request.args.get("sports", ",".join(EV_SPORTS)).split(",") if s in EV_SPORTS]
        rows: list[dict] = []
        status: dict[str, dict] = {}
        for sport in wanted:
            store = get_store(sport)
            rows.extend(store.ev_snapshot(min_ev=min_ev / 100.0, background=True))
            snap = store.board_snapshot()
            groups = [g for g in snap["matched"] if len(g.bookies) >= 2]
            status[sport] = {
                "matches": len(groups),
                "books": {
                    b: {
                        "events": snap["event_counts"].get(b, 0),
                        "error": b in snap["book_errors"],
                        "age": (
                            round((datetime.now() - snap["last_update"][b]).total_seconds())
                            if b in snap["last_update"] else None
                        ),
                    }
                    for b in store.bookie_order
                },
            }
        settings = _ev_settings()
        max_hours, max_odds = settings["max_hours"], settings["max_odds"]
        if max_hours is not None:
            cutoff = datetime.now(timezone.utc).timestamp() + max_hours * 3600.0
            rows = [r for r in rows if datetime.fromisoformat(r["start"]).timestamp() <= cutoff]
        if max_odds is not None:
            rows = [r for r in rows if r["price"] <= max_odds + 1e-9]
        rows.sort(key=lambda r: -r["ev"])
        rows = [{k: v for k, v in r.items() if k != "fair_pair"} for r in rows]  # the recorder's, not JSON
        return jsonify({"rows": rows, "status": status, "settings": settings,
                        "generated": datetime.now(timezone.utc).isoformat()})

    @app.route("/api/settings/ev", methods=["GET", "POST"])
    def api_ev_settings():
        """The +EV page's saved toggles: max_hours (only events starting
        within N hours), max_odds (only prices <= N), fair_max_spread_c (a
        reference venue whose hold/spread is above N cents is left out of the
        fair). Empty/0 turns a filter off; the cutoff reverts to the default."""
        if request.method == "POST":
            body = request.get_json(silent=True) or {}
            if "max_hours" in body:
                notify.set_setting("ev_max_hours", _positive_or_none(body["max_hours"]))
            if "max_odds" in body:
                v = _positive_or_none(body["max_odds"])
                notify.set_setting("ev_max_odds", v if v is None or v > 1.0 else None)
            if "fair_max_spread_c" in body:
                v = _positive_or_none(body["fair_max_spread_c"])
                v = ev_mod.set_fair_max_spread((v if v is not None else ev_mod.FAIR_MAX_SPREAD * 100) / 100.0)
                notify.set_setting("ev_fair_max_spread_c", round(v * 100, 2))
                for sport in EV_SPORTS:
                    if sport in _stores:
                        _stores[sport].invalidate_ev()
        return jsonify(_ev_settings())

    @app.route("/api/ev/detail")
    def api_ev_detail():
        """One +EV row's click-through (ev.explain): every source behind the
        fair with its weight and share, and every book's price on the outcome
        and its complement. `id` is the row's detail_id from /api/ev."""
        sport = request.args.get("sport", "")
        if sport not in EV_SPORTS:
            abort(400)
        detail = get_store(sport).ev_detail(request.args.get("id", ""))
        if detail is None:
            return jsonify({"gone": True})
        return jsonify(detail)

    @app.route("/api/ev/mock_bet", methods=["POST"])
    def api_ev_mock_bet():
        """Log a "Mock bet" from the +EV dropdown (mock_bets.py): the user's
        pick of one book's price on one outcome, no stake. The breakdown is
        re-read server-side when the outcome is still on the board (what the
        model says at the click), else the dropdown's own copy is kept."""
        body = request.get_json(silent=True) or {}
        sport, key = body.get("sport", ""), body.get("key", "")
        align_key, outcome, bookie = body.get("align_key", ""), body.get("outcome", ""), body.get("bookie", "")
        if sport not in EV_SPORTS or not (key and align_key and outcome and bookie):
            return jsonify({"error": "missing sport/key/align_key/outcome/bookie"}), 400
        store = get_store(sport)
        detail = store.ev_detail(f"{key}|{align_key}|{outcome}")
        live = bool(detail) and not detail.get("gone")
        if not live:
            detail = body.get("detail")
            if not isinstance(detail, dict) or detail.get("gone"):
                return jsonify({"error": "that outcome is no longer on the board"}), 409
        info = store.match_info(key)
        match, start = info if info else (body.get("match"), body.get("start"))
        try:
            saved = get_mock_bets().add(
                sport=sport, match_key=key, align_key=align_key, outcome=outcome, bookie=bookie,
                detail=detail, match=match, start=start, detail_live=live,
                source="sheet" if body.get("source") == "sheet" else "board")
        except ValueError as e:
            return jsonify({"error": str(e)}), 409
        return jsonify(saved)

    @app.route("/api/ev/mock_bet/<int:bet_id>", methods=["DELETE"])
    def api_ev_mock_bet_delete(bet_id: int):
        return jsonify({"deleted": get_mock_bets().delete(bet_id)})

    @app.route("/api/ev/mock_bets")
    def api_ev_mock_bets():
        """Logged mock bets, newest first (`hours` back, default 48;
        detail=1 includes each one's full breakdown)."""
        try:
            hours = float(request.args.get("hours", "48"))
            limit = max(1, min(int(request.args.get("limit", "500")), 5000))
        except ValueError:
            return jsonify({"error": "bad query"}), 400
        since = time.time() - hours * 3600 if hours > 0 else None
        return jsonify({"bets": get_mock_bets().recent(since=since, limit=limit,
                                                       with_detail=request.args.get("detail") == "1")})

    @app.route("/api/ev/poly_depth")
    def api_ev_poly_depth():
        """Polymarket's (or, venue=polymarket_us, Poly US's) live ask ladder
        for one outcome token as stakeable
        dollars, with how much of it stays +EV against `fair` (a probability)
        after Polymarket's fee -- see ev.ladder_depth."""
        token = request.args.get("token", "")
        if not token:
            abort(400)
        try:
            fair = float(request.args["fair"]) if request.args.get("fair") else None
        except ValueError:
            fair = None
        venue = request.args.get("venue") or "polymarket"
        if venue == "polymarket_us":
            # Poly US token = "{market slug}|{long|short}" (ev.explain).
            slug, _, side = token.rpartition("|")
            asks = book_api.polyus_ask_ladder(slug, side) if slug else None
        elif venue == "polymarket":
            asks = book_api.ask_ladder(token)
        else:
            abort(400)
        if asks is None:
            return jsonify({"error": "book unavailable"}), 502
        return jsonify(ev_ladder_depth(asks, venue, fair, request.args.get("sport")))

    @app.route("/ev/history")
    def ev_history_page():
        hist = get_ev_history()
        return render_template(
            "ev_history.html", ev_sports=EV_SPORTS, db_path=str(hist.path) if hist else None,
            trace_ev=EV_TRACE_EV * 100,
        )

    @app.route("/api/ev/history")
    def api_ev_history():
        """Recorded +EV spells (ev_history.py), newest first, one page of
        `limit` at a time (`before` = opened_ts of the oldest row already
        shown, for "load older"). Light columns only."""
        hist = get_ev_history()
        if hist is None:
            return jsonify({"rows": [], "error": "ev history is not recording"})
        try:
            min_peak = float(request.args.get("min_peak", "3")) / 100.0
            hours = float(request.args.get("hours", "6"))
            limit = max(1, min(int(request.args.get("limit", "300")), 2000))
            before = float(request.args["before"]) if request.args.get("before") else None
        except ValueError:
            return jsonify({"rows": [], "error": "bad query"}), 400
        sport = request.args.get("sport") or None
        since = time.time() - hours * 3600 if hours > 0 else None
        rows = hist.spells(since=since, min_peak=min_peak, sport=sport, limit=limit, before=before, light=True)
        return jsonify({"rows": rows, "more": len(rows) >= limit, "recorder": hist.summary(), "now": time.time()})

    @app.route("/ev/archive")
    def ev_archive_page():
        hist = get_ev_history()
        return render_template(
            "ev_archive.html", ev_sports=EV_SPORTS, db_path=str(hist.path) if hist else None,
            trace_ev=EV_TRACE_EV * 100,
        )

    @app.route("/api/ev/archive")
    def api_ev_archive():
        """Past matches' +EV bets, settled against ESPN (ev_results.py)."""
        # Only the window is server-side (cached, ev_results.ArchiveCache);
        # sport / peak EV / book / market / stake filter in the browser.
        if _ev_archive is None:
            return jsonify({"matches": [], "error": "ev history is not recording"})
        try:
            days = float(request.args.get("days", "7"))
        except ValueError:
            return jsonify({"matches": [], "error": "bad query"}), 400
        if "gzip" in request.headers.get("Accept-Encoding", ""):
            resp = Response(_ev_archive.get(days, gzipped=True), mimetype="application/json")
            resp.headers["Content-Encoding"] = "gzip"
            resp.headers["Vary"] = "Accept-Encoding"
            return resp
        return Response(_ev_archive.get(days), mimetype="application/json")

    @app.route("/api/ev/archive/status")
    def api_ev_archive_status():
        return jsonify(_ev_results.stats if _ev_results else None)

    @app.route("/api/ev/archive/bet")
    def api_ev_archive_bet():
        """An archived bet's click-through (static/ev_archive.js): the spell
        as first seen -- the fair and its sources, every book's price on the
        outcome then with its EV against that fair, and each book's recorded
        depth -- plus, for a traced bet, the closing prices and every tick to
        kickoff (price / fair / other books / depth)."""
        hist = get_ev_history()
        if hist is None:
            return jsonify({"error": "ev history is not recording"}), 503
        try:
            sid = int(request.args["spell"])
            tid = int(request.args["trace"]) if request.args.get("trace") else None
        except (KeyError, ValueError):
            abort(400)
        return jsonify(ev_results_bet_detail(hist, sid, tid))

    @app.route("/api/debug/ev_dump")
    def api_debug_ev_dump():
        """Localhost only: pickle one sport's EV-compute inputs (matched
        groups, props, scan times, book order) to logs/ev_dump_{sport}.pkl,
        so scripts/bench_ev.py can profile / regression-check _compute_ev
        offline on the real board."""
        if request.remote_addr not in ("127.0.0.1", "::1"):
            abort(403)
        sport = request.args.get("sport", "")
        if sport not in EV_SPORTS:
            abort(400)
        import pickle

        store = get_store(sport)
        with store._lock:
            data = {
                "sport": sport, "dumped": time.time(), "matched": list(store._matched),
                "props": {b: dict(c) for b, c in store._props.items()}, "scanned": dict(store._scanned),
                "order": list(store._bookie_order), "fair_max_spread": ev_mod.fair_max_spread(),
            }
        out = Path(__file__).resolve().parents[2] / "logs" / f"ev_dump_{sport}.pkl"
        with open(out, "wb") as f:
            pickle.dump(data, f, protocol=pickle.HIGHEST_PROTOCOL)
        return jsonify({"path": str(out), "bytes": out.stat().st_size,
                        "matched": len(data["matched"]), "books": len(data["props"])})

    @app.route("/api/admin/shutdown", methods=["POST"])
    def api_admin_shutdown():
        """Localhost only: flush the recording and exit (scripts/racing.ps1
        restart/stop call this before falling back to a hard kill). A hard
        kill loses the history's buffered traced ticks (up to TRACE_FLUSH,
        5 min of them) and leaves the run unmarked in the tape's `runs`."""
        if request.remote_addr not in ("127.0.0.1", "::1"):
            abort(403)
        reason = (request.args.get("reason") or "clean")[:40]

        def _go():
            stop_ev_recorder(reason)
            logging.shutdown()
            os._exit(0)

        threading.Thread(target=_go, name="shutdown", daemon=False).start()
        return jsonify({"shutting_down": True}), 202

    @app.route("/api/ev/health")
    def api_ev_health():
        """Recording health for scripts/ev_watchdog.py (no database reads):
        the recorder's last cycle, its checkpointers and the depth child."""
        if _ev_recorder is None:
            return jsonify({"recording": False, "now": time.time()})
        return jsonify({"recording": True, **_ev_recorder.health()})

    @app.route("/api/ev/history/<int:spell_id>/ticks")
    def api_ev_history_ticks(spell_id: int):
        hist = get_ev_history()
        return jsonify({"ticks": hist.ticks(spell_id) if hist else []})

    @app.route("/sports")
    def overview():
        sport = _requested_sport()
        store = get_store(sport)
        columns = [bookie_display_name(b) for b in store.bookie_order]
        poly_column = (
            store.bookie_order.index("polymarket") if "polymarket" in store.bookie_order else -1
        )
        return render_template(
            "overview.html",
            bookie_columns=columns,
            volume_bookies="poly / kalshi",
            poly_column=poly_column,
            sport=sport,
            sports=SUPPORTED_SPORTS,
        )

    @app.route("/analytics")
    def analytics():
        """Live view of every outbound request the server makes -- to which
        bookie, why, and how it went. Reads the request_log ring buffer; not
        tied to a sport or a DataStore (the trace is process-wide)."""
        return render_template("analytics.html", sports=SUPPORTED_SPORTS)

    @app.route("/api/analytics")
    def api_analytics():
        # Incremental: the page sends the highest seq it already holds and gets
        # only newer entries back, so a steady poll ships just the new requests
        # rather than the whole buffer each time. since=0 (first load) returns
        # the most recent `limit`.
        since = request.args.get("since", default=0, type=int)
        limit = request.args.get("limit", default=400, type=int)
        events = recent_requests(limit=limit, since_seq=since)
        for e in events:  # attach the display name the grid uses (cheap, <=limit)
            e["bookie_label"] = bookie_display_name(e["bookie"])
        return jsonify({"requests": events, "stats": request_stats()})

    @app.route("/api/overview")
    def api_overview():
        store = get_store(_requested_sport())
        store.touch_grid()  # the US leagues count arbs only while this grid is open
        load_live = request.args.get("load_live") == "1"
        # The browser's scan-horizon control (see overview.js) rides along on
        # every poll, same as load_live -- there's no separate settings
        # endpoint. See DataStore.set_scan_horizon for why applying it here is
        # cheap even at a 2s poll cadence (a no-op unless it actually changed).
        horizon_hours = request.args.get(
            "scan_horizon_hours", default=DEFAULT_SCAN_HORIZON_HOURS, type=float
        )
        horizon_enabled = request.args.get("scan_horizon_enabled", default="1") == "1"
        store.set_scan_horizon(horizon_hours, horizon_enabled)
        board = store.board_snapshot()
        rows = overview_rows(board, load_live, store.bookie_order, store.sport)
        matched_count = len(rows)
        return jsonify(
            {
                "rows": rows,
                "matched_count": matched_count,
                # Per-book health rides in `bookies` (each carries an `error`
                # flag that paints its name red); the raw error text is no
                # longer surfaced to the UI -- it goes to stdout/logs instead.
                "bookies": bookie_status(board, store.bookie_order),
            }
        )

    @app.route("/api/server", methods=["GET"])
    def api_server():
        """This server process's id + whether it can restart itself -- the
        Restart button polls this until the pid changes, then reloads."""
        return jsonify({"pid": os.getpid(), "supervised": _supervisor_alive()})

    @app.route("/api/restart", methods=["POST"])
    def api_restart():
        """The header's Restart button: pick up new code on disk, same as
        `scripts/racing.ps1 restart`. Only under that script's supervisor,
        which relaunches web.py whenever it exits -- so exiting IS the restart.
        History survives (SQLite, committed every poll). A bare `python web.py`
        has nothing to bring it back, so it refuses rather than just dying."""
        if not _supervisor_alive():
            return jsonify({"error": "Not running under scripts\\racing.ps1 -- restart it by hand."}), 409
        logging.getLogger(__name__).warning("restart requested from the web UI")

        def _exit() -> None:
            time.sleep(0.5)  # let this response reach the browser first
            os._exit(0)

        threading.Thread(target=_exit, daemon=True).start()
        return jsonify({"pid": os.getpid(), "restarting": True})

    @app.route("/api/ack_error", methods=["POST"])
    def api_ack_error():
        """Acknowledge a failing book's error for this session (the user
        double-clicked its red name in the status bar). Keeps the book red but
        stops the failure being re-logged -- see DataStore.acknowledge_error."""
        store = get_store(_requested_sport())
        bookie = request.args.get("bookie", "")
        return jsonify({"ok": store.acknowledge_error(bookie)})

    # -- Racing (its own engine; not a sport in SUPPORTED_SPORTS) -----------

    @app.route("/racing")
    def racing_overview():
        """The Racing overview: every imminent race, cross-book, laid out like
        the two-sided grid (a cell per book) with its best win-market dutch. A
        wholly separate screen from the two-sided grid -- racing is an N-runner
        field (see racing_store/racing_render)."""
        store = get_racing_store()  # start the engine / mark viewed
        columns = [bookie_display_name(b) for b in store.client_names]
        return render_template(
            "racing_overview.html", sports=SUPPORTED_SPORTS, bookie_columns=columns
        )

    @app.route("/api/racing/overview")
    def api_racing_overview():
        store = get_racing_store()
        book_order = store.client_names
        groups = store.matched()
        rows = racing_overview_rows(groups, book_order)
        return jsonify(
            {
                "rows": rows,
                "race_count": len(rows),
                "book_order": book_order,
                "bookies": racing_status_rows(store.statuses()),
            }
        )

    @app.route("/racing/race")
    def racing_race():
        """One race's field sheet -- runner rows x book columns of win/place
        odds, best price and dutch legs highlighted."""
        key = request.args.get("key", "")
        return render_template("racing_detail.html", key=key, sports=SUPPORTED_SPORTS)

    @app.route("/api/racing/race")
    def api_racing_race():
        store = get_racing_store()
        key = request.args.get("key", "")
        group = store.group_for(key)
        if group is None:
            return jsonify({"missing": True, "key": key})
        detail = racing_race_detail(group, store.client_names)
        detail["bookies"] = racing_detail_status_list(group, store.statuses(), store.client_names)
        # Per-bookie cash available (net deposits + realised P/L - open stakes;
        # see bet_log.bookie_cash_available), so the staking modal can flag a back
        # leg whose stake outruns the money on that book AND -- unique to the
        # racing back/lay -- a Betfair lay whose LIABILITY outruns the Betfair
        # balance. A bookie with no logged history is absent (unknown, not $0).
        detail["cash_by_bookie"] = bet_log.bookie_cash_available()
        # The bonus bets actually sitting on each book right now, so the sheet's
        # Bonus menu can mark which of its per-book conversions you can really
        # place today and prefill the face value (see bet_log.active_bonus_by_bookie).
        detail["bonus_by_bookie"] = bet_log.active_bonus_by_bookie()
        return jsonify(detail)

    @app.route("/api/racing/exotics")
    def api_racing_exotics():
        """The race sheet's Exotics panel -- the tote's pools and live
        quinella/exacta/duet approximates. Separate from /api/racing/race (and
        polled more lazily) because it costs real tote calls, cached per race in
        RacingStore.exotics_for."""
        store = get_racing_store()
        group = store.group_for(request.args.get("key", ""))
        if group is None:
            return jsonify({"missing": True})
        source, approximates = store.exotics_for(group)
        return jsonify(racing_exotics_payload(group, source, approximates))

    @app.route("/racing/history")
    def racing_history():
        """Every race the board has recorded over the last few days: result,
        what the winner paid, and the arbs it showed."""
        get_racing_store()  # make sure the recorder is running
        return render_template("racing_history.html", days=RACING_HISTORY_DAYS)

    @app.route("/api/racing/history")
    def api_racing_history():
        store = get_racing_store()
        now = int(time.time())
        since = now - RACING_HISTORY_DAYS * 86400 if RACING_HISTORY_DAYS else 0
        rows = store.history.list_races(since, now + 86400, limit=20000)
        # Only races that have jumped belong in "history"; the rest are still on
        # the live board.
        rows = [r for r in rows if r["start_ts"] <= now]
        return jsonify({"rows": racing_history_rows(rows), "days": RACING_HISTORY_DAYS})

    @app.route("/racing/history/close-lag")
    def racing_close_lag():
        """How long each book keeps taking bets after the off: its own
        open/closed flag (RaceEvent.book_open) against Betfair's jump."""
        get_racing_store()
        return render_template("racing_close_lag.html", days=RACING_HISTORY_DAYS)

    @app.route("/api/racing/close-lag")
    def api_racing_close_lag():
        store = get_racing_store()
        now = int(time.time())
        since = now - RACING_HISTORY_DAYS * 86400 if RACING_HISTORY_DAYS else 0
        return jsonify({"rows": close_lag_rows(store.history.close_lag(since, now + 86400))})

    @app.route("/racing/history/arb-durations")
    def racing_arb_durations():
        """How long arbs stay open: every continuous spell, timed to the
        live-arb pass (history.arb_spells), summarised by book/market/edge."""
        get_racing_store()
        return render_template("racing_arb_durations.html", days=RACING_HISTORY_DAYS)

    @app.route("/api/racing/arb-durations")
    def api_racing_arb_durations():
        store = get_racing_store()
        now = int(time.time())
        since = now - RACING_HISTORY_DAYS * 86400 if RACING_HISTORY_DAYS else 0
        return jsonify({"rows": arb_spell_rows(store.history.arb_spells(since, now + 86400))})

    @app.route("/racing/horse")
    def racing_horse_page():
        return render_template(
            "racing_horse.html",
            key=request.args.get("key", ""),
            number=request.args.get("n", default=0, type=int),
        )

    @app.route("/api/racing/horse")
    def api_racing_horse():
        """One runner, identified by its race (racing.race_key) + saddlecloth
        number: its form from the tote, every race of its the history recorded,
        and its price movement in this race. Works whether the race is still on
        the live board or only in history."""
        store = get_racing_store()
        key = request.args.get("key", "")
        number = request.args.get("n", default=0, type=int)
        hist = store.history.race(key)
        group = store.group_for(key)
        name, race, detail_url = None, None, None
        if group is not None:
            ar = next((a for a in racing_align_runners(group) if a.number == number), None)
            rep = group.representative()
            name = ar.name if ar else None
            race = {
                "venue": rep.venue, "race_number": rep.race_number, "race_type": rep.race_type,
                "country": rep.country, "start_ts": int(rep.start_time.timestamp()),
            }
            detail_url = next((r.detail_url for r in group.races.values() if r.detail_url), None)
        if hist is not None:
            name = name or next((r["name"] for r in hist["runners"] if r["number"] == number), None)
            race = race or {k: hist[k] for k in ("venue", "race_number", "race_type", "country", "start_ts")}
            detail_url = detail_url or hist.get("form_base")
        if not name or race is None:
            return jsonify({"missing": True})
        form = store.form_for(detail_url, number, race["race_type"])
        recorded = store.history.horse_races(name, race["race_type"])
        return jsonify(
            racing_horse_payload(key, number, name, race, form, recorded, hist, store.client_names)
        )

    @app.route("/racing/history/race")
    def racing_history_race_page():
        return render_template("racing_history_race.html", key=request.args.get("key", ""))

    @app.route("/api/racing/history/race")
    def api_racing_history_race():
        store = get_racing_store()
        data = store.history.race(request.args.get("key", ""))
        if data is None:
            return jsonify({"missing": True})
        return jsonify(racing_history_race(data, store.client_names))

    @app.route("/api/racing/race/arbs")
    def api_racing_race_arbs():
        """Every arb already seen on a race (the history's record, so it
        includes ones that have since closed) -- the race sheet's "Past arbs"
        panel. Same rows as the History sheet's "Arbs seen"."""
        store = get_racing_store()
        data = store.history.race_arbs(request.args.get("key", ""))
        if data is None:
            return jsonify({"arbs": []})
        names = {x["number"]: x["name"] for x in data["runners"]}
        return jsonify({"arbs": racing_history_arb_rows(data, names)})

    @app.route("/api/settings/arb_alerts", methods=["GET", "POST"])
    def api_arb_alerts():
        """The desktop arb alert switch (notify.py; on by default, persisted)."""
        if request.method == "POST":
            notify.set_enabled(bool((request.get_json(silent=True) or {}).get("enabled")))
        return jsonify({"enabled": notify.enabled()})

    @app.route("/api/settings/arb_alert_sound", methods=["GET", "POST"])
    def api_arb_alert_sound():
        """Mute/unmute the alerts' sound only (persisted; on by default)."""
        if request.method == "POST":
            notify.set_sound_enabled(bool((request.get_json(silent=True) or {}).get("enabled")))
        return jsonify({"enabled": notify.sound_enabled()})

    @app.route("/api/alerts")
    def api_alerts():
        """The arb overlay's feed (overlay.py polls this ~every 0.5s): every
        unacknowledged alert card, each flagged live while its arb still is.

        While alerts are on, a running overlay counts as watching the racing
        board: otherwise, with the Racing page closed (e.g. while placing a bet
        on the book's own site), every polled book drops to POLL_IDLE_SECONDS
        and the overlay's cards come from prices up to a minute old."""
        # Only TOUCH a racing engine that's already running -- never start one:
        # racing is opt-in (web.py --racing), and an overlay left over from an
        # earlier racing run would otherwise switch it back on by polling here.
        if notify.enabled() and _racing_store is not None:
            _racing_store.touch()  # keeps the watched poll cadence
        return jsonify({"alerts": notify.feed(), "enabled": notify.enabled(), "sound": notify.sound_enabled()})

    @app.route("/api/alerts/ack", methods=["POST"])
    def api_alerts_ack():
        """Acknowledge alert cards: {"ids": [...]}, or every card when no ids."""
        ids = (request.get_json(silent=True) or {}).get("ids")
        try:
            ids = None if ids is None else [int(i) for i in ids]
        except (TypeError, ValueError):
            return jsonify({"error": "ids must be a list of integers"}), 400
        return jsonify({"acked": notify.ack(ids)})

    @app.route("/logs")
    def bet_logs():
        """Personal record of deposits/withdrawals and bets placed -- see
        bet_log.py. Bets are entered by hand here, or arrive automatically
        when the arb modal's "Mark placed" is clicked (arb_modal.js posts to
        /api/bet_log/bets with source="arb_leg"); resolving win/loss is
        always a manual step done on this page."""
        bookies = sorted(arb.USABLE_BOOKIES, key=bookie_display_name)
        return render_template(
            "logs.html",
            sports=SUPPORTED_SPORTS,
            bookies=[{"id": b, "name": bookie_display_name(b)} for b in bookies],
        )

    @app.route("/api/bet_log")
    def api_bet_log():
        return jsonify(bet_log.snapshot())

    @app.route("/api/bet_log/bets", methods=["POST"])
    def api_bet_log_add_bet():
        data = request.get_json(silent=True) or {}
        sport = str(data.get("sport", "")).strip()
        match_key = str(data.get("match_key") or "").strip() or None
        try:
            arb_market_id = int(data["arb_market_id"]) if data.get("arb_market_id") not in (None, "") else None
        except (TypeError, ValueError):
            arb_market_id = None
        # For an arb-leg bet, look up the match's kickoff time from the live
        # board right now -- this is the one piece of context the closing-line
        # job (_closing_line_worker) needs that isn't already on the leg
        # itself. A manual bet has no live match to look up, so it may instead
        # carry a kickoff time the user typed on the form -- enough to enter
        # the closing line as "minutes before kickoff" (but not to auto-fetch
        # it, which still needs match_key -- see BetEntry's kickoff_at docs).
        kickoff_at = str(data.get("kickoff_at") or "").strip() or None
        if match_key and sport in SUPPORTED_SPORTS:
            try:
                group = get_store(sport).group_for(match_key)
                if group is not None:
                    rep = next(iter(group.events.values()))
                    kickoff_at = rep.start_time.astimezone(timezone.utc).isoformat()
            except Exception:
                _log.warning("bet_log: kickoff lookup failed for match_key=%s", match_key, exc_info=True)
        try:
            ev = float(data["ev"]) if data.get("ev") not in (None, "") else None
        except (TypeError, ValueError):
            ev = None
        try:
            entry = bet_log.add_bet(
                bookie=str(data.get("bookie", "")).strip(),
                sport=sport,
                match=str(data.get("match", "")).strip(),
                market=str(data.get("market", "")).strip(),
                selection=str(data.get("selection", "")).strip(),
                price=float(data.get("price")),
                stake=float(data.get("stake")),
                source=data.get("source") if data.get("source") in ("manual", "arb_leg") else "manual",
                align_key=data.get("align_key") or None,
                notes=str(data.get("notes", "")).strip(),
                ev=ev,
                snr_bonus=bool(data.get("snr_bonus", False)),
                other_legs=str(data.get("other_legs", "")).strip(),
                match_key=match_key,
                arb_market_id=arb_market_id,
                kickoff_at=kickoff_at,
            )
        except (TypeError, ValueError):
            return jsonify({"error": "price and stake are required numbers"}), 400
        if not entry["bookie"] or not entry["match"] or not entry["selection"]:
            return jsonify({"error": "bookie, match and selection are required"}), 400
        return jsonify(entry), 201

    @app.route("/api/bet_log/bets/<int:bet_id>/resolve", methods=["POST"])
    def api_bet_log_resolve_bet(bet_id: int):
        data = request.get_json(silent=True) or {}
        status = data.get("status")
        if status not in ("open", "won", "lost"):
            return jsonify({"error": "status must be open, won or lost"}), 400
        entry = bet_log.resolve_bet(bet_id, status)
        if entry is None:
            return jsonify({"error": "no such bet"}), 404
        return jsonify(entry)

    @app.route("/api/bet_log/bets/<int:bet_id>", methods=["PATCH"])
    def api_bet_log_update_bet(bet_id: int):
        """Correct any of a bet's own fields after the fact -- price/stake
        typos (see bet_log._EDITABLE_BET_FIELDS), a closing price entered
        once the market goes off, or the SNR-bonus flag. Only the fields
        present in the request body are touched."""
        data = request.get_json(silent=True) or {}
        fields: dict = {}
        try:
            if "bookie" in data:
                fields["bookie"] = str(data["bookie"]).strip()
            if "sport" in data:
                fields["sport"] = str(data["sport"]).strip()
            if "match" in data:
                fields["match"] = str(data["match"]).strip()
            if "market" in data:
                fields["market"] = str(data["market"]).strip()
            if "selection" in data:
                fields["selection"] = str(data["selection"]).strip()
            if "price" in data:
                fields["price"] = float(data["price"])
            if "stake" in data:
                fields["stake"] = float(data["stake"])
            if "ev" in data:
                fields["ev"] = float(data["ev"]) if data["ev"] not in (None, "") else None
            if "notes" in data:
                fields["notes"] = str(data["notes"]).strip()
            if "closing_price" in data:
                fields["closing_price"] = float(data["closing_price"]) if data["closing_price"] not in (None, "") else None
                # A price typed/changed without an explicit timestamp is
                # "right now, by hand" -- the auto job always sends both
                # together, so this branch only fires for manual edits.
                if "closing_captured_at" not in data:
                    fields["closing_captured_at"] = datetime.now(timezone.utc).isoformat()
                    fields["closing_source"] = "manual"
            if "closing_captured_at" in data:
                fields["closing_captured_at"] = str(data["closing_captured_at"]) if data["closing_captured_at"] else None
                if "closing_price" not in data:
                    fields["closing_source"] = "manual"
            # Only the closing-line worker itself sets this (by calling
            # bet_log.update_bet directly, not through this route) -- exposed
            # here too so an explicit value in the request always wins over
            # the manual-edit inference above, rather than being silently
            # dropped.
            if "closing_source" in data:
                fields["closing_source"] = str(data["closing_source"]) if data["closing_source"] else None
            if "snr_bonus" in data:
                fields["snr_bonus"] = bool(data["snr_bonus"])
            if "other_legs" in data:
                fields["other_legs"] = str(data["other_legs"]).strip()
            if "kickoff_at" in data:
                fields["kickoff_at"] = str(data["kickoff_at"]) if data["kickoff_at"] else None
        except (TypeError, ValueError):
            return jsonify({"error": "invalid field value"}), 400
        if not fields:
            return jsonify({"error": "no editable fields in request"}), 400
        try:
            entry = bet_log.update_bet(bet_id, **fields)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        if entry is None:
            return jsonify({"error": "no such bet"}), 404
        return jsonify(entry)

    @app.route("/api/bet_log/bets/<int:bet_id>", methods=["DELETE"])
    def api_bet_log_delete_bet(bet_id: int):
        if not bet_log.delete_bet(bet_id):
            return jsonify({"error": "no such bet"}), 404
        return jsonify({"ok": True})

    @app.route("/api/bet_log/bets.csv")
    def api_bet_log_bets_csv():
        rows = bet_log.snapshot()["bets"]
        buf = io.StringIO()
        fields = [
            "id", "created_at", "bookie", "sport", "match", "market", "selection",
            "price", "stake", "ev", "closing_price", "closing_prices_all",
            "snr_bonus", "source", "other_legs",
            "align_key", "status", "resolved_at", "notes",
        ]
        writer = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
        return Response(
            buf.getvalue(), mimetype="text/csv",
            headers={"Content-Disposition": "attachment; filename=bets.csv"},
        )

    @app.route("/api/bet_log/line_history.csv")
    def api_bet_log_line_history_csv():
        rows = bet_log.line_history_rows()
        buf = io.StringIO()
        fields = ["bet_id", "captured_at", "bookie", "price"]
        writer = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
        return Response(
            buf.getvalue(), mimetype="text/csv",
            headers={"Content-Disposition": "attachment; filename=line_history.csv"},
        )

    @app.route("/api/bet_log/ledger", methods=["POST"])
    def api_bet_log_add_ledger():
        data = request.get_json(silent=True) or {}
        kind = data.get("kind")
        if kind not in ("deposit", "withdrawal"):
            return jsonify({"error": "kind must be deposit or withdrawal"}), 400
        try:
            amount = float(data.get("amount"))
        except (TypeError, ValueError):
            return jsonify({"error": "amount is required"}), 400
        bookie = str(data.get("bookie", "")).strip()
        if not bookie or amount <= 0:
            return jsonify({"error": "bookie and a positive amount are required"}), 400
        entry = bet_log.add_ledger_entry(
            bookie=bookie, kind=kind, amount=amount,
            notes=str(data.get("notes", "")).strip(),
            created_at=data.get("created_at") or None,
        )
        return jsonify(entry), 201

    @app.route("/api/bet_log/ledger/<int:entry_id>/time", methods=["POST"])
    def api_bet_log_update_ledger_time(entry_id: int):
        data = request.get_json(silent=True) or {}
        created_at = data.get("created_at")
        if not created_at:
            return jsonify({"error": "created_at is required"}), 400
        entry = bet_log.update_ledger_time(entry_id, created_at)
        if entry is None:
            return jsonify({"error": "no such entry"}), 404
        return jsonify(entry)

    @app.route("/api/bet_log/ledger/<int:entry_id>", methods=["DELETE"])
    def api_bet_log_delete_ledger(entry_id: int):
        if not bet_log.delete_ledger_entry(entry_id):
            return jsonify({"error": "no such entry"}), 404
        return jsonify({"ok": True})

    @app.route("/api/bet_log/ledger.csv")
    def api_bet_log_ledger_csv():
        rows = bet_log.snapshot()["ledger"]
        buf = io.StringIO()
        fields = ["id", "created_at", "bookie", "kind", "amount", "notes"]
        writer = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
        return Response(
            buf.getvalue(), mimetype="text/csv",
            headers={"Content-Disposition": "attachment; filename=ledger.csv"},
        )

    @app.route("/api/bet_log/bonus_bets", methods=["POST"])
    def api_bet_log_add_bonus_bet():
        data = request.get_json(silent=True) or {}
        try:
            amount = float(data.get("amount"))
        except (TypeError, ValueError):
            return jsonify({"error": "amount is required"}), 400
        bookie = str(data.get("bookie", "")).strip()
        if not bookie or amount <= 0:
            return jsonify({"error": "bookie and a positive amount are required"}), 400
        entry = bet_log.add_bonus_bet(
            bookie=bookie, amount=amount,
            expires_at=str(data.get("expires_at") or "").strip() or None,
            notes=str(data.get("notes", "")).strip(),
        )
        return jsonify(entry), 201

    @app.route("/api/bet_log/bonus_bets/<int:bonus_id>/redeem", methods=["POST"])
    def api_bet_log_redeem_bonus_bet(bonus_id: int):
        data = request.get_json(silent=True) or {}
        entry = bet_log.set_bonus_bet_redeemed(bonus_id, bool(data.get("redeemed", True)))
        if entry is None:
            return jsonify({"error": "no such bonus bet"}), 404
        return jsonify(entry)

    @app.route("/api/bet_log/bonus_bets/<int:bonus_id>", methods=["DELETE"])
    def api_bet_log_delete_bonus_bet(bonus_id: int):
        if not bet_log.delete_bonus_bet(bonus_id):
            return jsonify({"error": "no such bonus bet"}), 404
        return jsonify({"ok": True})

    @app.route("/api/bet_log/bonus_bets.csv")
    def api_bet_log_bonus_bets_csv():
        rows = bet_log.snapshot()["bonus_bets"]
        buf = io.StringIO()
        fields = ["id", "created_at", "bookie", "amount", "expires_at", "status", "redeemed", "notes"]
        writer = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
        return Response(
            buf.getvalue(), mimetype="text/csv",
            headers={"Content-Disposition": "attachment; filename=bonus_bets.csv"},
        )

    @app.route("/match")
    def match_detail():
        sport = _requested_sport()
        store = get_store(sport)
        key = request.args.get("key", "")
        group = store.group_for(key)
        if group is None:
            return render_template("detail.html", missing=True, key=key, sport=sport)
        rep = next(iter(group.events.values()))
        subtitle = f"{rep.competition} -- {rep.start_time.astimezone().strftime('%a %d %b, %H:%M')}"
        clients = store.clients_by_name
        match_urls = {
            detail_bookie_label(b): url
            for b, ev in group.events.items()
            if (url := clients[b].match_url(ev)) is not None
        }
        columns = [detail_bookie_label(b) for b in store.bookie_order]
        poly = group.events.get("polymarket")
        return render_template(
            "detail.html",
            missing=False,
            key=key,
            title=f"{rep.side_a} v {rep.side_b}",
            subtitle=subtitle,
            bookie_columns=columns,
            # Raw bookie keys in column order -- detail.js posts these (not the
            # display labels) when a cell is dismissed, so they line up with
            # how removals are stored/matched (see DataStore._removed_cells).
            bookie_keys=store.bookie_order,
            match_urls=match_urls,
            poly_event_id=poly.event_id if poly else None,
            poly_column=store.bookie_order.index("polymarket") if "polymarket" in store.bookie_order else -1,
            sport=sport,
        )

    @app.route("/api/match")
    def api_match():
        """Every market for one match, rendered from whatever's currently
        cached -- always instant, no network on this request's own thread.
        Each bookie's live props fetch runs detached in the background (see
        _trigger_detail_fetch, called below to make sure a round is either
        already running or gets started) and writes straight into the shared
        detail cache the moment it lands; this route just reads that cache
        through merge_detail_props (fresh={} -> no new fetch, everything
        served from cache) the same way the cell-toggle and arb-plan routes
        already do. That means a fast bookie's fresh price reaches the very
        next poll in seconds, without waiting on a slow/rate-limited one --
        this route used to block on every bookie finishing before painting
        anything, so one congested book (PlayUp, confirmed live at 55s+ under
        combined multi-sport load) held even already-fresh bookies' data
        off-screen for as long as it took."""
        store = get_store(_requested_sport())
        key = request.args.get("key", "")
        as_percentage = request.args.get("pct") == "1"
        # Hide Betfair-only ladder rungs by default; sheet toggle passes bfo=0.
        hide_betfair_only = request.args.get("bfo") != "0"
        group = store.group_for(key)
        if group is None:
            return jsonify({"missing": True})

        _trigger_detail_fetch(store, group)
        empty_fresh = {b: None for b in group.events}
        # `stamps` is when each bookie last gave us anything; `stale_ages` flags
        # exactly which (bookie, category) cells are showing carried-over data.
        props_by_bookie, stamps, stale_ages = store.merge_detail_props(key, empty_fresh, group.events)
        props_by_bookie = _with_moneyline_fallback(props_by_bookie, group.events)
        lines_by_category, category_labels = _assemble_categories(props_by_bookie)
        detail, counts, summary = build_detail(
            lines_by_category, category_labels, store.bookie_order, as_percentage, stale_ages,
            removed=store.removed_cells_for(key), hide_betfair_only=hide_betfair_only,
            sport=store.sport,
        )
        # Heal the Overview's periodically-swept [n/m] + breadcrumb against
        # this cache read so a stale green flag can't outlive the arb it
        # counted (see reconcile_counts).
        store.reconcile_counts(key, counts, summary)
        poly = group.events.get("polymarket")
        detail["poly_event_id"] = poly.event_id if poly else None
        detail["bookies"] = _bookie_status_list(store, group, props_by_bookie, stamps)
        return jsonify(detail)

    @app.route("/api/match/status")
    def api_match_status():
        """Lightweight per-bookie status for the detail sheet's bottom bar,
        polled on its own fast cadence (detail.js) independently of the
        heavier /api/match render -- reads the same cached/in-flight state but
        skips build_detail's full market formatting (a busy MLB match can run
        into the hundreds of categories), so this stays cheap enough to poll
        often. detail.js also uses a change in what this returns as the
        signal to fire an immediate /api/match repaint instead of waiting for
        the next scheduled one -- that's what makes a bookie's column update
        the moment its own background fetch lands, not just every
        AUTO_REFRESH_MS."""
        store = get_store(_requested_sport())
        key = request.args.get("key", "")
        group = store.group_for(key)
        if group is None:
            return jsonify({"missing": True})
        empty_fresh = {b: None for b in group.events}
        props_by_bookie, stamps, _stale_ages = store.merge_detail_props(key, empty_fresh, group.events)
        props_by_bookie = _with_moneyline_fallback(props_by_bookie, group.events)
        return jsonify({"bookies": _bookie_status_list(store, group, props_by_bookie, stamps)})

    @app.route("/api/match/raw")
    def api_match_raw():
        """Download the raw upstream API response(s) one bookie returns for one
        match -- the [D] link in each detail-sheet column header. Runs that
        bookie's live per-match props fetch synchronously (so a fan-out bookie
        like Sportsbet makes several calls) and hands back every response body
        it produced, un-parsed, as a JSON attachment. This is the source of
        truth behind that column, for auditing how a market was aligned/parsed.

        Deliberately a fresh live fetch, not the cached parse: the point is to
        see exactly what the sportsbook is serving right now. It's therefore
        subject to that bookie's rate-limit cooldown -- if parked, the fetch
        raises RateLimited and the download carries an `error` with no bodies."""
        sport = _requested_sport()
        store = get_store(sport)
        key = request.args.get("key", "")
        bookie = request.args.get("bookie", "")
        group = store.group_for(key)
        if group is None or bookie not in group.events:
            return jsonify({"error": "no such match/bookie"}), 404
        event = group.events[bookie]
        method = getattr(store.clients_by_name[bookie], match_props_method_name(sport))
        rep = next(iter(group.events.values()))
        match_label = f"{rep.side_a} v {rep.side_b}"
        error = None
        with capture_responses(bookie) as captured:
            with request_reason(f"raw download ({sport})", match_label):
                try:
                    method(event.event_id)
                except Exception as exc:  # noqa: BLE001 -- surfaced in the payload
                    error = f"{type(exc).__name__}: {exc}"
        payload = {
            "bookie": bookie,
            "sport": sport,
            "match": match_label,
            "event_id": event.event_id,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "request_count": len(captured),
            "responses": captured,
        }
        if error:
            payload["error"] = error
        body = json.dumps(payload, indent=2, ensure_ascii=False)
        safe_id = "".join(c if c.isalnum() or c in "-." else "_" for c in event.event_id)
        filename = f"{bookie}_{sport}_{safe_id}.json"
        return Response(
            body,
            mimetype="application/json",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.route("/api/match/cells", methods=["POST"])
    def api_match_cells():
        """Record or undo a dismissed cell (the user double-clicked a stale
        price on the detail sheet, or hit "restore"), then hand back the sheet
        re-rendered from the last-good cache -- no network, so it repaints
        instantly with the cell gone and the arb recounted. The Overview's own
        [g/y/r] self-heals on its next refresh (remove_cell/restore mark the
        match for a recount; the live moneyline reads the removals at render).

        Body: {key, sport?, action: "remove"|"restore"|"restore_all",
        align_key?, label?, bookie?}. `pct` mirrors the sheet's percentage
        toggle so the repaint matches."""
        store = get_store(_requested_sport())
        payload = request.get_json(silent=True) or {}
        key = payload.get("key", "")
        action = payload.get("action", "")
        group = store.group_for(key)
        if group is None:
            return jsonify({"missing": True})
        if action == "remove":
            store.remove_cell(key, payload["align_key"], payload["label"], payload["bookie"])
        elif action == "restore":
            store.restore_cell(key, payload["align_key"], payload["label"], payload["bookie"])
        elif action == "restore_all":
            store.restore_all(key)
        else:
            return jsonify({"error": f"unknown action {action!r}"}), 400

        # Re-render from the current last-good detail cache (fresh={} -> nothing
        # fetched, everything served from cache) so the response is immediate.
        as_percentage = payload.get("pct") == "1"
        hide_betfair_only = payload.get("bfo") != "0"
        empty_fresh = {b: None for b in group.events}
        props_by_bookie, stamps, stale_ages = store.merge_detail_props(key, empty_fresh, group.events)
        props_by_bookie = _with_moneyline_fallback(props_by_bookie, group.events)
        lines_by_category, category_labels = _assemble_categories(props_by_bookie)
        detail, counts, summary = build_detail(
            lines_by_category, category_labels, store.bookie_order, as_percentage, stale_ages,
            removed=store.removed_cells_for(key), hide_betfair_only=hide_betfair_only,
            sport=store.sport,
        )
        store.reconcile_counts(key, counts, summary)
        poly = group.events.get("polymarket")
        detail["poly_event_id"] = poly.event_id if poly else None
        detail["bookies"] = _bookie_status_list(store, group, props_by_bookie, stamps)
        return jsonify(detail)

    @app.route("/api/arb_plan")
    def api_arb_plan():
        """The double-click "arb window": a concrete execution plan (which
        book to back each leg on, how much to stake, fair value vs the price
        you're taking) for one arbing market.

        `align_key=match_winner` sources the two legs straight from the live
        `group` (arb.moneyline_alignment) -- the same always-fresh prices the
        Overview's cell reads, never the possibly-stale swept detail cache.
        Any other align_key is a prop market: sourced from the detail cache
        (no network -- the same fast path /api/match itself reads) and
        filtered to one `arb_market_id` (see props.OutcomeRow.arb_market_id, only
        unique within one build_outcome_rows call, which is why this redoes
        that one category's clustering rather than trying to look the market
        up some other way).

        `snr_label` (with `bonus_amount`) switches the plan into an SNR
        bonus-bet conversion: the named leg is funded by a stake-not-returned
        bonus bet on a corporate book (it pays out as its odds - 1, and its
        stake is free credit), and the other legs are sized in real cash to
        lock the same profit whichever way it lands -- a bonus conversion, not
        an arb, so it bypasses the arb/cap search (see
        arb_plan.plan_bonus_conversion). Absent it, the normal arb plan below.

        `total_stake` is the total $ to plan for, entered directly (no
        bankroll/Kelly-fraction indirection); `round_to` rounds each leg's
        stake (0 to disable) and is now always honoured, even when that
        guarantees a loss -- the plan also reports the unrounded ("exact")
        stakes/profit alongside so a caller can show both; `max_stake`
        hard-caps the plan's largest leg, scaling every other leg down with
        it (0/absent to disable). Uses arb_plan.find_clean_plan rather than
        plan_from_legs directly -- if `max_stake` doesn't round to a genuine
        profit, it retries at smaller caps ($5 steps) and uses the first one
        that does, reporting whatever cap it actually used as
        `max_stake_used`. See arb_plan.plan_from_legs for the staking math,
        the green/yellow taker-fee cascade, and the EV (devigged-fair-price)
        figure."""
        store = get_store(_requested_sport())
        key = request.args.get("key", "")
        align_key = request.args.get("align_key", "")
        arb_market_id = request.args.get("arb_market_id", type=int)
        total_stake = max(0.0, request.args.get("total_stake", default=500.0, type=float))
        round_to = request.args.get("round_to", default=5.0, type=float)
        max_stake = request.args.get("max_stake", default=50.0, type=float)
        # SNR ("stake not returned") bonus-bet mode: the user has marked one
        # leg (by its outcome label) as funded by a bonus bet on a corporate
        # book. When set, the plan is a bonus conversion (size the cash legs
        # against a fixed bonus), not an arb -- see arb_plan.plan_bonus_conversion.
        snr_label = request.args.get("snr_label", default="", type=str)
        bonus_amount = max(0.0, request.args.get("bonus_amount", default=50.0, type=float))
        # Per-leg book override: the user clicked a book's chip in the arb
        # window to back that leg somewhere other than the automatic best
        # price (see arb_plan.plan_from_legs' forced_bookie_per_leg). A JSON
        # object of {outcome label -> bookie key}; ignored if unparseable so a
        # stray value never breaks the plan.
        book_override: dict[str, str] = {}
        raw_override = request.args.get("book_override", default="", type=str)
        if raw_override:
            try:
                parsed = json.loads(raw_override)
                if isinstance(parsed, dict):
                    book_override = {str(k): str(v) for k, v in parsed.items()}
            except (ValueError, TypeError):
                book_override = {}
        group = store.group_for(key)
        if group is None:
            return jsonify({"missing": True})

        if align_key == MONEYLINE_ALIGN_KEY:
            aligned = arb.moneyline_alignment(group)
            if aligned is None:
                return jsonify({"error": "not enough bookies list this match"})
            rep, side_a, side_b = aligned
            labels = [rep.side_a, rep.side_b]
            # Same None-guard as arb.moneyline_arb's own raw_a/raw_b build: a
            # bookie can list the fixture without pricing this particular
            # side yet, leaving both `p` and `ex` None -- that bookie simply
            # isn't a candidate for this leg, not a None entry in the pool.
            prices_per_leg = [
                {b: (ex if ex is not None else p) for b, (p, ex, _sz) in side.items() if ex is not None or p is not None}
                for side in (side_a, side_b)
            ]
            # bookie -> available size, only where the bookie reports one
            # (currently Betfair -- see NormalizedEvent.available_size_a/b),
            # read by arb_plan.plan_from_legs to stop a stake plan proposing
            # more than the quoted price can actually fill.
            sizes_per_leg = [
                {b: sz for b, (_p, _ex, sz) in side.items() if sz is not None}
                for side in (side_a, side_b)
            ]
            fair_legs = arb.fair_market([side_a, side_b])
            fair_per_leg = [(f.price, f.source) if f is not None else None for f in fair_legs]
            book_refs_per_leg = [{}, {}]
            # Polymarket's outcome token for each leg, aligned to the two names
            # by matching the poly event's own side_a against them -- its listing
            # order can be flipped vs rep's (see moneyline_alignment), so the
            # token can't just be assigned positionally. Feeds the live-depth
            # overlay below; [None, None] when Polymarket doesn't list this match.
            poly_event = group.events.get("polymarket")
            poly_token_per_leg = [None, None]
            if poly_event is not None and poly_event.book_token_id_a is not None:
                if names_match(poly_event.side_a, labels[0]):
                    poly_token_per_leg = [poly_event.book_token_id_a, poly_event.book_token_id_b]
                elif names_match(poly_event.side_a, labels[1]):
                    poly_token_per_leg = [poly_event.book_token_id_b, poly_event.book_token_id_a]
            category_label = label_for(MONEYLINE_ALIGN_KEY, MONEYLINE_ALIGN_KEY)
        else:
            # Same last-good DETAIL cache /api/match's row came from -- NOT
            # the background scanner's own cache (self._props), which can
            # cluster into a different arb_market_id even at the same
            # instant. No live fetch here (empty `fresh`): the row the
            # user double-clicked was already rendered from this cache a
            # moment ago, so re-reading it (not re-fetching) is what keeps
            # this call's arb_market_id meaning the same market -- same
            # pattern api_match_cells uses for its own instant re-render.
            empty_fresh = {b: None for b in group.events}
            props_by_bookie, _stamps, _stale_ages = store.merge_detail_props(key, empty_fresh, group.events)
            props_by_bookie = _with_moneyline_fallback(props_by_bookie, group.events)
            lines_by_category, category_labels = _assemble_categories(props_by_bookie)
            lines_by_bookie = lines_by_category.get(align_key)
            if not lines_by_bookie:
                return jsonify({"error": "this market isn't on the board any more"}), 404
            canonical_subjects = canonical_subject_names(lines_by_category, store.bookie_order)
            removed = _removed_for_align_key(store.removed_cells_for(key), align_key)
            rows = build_outcome_rows(
                lines_by_bookie, store.bookie_order, align_key, format_cells=False,
                removed_cells=removed, canonical_subjects=canonical_subjects, sport=store.sport,
            )
            # Same default-on Betfair-only-row drop build_detail applies (see
            # its hide_betfair_only param) -- without it a market's legs here
            # could include a betfair-only row the detail sheet never showed,
            # which plan_from_legs would then see as an unpriced-on-usable-
            # books leg and refuse to plan the whole market over.
            rows = [row for row in rows if set(row.prices) != {"betfair"}]
            legs_rows = [r for r in rows if r.arb_market_id == arb_market_id]
            if not legs_rows:
                return jsonify({"error": "this market has moved off since you opened it"}), 404
            labels = [r.label for r in legs_rows]
            prices_per_leg = [r.prices for r in legs_rows]
            sizes_per_leg = [r.sizes for r in legs_rows]
            fair_per_leg = [
                (r.fair_price, r.fair_source) if r.fair_price is not None else None for r in legs_rows
            ]
            book_refs_per_leg = [r.book_refs for r in legs_rows]
            # Polymarket outcome token per leg, straight from each row's book
            # refs (bookie -> (condition_id, token_id)); None where this leg has
            # no Polymarket price. Feeds the live-depth overlay below.
            poly_token_per_leg = [(refs.get("polymarket") or (None, None))[1] for refs in book_refs_per_leg]
            category_label = category_labels.get(align_key, align_key)

        # Cap each Polymarket leg at its live order-book depth, fetched on demand
        # (Polymarket's board feed carries none, unlike Betfair). Skipped
        # entirely -- no network -- when no leg lands on Polymarket.
        if any(poly_token_per_leg):
            sizes_per_leg = _with_polymarket_sizes(sizes_per_leg, prices_per_leg, poly_token_per_leg)

        # Bonus-bet conversion when the user has marked a still-present leg SNR;
        # otherwise the normal arb plan. A bonus conversion isn't an arb, so it
        # bypasses find_clean_plan's cap search (max_stake_used stays None).
        if snr_label and snr_label in labels:
            plan = arb_plan.plan_bonus_conversion(
                labels, prices_per_leg, fair_per_leg, book_refs_per_leg,
                labels.index(snr_label), bonus_amount, round_to or None, sport=store.sport,
                sizes_per_leg=sizes_per_leg,
            )
            max_stake_used = None
            if plan is None:
                return jsonify({"error": "no corporate book prices that leg for a bonus bet"})
        else:
            # Map the {label -> bookie} override onto the ordered legs; a leg
            # with no override (or an unknown label) stays None -> auto best.
            forced_bookie_per_leg = [book_override.get(lbl) for lbl in labels] if book_override else None
            plan, max_stake_used = arb_plan.find_clean_plan(
                labels, prices_per_leg, fair_per_leg, book_refs_per_leg, total_stake,
                round_to or None, max_stake or None, sport=store.sport,
                sizes_per_leg=sizes_per_leg, forced_bookie_per_leg=forced_bookie_per_leg,
            )
            if plan is None:
                # The market's still on the board (we found its legs above), it
                # just doesn't arb any more -- the prices moved off after the
                # window was opened. Return the current odds alongside the
                # message so the window keeps showing (and flashing) the live
                # board instead of going blank; the user can watch for it to
                # come back rather than reopening.
                return jsonify(
                    {
                        "error": "this market no longer arbs on books you can bet with",
                        "moved_off": True,
                        "category_label": category_label,
                        "legs": _leg_odds_snapshot(labels, prices_per_leg, fair_per_leg),
                    }
                )

        bonus_mode = plan.tier == "bonus"
        poly = group.events.get("polymarket")
        # {bookie -> cash currently available there} from the bet log (see
        # bet_log.bookie_cash_available) -- lets the modal flag a leg red
        # when its suggested stake outstrips real funds on hand. A bookie
        # with no ledger/bet history at all is absent from this dict, so
        # `cash_available` below is None (unknown), never a false $0.
        cash_by_bookie = bet_log.bookie_cash_available()
        return jsonify(
            {
                "category_label": category_label,
                "tier": plan.tier,
                "edge": plan.edge,
                "edge_exact": plan.edge_exact,
                "total_stake": plan.total_stake,
                "total_stake_exact": plan.total_stake_exact,
                "guaranteed_profit": plan.guaranteed_profit,
                "guaranteed_profit_exact": plan.guaranteed_profit_exact,
                "ev": plan.ev,
                "ev_pct": plan.ev_pct,
                "stakes_rounded": plan.stakes_rounded,
                "capped": plan.capped,
                "liquidity_capped": plan.liquidity_capped,
                # Only differs from the requested max_stake when find_clean_plan
                # had to search a smaller cap to get a plan that rounds to a
                # genuine profit -- None when no cap was requested at all.
                "max_stake_used": max_stake_used,
                # SNR bonus-bet conversion state (see arb_plan.plan_bonus_conversion):
                # bonus_mode true means `total_stake` above is the REAL cash outlay
                # (the bonus leg's stake is free credit, excluded), and the SNR leg
                # pays out at its `net_price` (its effective odds - 1).
                "bonus_mode": bonus_mode,
                "snr_label": snr_label if bonus_mode else "",
                "bonus_amount": bonus_amount if bonus_mode else None,
                "poly_event_id": poly.event_id if poly else None,
                "legs": [
                    {
                        "label": leg.label,
                        "bookie": leg.bookie,
                        "bookie_name": bookie_display_name(leg.bookie),
                        "price": leg.price,
                        "net_price": leg.net_price,
                        "fair_price": leg.fair_price,
                        "fair_source": leg.fair_source,
                        "edge_vs_fair": leg.edge_vs_fair,
                        "stake": leg.stake,
                        "payout": leg.payout,
                        "stake_exact": leg.stake_exact,
                        "payout_exact": leg.payout_exact,
                        "is_polymarket": leg.is_polymarket,
                        # The fee/commission this leg's book charges, surfaced so
                        # the arb window can show the drag explicitly (see
                        # arb.after_fee_price). `fee_kind` is "polymarket_fee"
                        # (an upfront taker fee) or "betfair_commission" (charged
                        # on winnings, only if this leg wins), null for every
                        # other book; `fee_rate` is the nominal rate the modal
                        # prices both the net odds and the $ cost off itself --
                        # done client-side from the raw price so the figure is
                        # right regardless of which tier priced the plan (a
                        # yellow plan quotes raw, pre-fee prices, but the fee is
                        # still really charged). Betfair's rate is per-sport
                        # (None for a sport with no known rate -> no fee shown).
                        "fee_kind": (
                            "polymarket_fee"
                            if leg.bookie == arb.POLYMARKET
                            else "betfair_commission"
                            if leg.bookie == arb.BETFAIR
                            and arb.BETFAIR_COMMISSION_BY_SPORT.get(store.sport) is not None
                            else None
                        ),
                        "fee_rate": (
                            arb.POLYMARKET_SPORTS_FEE_RATE
                            if leg.bookie == arb.POLYMARKET
                            else arb.BETFAIR_COMMISSION_BY_SPORT.get(store.sport)
                            if leg.bookie == arb.BETFAIR
                            else None
                        ),
                        "condition_id": leg.condition_id,
                        "token_id": leg.token_id,
                        "capped": leg.capped,
                        # Cash currently sitting in this leg's bookie account
                        # (see bet_log.bookie_cash_available), or null if
                        # that bookie has no logged deposit/bet history at
                        # all -- the modal only flags a leg red when this is
                        # a known number the stake actually exceeds.
                        "cash_available": cash_by_bookie.get(leg.bookie),
                        # This leg's stake was scaled down because the
                        # bookie's own quoted price doesn't have enough size
                        # behind it to fill the proportional target (see
                        # arb_plan.plan_from_legs' sizes_per_leg) --
                        # available_size is the liquidity ceiling that bound
                        # it, for the modal to show alongside "capped".
                        "liquidity_capped": leg.liquidity_capped,
                        "available_size": leg.available_size,
                        # This leg is funded by the SNR bonus (see is_snr on the
                        # PlannedLeg); `net_price` then carries its effective
                        # "wins as" odds (raw price - 1), and `stake` is the
                        # bonus's face value, not real money at risk.
                        "is_snr": leg.is_snr,
                        # Can this outcome hold a bonus bet at all -- i.e. does any
                        # corporate book price it (not just an exchange/Polymarket)?
                        # Drives whether the modal offers the SNR toggle on this leg.
                        "snr_eligible": any(b in arb.SNR_BONUS_BOOKIES for b in leg.all_prices),
                        # Every bookie's price for this outcome, best first,
                        # each pre-formatted the same way the detail sheet
                        # displays a price -- so the modal can show "the
                        # usual format" without duplicating that formatting
                        # logic in JS. `usable` flags whether it's a book
                        # this plan could actually have backed.
                        "all_prices": [
                            {
                                "bookie": b,
                                "bookie_name": bookie_display_name(b),
                                "price": p,
                                "display": format_price_number(b, p),
                                "is_backed": b == leg.bookie,
                                "usable": b in arb.USABLE_BOOKIES,
                            }
                            for b, p in sorted(leg.all_prices.items(), key=lambda kv: -kv[1])
                        ],
                    }
                    for leg in plan.legs
                ],
            }
        )

    @app.route("/book")
    def book_view():
        return render_template(
            "book.html",
            title=request.args.get("title", "Polymarket"),
            event_id=request.args.get("event_id", ""),
            condition_id=request.args.get("condition_id", ""),
            token_id=request.args.get("token_id", ""),
        )

    @app.route("/api/book")
    def api_book():
        event_id = request.args.get("event_id", "")
        condition_id = request.args.get("condition_id") or None
        if not event_id:
            return jsonify({"error": "missing event_id"}), 400
        try:
            # Tag the order-book fetch's requests for the analytics trace, with
            # the match title as the event. Runs on this request thread, so the
            # reason() tag covers load_book's (record-only instrumented) session
            # directly.
            with request_reason("order book", request.args.get("title") or event_id):
                return jsonify(book_api.load_book(event_id, condition_id))
        except book_api.NoTradeableMarkets as exc:  # expected -- match isn't on Polymarket
            return jsonify({"error": str(exc)})
        except Exception as exc:  # network/parse boundary -- report to the page
            _log.warning("order-book fetch failed for event_id=%s: %s", event_id, exc, exc_info=True)
            return jsonify({"error": str(exc)})

    @app.route("/ingest/goldenbet", methods=["POST", "OPTIONS"])
    def ingest_goldenbet():
        """Receiving dock for the GoldenBet browser extension (see
        extension/goldenbet-firefox/). The extension reads the board/prop JSON
        the site's own page fetches -- past Cloudflare, in the user's real
        session -- and POSTs each captured response here as {url, body} (or a
        list of them). We just hand them to the goldenbet inbox, which the
        bookie client parses on its next tick. See bookies/goldenbet.py for why
        this indirection exists (the endpoint is unreachable by any HTTP client).

        The extension's origin is moz-extension://..., so this route answers the
        CORS preflight and echoes an allow-origin; nothing sensitive is exposed
        (it only accepts odds payloads, and the server binds to 127.0.0.1)."""
        cors = {
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "POST, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type",
        }
        if request.method == "OPTIONS":
            return ("", 204, cors)
        payload = request.get_json(silent=True)
        items = payload if isinstance(payload, list) else [payload]
        accepted = 0
        for item in items:
            if isinstance(item, dict) and "url" in item:
                goldenbet_inbox.ingest(item.get("url", ""), item.get("body"))
                accepted += 1
        return jsonify({"ok": True, "accepted": accepted}), 200, cors

    @app.route("/ingest/bet365", methods=["POST", "OPTIONS"])
    def ingest_bet365():
        """Receiving dock for the bet365 browser extension (see
        extension/bet365-firefox/) -- same shape as /ingest/goldenbet above,
        see that route's docstring and bookies/bet365.py for why this
        indirection exists. One difference: bet365's response bodies are
        NOT JSON (a flat pipe/semicolon text format -- see bookies/bet365.py's
        module docstring), so `body` here is the raw string the extension
        forwarded, not a parsed object."""
        cors = {
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "POST, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type",
        }
        if request.method == "OPTIONS":
            return ("", 204, cors)
        payload = request.get_json(silent=True)
        items = payload if isinstance(payload, list) else [payload]
        accepted = 0
        for item in items:
            if isinstance(item, dict) and "url" in item:
                bet365_inbox.ingest(item.get("url", ""), item.get("body"))
                accepted += 1
        return jsonify({"ok": True, "accepted": accepted}), 200, cors

    _ensure_closing_line_worker()
    return app

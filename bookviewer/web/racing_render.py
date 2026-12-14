"""Turn matched race groups into the row/cell dicts the Racing templates
render -- the racing twin of web/render.py, kept separate for the same reason
racing_store is (racing is an N-runner field, not the two-sided grid).

Nothing here fetches or matches; it formats an already-matched RaceGroup. The
best-price highlight and the dutch legs are both read from racing.best_race_dutch
/ align_runners so the displayed "back this book" and the counted arb can never
disagree.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from ..arb import is_worthwhile_edge
from ..models import RaceEvent
from ..notify import Alert
from ..racing import (
    BETFAIR,
    EXOTIC_PRODUCTS,
    EXTRA_MARKETS,
    AlignedRunner,
    RaceGroup,
    align_runners,
    best_racing_arb,
    confirmed_place_positions,
    group_betfair_commission,
    group_off,
    race_type_code,
    race_type_label,
    runner_back_lay,
    runner_bonus_options,
    runner_place_back_lay,
)
from .racing_store import BookieRacingStatus
from .render import detail_bookie_label

SYDNEY = ZoneInfo("Australia/Sydney")

def _display_place_lay(runner) -> float | None:
    """Betfair's place lay to show as "lay@back", or None when there's no
    genuine two-sided price (a lay AND a back side both present). Shows the FULL
    width of the market exactly as Betfair quotes it online -- including
    junk-wide lays a thin place market rests miles out (back 4.1 / lay 250) --
    rather than suppressing them, so the sheet mirrors the exchange instead of
    hiding a real (if wide) place market. Previously gated on a max back/lay
    ratio, which hid genuinely-wide-but-real markets the user could see on
    Betfair (live-caught 2026-07-29: Taree greyhounds R5 showed one-sided here
    while the exchange had a two-sided lay on every runner). Display-only; the
    arb applies its own far stricter tightness+depth gate in racing.py, so a
    wide displayed lay can never fabricate an arb."""
    lay, back = runner.place_lay_odds, runner.place_odds
    if not lay or not back:
        return None
    return lay


# A place market wider than this back/lay ratio gets NO Fair value: its
# midpoint would be dragged out to a meaningless number by a junk-wide lay
# (back 4.9 / lay 250 -> a nonsense "fair" ~8.0). The lay is STILL SHOWN however
# wide (see _display_place_lay) -- display and Fair are separate: we mirror the
# full exchange book but only fair-price a book tight enough for its midpoint to
# mean something.
FAIR_PLACE_LAY_MAX_RATIO = 4.0


def _fair_place_lay(runner) -> float | None:
    """Betfair's place lay to use for the Fair midpoint, or None when the book
    is too wide to fair-price (lay > FAIR_PLACE_LAY_MAX_RATIO x back). Unlike
    _display_place_lay (which shows the lay however wide), a wide book yields no
    Fair rather than a misleading one."""
    lay, back = runner.place_lay_odds, runner.place_odds
    if not lay or not back or lay > back * FAIR_PLACE_LAY_MAX_RATIO:
        return None
    return lay


def _fmt_edge(edge: float) -> str:
    return f"{edge * 100:+.1f}%"


def _start_fields(race: RaceEvent) -> tuple[int, str]:
    """(epoch seconds, Sydney HH:MM) for a race's jump time -- the epoch feeds a
    live client-side countdown, the string is the human label."""
    dt = race.start_time.astimezone(timezone.utc)
    return int(dt.timestamp()), race.start_time.astimezone(SYDNEY).strftime("%H:%M")


def _arb_text(arb) -> str:
    """One-line description of a back/lay arb for the overview Arb cell, in the
    same shape the two-sided grid uses ("back X / lay Y +z%"). A place-market arb
    is tagged "(place)" so it reads distinctly from a win one."""
    market = "" if getattr(arb, "market", "win") == "win" else f" ({arb.market})"
    return (
        f"{arb.name}{market}: back {detail_bookie_label(arb.back_bookie)} {arb.back_price:.2f}"
        f" / lay Betfair {arb.lay_price:.2f}  {_fmt_edge(arb.edge)}"
    )


def overview_rows(groups: list[RaceGroup], book_order: list[str]) -> list[dict]:
    """One row per matched race, laid out EXACTLY like the two-sided grid: each
    book column is a "Y" flag (does this book price the race), then an Arb
    column carrying the best back-bookie / lay-Betfair arb, then the jump time.
    A single-book race still shows, its lone Y flagged as unmatched. Sorted by
    the store already."""
    rows: list[dict] = []
    for group in groups:
        rep = group.representative()
        epoch, hhmm = _start_fields(rep)
        tier, arb = best_racing_arb(group)
        rows.append(
            {
                "key": group.key,
                "match": f"{rep.venue} R{rep.race_number}",
                # Single-letter race code (T/H/G) so the three codes are told
                # apart at a glance now that all of them share the board.
                "code": race_type_code(rep.race_type),
                "race_type": rep.race_type,
                "country": rep.country or "",
                "bookie_flags": ["Y" if b in group.bookies else "" for b in book_order],
                "unmatched": len(group.bookies) < 2,
                "arb_text": _arb_text(arb) if arb else "",
                "arb_tier": tier,
                "start_epoch": epoch,
                "starts": hhmm,
                # Gone off for real (Betfair), None when no book says -- the
                # countdown then just runs negative for a late race.
                "off": group_off(group),
            }
        )
    return rows


def _fair_price(ar: AlignedRunner, which: str) -> float | None:
    """Approximate fair value for a runner: the midpoint of Betfair's back and
    lay quotes in probability space, inverted back to decimal odds -- exactly
    the "tightest-spread exchange midpoint" the two-sided detail sheet's Fair
    column uses (render._format_fair, source "exchange"), so racing presents
    fair value the same way. Read off the win market's back/lay for the Win
    section and the place market's back/lay for the Place section -- the place
    lay is only present when it's a takeable two-sided price (see racing.py), so a
    Place Fair only shows for a genuinely liquid place market. None when Betfair
    doesn't price the runner (absent, scratched, or missing a back/lay side)."""
    bf = ar.runners.get(BETFAIR)
    if bf is None or bf.scratched:
        return None
    back = bf.win_odds if which == "win" else bf.place_odds
    # A place Fair only shows for a book tight enough to have a meaningful
    # midpoint (lay <= 4x back); a junk-wide place lay is still SHOWN as lay@back
    # but gets no Fair (see _fair_place_lay). The win lay is always used as-is.
    lay = bf.lay_odds if which == "win" else _fair_place_lay(bf)
    if not back or not lay or back <= 1.0 or lay <= 1.0:
        return None
    mid_prob = (1.0 / back + 1.0 / lay) / 2.0
    return 1.0 / mid_prob if mid_prob > 0 else None




# Display order of tote products within one book's columns (unknown names sort
# after, alphabetically). The book's headline product always leads.
_TOTE_ORDER = (
    "TAB pool", "TabTouch tote", "Best Tote", "Mid Tote", "NSW Tote", "VIC Tote", "QLD Tote",
    "Best of 2 Totes", "Ladbrokes Pool", "HK Tote", "Singapore Tote", "NTS tote", "VIC tote", "Tote",
)


def _tote_col_id(book: str, product: str) -> str:
    return f"{book}|{product}"


def _tote_columns(by_book: dict[str, set[str]], headline: dict[str, str], book_order: list[str]) -> list[dict]:
    """One column per (book, tote product) that has a price on this race -- every
    tote that exists, each book's own products grouped together in book order,
    its headline product first."""
    def rank(book, product):
        known = _TOTE_ORDER.index(product) if product in _TOTE_ORDER else len(_TOTE_ORDER)
        return (product != headline.get(book), known, product)

    cols = []
    for book in [b for b in book_order if b in by_book] + sorted(set(by_book) - set(book_order)):
        for product in sorted(by_book[book], key=lambda pr: rank(book, pr)):
            cols.append(
                {
                    "id": _tote_col_id(book, product),
                    "bookie_key": book,
                    "bookie": detail_bookie_label(book),
                    "product": product,
                }
            )
    return cols


def _tote_row(prices: dict[str, float]) -> dict:
    """A runner's tote cells on one market: {column id: price} plus the columns
    that pay most right now (`best`, ties included) for highlighting -- empty
    when every tote agrees, since then no column is better than another."""
    top = max(prices.values()) if prices else None
    best = [k for k, v in prices.items() if v == top] if prices and len(set(prices.values())) > 1 else []
    return {"prices": prices, "best": best}


def _market_row(
    ar: AlignedRunner,
    books: list[str],
    which: str,
    commission: float,
    places: int = 0,
    tote_side: int | None = None,
) -> dict:
    """One runner's row for a market ("win" or "place"): a cell per book with
    that book's price, best (highest) highlighted, Betfair carrying its lay price
    alongside the back; plus this runner's back-bookie/lay-Betfair arb (priced at
    `commission`) for the Arb column and its ranked SNR bonus-bet conversions for
    the Bonus column. For the Place market the arb is the place
    back/lay one and `places` is the confirmed number of places both sides pay
    (0 disables it -- see racing.confirmed_place_positions), keeping the displayed
    per-runner place arb in lockstep with the counted overview arb."""
    core = which in ("win", "place")

    def price(r):
        if r is None:
            return None
        if which == "win":
            return r.win_odds
        if which == "place":
            return r.place_odds
        return r.extras.get(which)

    # A runner a majority of books have scratched is scratched everywhere (see
    # racing.AlignedRunner): no active price, no best highlight, and out of the
    # arb. The lagging books that still quote it get an inferred, italic "Scr".
    active: dict[str, float] = {}
    if not ar.majority_scratched:
        active = {b: price(ar.runners.get(b)) for b in books}
        active = {b: p for b, p in active.items() if p and not ar.runners[b].scratched}
    best_book = max(active, key=active.get) if active else None

    cells = {}
    for b in books:
        r = ar.runners.get(b)
        if r is None:
            cells[b] = None
            continue
        cells[b] = {
            "price": price(r),
            # Betfair carries a lay side; shown as "lay@back" like the two-sided
            # sheet. None for every corporate book (no lay side). The win section
            # shows the win-market lay; the place section shows the place-market
            # lay whenever it's a real two-sided price (see _display_place_lay) --
            # so place reads two-way like win, not the placeholder-only one-way.
            "lay": (r.lay_odds if which == "win" else _display_place_lay(r)) if b == BETFAIR and core else None,
            "scratched": r.scratched,
            # Not this book's own scratch -- inferred from the majority. The
            # sheet renders it as an italic "Scr" (vs the upright "SCR" a book
            # that reported the scratch itself gets).
            "inferred_scratched": ar.majority_scratched and not r.scratched,
            "is_best": (b == best_book) and bool(price(r)) and not r.scratched,
        }
    # Only the fixed win/place markets arb (back a corporate, lay Betfair); the
    # extras markets are display-only -- see racing.EXTRA_MARKETS.
    arb = None
    if which == "win":
        arb = runner_back_lay(ar, commission)
    elif which == "place":
        arb = runner_place_back_lay(ar, commission, places)
    # Every way to convert an SNR bonus bet on this runner, best retention first
    # (racing.runner_bonus_options). Independent of the arb: a bonus converts on
    # ANY runner with a Betfair lay to hedge against, and the best one is usually
    # a long-priced runner that doesn't arb at all. The list is what the Bonus
    # column's menu offers; the head option's retention is the button's label.
    bonus = [
        {
            "bookie": detail_bookie_label(o.bookie),
            # Raw key so the client can bold that book's price cell and look its
            # cash balance up, exactly as the arb cell does with back_bookie_key.
            "bookie_key": o.bookie,
            "back": o.back_price,
            "lay": o.lay_price,
            "retention": o.retention,
            "retention_text": f"{o.retention * 100:.1f}%",
            "lay_size": o.lay_size,
        }
        for o in (runner_bonus_options(ar, commission, which) if core else [])
    ]
    # Every tote's price for this runner on this market (win side on Win rows,
    # place side on Place rows) -- one sheet column per (book, tote product).
    tote_prices: dict[str, float] = {}
    if tote_side is not None and not ar.majority_scratched:
        for b, r in ar.runners.items():
            if r.scratched:
                continue
            for product, pair in r.totes.items():
                if pair[tote_side] is not None:
                    tote_prices[_tote_col_id(b, product)] = pair[tote_side]
    return {
        "number": ar.number,
        "name": ar.name,
        "barrier": next((r.barrier for r in ar.runners.values() if r.barrier), None),
        "scratched": not active,
        # This runner's price in every Tote column (display-only, never arbed).
        "totes": _tote_row(tote_prices),
        "name_conflict": ar.name_conflict,
        "cells": cells,
        # Betfair back/lay midpoint fair value, same as the two-sided sheet's
        # Fair column. Shown for the win market and for a place market tight
        # enough to have a meaningful midpoint (a junk-wide place book still
        # displays its lay but gets no Fair -- see _fair_price / _fair_place_lay).
        "fair": _fair_price(ar, which) if core else None,
        "arb": (
            {
                "edge": _fmt_edge(arb.edge),
                # Numeric edge + colour tier so the client can sort the
                # top-of-sheet arb digest and colour each Arb cell/line by tier
                # (green worthwhile, yellow barely-there), exactly as the
                # two-sided sheet does. Racing has no red tier (both legs are
                # always on books the user holds -- see best_back_lay).
                "edge_num": arb.edge,
                "tier": "green" if is_worthwhile_edge(arb.edge) else "yellow",
                "back_bookie": detail_bookie_label(arb.back_bookie),
                # Raw key so the client can bold the exact back cell (cells are
                # keyed by raw bookie name, not the display label).
                "back_bookie_key": arb.back_bookie,
                "back": arb.back_price,
                "lay": arb.lay_price,
            }
            if arb
            else None
        ),
        "bonus": bonus,
    }


def race_detail(group: RaceGroup, book_order: list[str]) -> dict:
    """One race's sheet, laid out like the two-sided detail sheet: market
    sections (Win, Place) each a runner-row x book-column grid, best price
    highlighted, Betfair showing lay@back, a per-runner Arb column carrying the
    back-bookie / lay-Betfair arb, and a per-runner Bonus column carrying the
    ranked SNR bonus-bet conversions (see racing.runner_bonus_options -- every
    runner with a Betfair lay to hedge against, not only the arbing ones).
    `book_order` fixes the column order (the
    racing-capable books, ALL_CLIENTS order); EVERY racing-capable book gets a
    column, exactly like the two-sided sheet -- a book that doesn't price this
    race just shows empty cells (and reads as "not_listed" in the status bar),
    rather than being dropped so the column set silently shrinks per race."""
    rep = group.representative()
    aligned = align_runners(group)
    epoch, hhmm = _start_fields(rep)
    tier, arb = best_racing_arb(group)
    commission = group_betfair_commission(group)
    # Confirmed places-paid for the place arb (0 if it can't be corroborated) --
    # the SAME gate best_racing_arb used, so the per-runner place arb shown in the
    # Place section matches the counted overview arb.
    places = confirmed_place_positions(group)

    books = list(book_order)
    book_cols = [{"name": b, "label": detail_bookie_label(b)} for b in books]
    tote_by_book: dict[str, set[str]] = {}
    for b, race in group.races.items():
        for r in race.runners:
            if not r.scratched:
                for product, pair in r.totes.items():
                    if pair[0] is not None or pair[1] is not None:
                        tote_by_book.setdefault(b, set()).add(product)
    tote_cols = _tote_columns(
        tote_by_book, {b: r.tote_product for b, r in group.races.items() if r.tote_product}, books
    )

    markets = [
        {
            "key": "win",
            "label": "Win",
            "rows": [_market_row(ar, books, "win", commission, tote_side=0) for ar in aligned],
        },
    ]
    # Place market -- shown if some book prices it (several corporates do, and now
    # Betfair too via its separate place market) or, failing that, a tote place. Carries the place back/lay arb
    # when the places count is confirmed and Betfair's place lay is takeable.
    if any(
        r.place_odds or any(pair[1] for pair in r.totes.values())
        for ar in aligned
        for r in ar.runners.values()
    ):
        markets.append(
            {
                "key": "place",
                "label": "Place",
                "rows": [
                    _market_row(ar, books, "place", commission, places, tote_side=1) for ar in aligned
                ],
            }
        )

    # The extras markets (tote, Top-N) follow Win/Place, each shown only when
    # some book prices it. Each carries the per-book PRODUCT it is (books sell
    # different tote products; Top-N is a standalone bet at some books and only
    # a same-race-multi leg at others), so the sheet labels columns honestly.
    for key, label, kind in EXTRA_MARKETS:
        if kind == "tote":
            continue  # tote columns on Win/Place, not a section (see _tote_columns)
        if not any(key in r.extras for ar in aligned for r in ar.runners.values()):
            continue
        products = {
            b: (race.tote_product if kind == "tote" else race.top_n_product)
            for b, race in group.races.items()
            if any(key in r.extras for r in race.runners)
        }
        markets.append(
            {
                "key": key,
                "label": label,
                "kind": kind,
                "products": {b: v for b, v in products.items() if v},
                "rows": [_market_row(ar, books, key, commission) for ar in aligned],
            }
        )

    return {
        "key": group.key,
        "venue": rep.venue,
        "race_number": rep.race_number,
        "race_type": rep.race_type,
        "race_type_label": race_type_label(rep.race_type),
        "country": rep.country or "",
        "start_epoch": epoch,
        "start_display": hhmm,
        "off": group_off(group),  # real off from Betfair; None = unknown
        "books": book_cols,
        # One column per tote product on offer (see _tote_columns).
        "tote_cols": tote_cols,
        "markets": markets,
        "num_books": len(group.bookies),
        "tier": tier,
        "arb_text": _arb_text(arb) if arb else "",
        # Betfair's per-state racing commission for this race, as a fraction --
        # the client-side staking plan (racing_arb_modal.js) needs it to size
        # the lay stake and net the edge, the same value the per-runner arbs
        # were priced at (group_betfair_commission).
        "commission": commission,
    }


def exotics_payload(group: RaceGroup, source: str | None, approximates) -> dict:
    """The race sheet's Exotics panel: the tote's pools (sizes, open/closed) and,
    for the two-runner pools, a matrix of live approximate dividends. Runner
    names come from the matched field so the matrix reads "#3 Name"; scratched
    runners are left off its axes."""
    rep = group.races.get(source) if source else None
    aligned = align_runners(group)
    runners = [
        {"number": ar.number, "name": ar.name}
        for ar in aligned
        if not ar.majority_scratched and not all(r.scratched for r in ar.runners.values())
    ]
    pools = [
        {"product": p.product, "label": p.label, "total": p.total, "open": p.open}
        for p in (rep.pools if rep is not None else ())
    ]
    markets = []
    for a in approximates:
        combos = [{"sel": list(sel), "price": price} for sel, price in sorted(a.combos.items(), key=lambda kv: kv[1])]
        markets.append(
            {
                "product": a.product,
                "label": a.label,
                "ordered": a.product == "exacta",
                "pool_total": a.pool_total,
                "combos": combos,
            }
        )
    return {
        "source": detail_bookie_label(source) if source else None,
        "pools": pools,
        "runners": runners,
        "markets": markets,
    }


def detail_status_list(
    group: RaceGroup,
    statuses: dict[str, BookieRacingStatus],
    book_order: list[str],
) -> list[dict]:
    """Per-book status for the race sheet's bottom bar, the racing twin of
    web/app.py::_bookie_status_list. Every racing-capable book (book_order),
    not just ones pricing this race, so a book absent from the field reads as
    "not_listed" rather than a silent gap:

      not_listed -- this book doesn't quote this race (not in group.bookies),
        e.g. Betfair carries the meeting but not this leg, or a corporate that
        simply isn't fielding it.
      ok         -- prices this race; `updated` is when its board last fetched
        cleanly, so a book still standing on stale last-good data (its poller
        now failing) shows an age that climbs -- the cue a column is stale.

    Racing has no per-match on-demand fetch (one whole-board poll per book on a
    fixed interval -- see racing_store), so there's no "fetching" state to
    report, unlike the two-sided sheet.

    `updated` is a wall-clock epoch derived from the poller's monotonic stamp
    (now_epoch - elapsed-since-last-ok), so the client can tick a live "Xs ago"
    with the SAME ago() it uses on the two-sided sheet."""
    now_epoch = time.time()
    now_mono = time.monotonic()
    listed = group.bookies
    out: list[dict] = []
    for name in book_order:
        entry = {"id": name, "name": detail_bookie_label(name)}
        if name not in listed:
            entry["state"] = "not_listed"
        else:
            entry["state"] = "ok"
            st = statuses.get(name)
            if st is not None and st.last_ok_monotonic is not None:
                entry["updated"] = now_epoch - (now_mono - st.last_ok_monotonic)
        out.append(entry)
    return out


# -- history ----------------------------------------------------------------

_DIVIDEND_LABELS = {key: label for key, label in EXOTIC_PRODUCTS.values()}
# A logged arb whose back book hadn't refreshed for longer than this (the slow
# poll tier is 20s, so this is a few missed polls) is flagged as likely stale.
STALE_BACK_SECONDS = 60
# An arb first seen this close before the recorded off (Betfair leaving open)
# is flagged "at the off": Betfair sometimes suspends a second or two AFTER the
# race has started, and in that window its prices already move in running
# while still OPEN/pre-play -- caught live 2026-10-16, Albion Park R4: a 10.0
# runner crashed to 4.9/6.8 and the second favourite's lay blew 5.5 -> 12.5 on
# the two polls before suspension, with $1,150 matching in one second.
# Against a corporate's stale pre-jump price that reads as an arb. One poll
# (~5s near the jump) plus that window.
AT_OFF_SECONDS = 15


def arb_alerts(live: list[dict]) -> list[Alert]:
    """The desktop-alert view (notify.py) of RacingHistory.record_groups'
    live arbs: only green ones (worth taking), never a stale back price (the
    same STALE_BACK_SECONDS cut the history flags) or a post-off sighting.

    An alert's identity is the arb -- race, runner, market -- NOT its back
    book: the card follows the arb (book, prices, link refreshed each pass)
    and greys only when the runner stops arbing at every book. Caught live
    2026-10-17: Sportsbet 4.00 came in to 3.80 against a 3.40 lay, still +5%
    with Betr/Playup level at 3.80, but the best back book changed hands, so
    the Sportsbet card greyed and "new" Betr then Playup cards fired for the
    one arb. Same identity the history's arb spells use."""
    out = []
    for a in live:
        if a["market"] not in ("win", "place") or not is_worthwhile_edge(a["edge"]):
            continue
        if a["back_age"] is not None and a["back_age"] > STALE_BACK_SECONDS:
            continue
        out.append(
            Alert(
                key=("racing", a["race"], a["number"], a["market"]),
                edge=a["edge"],
                headline=f"{a['market'].upper()} #{a['number']} @ {a['back']:.2f}",
                line=(
                    f"{detail_bookie_label(a['back_book'])} @ {a['back']:.2f} / lay @ {a['lay']:.2f}"
                    f" ({_fmt_edge(a['edge'])}) · {a['venue']} R{a['race_number']} {a['runner']}"
                ),
                path="/racing/race?" + urlencode({"key": a["race"]}),
                links=tuple(a.get("links") or ()),
                detail=(a["back_book"], a["back"], a["lay"]),
            )
        )
    return out


def _runner_on(race: RaceEvent | None, number: int):
    if race is None:
        return None
    return next((r for r in race.runners if r.number == number), None)


def arb_close_change(
    key: tuple, detail: tuple, groups: dict[str, RaceGroup], book_ages: dict[str, float]
) -> str:
    """What closed an alerted arb, for its grey overlay card: the back and/or
    lay price move since the card last showed it -- its prices are refreshed
    while the arb stays live (notify._refresh_cards) -- ("Sportsbet 5.50 →
    5.00 · lay 5.20 → 5.40"), or why a leg is gone (the race went off, the book
    closed or stopped quoting, its board went stale). `key`/`detail` are
    arb_alerts' -- the detail names the back book the card last showed."""
    _, race_key, number, market = key
    book, back0, lay0 = detail
    label = detail_bookie_label(book)
    group = groups.get(race_key)
    if group is None:
        return "race left the board"
    if group_off(group):
        return "race went off"
    race = group.races.get(book)
    if race is not None and race.book_open is False:
        return f"{label} closed betting"
    runner = _runner_on(race, number)
    bf = _runner_on(group.races.get(BETFAIR), number)
    if runner is not None and runner.scratched:
        return "scratched"
    back = None if runner is None else (runner.win_odds if market == "win" else runner.place_odds)
    lay = None if bf is None else (bf.lay_odds if market == "win" else bf.place_lay_odds)
    parts = []
    if back is None:
        parts.append(f"{label} no longer quoting")
    elif abs(back - back0) > 1e-9:
        parts.append(f"{label} {back0:.2f} → {back:.2f}")
    if lay is None:
        parts.append("Betfair lay gone")
    elif abs(lay - lay0) > 1e-9:
        parts.append(f"lay {lay0:.2f} → {lay:.2f}")
    if parts:
        return " · ".join(parts)
    age = book_ages.get(book)
    if age is not None and age > STALE_BACK_SECONDS:
        return f"{label} price stale ({age:.0f}s old)"
    if market == "place":
        return "prices unchanged (Betfair place lay too thin)"
    return "prices unchanged"


def _book_close_row(b: dict, jump_ts: int | None) -> dict:
    """One book's close record for one race, relative to Betfair's off:
    `open_after` = its last poll saying open minus the jump (seconds; > 0 =
    still taking bets after the off, a LOWER bound -- it closed some time
    before the next poll), `closed_by` = its first poll saying closed minus the
    jump (the UPPER bound). Either is None when unseen or there's no off."""
    def rel(ts):
        return ts - jump_ts if ts is not None and jump_ts is not None else None

    return {
        "book": detail_bookie_label(b["book"]),
        "open_after": rel(b["last_open_ts"]),
        "closed_by": rel(b["closed_ts"]),
        "open_status": b["open_status"],
        "closed_status": b["closed_status"],
    }


def close_lag_rows(rows: list[dict]) -> list[dict]:
    """The close-lag report: every book's close record on every race with a
    recorded off, newest first -- summarised per book client-side (filters)."""
    out = []
    for r in rows:
        day, hhmm = _sydney(r["start_ts"])
        d = _book_close_row(r, r["jump_ts"])
        d.update(
            key=r["race"],
            race=f"{r['venue']} R{r['race_number']}",
            code=race_type_code(r["race_type"]),
            race_type=r["race_type"],
            day=day,
            time=hhmm,
            # How late the race actually went vs its scheduled start.
            late=r["jump_ts"] - r["start_ts"],
            # Betfair's own off window (last open poll .. first off poll).
            off_window=r["jump_ts"] - r["jump_after"] if r["jump_after"] is not None else None,
        )
        out.append(d)
    return out


def arb_spell_rows(rows: list[dict]) -> list[dict]:
    """The arb-durations report: every arb spell (history.arb_spells), newest
    first, summarised client-side so its filters need no round trip.
    `duration` is close minus open (None while still open or never seen
    closing); `resolution` the worse of the open/close poll gaps, i.e. roughly
    how far either end could be off. `stale` = the back price was ever older
    than STALE_BACK_SECONDS (a failing poller's last-good price, not an edge);
    `at_off` = opened within AT_OFF_SECONDS of the recorded off. The
    stale-quote evidence rides along as recorded: which side moved to close
    it (`close_moved`, None for spells from before it was recorded) and, at
    open, when each side last moved and what Betfair was trading."""
    out = []
    for r in rows:
        day, hhmm = _sydney(int(r["open_ts"]))
        gaps = [g for g in (r["open_gap"], r["close_gap"]) if g is not None]
        jump = r["jump_ts"]
        out.append(
            {
                "key": r["race"],
                "race": f"{r['venue']} R{r['race_number']}" if r["venue"] else r["race"],
                "code": race_type_code(r["race_type"]) if r["race_type"] else "",
                "race_type": r["race_type"],
                "day": day,
                "time": hhmm,
                "number": r["number"],
                "runner": r["runner"],
                "market": r["market"],
                "book": detail_bookie_label(r["back_book"]),
                "books": [detail_bookie_label(b) for b in r["back_books"]],
                "duration": round(r["close_ts"] - r["open_ts"], 2) if r["close_ts"] is not None else None,
                "seen_for": round(r["last_ts"] - r["open_ts"], 2),
                "resolution": round(max(gaps), 1) if gaps else None,
                # Already open at the first check after a (re)start.
                "censored": bool(r["open_censored"]),
                "open_edge": r["open_edge"],
                "peak_edge": r["peak_edge"],
                "green": is_worthwhile_edge(r["peak_edge"]),
                "back": r["back"],
                "lay": r["lay"],
                "stale": r["max_back_age"] is not None and r["max_back_age"] > STALE_BACK_SECONDS,
                # Seconds before the off it opened (negative = after).
                "before_off": round(jump - r["open_ts"]) if jump is not None else None,
                "at_off": jump is not None and jump - r["open_ts"] <= AT_OFF_SECONDS,
                "close_moved": r.get("close_moved"),
                "back_moved_age": r.get("back_moved_age"),
                "lay_moved_age": r.get("lay_moved_age"),
                "lay_size": r.get("lay_size"),
                "bf_matched_60s": r.get("bf_matched_60s"),
                "bf_last_trade_age": r.get("bf_last_trade_age"),
                "bf_last_trade_price": r.get("bf_last_trade_price"),
            }
        )
    return out


def _sydney(epoch: int) -> tuple[str, str]:
    """(date "Thu 15 Oct", time "19:42") in Sydney time for a history row."""
    dt = datetime.fromtimestamp(epoch, tz=timezone.utc).astimezone(SYDNEY)
    return dt.strftime("%a %d %b"), dt.strftime("%H:%M")


def _placing_names(placings, names: dict[int, str]) -> list[list[dict]]:
    return [[{"number": n, "name": names.get(n, "")} for n in pos] for pos in (placings or [])]


def _paid(dividends, product: str, number: int) -> float | None:
    """The declared tote dividend `number` paid on `product` ("win"/"place"):
    the amount, 0.0 if the race paid out but not on it, None before a result."""
    if not dividends:
        return None
    return next((amt for prod, sel, amt in dividends if prod == product and number in sel), 0.0)


def _bsp_of(bsp: dict | None, side: str, number: int) -> float | None:
    """Runner `number`'s Betfair Starting Price on `side` ("win"/"place"),
    or None (not reconciled yet, no BSP on that market, or a scratching)."""
    return ((bsp or {}).get(side) or {}).get(number)


def _clv(price: float | None, bsp: float | None) -> float | None:
    """Closing line value of backing at `price` when the side's BSP came out
    at `bsp`: price/BSP - 1, so +10% = took 10% better odds than the close."""
    if not price or not bsp:
        return None
    return price / bsp - 1


def history_list_rows(rows: list[dict]) -> list[dict]:
    """The History list: one row per recorded race, newest first, with its
    result (first three placings by number + name), what the winner paid
    (best closing fixed win anywhere / closing tote win) and its arb summary."""
    out = []
    for r in rows:
        names = {x["number"]: x["name"] for x in r["runners"]}
        day, hhmm = _sydney(r["start_ts"])
        winner = r.get("winner_prices") or {}
        edge = r["best_edge"]
        out.append(
            {
                "key": r["key"],
                "race": f"{r['venue']} R{r['race_number']}",
                "code": race_type_code(r["race_type"]),
                "race_type": r["race_type"],
                "country": r["country"] or "",
                "start_epoch": r["start_ts"],
                "day": day,
                "time": hhmm,
                "books": len(r["books"]),
                "result_status": r["result_status"],
                "placings": _placing_names(r["placings"], names)[:3],
                "winner_fixed": winner.get("win"),
                "winner_tote": winner.get("tote_win"),
                # What the winner's tote actually PAID (declared win dividend).
                "winner_paid": (
                    _paid(r["dividends"], "win", r["placings"][0][0]) if r["placings"] and r["placings"][0] else None
                ),
                # Betfair's actual Starting Price for the winner.
                "winner_bsp": (
                    _bsp_of(r.get("bsp"), "win", r["placings"][0][0]) if r["placings"] and r["placings"][0] else None
                ),
                "arb_count": r["arb_count"],
                "best_edge": edge,
                "best_edge_text": _fmt_edge(edge) if edge is not None else "",
                "arb_tier": ("green" if is_worthwhile_edge(edge) else "yellow") if edge is not None else None,
            }
        )
    return out


def history_arb_rows(data: dict, names: dict[int, str]) -> list[dict]:
    """Every pre-off arb recorded on one race (RacingHistory.race / race_arbs),
    best first -- the History sheet's "Arbs seen" and the live race sheet's
    "Past arbs" panel. win_post_off sightings are left out (see post_off)."""
    return [
        {
            "number": a["number"],
            "runner": a["runner"] or names.get(a["number"], ""),
            "market": a["market"],
            "back_book": detail_bookie_label(a["back_book"]),
            "back_book_key": a["back_book"],
            "best_edge": a["best_edge"],
            "best_edge_text": _fmt_edge(a["best_edge"]),
            "tier": "green" if is_worthwhile_edge(a["best_edge"]) else "yellow",
            "best_back": a["best_back"],
            "best_lay": a["best_lay"],
            "last_edge_text": _fmt_edge(a["last_edge"]) if a["last_edge"] is not None else "",
            # Seconds since the back book's board last refreshed, at the arb's
            # peak -- past STALE_BACK_SECONDS it was likely a stale price.
            "back_age": a.get("back_age"),
            "stale": a.get("back_age") is not None and a["back_age"] > STALE_BACK_SECONDS,
            # Closing line value: the back price taken vs Betfair's actual
            # Starting Price on that side (None until Betfair reconciles).
            "bsp": _bsp_of(data.get("bsp"), a["market"], a["number"]),
            "clv": _clv(a["best_back"], _bsp_of(data.get("bsp"), a["market"], a["number"])),
            "at_off": data.get("jump_ts") is not None
            and a["first_ts"] >= data["jump_ts"] - AT_OFF_SECONDS,
            "first_ts": a["first_ts"],
            "last_ts": a["last_ts"],
        }
        for a in data["arbs"]
        if a["market"] != "win_post_off"
    ]


def history_race_payload(data: dict, book_order: list[str]) -> dict:
    """One recorded race for the History sheet: the closing price grid (same
    market sections and cell shape as the live sheet -- best highlighted,
    Betfair as lay@back), the result + dividends, every arb seen, and the price
    ticks behind the movement chart."""
    runners = data["runners"]
    names = {x["number"]: x["name"] for x in runners}
    finish: dict[int, int] = {}
    for i, pos in enumerate(data["placings"] or []):
        for n in pos:
            finish[n] = i + 1

    closing: dict[str, dict[int, dict[str, dict]]] = {}
    for row in data["closing"]:
        closing.setdefault(row["market"], {}).setdefault(row["number"], {})[row["book"]] = row
    books_seen = {row["book"] for row in data["closing"]} | set(data["books"])
    books = [b for b in book_order if b in books_seen] + sorted(books_seen - set(book_order))

    tote_products = {b: v["tote"] for b, v in (data.get("products") or {}).items() if v.get("tote")}
    # Closing price of every tote product: market "tote:<product>:win|place".
    tote_closing: dict[str, dict[int, dict[str, float]]] = {"win": {}, "place": {}}
    tote_by_book: dict[str, set[str]] = {}
    for row in data["closing"]:
        market = row["market"]
        if not market.startswith("tote:") or row.get("price") is None or row.get("scratched"):
            continue
        product, side = market[5:].rsplit(":", 1)
        tote_closing[side].setdefault(row["number"], {})[_tote_col_id(row["book"], product)] = row["price"]
        tote_by_book.setdefault(row["book"], set()).add(product)
    tote_cols = _tote_columns(tote_by_book, tote_products, books)
    # What the tote actually PAID (TAB's declared dividend -- one national pool,
    # so every Australian tote product settles on it): {side: {number: $}}.
    paid: dict[str, dict[int, float]] = {"win": {}, "place": {}}
    for prod, sel, amount in data["dividends"] or []:
        if prod in paid:
            for n in sel:
                paid[prod][n] = amount

    def section(key: str, label: str, products: dict | None = None) -> dict | None:
        by_number = closing.get(key) or {}
        side = key if key in ("win", "place") else None
        tote_by_number = tote_closing.get(side, {}) if side else {}
        if not any(c.get("price") for cells in by_number.values() for c in cells.values()) and not tote_by_number:
            return None
        lay_key = {"win": "lay", "place": "place_lay"}.get(key)
        rows = []
        for runner in runners:
            n = runner["number"]
            cells_raw = by_number.get(n, {})
            live = {b: c["price"] for b, c in cells_raw.items() if c.get("price") and not c.get("scratched")}
            best = max(live, key=live.get) if live and not runner.get("scratched") else None
            cells = {}
            for b in books:
                c = cells_raw.get(b)
                lay = None
                if lay_key and b == BETFAIR:
                    lay = ((closing.get(lay_key) or {}).get(n, {}).get(b) or {}).get("price")
                if c is None and lay is None:
                    cells[b] = None
                    continue
                cells[b] = {
                    "price": c.get("price") if c else None,
                    "lay": lay,
                    "scratched": bool(c and c.get("scratched")),
                    "is_best": b == best,
                }
            rows.append(
                {
                    "number": n,
                    "name": runner["name"],
                    "barrier": runner.get("barrier"),
                    "scratched": bool(runner.get("scratched")),
                    "finish": finish.get(n),
                    "cells": cells,
                    "totes": _tote_row({} if runner.get("scratched") else dict(tote_by_number.get(n) or {})),
                    # Declared tote dividend for this side; 0 = ran but didn't
                    # pay (unplaced); None = no result yet / not a tote market.
                    "tote_paid": (
                        paid[side].get(n, 0.0 if data["dividends"] else None) if side else None
                    ),
                    # Betfair's actual Starting Price on this side; None before
                    # Betfair reconciles (or on a market with no BSP).
                    "bsp": _bsp_of(data.get("bsp"), side, n) if side else None,
                }
            )
        out = {"key": key, "label": label, "rows": rows}
        if products:
            out["products"] = products
        return out

    markets = [m for m in (section("win", "Win"), section("place", "Place")) if m]
    for key, label, kind in EXTRA_MARKETS:
        if kind == "tote":
            continue  # tote columns on Win/Place (see _tote_columns)
        field_name = "top_n"
        products = {b: v[field_name] for b, v in (data.get("products") or {}).items() if v.get(field_name)}
        m = section(key, label, products)
        if m:
            markets.append(m)

    ticks: dict[str, dict[int, dict[str, list]]] = {}
    for t in data["ticks"]:
        ticks.setdefault(t["market"], {}).setdefault(t["number"], {}).setdefault(t["book"], []).append(
            [t["ts"], t["price"]]
        )
    # Run every series to its closing value, so the line ends at the last
    # recorded price rather than the last (throttled) tick.
    for market, by_number in closing.items():
        if market not in ticks:
            continue
        for n, cells in by_number.items():
            for b, c in cells.items():
                series = ticks[market].setdefault(n, {}).setdefault(b, [])
                if not series or series[-1][0] < c["ts"]:
                    series.append([c["ts"], c["price"]])

    day, hhmm = _sydney(data["start_ts"])
    return {
        "key": data["key"],
        "venue": data["venue"],
        "race_number": data["race_number"],
        "race_type": data["race_type"],
        "race_type_label": race_type_label(data["race_type"]),
        "country": data["country"] or "",
        "start_epoch": data["start_ts"],
        "jump_epoch": data.get("jump_ts"),
        "jump_after": data.get("jump_after"),
        "day": day,
        "time": hhmm,
        "first_seen": data["first_seen"],
        "last_seen": data["last_seen"],
        "books": [{"name": b, "label": detail_bookie_label(b)} for b in books],
        "markets": markets,
        "result_status": data["result_status"],
        "placings": _placing_names(data["placings"], names),
        "dividends": [
            {"product": prod, "label": _DIVIDEND_LABELS.get(prod, prod), "selections": sel, "amount": amount}
            for prod, sel, amount in (data["dividends"] or [])
        ],
        "pools": data["pools"],
        "tote_products": tote_products,
        "tote_cols": tote_cols,
        "arbs": history_arb_rows(data, names),
        # After the off: a book still showing a win price against Betfair's
        # in-running lay (racing.runner_post_off_back_lay) -- what to look at
        # for books that don't close at the jump. Not arbs anyone could trust.
        "post_off": [
            {
                "number": a["number"],
                "runner": a["runner"] or names.get(a["number"], ""),
                "back_book": detail_bookie_label(a["back_book"]),
                "best_edge_text": _fmt_edge(a["best_edge"]),
                "best_back": a["best_back"],
                "best_lay": a["best_lay"],
                "after_off": a["first_ts"] - data["jump_ts"] if data.get("jump_ts") else None,
                "first_ts": a["first_ts"],
                "last_ts": a["last_ts"],
                "back_age": a.get("back_age"),
            }
            for a in data["arbs"]
            if a["market"] == "win_post_off"
        ],
        "ticks": ticks,
        # Each book's own open/closed flag around the off (book_close) -- how
        # long after Betfair's jump it still said it was taking bets.
        "book_close": sorted(
            (_book_close_row(b, data.get("jump_ts")) for b in data.get("book_close") or []),
            key=lambda b: (b["open_after"] is None, -(b["open_after"] or 0)),
        ),
    }


def status_rows(statuses: dict[str, BookieRacingStatus]) -> list[dict]:
    """Per-book poller health for the Racing status bar."""
    out = []
    for name, st in sorted(statuses.items()):
        out.append(
            {
                "bookie": detail_bookie_label(name),
                "ok": st.ok,
                "races": st.races,
                "error": st.error,
            }
        )
    return out


# -- horse page ---------------------------------------------------------------

# Labels for the form service's start-summary splits, in display order.
_FORM_SPLITS = (
    ("overall", "Career"),
    ("track", "This track"),
    ("distance", "This distance"),
    ("trackDistance", "Track & distance"),
    ("firstUp", "First up"),
    ("secondUp", "Second up"),
    ("firm", "Firm"),
    ("good", "Good"),
    ("soft", "Soft"),
    ("heavy", "Heavy"),
    ("synthetic", "Synthetic"),
    ("classSame", "Same class"),
    ("classStronger", "Stronger class"),
)


def _form_payload(form) -> dict | None:
    if form is None:
        return None
    return {
        "age": form.age,
        "sex": form.sex,
        "colour": form.colour,
        "sire": form.sire,
        "dam": form.dam,
        "trainer": form.trainer,
        "trainer_location": form.trainer_location,
        "rider": form.rider,
        "prize_money": form.prize_money,
        "last_starts": form.last_starts,
        "comment": form.comment,
        "days_since_last_run": form.days_since_last_run,
        "summary": [
            {"label": label, "starts": form.summary[key][0], "wins": form.summary[key][1], "places": form.summary[key][2]}
            for key, label in _FORM_SPLITS
            if form.summary.get(key) and form.summary[key][0]  # splits it has actually run in
        ],
        "starts": [
            {
                "date": s.date,
                "venue": s.venue,
                "race_number": s.race_number,
                "finish": s.finish,
                "starters": s.starters,
                "margin": s.margin,
                "distance": s.distance,
                "race_class": s.race_class,
                "track_condition": s.track_condition,
                "odds": s.odds,
                "rider": s.rider,
                "weight": s.weight,
                "position_in_run": s.position_in_run,
                "time": s.time,
                "winner_or_second": s.winner_or_second,
                "replay_url": s.replay_url,
            }
            for s in form.starts
        ],
    }


def horse_payload(
    key: str,
    number: int,
    name: str,
    race: dict,
    form,
    recorded: list[dict],
    race_history: dict | None,
    book_order: list[str],
) -> dict:
    """The horse page: who it is and its form (past starts, from the tote's form
    service), every race of its that the history recorded (closing prices, finish,
    arbs), and its price movement in this race per book. `race` carries the
    race's display fields (venue, race_number, race_type, start_ts, country)."""
    day, hhmm = _sydney(race["start_ts"])
    ticks: dict[str, dict[str, list]] = {}
    tote_products: dict[str, str] = {}
    books: list[str] = []
    runners: list[dict] = []
    if race_history is not None:
        payload = history_race_payload(race_history, book_order)
        ticks = {m: by_n.get(number, {}) for m, by_n in payload["ticks"].items()}
        runners = [
            {"number": r["number"], "name": r["name"], "scratched": r["scratched"]}
            for r in (payload["markets"][0]["rows"] if payload["markets"] else [])
        ]
        tote_products = {
            b: v["tote"] for b, v in (race_history.get("products") or {}).items() if v.get("tote")
        }
        books = [b["name"] for b in payload["books"]]
    return {
        "key": key,
        "number": number,
        "name": name,
        "race": {
            "venue": race["venue"],
            "race_number": race["race_number"],
            "race_type_label": race_type_label(race["race_type"]),
            "country": race.get("country") or "",
            "start_epoch": race["start_ts"],
            "day": day,
            "time": hhmm,
        },
        "form": _form_payload(form),
        "recorded": [
            {
                "key": r["key"],
                "race": f"{r['venue']} R{r['race_number']}",
                "day": _sydney(r["start_ts"])[0],
                "time": _sydney(r["start_ts"])[1],
                "number": r["number"],
                "scratched": r["scratched"],
                "finish": r["finish"],
                "starters": sum(len(p) for p in (r["placings"] or [])) or None,
                "result_status": r["result_status"],
                "best_fixed": r["best_fixed"],
                "best_tote": r["best_tote"],
                "betfair_lay": r["betfair_lay"],
                "tote_paid_win": _paid(r["dividends"], "win", r["number"]),
                "tote_paid_place": _paid(r["dividends"], "place", r["number"]),
                "bsp_win": _bsp_of(r.get("bsp"), "win", r["number"]),
                "bsp_place": _bsp_of(r.get("bsp"), "place", r["number"]),
                "arbs": [
                    {
                        "market": a["market"],
                        "back_book": detail_bookie_label(a["back_book"]),
                        "best_edge_text": _fmt_edge(a["best_edge"]),
                        "tier": "green" if is_worthwhile_edge(a["best_edge"]) else "yellow",
                    }
                    for a in r["arbs"]
                ],
                "is_this_race": r["key"] == key,
            }
            for r in recorded
        ],
        # Price movement in THIS race, shaped like the history sheet's ticks but
        # for one runner: {market: {book: [[ts, price], ...]}}.
        "ticks": ticks,
        "tote_products": tote_products,
        "books": [{"name": b, "label": detail_bookie_label(b)} for b in books],
        # The race's field, for the chart's runner picker (the others' ticks come
        # from the race-history endpoint on demand).
        "runners": runners,
    }

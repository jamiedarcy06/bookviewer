"""Presentation helpers for the web UI: they turn a DataStore snapshot into the
plain row/cell dicts the Jinja templates render.

This is where every formatting rule, colour tier, and best-odds/arb highlight
lives -- the overview grid's Arb cell (`_arb_cell`), the detail sheet's
best-odds highlighting (`_best_bookies`), age/count formatting, and so on. The
arb-cell colour tiers are emitted as CSS class names ("green"/"yellow"/"red");
the matching colour hexes live in the stylesheet (ARB_GREEN 198,239,206 etc.).
"""
from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from ..arb import USABLE_BOOKIES, MoneylineArb, best_moneyline_arb
from ..arb_scan import (
    MONEYLINE_ALIGN_KEY,
    ArbCounts,
    ArbSummary,
    _removed_for_align_key,
    count_and_describe_in_rows,
)
from .. import ev as ev_mod
from .. import us_layout
from ..matching import MatchedEvent
from ..props import (
    OutcomeRow,
    build_outcome_rows,
    canonical_subject_names,
    category_sort_key,
    has_any_real_book,
    label_for,
)

# -- shared bookie-name formatting -------------------------------------------

# Betfair volume isn't fetched reliably, so it's excluded.
VOLUME_COLUMN_BOOKIES = ["polymarket", "kalshi"]
SYDNEY_TZ = ZoneInfo("Australia/Sydney")

_DISPLAY_NAME_OVERRIDES = {
    "tab": "TAB",
    "tabtouch": "TabTouch",
    "pointsbet": "PointsBet",
    "picklebet": "Pickle",
    "betright": "BetRight",
    "playup": "PlayUp",
    "goldenbet": "GoldenBet",
    "predictfun": "predict.fun",
    "fourcasters": "4casters",
    "fourcodds": "4codds*",
    "bestbook": "BestBook*",
    "polymarket_us": "Poly US",
}
_ARB_NICKNAMES = {
    "polymarket": "Poly",
    "polymarket_us": "PolyUS",
    "kalshi": "Ksh",
    "pinnacle": "Pinny",
    "betr": "Betr",
    "betright": "B/rgt",
    "sportsbet": "S/bet",
    "tab": "TAB",
    "tabtouch": "T/tch",
    "ladbrokes": "L/brk",
    "betfair": "B/fair",
    "pointsbet": "P/bet",
    "unibet": "Uni",
    "picklebet": "Pickle",
    "playup": "P/up",
    "goldenbet": "Gold",
}


def bookie_display_name(bookie: str) -> str:
    return _DISPLAY_NAME_OVERRIDES.get(bookie, bookie.capitalize())


def detail_bookie_label(bookie: str) -> str:
    # The detail sheet uses a plain capitalise-first, not the overview overrides.
    return bookie[:1].upper() + bookie[1:]


def _arb_nickname(bookie: str) -> str:
    return _ARB_NICKNAMES.get(bookie, bookie_display_name(bookie))


# -- formatting ---------------------------------------------------------------


def _describe_arb(arb: MoneylineArb) -> str:
    return (
        f"{_arb_nickname(arb.leg_a.bookie)} {arb.leg_a.price:.2f}"
        f" / {_arb_nickname(arb.leg_b.bookie)} {arb.leg_b.price:.2f}"
        f"  {arb.edge * 100:+.1f}%"
    )


def _format_counts(counts: ArbCounts) -> str:
    return f"[{counts.green}/{counts.yellow}/{counts.red}]"


def _describe_summary(summary: ArbSummary) -> str:
    """A brief breadcrumb for a non-moneyline arb the [n/m] alone can't point
    at: the market, the books to back, and the edge -- e.g. "Set Handicap:
    Betr/Poly +2.3%". Kept terse on purpose (the full leg-by-leg sheet is one
    click into the match)."""
    books = "/".join(_arb_nickname(b) for b in summary.leg_bookies)
    return f"{label_for(summary.align_key, summary.align_key)}: {books} {summary.edge * 100:+.1f}%"


def _counts_tier(counts: ArbCounts) -> str:
    if counts.realisable:
        return "green"
    if counts.pre_fee_realisable:
        return "yellow"
    return "red"


def format_age(seconds: float) -> str:
    if seconds < 0:
        return "0s"
    if seconds < 60:
        return f"{int(seconds)}s"
    minutes, secs = divmod(int(seconds), 60)
    if minutes < 60:
        return f"{minutes}m {secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def _format_volume(volume: float | None) -> str:
    if volume is None:
        return "-"
    if volume >= 1_000_000:
        return f"${volume / 1_000_000:.1f}M"
    if volume >= 1_000:
        return f"${volume / 1_000:.0f}K"
    return f"${volume:.0f}"


# -- overview grid ------------------------------------------------------------


def _representative_event(group: MatchedEvent, bookie_order: list[str]):
    for bookie in bookie_order:
        if bookie in group.events:
            return group.events[bookie]
    return None


def _start_time_key(group: MatchedEvent):
    return next(iter(group.events.values())).start_time


def _has_started(group: MatchedEvent) -> bool:
    if any(e.is_live for e in group.events.values()):
        return True
    start = _start_time_key(group)
    now = datetime.now(timezone.utc) if start.tzinfo else datetime.now()
    return start <= now


def _arb_cell(
    group: MatchedEvent,
    counts: ArbCounts | None,
    summary: ArbSummary | None,
    bookie_order: list[str],
    removed: frozenset[tuple[str, str, str]] | None = None,
    sport: str | None = None,
) -> tuple[str, str | None]:
    """Overview Arb cell text + colour tier, best-tier-wins.

    The moneyline is folded in live from the poll (best_moneyline_arb +
    ArbCounts.plus_moneyline) rather than counted by the sweep, so the
    [green/yellow/red] can never lag or contradict the arb it describes (see
    MONEYLINE_ALIGN_KEY). A moneyline arb is then described in words; otherwise,
    if the sweep found a non-moneyline arb, `summary` points at it so the cell
    isn't just a bare [n/m].

    `removed` is the match's dismissed cells. Its match_winner entries are
    handed to best_moneyline_arb so a dismissed moneyline price stops feeding
    the live head-to-head arb here; the swept non-moneyline removals are
    already baked into `counts` upstream (see DataStore._recompute_counts)."""
    rep = _representative_event(group, bookie_order)
    removed_sides = set(_removed_for_align_key(removed, MONEYLINE_ALIGN_KEY))
    tier, arb = best_moneyline_arb(group, rep, removed_sides=removed_sides or None, sport=sport)
    display = (counts if counts is not None else ArbCounts(0, 0, 0)).plus_moneyline(tier)
    show_counts = counts is not None or tier is not None
    prefix = f"{_format_counts(display)} " if show_counts else ""
    if arb is not None:
        return f"{prefix}{_describe_arb(arb)}", _counts_tier(display)
    if show_counts and display.any:
        text = _format_counts(display)
        if summary is not None:
            text = f"{text} {_describe_summary(summary)}"
        return text, _counts_tier(display)
    return "", None


def overview_rows(board: dict, load_live: bool, bookie_order: list[str], sport: str | None = None) -> list[dict]:
    """The grid's rows, sorted/filtered by start time. Every fixture is shown,
    including ones that list on only a single bookie (a size-1 group) -- those
    render with just their one book's column filled and no arb (nothing to
    compare against). Started matches stay hidden unless load_live."""
    matched: list[MatchedEvent] = board["matched"]
    arb_counts: dict[str, ArbCounts] = board["arb_counts"]
    arb_summaries: dict[str, ArbSummary] = board["arb_summaries"]
    scanned_at: dict[str, datetime] = board["scanned_at"]
    removed_cells: dict[str, frozenset[tuple[str, str, str]]] = board.get("removed_cells", {})
    scan_disabled: set[str] = board.get("scan_disabled", set())

    eligible = list(matched)
    if not load_live:
        eligible = [g for g in eligible if not _has_started(g)]
    eligible.sort(key=_start_time_key)

    now = datetime.now()
    rows = []
    for group in eligible:
        rep = _representative_event(group, bookie_order)
        if rep is None:
            continue
        counts = arb_counts.get(group.key)
        summary = arb_summaries.get(group.key)
        arb_text, arb_tier = _arb_cell(
            group, counts, summary, bookie_order, removed_cells.get(group.key), sport
        )

        scanned = scanned_at.get(group.key)
        scanned_suffix = f" ({format_age((now - scanned).total_seconds())})" if scanned else ""

        volumes = []
        for bookie in VOLUME_COLUMN_BOOKIES:
            ev = group.events.get(bookie)
            volumes.append(_format_volume(ev.volume if ev else None))

        poly = group.events.get("polymarket")
        rows.append(
            {
                "key": group.key,
                "match": f"{rep.side_a} v {rep.side_b}",
                "is_live": rep.is_live,
                # Not being background-scanned (starts beyond the scan horizon
                # -- see DataStore._push_scan_targets); the grid greys the
                # title to signal this. Opening the match still fetches its
                # markets live regardless.
                "scan_disabled": group.key in scan_disabled,
                "scanned_suffix": scanned_suffix,
                "volume": " / ".join(volumes),
                "competition": rep.competition,
                "bookie_flags": ["Y" if b in group.bookies else "" for b in bookie_order],
                # Single-book fixture: nothing matched against it, so its lone
                # "Y" is flagged red in the grid.
                "unmatched": len(group.bookies) < 2,
                "arb_text": arb_text,
                "arb_tier": arb_tier,
                "starts": rep.start_time.astimezone(SYDNEY_TZ).strftime("%a %d %b, %H:%M"),
                # For the Polymarket order-book drill-down (double-click the
                # Polymarket cell) -- the match's own Polymarket event id, if it
                # lists on Polymarket at all.
                "poly_event_id": poly.event_id if poly else None,
            }
        )
    return rows


def bookie_status(board: dict, bookie_order: list[str]) -> list[dict]:
    """Per-bookie refresh state for the bottom status bar: name, event count,
    and when it last updated (epoch seconds, or null). The browser turns the
    timestamp into a live-ticking "Xs ago" so the bar shows how long since each
    book last refreshed without a server round-trip every second.

    Also carries `error` (this book is currently failing its fetch/scan -- the
    bar shows its name red; the error text itself stays out of the UI and goes
    to stdout/logs) and `acked` (the user double-clicked to acknowledge it).
    `id` is the raw bookie key the acknowledge endpoint expects."""
    errors = board.get("book_errors", {})
    acked = board.get("acked_errors", {})
    out = []
    for bookie in bookie_order:
        ts = board["last_update"].get(bookie)
        out.append(
            {
                "id": bookie,
                "name": bookie_display_name(bookie),
                "events": board["event_counts"].get(bookie, 0),
                "updated": ts.timestamp() if ts else None,
                "error": bookie in errors,
                "acked": bookie in acked,
            }
        )
    return out


# -- detail sheet -------------------------------------------------------------


def _best_bookies(prices: dict[str, float]) -> set[str]:
    if not prices:
        return set()
    best = max(round(p, 2) for p in prices.values())
    return {b for b, p in prices.items() if round(p, 2) == best}


def _best_usable_bookies(prices: dict[str, float], best_bookies: set[str]) -> set[str]:
    if best_bookies & USABLE_BOOKIES:
        return set()
    usable = {b: p for b, p in prices.items() if b in USABLE_BOOKIES}
    return _best_bookies(usable)


def _arb_back_bookie(row: OutcomeRow) -> str | None:
    """The bookie whose price you'd actually back for this arbing leg: the best
    executable price, restricted to books the user can bet on for the realisable
    (green/yellow) tiers, exactly as the Overview's leg pick does it. This is the
    cell the sheet bolds (the "Back X" the breadcrumb names) so the highlighted
    price and the description can't point at two different books. None when the
    row isn't an arb."""
    if row.arb_edge is None or not row.prices:
        return None
    prices = row.prices
    if row.arb_tier in ("green", "yellow"):
        # Realisable tiers price their legs on books the user can actually bet
        # with -- the same restriction the Overview's leg pick uses -- so the
        # "Back X" book is one you can place, not an offshore best price this
        # row's green/yellow colour promised was takeable. A green/yellow row
        # arbs on usable books, so at least one usable book prices this leg.
        usable = {b: p for b, p in prices.items() if b in USABLE_BOOKIES}
        if usable:
            prices = usable
    return max(prices, key=prices.get)


def _arb_description(row: OutcomeRow) -> str:
    best_bookie = _arb_back_bookie(row)
    if best_bookie is None:
        return ""
    best_price = row.prices[best_bookie]
    implied_pct = 100.0 / best_price
    return (
        f"Back {detail_bookie_label(best_bookie)} @{best_price:.2f} "
        f"({implied_pct:.1f}%) [{row.arb_edge * 100:+.1f}% edge]"
    )


_FAIR_SOURCE_TITLES = {
    "exchange": "Fair value: tightest-spread exchange (Polymarket/Kalshi/Betfair) midpoint",
    "pinnacle": "Fair value: Pinnacle, devigged",
    "all_books": "Fair value: best price per leg across every listed book, devigged",
}


def _format_fair(row: OutcomeRow, as_percentage: bool) -> tuple[str, str | None]:
    """Detail sheet's Fair cell for one outcome row: its approximate
    fair-value price or implied percentage (see arb.fair_market), plus a
    hover title naming which tier produced it. Blank text and None title
    when the row has no fair value -- its market isn't one of the
    hand-verified two-way shapes, or some leg of it had no price to compute
    from at all (see props.build_outcome_rows)."""
    if row.fair_price is None:
        return "", None
    text = f"{100.0 / row.fair_price:.1f}%" if as_percentage else f"{row.fair_price:.2f}"
    return text, _FAIR_SOURCE_TITLES.get(row.fair_source)


_EV_SOURCE_NAMES = {"fourcodds": "4codds", "bestbook": "BestBook","fourcasters": "4casters", "polymarket_us": "Poly US"}


def _ev_fair_title(fair) -> str:
    names = ", ".join(_EV_SOURCE_NAMES.get(s, detail_bookie_label(s)) for s in fair.sources)
    return f"Fair value (+EV model): {names}"


def _ev_description(ev_rows: list) -> str:
    """The +EV column for one outcome row: the best +EV book first, then how
    many other bettable books also beat fair. EV is after fee/commission."""
    best = ev_rows[0]
    text = f"+{best.ev * 100:.1f}% {detail_bookie_label(best.bookie)} @{best.price:.2f}"
    if len(ev_rows) > 1:
        text += f" (+{len(ev_rows) - 1} more)"
    return text


def build_detail(
    lines_by_category: dict[str, dict[str, list]],
    category_labels: dict[str, str],
    bookie_order: list[str],
    as_percentage: bool,
    stale_ages: dict[tuple[str, str], float] | None = None,
    removed: frozenset[tuple[str, str, str]] | None = None,
    hide_betfair_only: bool = True,
    sport: str | None = None,
) -> tuple[dict, ArbCounts, ArbSummary | None]:
    """Build the match detail sheet: turn each bookie's per-category lines into
    the rendered sheet structure the
    template paints (category header rows + per-outcome rows with best-odds/arb
    highlighting), plus the "Arb [green/yellow/red]" header count.

    `stale_ages` (from DataStore.merge_detail_props) maps (bookie, align_key)
    to an age in seconds for any category this cycle's fetch didn't actually
    reconfirm -- carried-over data the caller couldn't tell apart from a
    genuinely withdrawn market, so it's shown rather than dropped. Every
    bookie cell in that category gets its age appended in brackets and a
    "stale" class layered on top of whatever else applies -- best-odds
    highlighting included, since carried-over data can still be the best
    price on offer, just not confirmed this cycle.

    Returns the rendered dict *and* a freshly-computed ArbCounts + best-arb
    breadcrumb, so the caller can reconcile the Overview's cached
    (periodically-swept) count and summary for this match against what the
    detail actually fetched live -- otherwise the grid can keep painting a
    stale green [g/y/r] for an arb that has since moved off, with nothing
    showing when you open the sheet. The returned count is the
    *non-moneyline* one for exactly that reconcile (the grid owns the live
    moneyline separately -- see MONEYLINE_ALIGN_KEY); the sheet's own header,
    inside the dict, still counts the moneyline off the rows it shows."""
    stale_ages = stale_ages or {}
    sections = []
    # The match's canonical side names (from its moneyline), so every
    # handicap/total row spells each side the way the Overview does -- computed
    # once here and threaded through, and mirrored identically in the swept
    # count path (arb_scan.count_and_describe) so the rewritten row label, which
    # is the identity removed_cells is matched on, can't drift between them.
    canonical_subjects = canonical_subject_names(lines_by_category, bookie_order)
    computed_for_count: list[tuple[str, list[OutcomeRow]]] = []
    # US leagues show +EV (ev.py, the same model as the +EV board) in place of
    # arbs: the Arb column, header, summary and highlights all read EV there.
    ev_mode = sport in us_layout.US_SPORTS
    ev_total = 0
    for align_key in sorted(lines_by_category, key=category_sort_key):
        lines_by_bookie = lines_by_category[align_key]
        if not has_any_real_book(lines_by_bookie):
            continue
        outcome_rows = build_outcome_rows(
            lines_by_bookie,
            bookie_order,
            align_key,
            as_percentage=as_percentage,
            removed_cells=_removed_for_align_key(removed, align_key),
            canonical_subjects=canonical_subjects,
            sport=sport,
        )
        # EV runs before the Betfair-only filter: a hidden Betfair-only Under
        # still makes Betfair a two-sided fair source for its Over.
        ev_by_row, ev_fairs = (
            ev_mod.evaluate_rows(outcome_rows, align_key, sport) if ev_mode else ({}, {})
        )
        if hide_betfair_only:
            # Betfair is an exchange and floods deep ladders (esp. AFL Line /
            # Total Points) with handicap/total rungs no other book quotes.
            # Drop any row whose only price is Betfair's -- it can't line up
            # with, or arb against, anything, so it's pure noise on the sheet.
            # A rung Betfair shares with even one other book still has both
            # bookies in `prices` and stays. `computed_for_count` gets the
            # filtered rows too, so the header's Arb [g/y/r] counts exactly
            # what's shown. On by default; the sheet's toggle turns it off.
            outcome_rows = [row for row in outcome_rows if set(row.prices) != {"betfair"}]
        if not outcome_rows:
            continue
        computed_for_count.append((align_key, outcome_rows))

        rendered_rows = []
        for row in outcome_rows:
            best = _best_bookies(row.prices)
            best_usable = _best_usable_bookies(row.prices, best)
            row_evs = [e for e in ev_by_row.get(id(row), []) if e.ev > 0.0]
            ev_bookies = {e.bookie for e in row_evs}
            # The one cell to back for this arbing leg -- bolded so the price
            # the arb actually rides on stands out from the other books quoting
            # the same outcome (see _arb_back_bookie).
            arb_leg_bookie = _arb_back_bookie(row) if row.arb and not ev_mode else None
            cells = []
            for bookie in bookie_order:
                text = row.cells.get(bookie, "")
                cls = None
                if "@" in text and "(" not in text:
                    cls = "grey"  # bare bid@offer fallback -- greyed out
                if bookie in best:
                    cls = "best"
                elif bookie in best_usable:
                    cls = "best-usable"
                age = stale_ages.get((bookie, align_key)) if text else None
                if age is not None:
                    text = f"{text} [{format_age(age)}]"
                    cls = f"{cls} stale" if cls else "stale"
                if bookie == arb_leg_bookie:
                    cls = f"{cls} arb-leg" if cls else "arb-leg"
                if bookie in ev_bookies:
                    cls = f"{cls} ev-leg" if cls else "ev-leg"
                cell = {"text": text, "cls": cls}
                # Double-clicking a Polymarket price cell opens that specific
                # market's order book (OutcomeRow.book_refs carries the
                # conditionId/tokenId down).
                # Poly US carries refs too (slug, side) but only for the +EV
                # depth, not this Polymarket-CLOB viewer.
                ref = row.book_refs.get(bookie) if bookie == "polymarket" else None
                if ref is not None:
                    cell["book"] = {"condition_id": ref[0], "token_id": ref[1]}
                cells.append(cell)
            fair_text, fair_title = _format_fair(row, as_percentage)
            if ev_mode:
                # The Fair column shows the EV model's fair, so the +EV figure
                # beside it is checkable by eye; blank where the model has none.
                fair = ev_fairs.get(id(row))
                if fair is None:
                    fair_text, fair_title = "", None
                else:
                    fair_text = f"{fair.prob_a * 100:.1f}%" if as_percentage else f"{1.0 / fair.prob_a:.2f}"
                    fair_title = _ev_fair_title(fair)
                ev_total += len(row_evs)
                rendered_rows.append(
                    {
                        "label": row.label,
                        "cells": cells,
                        "arb": False,
                        "arb_tier": None,
                        "arb_edge": None,
                        "arb_text": "",
                        "arb_market_id": None,
                        "ev": row_evs[0].ev if row_evs else None,
                        "ev_text": _ev_description(row_evs) if row_evs else "",
                        "ev_title": "\n".join(
                            f"{detail_bookie_label(e.bookie)} @{e.price:.2f}: +{e.ev * 100:.1f}% "
                            f"(fair {e.fair_price:.2f})"
                            for e in row_evs
                        ) or None,
                        "fair_text": fair_text,
                        "fair_title": fair_title,
                        # The click-through (ev.explain): every source behind
                        # the fair and every book on both sides -- +EV rows
                        # only, so the sheet's payload stays small.
                        "ev_detail": row_evs[0].explain() if row_evs and row_evs[0].explain else None,
                    }
                )
                continue
            rendered_rows.append(
                {
                    "label": row.label,
                    "cells": cells,
                    "arb": row.arb,
                    # Green/yellow/red matching the Overview, so the row-level
                    # highlight can't contradict the cell that points at it (a
                    # fee-erased arb reads yellow here, not green).
                    "arb_tier": row.arb_tier,
                    # Numeric edge (fraction) so the client can sort the
                    # top-of-sheet arbs summary descending without parsing it
                    # back out of arb_text. Same value for every leg of one
                    # market (see props.build_outcome_rows).
                    "arb_edge": row.arb_edge,
                    "arb_text": _arb_description(row),
                    # Which arbing market this row belongs to (see
                    # OutcomeRow.arb_market_id) -- detail.js needs it to ask
                    # /api/arb_plan for exactly this market's legs when the
                    # row's Arb cell is double-clicked.
                    "arb_market_id": row.arb_market_id,
                    # Detail sheet's Fair column -- rendered outside `cells`
                    # (it has no bookie of its own) and spliced in at the
                    # Polymarket column by detail.js, same pattern as its
                    # header (see templates/detail.html).
                    "fair_text": fair_text,
                    "fair_title": fair_title,
                }
            )
        sections.append(
            {
                "label": category_labels.get(align_key, align_key),
                "align_key": align_key,
                "ev_mode": ev_mode,
                "rows": rendered_rows,
                "subjects": [row.subject for row in outcome_rows],
            }
        )
    if sport in us_layout.US_SPORTS:
        # Overarching groups (Moneyline / Line / Total Points / 1x2 / Scores /
        # player-by-player / unmatched) -- ordering only, see us_layout.
        sections = us_layout.arrange(sport, sections)
    else:
        for section in sections:
            section.pop("subjects", None)
            section["key"] = section["align_key"]

    # Header: counted straight off the rows just rendered -- moneyline included
    # -- so the "Arb [g/y/r]" and the highlighted cells below it can't disagree.
    header_counts, summary = count_and_describe_in_rows(computed_for_count, sport)
    # Reconcile value handed back to the Overview: the *non*-moneyline count,
    # because the grid folds the live-poll moneyline in itself (see
    # MONEYLINE_ALIGN_KEY / render._arb_cell). Passing the moneyline-inclusive
    # header count would make the grid double-count the head-to-head. The
    # summary already skips the moneyline, so it carries over unchanged.
    overview_counts, _ = count_and_describe_in_rows(
        [(key, rows) for key, rows in computed_for_count if key != MONEYLINE_ALIGN_KEY], sport
    )
    categories = len(lines_by_category)
    aligned = sum(1 for lines in lines_by_category.values() if len(lines) == len(bookie_order))
    return {
        "sections": sections,
        "arb_header": (
            f"+EV [{ev_total}]" if ev_mode
            else f"Arb [{header_counts.green}/{header_counts.yellow}/{header_counts.red}]"
        ),
        "mode": "ev" if ev_mode else "arb",
        "status": f"{categories} market categories ({aligned} on every bookie)",
        # How many cells the user has dismissed on this match -- the sheet shows
        # a "N hidden · restore" control when non-zero (see detail.js).
        "removed_count": len(removed) if removed else 0,
    }, overview_counts, summary

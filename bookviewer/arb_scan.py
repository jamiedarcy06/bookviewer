"""Counting arbs across every market of one match, not just its moneyline.

bookviewer.arb answers "does this match's head-to-head arb?" from the
NormalizedEvents the overview poll already has. This module answers the
broader question the Arb column's [n/m] shows: across *all* of a match's
markets -- set handicaps, totals, player games won -- how many arb, and how
many of those can actually be taken on books the user can bet with?

It takes the same per-bookie PropCategory lists the detail tab renders, so
the counts here and the rows shown there come from one code path
(props.build_outcome_rows) and can't drift apart.
"""
from __future__ import annotations

from dataclasses import dataclass

from .arb import USABLE_BOOKIES, after_fee_price, arb_edge, is_worthwhile_edge
from .props import (
    OutcomeRow,
    PropCategory,
    PropLine,
    build_outcome_rows,
    canonical_subject_names,
    has_any_real_book,
)

# The moneyline market is deliberately NOT counted by the whole-board sweep:
# it's the one market the ordinary overview poll already has, live and for
# every bookie, whereas the sweep reaches each match only on its own rotating
# cadence -- so a sweep-owned moneyline count lags (or, mid-rotation, is a
# flat [0/0/0]) while the cell right beside it describes the arb from the
# fresh poll. Instead the sweep owns every *other* market, and the always-
# fresh live moneyline is folded into the displayed count at render time via
# ArbCounts.plus_moneyline (see arb.best_moneyline_arb and web/render). The
# detail sheet is exempt: it fetches every market live at
# open, so its own header still counts the moneyline straight off the rows it
# renders (count_and_describe_in_rows), keeping header and highlighted rows in
# lockstep.
MONEYLINE_ALIGN_KEY = "match_winner"


@dataclass(frozen=True)
class ArbCounts:
    """Three nested tallies of a match's arbing markets, one per colour the
    overview paints (see web/render.py):

      realisable         arbs on books the user can bet with, surviving
                         Polymarket's taker fee *and* with an edge that
                         doesn't round to a displayed 0.0% -- genuinely
                         takeable (green; see arb.is_worthwhile_edge).
      pre_fee_realisable arbs on those same books before the fee is charged;
                         the ones above `realisable` either arbed until the
                         fee ate them, or survive the fee only to a breakeven
                         0.0% edge (yellow).
      total              arbs across all books before fees; the ones above
                         `pre_fee_realisable` need a book the user can't bet
                         on -- Pinnacle/Kalshi (red).

    They nest: realisable <= pre_fee_realisable <= total. Netting the fee
    only ever worsens a price, so an arb that survives it also arbs without
    it; and restricting to a subset of books can only lower each leg's best
    price, so an arb on the usable subset is also an arb across all books."""

    realisable: int
    pre_fee_realisable: int
    total: int

    @property
    def any(self) -> bool:
        return self.total > 0

    def plus_moneyline(self, tier: str | None) -> "ArbCounts":
        """This count with a single live moneyline arb of colour `tier`
        ("green"/"yellow"/"red", or None for no moneyline arb) folded in.

        The sweep no longer tallies the moneyline (see MONEYLINE_ALIGN_KEY);
        it's owned by the always-fresh overview poll and added here at display
        time, so this is where the swept non-moneyline count and the live
        moneyline combine into the [green/yellow/red] the cell shows. Folding
        respects the nesting (realisable <= pre_fee_realisable <= total): a
        green arb survives the fee so it lifts all three, a yellow one only
        pre-fee and total, a red one only total."""
        if tier is None:
            return self
        if tier == "green":
            return ArbCounts(self.realisable + 1, self.pre_fee_realisable + 1, self.total + 1)
        if tier == "yellow":
            return ArbCounts(self.realisable, self.pre_fee_realisable + 1, self.total + 1)
        return ArbCounts(self.realisable, self.pre_fee_realisable, self.total + 1)  # red

    @property
    def green(self) -> int:
        return self.realisable

    @property
    def yellow(self) -> int:
        return self.pre_fee_realisable - self.realisable

    @property
    def red(self) -> int:
        return self.total - self.pre_fee_realisable



@dataclass(frozen=True)
class ArbSummary:
    """A one-line pointer to a match's best non-moneyline arb, so the Overview
    can put *something* legible next to a green/yellow/red [n/m] whose arb
    isn't the moneyline (moneyline arbs are already described live in the grid
    cell; every other market only had the bare count until now).

    `align_key` names the market (mapped to a friendly label at display time),
    `edge` is its guaranteed return at the same tier the count's colour
    reflects, and `leg_bookies` is the book to back for each leg, in leg order
    -- i.e. the two (or more) books that together make the arb. Deliberately
    thin: the user clicks into the match for the full sheet, so this is a
    breadcrumb, not the whole leg-by-leg breakdown."""

    align_key: str
    edge: float
    leg_bookies: tuple[str, ...]


def _best_leg_bookie(prices: dict[str, float], after_fees: bool, sport: str | None) -> str:
    """The book offering the best price for one leg (net of fees/commission
    when `after_fees`, so the pick matches the tier the edge was judged on --
    same reason moneyline_arb picks its legs off the fee-adjusted prices;
    `sport` selects Betfair's commission rate). `prices` is non-empty here:
    this is only reached for a leg of a market arb_edge just accepted, and
    arb_edge rejects any market with an unpriced leg."""
    if after_fees:
        return max(prices, key=lambda b: after_fee_price(b, prices[b], sport))
    return max(prices, key=prices.get)


def _record_best(
    best: dict[str, tuple[float, ArbSummary]],
    tier: str,
    align_key: str,
    edge: float | None,
    price_dicts: list[dict[str, float]],
    after_fees: bool,
    sport: str | None,
) -> None:
    """Keep the highest-edge arb seen so far at `tier`, ignoring moneyline
    (the grid describes that one live from the poll, not the sweep)."""
    if edge is None or align_key == "match_winner":
        return
    current = best.get(tier)
    if current is None or edge > current[0]:
        legs = tuple(_best_leg_bookie(d, after_fees, sport) for d in price_dicts)
        best[tier] = (edge, ArbSummary(align_key=align_key, edge=edge, leg_bookies=legs))


def _tally_and_describe(
    markets_by_category: list[tuple[str, list[list[OutcomeRow]]]],
    sport: str | None = None,
) -> tuple["ArbCounts", ArbSummary | None]:
    """Shared core behind the count-and-describe entry points: one pass over a
    match's arbing markets (already clustered) that both tallies the three
    nested counts and picks the single best arb to describe.

    The described arb is chosen at whichever tier the count's colour will show
    (realisable -> pre-fee -> any), so the breadcrumb always matches the cell
    it sits in. Returns no summary when the only arbs are moneyline ones (shown
    live) or there are none."""
    realisable = 0
    pre_fee_realisable = 0
    total = 0
    best: dict[str, tuple[float, ArbSummary]] = {}
    for align_key, markets in markets_by_category:
        for legs in markets:
            total += 1
            price_dicts = [leg.prices for leg in legs]
            usable = [{b: p for b, p in d.items() if b in USABLE_BOOKIES} for d in price_dicts]
            edge_pre = arb_edge(usable)
            edge_fee = arb_edge(usable, after_fees=True, sport=sport) if edge_pre is not None else None
            if edge_pre is not None:
                pre_fee_realisable += 1
                if is_worthwhile_edge(edge_fee):
                    realisable += 1
            _record_best(best, "all", align_key, arb_edge(price_dicts), price_dicts, False, sport)
            _record_best(best, "usable", align_key, edge_pre, usable, False, sport)
            _record_best(best, "usable_fee", align_key, edge_fee, usable, True, sport)
    counts = ArbCounts(realisable=realisable, pre_fee_realisable=pre_fee_realisable, total=total)
    tier = "usable_fee" if realisable else "usable" if pre_fee_realisable else "all" if total else None
    summary = best[tier][1] if tier is not None and tier in best else None
    return counts, summary


def _lines_by_category(
    props_by_bookie: dict[str, list[PropCategory]],
) -> dict[str, dict[str, list[PropLine]]]:
    """Regroup {bookie: [category]} into {align_key: {bookie: [line]}} --
    the shape build_outcome_rows clusters over, since a row is built by
    comparing one category across every bookie that offers it."""
    by_category: dict[str, dict[str, list[PropLine]]] = {}
    for bookie, categories in props_by_bookie.items():
        for category in categories:
            by_category.setdefault(category.align_key, {})[bookie] = category.lines
    return by_category


def _markets(rows: list[OutcomeRow]) -> list[list[OutcomeRow]]:
    """The arbing markets among `rows`, each as its full set of legs.
    Grouped on OutcomeRow.arb_market_id, which is only meaningful within a
    single build_outcome_rows call -- hence one call to this per category."""
    by_id: dict[int, list[OutcomeRow]] = {}
    for row in rows:
        if row.arb_market_id is not None:
            by_id.setdefault(row.arb_market_id, []).append(row)
    return list(by_id.values())


def _removed_for_align_key(
    removed: frozenset[tuple[str, str, str]] | None, align_key: str
) -> frozenset[tuple[str, str]]:
    """The (row_label, bookie) cells the user dismissed within one market --
    build_outcome_rows' `removed_cells` shape -- pulled out of a match's whole
    (align_key, row_label, bookie) removal set."""
    if not removed:
        return frozenset()
    return frozenset((label, bookie) for ak, label, bookie in removed if ak == align_key)


def count_and_describe(
    props_by_bookie: dict[str, list[PropCategory]],
    bookie_order: list[str],
    removed: frozenset[tuple[str, str, str]] | None = None,
    sport: str | None = None,
    memo: dict | None = None,
) -> tuple[ArbCounts, ArbSummary | None]:
    """How many of this match's non-moneyline markets arb (and how many are
    realisable), plus a one-line pointer to the best such arb (see ArbSummary).
    The moneyline is excluded here -- it's owned by the live poll and folded
    into the displayed count via ArbCounts.plus_moneyline (see
    MONEYLINE_ALIGN_KEY). `props_by_bookie` is one match's markets as each
    bookie reports them; `bookie_order` fixes which bookie acts as the
    representative when clustering outcomes into rows (same role as on the
    detail sheet), so pass the app's usual client order. `sport` selects
    Betfair's commission rate when netting the realisable tier's fees.

    `removed` is the match's dismissed (align_key, row_label, bookie) cells (see
    build_outcome_rows), so the Overview's swept non-moneyline count honours the
    same double-click removals the detail sheet does. The moneyline is skipped
    here regardless (owned by the live poll); its removals reach the grid via
    best_moneyline_arb's own removed_sides.

    `memo`, when given, is this match's per-market cache from the previous
    call, replaced in place by this call's: a market whose (bookie, id of its
    lines list) tuple, canonical side names and removals are all unchanged
    reuses last time's clustered markets instead of re-running
    build_outcome_rows. Sound because PropCategory/PropLine are frozen and
    the caller keeps an unchanged category's object across deliveries
    (DataStore._on_props_ready); each entry holds its lines lists so an id in
    its key can't be recycled while it lives."""
    lines_by_category = _lines_by_category(props_by_bookie)
    old_memo = dict(memo) if memo is not None else {}
    if memo is not None:
        memo.clear()
    # Rename each handicap/total row's subject onto the match's canonical side
    # names exactly as the sheet render does (render.build_detail) -- the
    # rewritten label is the identity removed_cells is matched against below, so
    # computing it the same way here is what keeps a dismissed cell honoured
    # identically in the swept count and on the sheet.
    canonical_subjects = canonical_subject_names(lines_by_category, bookie_order)
    markets_by_category = []
    for align_key, lines_by_bookie in lines_by_category.items():
        if align_key == MONEYLINE_ALIGN_KEY:
            continue  # owned by the live poll, folded in at render (see MONEYLINE_ALIGN_KEY)
        removed_here = _removed_for_align_key(removed, align_key)
        sig = (
            tuple((b, id(lines)) for b, lines in lines_by_bookie.items()),
            tuple(canonical_subjects),
            removed_here,
        )
        hit = old_memo.get(align_key)
        if hit is not None and hit[0] == sig:
            markets = hit[1]
        elif not has_any_real_book(lines_by_bookie):
            markets = None
        else:
            rows = build_outcome_rows(
                lines_by_bookie,
                bookie_order,
                align_key,
                format_cells=False,
                removed_cells=removed_here,
                canonical_subjects=canonical_subjects,
                sport=sport,
            )
            markets = _markets(rows)
        if memo is not None:
            memo[align_key] = (sig, markets, lines_by_bookie)
        if markets is not None:
            markets_by_category.append((align_key, markets))
    return _tally_and_describe(markets_by_category, sport)


def count_and_describe_batch(
    props_by_match: dict[str, dict[str, list[PropCategory]]],
    bookie_order: list[str],
    removed_by_match: dict[str, frozenset[tuple[str, str, str]]] | None = None,
    sport: str | None = None,
    memos: dict[str, dict] | None = None,
) -> dict[str, tuple[ArbCounts, ArbSummary | None]]:
    """count_and_describe over a whole batch of matches -- the web coordinator's
    unit of work.

    `removed_by_match` maps a match key to its dismissed cells so each match's
    count reflects the user's removals (see count_and_describe). `sport`
    selects Betfair's commission rate (see count_and_describe). `memos`, when
    given, maps a match key to that match's count_and_describe memo; a match
    missing from it gets a fresh one added."""
    removed_by_match = removed_by_match or {}
    return {
        key: count_and_describe(
            props, bookie_order, removed_by_match.get(key), sport,
            memo=memos.setdefault(key, {}) if memos is not None else None,
        )
        for key, props in props_by_match.items()
    }


def count_and_describe_in_rows(
    rows_by_category: list[tuple[str, list[OutcomeRow]]], sport: str | None = None
) -> tuple[ArbCounts, ArbSummary | None]:
    """Same counts and ArbSummary, but from rows the detail sheet has already
    built -- so opening a match reconciles both its count *and* its Overview
    breadcrumb against the live per-match fetch, without redoing the (expensive)
    clustering purely to title its own column. `rows_by_category` is one entry
    per category; the align_key is unused beyond making the per-category
    grouping explicit at the call site, since arb_market_id is only unique
    within a category. `sport` selects Betfair's commission rate when netting
    the realisable tier."""
    return _tally_and_describe(
        [(align_key, _markets(rows)) for align_key, rows in rows_by_category], sport
    )

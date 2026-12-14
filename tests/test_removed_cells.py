"""Regression tests for user-dismissed cells (double-click a stale price on the
detail sheet to remove it -- see web/datastore.py's _removed_cells and the
`removed`/`removed_cells`/`removed_sides` params threaded through props.py,
arb.py and arb_scan.py).

A removed cell must drop out of BOTH the displayed sheet and every arb path:
the detail render, the swept Overview non-moneyline count, and the live
moneyline. And it must come back on its own once its own (bookie, market)
fetches successfully again.
"""
import unittest
from datetime import datetime, timezone

from bookviewer.arb import moneyline_arb
from bookviewer.arb_scan import count_and_describe
from bookviewer.matching import MatchedEvent
from bookviewer.models import NormalizedEvent
from bookviewer.props import PropCategory, PropLine, PropOutcome, build_outcome_rows

T0 = datetime(2026, 7, 18, 12, 0, tzinfo=timezone.utc)


def _total_runs_line(over_price, under_price, point=8.5):
    """A bookie's own Over/Under line -- one PropLine bundling the two
    complementary outcomes, which is what lets build_outcome_rows treat them as
    one mutually-exclusive market (see confirmed_markets)."""
    return PropLine(
        outcomes=[
            PropOutcome(label=f"Over {point}", price=over_price),
            PropOutcome(label=f"Under {point}", price=under_price),
        ]
    )


class TestBuildOutcomeRowsRespectsRemovedCells(unittest.TestCase):
    def _rows(self, removed=None):
        # a: Over 2.10 / Under 1.80 ; b: Over 1.80 / Under 2.10.
        # Best Over = a@2.10, best Under = b@2.10 -> 1/2.1 + 1/2.1 < 1 -> arb.
        lines = {
            "a": [_total_runs_line(2.10, 1.80)],
            "b": [_total_runs_line(1.80, 2.10)],
        }
        return build_outcome_rows(
            lines, ["a", "b"], "game_total_runs", removed_cells=removed
        )

    def test_arb_present_without_removals(self):
        rows = self._rows()
        self.assertTrue(any(r.arb for r in rows))

    def test_removing_the_winning_leg_kills_the_arb(self):
        # Drop a's Over 8.5 -- best Over falls to b@1.80 and the arb vanishes.
        rows = self._rows(removed=frozenset({("Over 8.5", "a")}))
        over = next(r for r in rows if r.label == "Over 8.5")
        self.assertNotIn("a", over.prices)  # excluded from the price pool
        self.assertEqual(over.cells.get("a", ""), "")  # and blanked in the sheet
        self.assertFalse(any(r.arb for r in rows))

    def test_removing_an_irrelevant_cell_leaves_the_arb(self):
        # Removing b's Over (the *worse* Over price) changes no best price.
        rows = self._rows(removed=frozenset({("Over 8.5", "b")}))
        self.assertTrue(any(r.arb for r in rows))


class TestCountAndDescribeRespectsRemovedCells(unittest.TestCase):
    def _props(self):
        return {
            "a": [PropCategory("game_total_runs", "Total Runs", [_total_runs_line(2.10, 1.80)])],
            "b": [PropCategory("game_total_runs", "Total Runs", [_total_runs_line(1.80, 2.10)])],
        }

    def test_removed_cell_drops_the_swept_count(self):
        counts, _ = count_and_describe(self._props(), ["a", "b"])
        self.assertEqual(counts.total, 1)
        removed = frozenset({("game_total_runs", "Over 8.5", "a")})
        counts_removed, _ = count_and_describe(self._props(), ["a", "b"], removed)
        self.assertEqual(counts_removed.total, 0)


def _make_event(bookie, side_a, side_b, odds_a, odds_b):
    return NormalizedEvent(
        bookie=bookie,
        event_id=f"{bookie}-1",
        sport="mlb",
        competition="Test",
        start_time=T0,
        side_a=side_a,
        side_b=side_b,
        odds_a=odds_a,
        odds_b=odds_b,
    )


class TestMoneylineArbRespectsRemovedSides(unittest.TestCase):
    def _group(self):
        # a: side_a 2.10 / side_b 1.80 ; b: side_a 1.80 / side_b 2.10.
        # Best side_a = a@2.10, best side_b = b@2.10 -> arb.
        g = MatchedEvent(key="test")
        g.events["a"] = _make_event("a", "Atlanta Braves", "San Diego Padres", 2.10, 1.80)
        g.events["b"] = _make_event("b", "Atlanta Braves", "San Diego Padres", 1.80, 2.10)
        return g

    def test_arb_without_removals(self):
        self.assertIsNotNone(moneyline_arb(self._group()))

    def test_removing_the_winning_side_kills_the_arb(self):
        # Dismiss a's Atlanta price (the best side_a) -> best side_a falls to
        # b@1.80 and the head-to-head no longer arbs.
        removed = {("Atlanta Braves", "a")}
        self.assertIsNone(moneyline_arb(self._group(), removed_sides=removed))

    def test_removing_the_other_side_of_a_book_is_independent(self):
        # Removing a's San Diego price leaves a's Atlanta price intact, so the
        # arb (a's Atlanta + b's San Diego) still stands.
        removed = {("San Diego Padres", "a")}
        self.assertIsNotNone(moneyline_arb(self._group(), removed_sides=removed))


class TestRemovalsComeBackOnFreshData(unittest.TestCase):
    """The "comes back on fresh price" half: a removal only survives while its
    own (bookie, market) stays stale. The moment that market fetches
    successfully again, the removal auto-clears (see DataStore._clear_removals,
    wired into the fetch callbacks)."""

    def _store_with_match(self):
        from bookviewer.web.datastore import DataStore

        ds = DataStore(sport="mlb")
        ev = _make_event("sportsbet", "Atlanta Braves", "San Diego Padres", 1.40, 3.00)
        g = MatchedEvent(key="mlb|atlanta|braves|diego|padres|san")
        g.events["sportsbet"] = ev
        ds._matched = [g]
        ds._matched_by_key = {g.key: g}
        return ds, g, ev

    def test_moneyline_removal_clears_when_moneyline_refetches(self):
        ds, g, ev = self._store_with_match()
        try:
            ds.remove_cell(g.key, "match_winner", "Atlanta Braves", "sportsbet")
            ds.remove_cell(g.key, "game_total_runs", "Over 8.5", "sportsbet")
            # A successful moneyline poll clears only the match_winner removal;
            # the still-stale prop removal survives.
            ds._on_events_ready("sportsbet", [ev])
            self.assertEqual(
                ds.removed_cells_for(g.key), frozenset({("game_total_runs", "Over 8.5", "sportsbet")})
            )
        finally:
            ds.stop()

    def test_prop_removal_clears_when_that_market_refetches(self):
        ds, g, ev = self._store_with_match()
        try:
            ds.remove_cell(g.key, "game_total_runs", "Over 8.5", "sportsbet")
            props = {
                "sportsbet-1": [
                    PropCategory("game_total_runs", "Total Runs", [_total_runs_line(2.10, 1.80)])
                ]
            }
            ds._on_props_ready("sportsbet", props, {"sportsbet-1": datetime.now()})
            self.assertEqual(ds.removed_cells_for(g.key), frozenset())
        finally:
            ds.stop()

    def test_prop_refetch_of_a_different_market_leaves_the_removal(self):
        ds, g, ev = self._store_with_match()
        try:
            ds.remove_cell(g.key, "game_total_runs", "Over 8.5", "sportsbet")
            # A fresh fetch that returns only first5_total_runs (not the market
            # the user removed a cell from) must not clear that removal.
            props = {
                "sportsbet-1": [
                    PropCategory("first5_total_runs", "1st 5 Total", [_total_runs_line(2.0, 1.9, 4.5)])
                ]
            }
            ds._on_props_ready("sportsbet", props, {"sportsbet-1": datetime.now()})
            self.assertEqual(
                ds.removed_cells_for(g.key), frozenset({("game_total_runs", "Over 8.5", "sportsbet")})
            )
        finally:
            ds.stop()

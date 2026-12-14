"""Regression tests for the overview Arb cell's "[green/yellow/red]" count
prefix and its colour tier (see web/render.py::_arb_cell).

The count comes from the background market scanner, which sweeps on its own
schedule -- so the cell has to distinguish "scanned, and there are no arbs"
from "not scanned yet", and must not contradict the moneyline arb it
describes from the overview's own live odds. The live head-to-head arb is
folded onto the swept counts (ArbCounts.plus_moneyline) so the [g/y/r] can
never lag the arb spelled out in the same cell.
"""
import unittest
from datetime import datetime, timezone

from bookviewer.arb_scan import ArbCounts
from bookviewer.matching import MatchedEvent
from bookviewer.models import NormalizedEvent
from bookviewer.web.render import _arb_cell, _format_counts, format_age

BOOKIE_ORDER = ["polymarket", "pinnacle", "sportsbet", "ladbrokes"]
START = datetime(2030, 1, 1, 12, 0, tzinfo=timezone.utc)  # far future: never "started"


def event(bookie: str, odds_a: float, odds_b: float) -> NormalizedEvent:
    return NormalizedEvent(
        bookie=bookie,
        event_id=f"{bookie}-1",
        sport="tennis",
        competition="ATP Test",
        start_time=START,
        side_a="Alice",
        side_b="Bob",
        odds_a=odds_a,
        odds_b=odds_b,
        is_live=False,
    )


def group(**odds: tuple[float, float]) -> MatchedEvent:
    return MatchedEvent(key="alice-v-bob", events={b: event(b, a, x) for b, (a, x) in odds.items()})


def arb_cell(matched: MatchedEvent, counts: ArbCounts | None = None):
    """Overview cell (text, tier) for a match, the way overview_rows renders
    it -- no dismissed cells, tennis commission."""
    return _arb_cell(matched, counts, None, BOOKIE_ORDER, None, "tennis")


class TestArbCellCounts(unittest.TestCase):
    def arb_text(self, matched: MatchedEvent, counts: ArbCounts | None = None) -> str:
        return arb_cell(matched, counts)[0]

    def test_unscanned_match_still_counts_the_live_moneyline_arb(self):
        """Even before the scanner reaches a match (counts=None), its live
        head-to-head arb is folded into the count -- so the [g/y/r] agrees
        with the arb described in the same cell instead of being hidden. Here
        that's a realisable (green) moneyline arb: [1/0/0]."""
        text = self.arb_text(group(sportsbet=(2.10, 1.70), ladbrokes=(1.70, 2.10)))
        self.assertTrue(text.startswith("[1/0/0] "))
        self.assertIn("S/bet 2.10", text)

    def test_scanned_match_prefixes_its_counts(self):
        # The scanner's count is *non-moneyline* now (3 total, 1 realisable);
        # the live green moneyline arb folds on top -> [2/0/2].
        matched = group(sportsbet=(2.10, 1.70), ladbrokes=(1.70, 2.10))
        text = self.arb_text(matched, ArbCounts(realisable=1, pre_fee_realisable=1, total=3))
        self.assertTrue(text.startswith("[2/0/2] "))

    def test_counts_without_a_moneyline_arb_show_alone(self):
        """Arbs in a match's other markets are worth surfacing even when the
        head-to-head itself doesn't arb -- the cell would otherwise be blank
        and hide them."""
        matched = group(sportsbet=(1.90, 1.90), ladbrokes=(1.85, 1.95))
        text = self.arb_text(matched, ArbCounts(realisable=0, pre_fee_realisable=0, total=2))
        self.assertEqual(text, "[0/0/2]")

    def test_no_arbs_anywhere_leaves_the_cell_blank(self):
        """Unlike the detail sheet's header, the overview doesn't spell out
        "[0/0/0]" on every arb-free row."""
        matched = group(sportsbet=(1.90, 1.90), ladbrokes=(1.85, 1.95))
        text = self.arb_text(matched, ArbCounts(realisable=0, pre_fee_realisable=0, total=0))
        self.assertEqual(text, "")


class TestArbCellColour(unittest.TestCase):
    """Three-colour moneyline arb: green survives Polymarket's fee, yellow
    arbs only before it, red needs an offshore book."""

    def colour(self, matched: MatchedEvent):
        return arb_cell(matched)[1]

    def test_green_when_arb_survives_the_fee(self):
        # Polymarket Alice @2.15 vs Sportsbet Bob @2.00 -- wide enough to hold.
        matched = group(polymarket=(2.15, 1.50), sportsbet=(1.50, 2.00))
        self.assertEqual(self.colour(matched), "green")

    def test_green_when_no_polymarket_leg_is_involved(self):
        matched = group(sportsbet=(2.10, 1.70), ladbrokes=(1.70, 2.10))
        self.assertEqual(self.colour(matched), "green")

    def test_yellow_when_the_fee_erases_the_arb(self):
        # Polymarket Alice @2.05 vs Sportsbet Bob @2.00 -- arbs until the fee.
        matched = group(polymarket=(2.05, 1.50), sportsbet=(1.50, 2.00))
        self.assertEqual(self.colour(matched), "yellow")

    def test_red_when_the_arb_needs_an_offshore_book(self):
        # Bob's best price is only on Pinnacle (offshore); on usable books
        # alone it doesn't arb.
        matched = group(sportsbet=(2.10, 1.70), pinnacle=(1.70, 2.10))
        self.assertEqual(self.colour(matched), "red")

    def test_blank_when_there_is_no_arb(self):
        matched = group(sportsbet=(1.90, 1.90), ladbrokes=(1.85, 1.95))
        self.assertIsNone(self.colour(matched))


class TestFormatting(unittest.TestCase):
    def test_counts_format(self):
        self.assertEqual(_format_counts(ArbCounts(realisable=2, pre_fee_realisable=3, total=5)), "[2/1/2]")

    def test_age_seconds(self):
        self.assertEqual(format_age(0), "0s")
        self.assertEqual(format_age(8.7), "8s")
        self.assertEqual(format_age(59.9), "59s")

    def test_age_minutes_pads_seconds(self):
        self.assertEqual(format_age(60), "1m 00s")
        self.assertEqual(format_age(134), "2m 14s")

    def test_age_hours(self):
        self.assertEqual(format_age(3600), "1h 00m")
        self.assertEqual(format_age(3600 + 61 * 60), "2h 01m")

    def test_negative_age_clamps(self):
        """Clock skew between the sweep timestamp and now must not render a
        negative age."""
        self.assertEqual(format_age(-3), "0s")


if __name__ == "__main__":
    unittest.main()

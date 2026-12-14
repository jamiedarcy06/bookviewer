"""Regression tests for the web detail sheet's stale-cell markup (see
web/render.py::build_detail's `stale_ages` handling).

A cell whose category wasn't reconfirmed this cycle (DataStore.merge_detail_props'
`stale_ages`) must still show its carried-over price, but greyed with its age
in brackets -- and, if it's still the best price on offer, keep its green
"best" highlight too, since stale-but-still-best is a real state worth seeing,
not one to hide.
"""
import unittest

from bookviewer.props import PropLine, PropOutcome
from bookviewer.web.render import build_detail


def lines_by_category(align_key: str, **prices: tuple[float, float]) -> dict[str, dict[str, list]]:
    """One moneyline-shaped line per bookie (both sides, so cross-bookie
    subject matching actually clusters them into shared rows -- a single
    unpaired outcome per bookie's line doesn't reflect a real market)."""
    return {
        align_key: {
            b: [PropLine(outcomes=[PropOutcome(label="Alice", price=a), PropOutcome(label="Bob", price=x)])]
            for b, (a, x) in prices.items()
        }
    }


class TestStaleCellRendering(unittest.TestCase):
    def cell_for(self, detail: dict, bookie_order: list[str], bookie: str) -> dict:
        row = detail["sections"][0]["rows"][0]
        return row["cells"][bookie_order.index(bookie)]

    def test_stale_cell_shows_age_and_grey_class(self):
        bookie_order = ["sportsbet", "ladbrokes"]
        detail, _counts, _summary = build_detail(
            lines_by_category("match_winner", sportsbet=(2.10, 1.80), ladbrokes=(1.95, 1.90)),
            {"match_winner": "Head To Head"},
            bookie_order,
            as_percentage=False,
            stale_ages={("ladbrokes", "match_winner"): 134},
        )
        fresh_cell = self.cell_for(detail, bookie_order, "sportsbet")
        stale_cell = self.cell_for(detail, bookie_order, "ladbrokes")
        self.assertNotIn("[", fresh_cell["text"])
        self.assertTrue(stale_cell["text"].endswith("[2m 14s]"), stale_cell["text"])
        self.assertIn("stale", stale_cell["cls"])

    def test_stale_best_price_keeps_its_best_highlight(self):
        """The stale marker layers onto "best", it doesn't replace it -- a
        carried-over price can still be the best one shown."""
        bookie_order = ["sportsbet", "ladbrokes"]
        detail, _counts, _summary = build_detail(
            lines_by_category("match_winner", sportsbet=(2.10, 1.80), ladbrokes=(1.95, 1.90)),
            {"match_winner": "Head To Head"},
            bookie_order,
            as_percentage=False,
            stale_ages={("sportsbet", "match_winner"): 8},
        )
        best_stale_cell = self.cell_for(detail, bookie_order, "sportsbet")
        self.assertIn("best", best_stale_cell["cls"])
        self.assertIn("stale", best_stale_cell["cls"])

    def test_no_stale_ages_leaves_cells_unmarked(self):
        bookie_order = ["sportsbet", "ladbrokes"]
        detail, _counts, _summary = build_detail(
            lines_by_category("match_winner", sportsbet=(2.10, 1.80), ladbrokes=(1.95, 1.90)),
            {"match_winner": "Head To Head"},
            bookie_order,
            as_percentage=False,
        )
        for cell in detail["sections"][0]["rows"][0]["cells"]:
            self.assertNotIn("stale", cell["cls"] or "")


class TestDetailHeaderMoneyline(unittest.TestCase):
    """The sheet's own header counts the moneyline off the rows it shows (so
    the header and the highlighted rows can't disagree), but the count handed
    back to reconcile the Overview excludes it -- the grid folds the live
    moneyline in itself, so counting it here too would double the head-to-head
    (see arb_scan.MONEYLINE_ALIGN_KEY)."""

    def test_header_counts_moneyline_but_reconcile_count_excludes_it(self):
        # Best Alice @2.10 / best Bob @2.10 -> 0.952 < 1, a realisable arb.
        detail, overview_counts, _summary = build_detail(
            lines_by_category("match_winner", sportsbet=(2.10, 1.70), ladbrokes=(1.70, 2.10)),
            {"match_winner": "Head To Head"},
            ["sportsbet", "ladbrokes"],
            as_percentage=False,
        )
        self.assertEqual(detail["arb_header"], "Arb [1/0/0]")
        self.assertEqual(
            (overview_counts.realisable, overview_counts.pre_fee_realisable, overview_counts.total),
            (0, 0, 0),
        )


if __name__ == "__main__":
    unittest.main()

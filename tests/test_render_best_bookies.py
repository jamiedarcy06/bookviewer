"""Regression tests for best-odds highlighting in the match detail sheet
(see web/render.py). _best_bookies compares OutcomeRow.prices, which is
always the tradeable price, not the displayed one -- Polymarket's headline
number can be a non-executable bid/ask midpoint (see props.py,
polymarket.py). Ties are compared at display precision (2dp) so cells that
read identically both get the highlight."""
import unittest

from bookviewer.web.render import _best_bookies, _best_usable_bookies


class TestBestBookies(unittest.TestCase):
    def test_single_best(self):
        self.assertEqual(_best_bookies({"pinnacle": 1.80, "polymarket": 1.70}), {"pinnacle"})

    def test_polymarket_offer_below_pinnacle_favours_pinnacle(self):
        """Even if Polymarket's displayed (mid) price would have read
        higher than Pinnacle's, the executable price fed into `prices` is
        what actually gets compared -- this only asserts the comparison
        itself; wiring the mid vs. executable split is props.py's job."""
        self.assertEqual(_best_bookies({"pinnacle": 1.85, "polymarket": 1.70}), {"pinnacle"})

    def test_exact_tie_highlights_both(self):
        self.assertEqual(_best_bookies({"pinnacle": 1.85, "betr": 1.85}), {"pinnacle", "betr"})

    def test_tie_within_display_precision_highlights_both(self):
        self.assertEqual(
            _best_bookies({"pinnacle": 1.851, "betr": 1.8504}), {"pinnacle", "betr"}
        )

    def test_empty_prices_returns_empty_set(self):
        self.assertEqual(_best_bookies({}), set())

    def test_single_bookie_is_trivially_best(self):
        self.assertEqual(_best_bookies({"pinnacle": 1.80}), {"pinnacle"})


class TestBestUsableBookies(unittest.TestCase):
    """The yellow highlight: the best price on a book the user can actually
    bet on, shown only when Pinnacle/Kalshi hold the outright best (Betfair is
    now a usable book -- its commission is netted in the arb math, see
    arb.after_fee_price)."""

    def _yellow(self, prices):
        return _best_usable_bookies(prices, _best_bookies(prices))

    def test_offshore_best_marks_best_onshore(self):
        self.assertEqual(
            self._yellow({"pinnacle": 1.95, "sportsbet": 1.90, "tab": 1.85}), {"sportsbet"}
        )

    def test_onshore_best_gets_no_yellow(self):
        self.assertEqual(self._yellow({"pinnacle": 1.85, "sportsbet": 1.95}), set())

    def test_tie_between_onshore_and_offshore_gets_no_yellow(self):
        # sportsbet already carries the green highlight -- a second one on
        # the same cell (or on a worse onshore price) would just be noise.
        self.assertEqual(self._yellow({"pinnacle": 1.90, "sportsbet": 1.90}), set())

    def test_onshore_tie_marks_both(self):
        self.assertEqual(
            self._yellow({"kalshi": 2.00, "tab": 1.90, "betr": 1.90}), {"tab", "betr"}
        )

    def test_no_usable_prices_marks_nothing(self):
        # Both offshore books the user can't bet on -- nothing to mark yellow.
        self.assertEqual(self._yellow({"pinnacle": 1.95, "kalshi": 1.92}), set())

    def test_betfair_best_usable_when_pinnacle_holds_best(self):
        # Betfair is bettable now, so when Pinnacle holds the outright best,
        # Betfair's price is the best *usable* one and takes the yellow.
        self.assertEqual(self._yellow({"pinnacle": 1.95, "betfair": 1.92}), {"betfair"})

    def test_polymarket_counts_as_bettable(self):
        # Offshore, but the user can bet on it -- so it takes green, not yellow;
        # Betfair (also bettable, but worse here) gets no second highlight.
        self.assertEqual(self._yellow({"betfair": 1.90, "polymarket": 1.95}), set())


if __name__ == "__main__":
    unittest.main()

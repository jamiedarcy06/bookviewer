"""Order-book depth helpers behind the arb planner's Polymarket liquidity cap
(polymarket_orderbook.back_size_usdc / fetch_back_sizes). Pure -- no network;
parse_book turns a raw CLOB /book body into a best-first OrderBook."""
import unittest

from bookviewer.polymarket_orderbook import BookLevel, OrderBook, back_size_usdc, parse_book


class TestBackSizeUsdc(unittest.TestCase):
    def _book(self, asks):
        return OrderBook(bids=[], asks=asks, last_trade_price=None, tick_size=None)

    def test_top_of_book_dollars_are_size_times_price(self):
        # Best ask sits at index 0 (OrderBook is best-first). Backing hits the
        # ask: 20 shares at $0.55 each = $11 of stake fillable at that price.
        book = self._book([BookLevel(price=0.55, size=20.0), BookLevel(price=0.60, size=100.0)])
        self.assertAlmostEqual(back_size_usdc(book), 11.0)

    def test_empty_ask_side_is_no_ceiling(self):
        self.assertIsNone(back_size_usdc(self._book([])))

    def test_parse_book_best_first_then_size(self):
        # CLOB lists asks worst-first (descending); parse_book re-sorts them
        # lowest-first, so back_size_usdc reads the genuine best ask ($0.55).
        raw = {
            "asks": [{"price": "0.99", "size": "5"}, {"price": "0.55", "size": "20"}],
            "bids": [{"price": "0.10", "size": "3"}, {"price": "0.45", "size": "8"}],
        }
        book = parse_book(raw)
        self.assertEqual(book.best_ask, 0.55)
        self.assertAlmostEqual(back_size_usdc(book), 11.0)


if __name__ == "__main__":
    unittest.main()

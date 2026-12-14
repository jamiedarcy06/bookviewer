"""polymarket_ws: the CLOB market channel's message handling (ported from
the predictfun app's app/ws/polymarket.py)."""
import unittest

from bookviewer.polymarket_ws import Book, apply_message


class TestApplyMessage(unittest.TestCase):
    def test_snapshot_then_absolute_changes(self):
        books = {}
        apply_message(books, {"event_type": "book", "asset_id": "t",
                              "bids": [{"price": "0.45", "size": "100"}, {"price": "0.44", "size": "50"}],
                              "asks": [{"price": "0.47", "size": "30"}]}, 1.0)
        self.assertEqual(books["t"].top(), ([[0.45, 100.0], [0.44, 50.0]], [[0.47, 30.0]]))
        # batched shape; size is absolute, 0 removes
        apply_message(books, {"event_type": "price_change", "price_changes": [
            {"asset_id": "t", "price": "0.45", "size": "0", "side": "BUY"},
            {"asset_id": "t", "price": "0.46", "size": "20", "side": "SELL"}]}, 2.0)
        self.assertEqual(books["t"].top(), ([[0.44, 50.0]], [[0.46, 20.0], [0.47, 30.0]]))
        self.assertEqual(books["t"].ts, 2.0)
        # flat shape
        apply_message(books, {"event_type": "price_change", "asset_id": "t", "price": "0.47", "size": "5",
                              "side": "SELL"}, 3.0)
        self.assertEqual(books["t"].top()[1], [[0.46, 20.0], [0.47, 5.0]])

    def test_change_before_snapshot_is_ignored(self):
        books = {}
        n = apply_message(books, {"event_type": "price_change", "asset_id": "x", "price": "0.5",
                                  "size": "10", "side": "BUY"}, 1.0)
        self.assertEqual((n, books), (0, {}))

    def test_snapshot_replaces_whole_book(self):
        books = {"t": Book()}
        books["t"].bids = {0.3: 1.0}
        apply_message(books, {"event_type": "book", "asset_id": "t", "bids": [], "asks": []}, 1.0)
        self.assertEqual(books["t"].top(), ([], []))


if __name__ == "__main__":
    unittest.main()

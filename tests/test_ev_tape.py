"""The +EV market tape (bookviewer/ev_tape.py): every outcome of every market
the EV model sees, every book's quote, written only on change -- +EV or not."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from bookviewer import ev as ev_mod
from bookviewer.ev_tape import EvTape, model_settings
from bookviewer.props import build_outcome_rows

from tests.test_datastore_ev_incremental import _deliver, _line_cat, _store


class TestTapeRecords(unittest.TestCase):
    def test_every_outcome_with_quotes_and_pair(self):
        lines = {"pinnacle": _line_cat(1.95, 1.95).lines, "sportsbet": _line_cat(2.10, 1.75).lines}
        rows = build_outcome_rows(lines, ["pinnacle", "sportsbet"], "nba_line", format_cells=False, sport="nba")
        recs = dict(ev_mod.tape_records(rows, "nba_line"))
        self.assertEqual(len(recs), 2)
        (la, qa), (lb, qb) = sorted((k, json.loads(v)) for k, v in recs.items())
        self.assertEqual(qa["pair"], lb)
        self.assertEqual(qb["pair"], la)
        self.assertEqual(set(qa["b"]), {"pinnacle", "sportsbet"})
        price, mid, exe, depth, size, via = qa["b"]["sportsbet"]
        self.assertIn(price, (2.10, 1.75))
        self.assertEqual(mid, price)


class TestEvTape(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tape = EvTape(Path(self.tmp.name) / "tape.sqlite3")

    def tearDown(self):
        self.tape.close()
        self.tmp.cleanup()

    def _rows(self):
        c = sqlite3.connect(self.tape.path)
        try:
            return c.execute("SELECT ts, outcome, q FROM tape ORDER BY rowid").fetchall()
        finally:
            c.close()

    def _entry(self, recs, start="2026-11-06T00:00:00+00:00"):
        return ("nba", [("k1", "A v B", start, "nba_line", recs)])

    def test_writes_only_changes(self):
        recs = (("A -1.5", '{"x":1}'), ("B +1.5", '{"x":2}'))
        self.assertEqual(self.tape.record([self._entry(recs)], now=1.0), 2)
        self.assertEqual(self.tape.record([self._entry(recs)], now=2.0), 0)  # same object
        moved = (("A -1.5", '{"x":1}'), ("B +1.5", '{"x":3}'))
        self.assertEqual(self.tape.record([self._entry(moved)], now=3.0), 1)
        self.assertEqual(self._rows()[-1], (3.0, "B +1.5", '{"x":3}'))

    def test_outcome_and_market_endings(self):
        self.tape.record([self._entry((("A -1.5", "1"), ("B +1.5", "2")))], now=1.0)
        self.tape.record([self._entry((("A -1.5", "1"),))], now=2.0)
        self.assertEqual(self._rows()[-1], (2.0, "B +1.5", None))
        self.tape.record([("nba", [])], now=3.0)  # match started: market gone
        self.assertEqual(self._rows()[-1], (3.0, "A -1.5", None))
        # Another sport's empty cycle says nothing about nba's markets.
        self.tape.record([self._entry((("A -1.5", "1"),))], now=4.0)
        n = len(self._rows())
        self.tape.record([("nfl", [])], now=5.0)
        self.assertEqual(len(self._rows()), n)

    def test_market_at_is_the_state_then(self):
        self.tape.record([self._entry((("A -1.5", '{"p":1}'), ("B +1.5", '{"p":2}')))], now=1.0)
        self.tape.record([self._entry((("A -1.5", '{"p":5}'),))], now=2.0)
        self.assertEqual(self.tape.market_at("k1", "nba_line", 1.5), {"A -1.5": {"p": 1}, "B +1.5": {"p": 2}})
        self.assertEqual(self.tape.market_at("k1", "nba_line", 2.0), {"A -1.5": {"p": 5}})

    def test_settings_logged_on_change(self):
        s = model_settings()
        self.tape.record([], now=1.0, settings=s)
        self.tape.record([], now=2.0, settings=s)
        self.tape.record([], now=3.0, settings={**s, "fair_max_spread": "0.07"})
        c = sqlite3.connect(self.tape.path)
        got = c.execute("SELECT ts, value FROM settings WHERE key = 'fair_max_spread'").fetchall()
        c.close()
        self.assertEqual([t for t, _ in got], [1.0, 3.0])

    def test_matches_table(self):
        self.tape.record([self._entry((("A -1.5", "1"),))], now=1.0)
        self.tape.record([self._entry((("A -1.5", "1"),), start="2026-11-06T01:00:00+00:00")], now=2.0)
        c = sqlite3.connect(self.tape.path)
        got = c.execute("SELECT match, start_ts, first_ts, last_ts FROM matches").fetchall()
        c.close()
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0][2:], (1.0, 2.0))


class TestDataStoreTape(unittest.TestCase):
    def test_tape_entry_identity_tracks_market_changes(self):
        store = _store()
        _deliver(store, "pinnacle", "p1", _line_cat(1.95, 1.95))
        _deliver(store, "sportsbet", "s1", _line_cat(2.10, 1.75))
        store.ev_snapshot(-1.0)
        sport, tape = store.ev_tape()
        self.assertEqual(sport, "nba")
        line = {e[3]: e for e in tape}["nba_line"]
        self.assertEqual(len(line[4]), 2)
        _deliver(store, "sportsbet", "s1", _line_cat(2.10, 1.75))  # equal redelivery
        store.invalidate_ev()
        store.ev_snapshot(-1.0)
        self.assertIs({e[3]: e for e in store.ev_tape()[1]}["nba_line"][4], line[4])
        _deliver(store, "sportsbet", "s1", _line_cat(2.20, 1.70))
        store.invalidate_ev()
        store.ev_snapshot(-1.0)
        self.assertIsNot({e[3]: e for e in store.ev_tape()[1]}["nba_line"][4], line[4])


if __name__ == "__main__":
    unittest.main()


class TestReplay(unittest.TestCase):
    def test_replay_matches_live_fair(self):
        from bookviewer.ev_tape import replay_fair

        lines = {"pinnacle": _line_cat(1.95, 1.95).lines, "sportsbet": _line_cat(2.10, 1.75).lines}
        rows = build_outcome_rows(lines, ["pinnacle", "sportsbet"], "nba_line", format_cells=False, sport="nba")
        recs = {k: json.loads(v) for k, v in ev_mod.tape_records(rows, "nba_line")}
        live = {r.outcome: r.fair_prob for r in ev_mod.find_ev({"nba_line": lines}, ["pinnacle", "sportsbet"],
                                                              "nba", min_ev=-1.0)}
        for label, rec in recs.items():
            f = replay_fair(rec, recs[rec["pair"]])
            self.assertAlmostEqual(f.prob_a, live[label], places=12)
        saved = ev_mod.fair_max_spread()
        self.assertIsNone(replay_fair(rec, recs[rec["pair"]], fair_max_spread=0.01))  # 2.6% margin > 1c
        self.assertEqual(ev_mod.fair_max_spread(), saved)


class _FakeBooks:
    def __init__(self):
        self.wanted, self.data = set(), {}

    def want(self, tokens):
        self.wanted = set(tokens)

    def books(self, tokens, since=None):
        return {t: self.data[t] for t in tokens if t in self.data}


class TestTapeDepth(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tape = EvTape(Path(self.tmp.name) / "tape.sqlite3")

    def tearDown(self):
        self.tape.close()
        self.tmp.cleanup()

    def _depth(self):
        c = sqlite3.connect(self.tape.path)
        try:
            return c.execute("SELECT ts, token, outcome, bids, asks FROM depth ORDER BY rowid").fetchall()
        finally:
            c.close()

    def test_polymarket_depth_logged_on_change(self):
        fb = _FakeBooks()
        recs = (("A -1.5", json.dumps({"b": {}, "poly_token": "tokA"})), ("B +1.5", json.dumps({"b": {}})))
        entry = ("nba", [("k1", "A v B", None, "nba_line", recs)])
        self.tape.record([entry], now=1.0, books=fb)
        self.assertEqual(fb.wanted, {"tokA"})
        self.assertEqual(self._depth(), [])  # no book yet: nothing (unknown), not empty
        fb.data["tokA"] = ([[0.45, 100.0]], [[0.47, 30.0]], 1.5)
        self.tape.record([entry], now=2.0, books=fb)
        self.tape.record([entry], now=3.0, books=fb)  # unchanged: no row
        fb.data["tokA"] = ([[0.45, 90.0]], [[0.47, 30.0]], 3.5)
        self.tape.record([entry], now=4.0, books=fb)
        got = self._depth()
        self.assertEqual([(t, tok, o) for t, tok, o, _, _ in got], [(2.0, "tokA", "A -1.5"), (4.0, "tokA", "A -1.5")])
        self.assertEqual(json.loads(got[-1][3]), [[0.45, 90.0]])
        # outcome gone -> token no longer wanted
        self.tape.record([("nba", [("k1", "A v B", None, "nba_line", recs[1:])])], now=5.0, books=fb)
        self.assertEqual(fb.wanted, set())

    def test_tape_record_carries_poly_token(self):
        from bookviewer.props import PropLine, PropOutcome, PropCategory

        def cat(token):
            return PropCategory(align_key="nba_line", label="Line", lines=[PropLine(outcomes=[
                PropOutcome(label="Detroit Pistons -1.5", price=1.9, book_condition_id="c", book_token_id=token),
                PropOutcome(label="Philadelphia 76ers +1.5", price=1.95)])])

        lines = {"polymarket": cat("tok1").lines, "pinnacle": _line_cat(1.95, 1.95).lines}
        rows = build_outcome_rows(lines, ["pinnacle", "polymarket"], "nba_line", format_cells=False, sport="nba")
        recs = {k: json.loads(v) for k, v in ev_mod.tape_records(rows, "nba_line")}
        self.assertEqual(recs["Detroit Pistons -1.5"].get("poly_token"), "tok1")

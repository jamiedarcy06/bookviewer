"""Recording coverage added 2026-11-06: quiet market vs dead recorder (the
tape's `cycles` / `runs`), REST order-book depth for Kalshi and Poly US
(rest_depth.py), Novig's full fetched ladder, and moneylines keeping their
book refs / ladders / limits (they're rebuilt from the event)."""
import json
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

from bookviewer import ev as ev_mod
from bookviewer.bookies import _exchange as ex
from bookviewer.bookies.kalshi import _ladder_line
from bookviewer.bookies.novig import NovigClient
from bookviewer.ev_tape import EvTape
from bookviewer.models import NormalizedEvent
from bookviewer.props import PropCategory, PropLine, PropOutcome, build_outcome_rows, moneyline_category_from_event
from bookviewer.rest_depth import RestDepth, kalshi_sides, polyus_sides

from tests.test_datastore_ev_incremental import _line_cat


def _db_rows(path, sql):
    c = sqlite3.connect(path)
    try:
        return c.execute(sql).fetchall()
    finally:
        c.close()


class TestRunsAndCycles(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "tape.sqlite3"

    def tearDown(self):
        self.tmp.cleanup()

    def test_run_marked_on_clean_close_only(self):
        a = EvTape(self.path, run_ts=100.0)
        a._conn.close()  # simulate a hard kill: never closed through close()
        b = EvTape(self.path, run_ts=200.0)
        b.close("restart")
        runs = _db_rows(self.path, "SELECT run_ts, stopped_ts, stop, code FROM runs ORDER BY run_ts")
        self.assertEqual(runs[0][:3], (100.0, None, None))  # killed: unmarked
        self.assertEqual(runs[1][0], 200.0)
        self.assertIsNotNone(runs[1][1])
        self.assertEqual(runs[1][2], "restart")
        self.assertTrue(runs[1][3])  # code fingerprint recorded

    def test_cycle_row_every_cycle_even_when_nothing_changed(self):
        tape = EvTape(self.path, run_ts=5.0)
        recs = (("A -1.5", "1"), ("B +1.5", "2"))
        entry = ("nba", [("k1", "A v B", None, "nba_line", recs)])
        health = {"nba": {"computed_ts": 0.5, "books": {"tab": [0.4, 0.3, None], "betr": [None, None, "HTTP 500"]}}}
        tape.record([entry, ("nfl", [])], now=1.0, health=health)
        self.assertEqual(tape.record([entry, ("nfl", [])], now=2.0, health=health), 0)  # no tape rows...
        tape.close()
        cyc = _db_rows(self.path, "SELECT ts, run_ts, sport, computed_ts, markets, outcomes, books FROM cycles ORDER BY rowid")
        # ...but a cycle row per sport per cycle: the market was quiet, not unrecorded
        self.assertEqual([(c[0], c[2]) for c in cyc], [(1.0, "nba"), (1.0, "nfl"), (2.0, "nba"), (2.0, "nfl")])
        nba = cyc[0]
        self.assertEqual((nba[1], nba[3], nba[4], nba[5]), (5.0, 0.5, 1, 2))
        self.assertEqual(json.loads(nba[6])["betr"], [None, None, "HTTP 500"])
        self.assertIsNone(cyc[1][6])  # no health given for nfl


class TestRecorderShutdown(unittest.TestCase):
    def test_shutdown_joins_flushes_and_marks_the_run(self):
        # Caught live 2026-11-06: EvRecorder/Checkpointer kept their stop
        # Event in `self._stop`, shadowing Thread._stop, so join() raised.
        from bookviewer.ev_history import EvHistory, EvRecorder

        with tempfile.TemporaryDirectory() as tmp:
            hist = EvHistory(Path(tmp) / "hist.sqlite3")
            tape = EvTape(Path(tmp) / "tape.sqlite3", run_ts=7.0)
            rec = EvRecorder(hist, lambda: [], tape=tape)
            rec.start()
            rec.shutdown(timeout=30, reason="test")
            self.assertFalse(rec.is_alive())
            runs = _db_rows(tape.path, "SELECT run_ts, stop FROM runs")
            self.assertEqual(runs, [(7.0, "test")])


class TestRestRefsOnTape(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tape = EvTape(Path(self.tmp.name) / "tape.sqlite3")

    def tearDown(self):
        self.tape.close()
        self.tmp.cleanup()

    def test_kalshi_refs_recorded_and_tracked(self):
        market = {"ticker": "KXNBASPREAD-X-DET2", "yes_bid_dollars": "0.48", "yes_ask_dollars": "0.50",
                  "no_bid_dollars": "0.50", "no_ask_dollars": "0.52", "yes_ask_size_fp": "100", "yes_bid_size_fp": "80"}
        kal = _ladder_line(market, "Detroit Pistons -1.5", "Philadelphia 76ers +1.5")
        self.assertEqual([(o.book_condition_id, o.book_token_id) for o in kal.outcomes],
                         [("KXNBASPREAD-X-DET2", "yes"), ("KXNBASPREAD-X-DET2", "no")])
        lines = {"kalshi": [kal], "pinnacle": _line_cat(1.95, 1.95).lines}
        rows = build_outcome_rows(lines, ["pinnacle", "kalshi"], "nba_line", format_cells=False, sport="nba")
        recs = ev_mod.tape_records(rows, "nba_line")
        by = {k: json.loads(v) for k, v in recs}
        self.assertEqual(by["Detroit Pistons -1.5"]["refs"], {"kalshi": "KXNBASPREAD-X-DET2|yes"})
        self.assertNotIn("poly_token", by["Detroit Pistons -1.5"])
        self.tape.record([("nba", [("k1", "A v B", None, "nba_line", recs)])], now=1.0)
        self.assertEqual(self.tape.rest_refs(), {
            ("kalshi", "KXNBASPREAD-X-DET2|yes"): ("k1", "nba_line", "Detroit Pistons -1.5"),
            ("kalshi", "KXNBASPREAD-X-DET2|no"): ("k1", "nba_line", "Philadelphia 76ers +1.5"),
        })
        self.tape.record([("nba", [])], now=2.0)  # market gone: refs dropped
        self.assertEqual(self.tape.rest_refs(), {})

    def test_write_depth_lands_in_depth_table(self):
        self.tape.write_depth([[1.5, "kalshi", "T|yes", "k1", "nba_line", "A", "[[0.48,10.0]]", "[[0.5,5.0]]"]])
        got = _db_rows(self.tape.path, "SELECT ts, bookie, token, outcome, bids, asks FROM depth")
        self.assertEqual(got, [(1.5, "kalshi", "T|yes", "A", "[[0.48,10.0]]", "[[0.5,5.0]]")])


class TestBookParsing(unittest.TestCase):
    def test_kalshi_sides(self):
        # Live shape (2026-11-06): each side's resting bids, ascending.
        ob = {"yes_dollars": [["0.0100", "316960.00"], ["0.5100", "250.00"], ["0.5200", "251.13"], ["0.5300", "27.00"]],
              "no_dollars": [["0.1200", "250.00"], ["0.1300", "200.00"], ["0.1400", "100.00"]]}
        s = kalshi_sides(ob)
        self.assertEqual(s["yes"][0], [[0.53, 27.0], [0.52, 251.13], [0.51, 250.0]])  # bids, best first
        self.assertEqual(s["yes"][1], [[0.86, 100.0], [0.87, 200.0], [0.88, 250.0]])  # asks = 1 - No bids
        self.assertEqual(s["no"][0], [[0.14, 100.0], [0.13, 200.0], [0.12, 250.0]])
        self.assertEqual(s["no"][1], [[0.47, 27.0], [0.48, 251.13], [0.49, 250.0]])

    def test_polyus_sides(self):
        md = {"bids": [{"px": {"value": "0.7400"}, "qty": "10"}, {"px": {"value": "0.7300"}, "qty": "5"}],
              "offers": [{"px": {"value": "0.7600"}, "qty": "3"}, {"px": {"value": "0.7700"}, "qty": "4"}]}
        s = polyus_sides(md)
        self.assertEqual(s["long"], ([[0.74, 10.0], [0.73, 5.0]], [[0.76, 3.0], [0.77, 4.0]]))
        self.assertEqual(s["short"], ([[0.24, 3.0], [0.23, 4.0]], [[0.26, 10.0], [0.27, 5.0]]))


class TestRestDepthScheduling(unittest.TestCase):
    def test_hot_first_then_oldest_and_writes_only_changes(self):
        written = []
        rd = RestDepth(written.extend)
        refs = {("kalshi", "HOT|yes"): ("k1", "nba_line", "A"), ("kalshi", "HOT|no"): ("k1", "nba_line", "B"),
                ("kalshi", "COLD|yes"): ("k2", "nba_total_points", "Over 220.5")}
        with rd._lock:  # follow() without starting the threads
            rd._threads.append(None)
        rd.follow(refs, hot={("k1", "nba_line", "A")})
        self.assertEqual(rd._take("kalshi", 100), ["HOT", "COLD"])  # hot first
        book = {"yes_dollars": [["0.5", "10"]], "no_dollars": [["0.4", "7"]]}
        rd._store("kalshi", ["HOT"], {"HOT": kalshi_sides(book)}, 10.0, time.monotonic())
        self.assertEqual(rd._take("kalshi", 100), ["COLD"])  # HOT just read
        rd._store("kalshi", ["HOT"], {"HOT": kalshi_sides(book)}, 11.0, time.monotonic())  # unchanged
        rd._flush(force=True)
        self.assertEqual([(r[0], r[2], r[5]) for r in written], [(10.0, "HOT|yes", "A"), (10.0, "HOT|no", "B")])
        self.assertEqual(json.loads(written[0][7]), [[0.6, 7.0]])  # Yes ask = 1 - No bid
        st = rd.status()["kalshi"]
        self.assertEqual((st["markets"], st["hot"], st["never_read"]), (2, 1, 1))

    def test_tiers_hot_then_warm_then_cold(self):
        rd = RestDepth(lambda rows: None)
        rd._threads.append(None)
        refs = {("polymarket_us", f"{m}|long"): (m, "nba_line", "A") for m in ("cold", "warm", "hot")}
        rd.follow(refs, hot={("hot", "nba_line", "A")}, warm={("warm", "nba_line", "A")})
        self.assertEqual(rd._take("polymarket_us", 10), ["hot", "warm", "cold"])
        self.assertEqual(rd._take("polymarket_us", 1), ["hot"])


class TestNovigLevels(unittest.TestCase):
    def test_ask_levels_off_the_other_sides_bids(self):
        bids = [{"price": "0.40", "qty": 1000}, {"price": "0.40", "qty": 500}, {"price": "0.38", "qty": 200},
                {"price": "0.35", "qty": 100}, {"price": "0.30", "qty": 100}]
        lv = NovigClient._ask_levels(bids)
        # 15 shares at 0.40 -> back at 1/0.6, $9 stakeable; best first, 3 levels
        self.assertEqual(lv, ((1.6667, 9.0), (1.6129, 1.24), (1.5385, 0.65)))
        self.assertIsNone(NovigClient._ask_levels([]))

    def test_two_way_line_carries_levels(self):
        line = ex.two_way_line("A", 0.4, 0.42, "B", 0.58, 0.6, 5, 6, ((2.38, 10.0),), None)
        self.assertEqual(line.outcomes[0].levels, ((2.38, 10.0),))
        self.assertIsNone(line.outcomes[1].levels)


class TestMoneylineKeepsDepth(unittest.TestCase):
    def test_event_fields_reach_the_moneyline_category(self):
        ev = NormalizedEvent(
            bookie="kalshi", event_id="E", sport="nba", competition="NBA",
            start_time=datetime(2026, 11, 7, tzinfo=timezone.utc), side_a="A", side_b="B",
            odds_a=1.9, odds_b=2.0, book_ref_a=("TA", "yes"), book_ref_b=("TB", "yes"),
            levels_a=((1.9, 50.0),), max_stake_b=300.0,
        )
        a, b = moneyline_category_from_event(ev).lines[0].outcomes
        self.assertEqual((a.book_condition_id, a.book_token_id, a.levels), ("TA", "yes", ((1.9, 50.0),)))
        self.assertEqual((b.book_condition_id, b.book_token_id, b.max_stake), ("TB", "yes", 300.0))

    def test_exchange_event_from_moneyline_keeps_refs_and_levels(self):
        line = PropLine(outcomes=[
            PropOutcome(label="A", price=1.9, book_condition_id="slug", book_token_id="long", levels=((1.9, 20.0),)),
            PropOutcome(label="B", price=2.0, book_condition_id="slug", book_token_id="short"),
        ])
        ev = ex.event_from_moneyline("polymarket_us", "E", "nba", "NBA", datetime(2026, 11, 7, tzinfo=timezone.utc),
                                     "A", "B", line)
        self.assertEqual((ev.book_ref_a, ev.book_ref_b, ev.levels_a), (("slug", "long"), ("slug", "short"), ((1.9, 20.0),)))


if __name__ == "__main__":
    unittest.main()

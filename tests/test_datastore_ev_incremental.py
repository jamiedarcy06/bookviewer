"""The EV snapshot and the swept arb count are incremental, and a reader
never waits on someone else's EV compute (see web/datastore.py::
DataStore._compute_ev / ev_snapshot / _counts_wanted, arb_scan.count_and_describe's
memo).

Caught live 2026-11-04: with player props on the board, every EV cycle
re-clustered every market of every match (3-4 minutes a pass), ran under the
lock /api/ev and /api/ev/detail read through (page loads of 10-40s, popups
timing out), and the coordinator's arb recount of the US leagues -- which only
their /sports grid ever shows -- took the rest of the one usable core.
"""
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from bookviewer import arb_scan
from bookviewer import ev as ev_mod
from bookviewer.matching import MatchedEvent
from bookviewer.models import NormalizedEvent
from bookviewer.props import PropCategory, PropLine, PropOutcome, moneyline_category_from_event
from bookviewer.web import datastore as ds
from bookviewer.web.datastore import EV_MAX_AGE, DataStore

HOME, AWAY = "Detroit Pistons", "Philadelphia 76ers"


def _line_cat(price_a: float, price_b: float) -> PropCategory:
    line = PropLine(outcomes=[
        PropOutcome(label=f"{HOME} -1.5", price=price_a),
        PropOutcome(label=f"{AWAY} +1.5", price=price_b),
    ])
    return PropCategory(align_key="nba_line", label="Line", lines=[line])


def _event(bookie: str, event_id: str) -> NormalizedEvent:
    return NormalizedEvent(
        bookie=bookie,
        event_id=event_id,
        sport="nba",
        competition="NBA",
        start_time=datetime.now(timezone.utc) + timedelta(hours=6),
        side_a=HOME,
        side_b=AWAY,
        odds_a=1.9,
        odds_b=1.95,
    )


def _store() -> DataStore:
    store = DataStore(sport="nba")
    events = {"pinnacle": _event("pinnacle", "p1"), "sportsbet": _event("sportsbet", "s1")}
    group = MatchedEvent(key="k1", events=events)
    store._matched = [group]
    store._matched_by_key = {"k1": group}
    return store


def _deliver(store: DataStore, bookie: str, eid: str, cat: PropCategory, when: datetime | None = None) -> None:
    store._on_props_ready(bookie, {eid: [cat]}, {eid: when or datetime.now()})


def _ev_ident(rows: list[dict]) -> set[tuple]:
    return {(r["align_key"], r["outcome"], r["bookie"], round(r["ev"], 9)) for r in rows}


class TestIncrementalEv(unittest.TestCase):
    def setUp(self) -> None:
        self.store = _store()
        _deliver(self.store, "pinnacle", "p1", _line_cat(1.95, 1.95))
        _deliver(self.store, "sportsbet", "s1", _line_cat(2.10, 1.75))

    def _fresh_find_ev(self) -> set[tuple]:
        """What the old, non-incremental path computed for the same board."""
        store = self.store
        props_by_bookie = {}
        for bookie, event in store._matched[0].events.items():
            cats = list(store._props[bookie][event.event_id])
            ml = moneyline_category_from_event(event)
            if ml is not None:
                cats.append(ml)
            props_by_bookie[bookie] = cats
        lines = ev_mod.lines_by_category_for_match(props_by_bookie)
        rows = ev_mod.find_ev(lines, store._bookie_order, "nba", min_ev=-1.0)
        return {(r.align_key, r.outcome, r.bookie, round(r.ev, 9)) for r in rows}

    def test_matches_the_from_scratch_computation(self):
        rows, _ = self.store._compute_ev(-1.0)
        self.assertTrue(any(r["align_key"] == "nba_line" and r["bookie"] == "sportsbet" for r in rows))
        self.assertEqual(_ev_ident(rows), self._fresh_find_ev())

    def test_identical_redelivery_reuses_the_market(self):
        self.store._compute_ev(-1.0)
        before = self.store._ev_memo[("k1", "nba_line")][1]
        _deliver(self.store, "sportsbet", "s1", _line_cat(2.10, 1.75))  # equal, fresh objects
        with mock.patch.object(ev_mod, "find_ev", side_effect=AssertionError("re-clustered")):
            self.store._compute_ev(-1.0)
        self.assertIs(self.store._ev_memo[("k1", "nba_line")][1], before)

    def test_changed_price_recomputes(self):
        rows, _ = self.store._compute_ev(-1.0)
        _deliver(self.store, "sportsbet", "s1", _line_cat(2.20, 1.70))
        rows2, _ = self.store._compute_ev(-1.0)
        price = lambda rs: {r["price"] for r in rs if r["align_key"] == "nba_line" and r["bookie"] == "sportsbet"}
        self.assertIn(2.10, price(rows))
        self.assertIn(2.20, price(rows2))
        self.assertNotIn(2.10, price(rows2))
        self.assertEqual(_ev_ident(rows2), self._fresh_find_ev())

    def test_a_book_aging_out_drops_its_market_rows(self):
        self.store._compute_ev(-1.0)
        self.store._scanned[("sportsbet", "s1")] = datetime.now() - EV_MAX_AGE - timedelta(seconds=1)
        rows, _ = self.store._compute_ev(-1.0)
        self.assertFalse(any(r["align_key"] == "nba_line" and r["bookie"] == "sportsbet" for r in rows))

    def test_unchanged_category_keeps_its_object(self):
        first = self.store._props["sportsbet"]["s1"]
        _deliver(self.store, "sportsbet", "s1", _line_cat(2.10, 1.75))
        self.assertIs(self.store._props["sportsbet"]["s1"], first)


class TestEvReadersNeverWait(unittest.TestCase):
    def test_stale_snapshot_served_while_another_thread_computes(self):
        store = _store()
        store._ev_cache = (time.monotonic() - 999, [{"ev": 0.05, "marker": "old"}])
        store._ev_compute_lock.acquire()  # someone else is mid-compute
        try:
            t0 = time.monotonic()
            rows = store.ev_snapshot(min_ev=0.0)
            self.assertLess(time.monotonic() - t0, 0.5)
            self.assertEqual(rows, [{"ev": 0.05, "marker": "old"}])
        finally:
            store._ev_compute_lock.release()

    def test_first_snapshot_waits_for_one(self):
        store = _store()
        _deliver(store, "pinnacle", "p1", _line_cat(1.95, 1.95))
        _deliver(store, "sportsbet", "s1", _line_cat(2.10, 1.75))
        results = []
        t = threading.Thread(target=lambda: results.append(store.ev_snapshot(min_ev=-1.0)))
        t.start()
        t.join(10)
        self.assertTrue(results and results[0])


class TestUsCountDeferredUntilGridViewed(unittest.TestCase):
    def test_deferred_then_recounted_on_view(self):
        store = _store()
        _deliver(store, "pinnacle", "p1", _line_cat(1.95, 1.95))
        _deliver(store, "sportsbet", "s1", _line_cat(2.10, 1.75))
        self.assertEqual(store._count_dirty, {"k1"})
        with mock.patch.object(ds, "count_and_describe_batch", side_effect=AssertionError("counted")):
            store._recompute_counts()
        self.assertEqual(store._count_dirty, set())
        self.assertEqual(store._count_deferred, {"k1"})
        store.touch_grid()
        self.assertEqual(store._count_dirty, {"k1"})
        self.assertEqual(store._count_deferred, set())
        store._recompute_counts()  # grid is now viewed: really counts
        self.assertIn("k1", store._arb_counts)

    def test_tennis_counts_regardless(self):
        store = DataStore(sport="tennis")
        self.assertTrue(store._counts_wanted())


class TestCountMemo(unittest.TestCase):
    def _props(self, price: float) -> dict:
        return {"pinnacle": [_line_cat(1.95, 1.95)], "sportsbet": [_line_cat(price, 1.75)]}

    def test_memo_reuses_unchanged_markets_and_matches_fresh(self):
        props = self._props(2.10)
        memo: dict = {}
        first = arb_scan.count_and_describe(props, ["pinnacle", "sportsbet"], sport="nba", memo=memo)
        self.assertEqual(first, arb_scan.count_and_describe(props, ["pinnacle", "sportsbet"], sport="nba"))
        with mock.patch.object(arb_scan, "build_outcome_rows", side_effect=AssertionError("re-clustered")):
            again = arb_scan.count_and_describe(props, ["pinnacle", "sportsbet"], sport="nba", memo=memo)
        self.assertEqual(again, first)

    def test_changed_lines_recluster(self):
        memo: dict = {}
        arb_scan.count_and_describe(self._props(2.10), ["pinnacle", "sportsbet"], sport="nba", memo=memo)
        changed = self._props(2.40)
        calls = []
        real = arb_scan.build_outcome_rows
        with mock.patch.object(arb_scan, "build_outcome_rows", side_effect=lambda *a, **k: calls.append(1) or real(*a, **k)):
            got = arb_scan.count_and_describe(changed, ["pinnacle", "sportsbet"], sport="nba", memo=memo)
        self.assertTrue(calls)
        self.assertEqual(got, arb_scan.count_and_describe(changed, ["pinnacle", "sportsbet"], sport="nba"))


if __name__ == "__main__":
    unittest.main()

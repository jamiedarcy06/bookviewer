"""Stale-quote evidence on arb spells (racing_history): when each side last
moved, Betfair's streamed trades, which side moved to close the arb -- plus
the streamed-board log (bf_quotes / bf_trades) and the store waking on a
pushed change (racing_store._wait_next)."""
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

from bookviewer.models import RaceEvent, RaceRunner
from bookviewer.racing import match_races, race_key
from bookviewer.racing_history import RacingHistory, close_moved
from bookviewer.web.racing_store import RacingStore

START = datetime.now(timezone.utc) + timedelta(minutes=5)


def race(book, back=None, lay=None, place=None, place_lay=None, off=None, lay_size=None):
    runner = RaceRunner(number=1, name="Alpha", win_odds=back, place_odds=place, lay_odds=lay,
                        place_lay_odds=place_lay, lay_size=lay_size)
    other = RaceRunner(number=2, name="Bravo", win_odds=3.0)
    return RaceEvent(bookie=book, event_id=f"{book}-1", race_type="thoroughbred", venue="Taree", race_number=1,
                     start_time=START, runners=(runner, other), country="AU", off=off)


KEY = race_key(race("tab"))


def live_arb(back=5.0, lay=4.6, book="tab", market="win", lay_size=55.0):
    return {"race": KEY, "venue": "Taree", "race_number": 1, "number": 1, "runner": "Alpha", "market": market,
            "back_book": book, "edge": 0.03, "back": back, "lay": lay, "back_age": 1.0, "lay_size": lay_size}


def spells(h):
    conn = sqlite3.connect(h.path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM arb_spells ORDER BY open_ts")]
    finally:
        conn.close()


class TestEvidenceAtOpen:
    def test_moved_ages_and_trades(self, tmp_path):
        h = RacingHistory(tmp_path / "h.sqlite3")
        h.record_board("tab", [race("tab", back=4.0)], now=1000.0)
        h.record_board("tab", [race("tab", back=5.0)], now=1100.0)   # the back moved at 1100
        h.record_board("betfair", [race("betfair", back=4.5, lay=4.6)], now=1000.0)  # never moved since
        h.record_betfair_stream([
            {"kind": "trade", "race": KEY, "number": 1, "market": "win", "ts": 1080.0, "price": 4.5, "size": 20.0},
            {"kind": "trade", "race": KEY, "number": 1, "market": "win", "ts": 1105.0, "price": 4.6, "size": 7.5},
            {"kind": "trade", "race": KEY, "number": 1, "market": "place", "ts": 1106.0, "price": 1.8, "size": 99.0},
        ])
        h.record_arb_check([], now=1109.0)
        h.record_arb_check([live_arb()], now=1110.0)
        (s,) = spells(h)
        assert s["back_moved_age"] == 10.0          # corporate moved 10s ago ...
        assert s["lay_moved_age"] is None           # ... Betfair's lay hasn't moved since we've watched
        assert s["lay_size"] == 55.0
        assert s["bf_matched_60s"] == 27.5          # both win trades within the minute; place excluded
        assert s["bf_last_trade_age"] == 5.0 and s["bf_last_trade_price"] == 4.6

    def test_streamed_lay_change_time_wins(self, tmp_path):
        h = RacingHistory(tmp_path / "h.sqlite3")
        h.record_board("betfair", [race("betfair", lay=4.4)], now=1000.0)
        h.record_board("betfair", [race("betfair", lay=4.6)], now=1100.0)
        h.record_betfair_stream([{"kind": "quote", "race": KEY, "number": 1, "market": "win", "ts": 1099.4,
                                  "side": "l", "price": 4.6, "size": 30.0, "initial": False}])
        h.record_arb_check([], now=1109.0)
        h.record_arb_check([live_arb()], now=1110.0)
        assert spells(h)[0]["lay_moved_age"] == 10.6

    def test_initial_quote_is_not_a_move(self, tmp_path):
        h = RacingHistory(tmp_path / "h.sqlite3")
        h.record_betfair_stream([{"kind": "quote", "race": KEY, "number": 1, "market": "win", "ts": 1100.0,
                                  "side": "l", "price": 4.6, "size": 30.0, "initial": True}])
        h.record_arb_check([], now=1109.0)
        h.record_arb_check([live_arb()], now=1110.0)
        assert spells(h)[0]["lay_moved_age"] is None
        conn = sqlite3.connect(h.path)
        assert conn.execute("SELECT initial FROM bf_quotes").fetchall() == [(1,)]
        conn.close()

    def test_no_stream_means_unknown_volume_not_zero(self, tmp_path):
        h = RacingHistory(tmp_path / "h.sqlite3")
        h.record_arb_check([], now=1109.0)
        h.record_arb_check([live_arb()], now=1110.0)
        assert spells(h)[0]["bf_matched_60s"] is None

    def test_silent_runner_on_a_live_stream_reads_zero(self, tmp_path):
        h = RacingHistory(tmp_path / "h.sqlite3")
        h.record_betfair_stream([{"kind": "trade", "race": "other", "number": 3, "market": "win", "ts": 1100.0,
                                  "price": 2.0, "size": 5.0}])
        h.record_arb_check([], now=1109.0)
        h.record_arb_check([live_arb()], now=1110.0)
        assert spells(h)[0]["bf_matched_60s"] == 0.0


class TestCloseMoved:
    def _spell(self, back=5.0, lay=4.6, market="win"):
        return {"race": KEY, "number": 1, "market": market, "back_books": ["tab"], "last_back": back, "last_lay": lay}

    def _groups(self, tab_back, bf_lay, off=None, place=None, place_lay=None):
        groups = match_races({"tab": [race("tab", back=tab_back, place=place)],
                              "betfair": [race("betfair", back=4.5, lay=bf_lay, place_lay=place_lay, off=off)]})
        return {g.key: g for g in groups}

    def test_back_came_in(self):
        assert close_moved(self._spell(), self._groups(4.4, 4.6)) == "back"

    def test_lay_moved(self):
        assert close_moved(self._spell(), self._groups(5.0, 5.2)) == "lay"

    def test_both(self):
        assert close_moved(self._spell(), self._groups(4.8, 5.2)) == "both"

    def test_neither(self):
        assert close_moved(self._spell(), self._groups(5.0, 4.6)) == "neither"

    def test_off(self):
        assert close_moved(self._spell(), self._groups(5.0, None, off=True)) == "off"

    def test_gone(self):
        assert close_moved(self._spell(), {}) == "gone"

    def test_place_reads_place_series(self):
        spell = self._spell(back=2.0, lay=1.9, market="place")
        assert close_moved(spell, self._groups(5.0, 4.6, place=1.8, place_lay=1.9)) == "back"

    def test_after_off_market_and_no_board_are_unknown(self):
        assert close_moved(self._spell(market="win_post_off"), {}) is None
        assert close_moved(self._spell(), None) is None

    def test_recorded_on_close(self, tmp_path):
        h = RacingHistory(tmp_path / "h.sqlite3")
        h.record_arb_check([], now=1.0)
        h.record_arb_check([live_arb()], now=2.0)
        h.record_arb_check([], now=3.0, groups=self._groups(4.4, 4.6).values())
        assert spells(h)[0]["close_moved"] == "back"


class TestStorage:
    def test_stream_rows_written(self, tmp_path):
        h = RacingHistory(tmp_path / "h.sqlite3")
        n = h.record_betfair_stream([
            {"kind": "quote", "race": KEY, "number": 1, "market": "win", "ts": 1.5, "side": "b", "price": 4.5,
             "size": 10.0, "initial": False},
            {"kind": "trade", "race": KEY, "number": 1, "market": "win", "ts": 2.5, "price": 4.5, "size": 3.0},
        ])
        assert n == 2
        conn = sqlite3.connect(h.path)
        assert conn.execute("SELECT race, number, market, side, ts, price, size FROM bf_quotes").fetchall() == [
            (KEY, 1, "win", "b", 1.5, 4.5, 10.0)]
        assert conn.execute("SELECT race, number, market, ts, price, size FROM bf_trades").fetchall() == [
            (KEY, 1, "win", 2.5, 4.5, 3.0)]
        conn.close()

    def test_old_file_gains_evidence_columns(self, tmp_path):
        path = tmp_path / "old.sqlite3"
        conn = sqlite3.connect(path)
        conn.execute("""CREATE TABLE arb_spells (race TEXT NOT NULL, number INTEGER NOT NULL, market TEXT NOT NULL,
            runner TEXT, venue TEXT, race_number INTEGER, back_book TEXT NOT NULL, back_books TEXT NOT NULL DEFAULT '[]',
            open_ts REAL NOT NULL, last_ts REAL NOT NULL, close_ts REAL, open_censored INTEGER NOT NULL DEFAULT 0,
            open_gap REAL, close_gap REAL, open_edge REAL NOT NULL, peak_edge REAL NOT NULL, last_edge REAL,
            back REAL, lay REAL, max_back_age REAL)""")
        conn.commit()
        conn.close()
        h = RacingHistory(path)
        h.record_arb_check([], now=1.0)
        h.record_arb_check([live_arb()], now=2.0)
        assert "close_moved" in spells(h)[0] and spells(h)[0]["lay_size"] == 55.0


class WakeClient:
    name = "betfair"
    racing_wake_min_gap = 0.3

    def __init__(self):
        self.racing_wake = threading.Event()


class TestWaitNext:
    def test_push_wakes_after_min_gap(self):
        store = RacingStore(clients=[])
        client = WakeClient()
        last_fetch = time.monotonic()
        threading.Timer(0.05, client.racing_wake.set).start()
        store._wait_next(client, last_fetch, 10.0)
        waited = time.monotonic() - last_fetch
        assert 0.29 <= waited < 2.0  # woke early, but not before the min gap
        assert not client.racing_wake.is_set()

    def test_without_push_waits_the_interval(self):
        store = RacingStore(clients=[])
        client = WakeClient()
        start = time.monotonic()
        store._wait_next(client, start, 0.2)
        assert time.monotonic() - start >= 0.19

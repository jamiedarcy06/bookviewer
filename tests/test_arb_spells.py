"""Arb spells: how long each racing arb stays open (racing_history.ArbSpellTracker,
RacingHistory.record_arb_check, racing_render.arb_spell_rows)."""
from bookviewer.racing_history import ArbSpellTracker, RacingHistory
from bookviewer.web.racing_render import arb_spell_rows


def arb(number=1, market="win", book="tab", edge=0.02, back_age=1.0, race="R1"):
    return {
        "race": race, "venue": "Randwick", "race_number": 3, "number": number,
        "runner": f"Horse {number}", "market": market, "back_book": book,
        "edge": edge, "back": 5.0, "lay": 4.6, "back_age": back_age,
    }


class TestTracker:
    def test_open_then_close_times_the_spell(self):
        t = ArbSpellTracker()
        assert t.update([], 100.0) == ([], [])
        opened, closed = t.update([arb()], 101.0, {"tab": 2.0, "betfair": 1.5})
        assert len(opened) == 1 and not closed
        s = opened[0]
        assert s["open_ts"] == 101.0 and not s["open_censored"] and s["open_gap"] == 2.0
        t.update([arb(edge=0.03)], 102.5)
        opened, closed = t.update([], 104.0, {"tab": 3.0, "betfair": 1.5})
        assert not opened and closed == [s]
        assert s["close_ts"] == 104.0 and s["last_ts"] == 102.5
        assert s["peak_edge"] == 0.03 and s["close_gap"] == 3.0

    def test_best_book_switch_is_one_spell(self):
        t = ArbSpellTracker()
        t.update([], 0.0)
        (s,), _ = t.update([arb(book="tab")], 1.0)
        opened, closed = t.update([arb(book="sportsbet")], 2.0)
        assert not opened and not closed
        assert s["back_book"] == "tab" and s["back_books"] == ["tab", "sportsbet"]

    def test_reopen_is_a_new_spell(self):
        t = ArbSpellTracker()
        t.update([], 0.0)
        (a,), _ = t.update([arb()], 1.0)
        t.update([], 2.0)
        (b,), _ = t.update([arb()], 3.0)
        assert a is not b and a["close_ts"] == 2.0 and b["open_ts"] == 3.0

    def test_markets_and_runners_are_separate(self):
        t = ArbSpellTracker()
        t.update([], 0.0)
        opened, _ = t.update([arb(1, "win"), arb(1, "place"), arb(2, "win")], 1.0)
        assert len(opened) == 3

    def test_live_at_first_check_is_censored(self):
        t = ArbSpellTracker()
        (s,), _ = t.update([arb()], 1.0)
        assert s["open_censored"]
        (s2,), _ = t.update([arb(number=2)], 2.0)
        assert not s2["open_censored"]

    def test_first_poll_of_a_leg_is_censored(self):
        # After a restart the first check is on an empty board; arbs already
        # standing appear as each book's first poll lands (no poll gap yet).
        t = ArbSpellTracker()
        t.update([], 0.0, {})
        (s,), _ = t.update([arb(book="tab")], 1.0, {"betfair": 1.5})
        assert s["open_censored"]
        (s2,), _ = t.update([arb(number=2, book="tab")], 2.0, {"betfair": 1.5, "tab": 2.0})
        assert not s2["open_censored"]

    def test_max_back_age_tracked(self):
        t = ArbSpellTracker()
        t.update([], 0.0)
        (s,), _ = t.update([arb(back_age=2.0)], 1.0)
        t.update([arb(back_age=90.0)], 2.0)
        t.update([arb(back_age=3.0)], 3.0)
        assert s["max_back_age"] == 90.0


class TestHistory:
    def test_spell_round_trip(self, tmp_path):
        h = RacingHistory(tmp_path / "h.sqlite3")
        h.record_arb_check([], now=1000.0)
        h.record_arb_check([arb()], now=1001.0, poll_gaps={"tab": 2.0, "betfair": 1.5})
        h.record_arb_check([arb(edge=0.04)], now=1001.5)
        h.record_arb_check([], now=1003.25, poll_gaps={"tab": 2.0, "betfair": 4.0})
        (row,) = h.arb_spells(0, 2000)
        assert row["open_ts"] == 1001.0 and row["close_ts"] == 1003.25
        assert row["peak_edge"] == 0.04 and row["back_books"] == ["tab"]
        (r,) = arb_spell_rows([row])
        assert r["duration"] == 2.25 and r["resolution"] == 4.0
        assert r["green"] and not r["stale"] and not r["censored"]
        assert r["race"] == "Randwick R3" and r["before_off"] is None

    def test_open_spell_flushed_and_left_unclosed(self, tmp_path):
        h = RacingHistory(tmp_path / "h.sqlite3")
        h.record_arb_check([], now=1000.0)
        h.record_arb_check([arb()], now=1001.0)
        h.record_arb_check([arb()], now=1004.0)  # inside the flush window: not written yet
        h.flush_arb_spells()
        (row,) = h.arb_spells(0, 2000)
        assert row["last_ts"] == 1004.0 and row["close_ts"] is None
        (r,) = arb_spell_rows([row])
        assert r["duration"] is None and r["seen_for"] == 3.0

    def test_stale_back_flagged(self, tmp_path):
        h = RacingHistory(tmp_path / "h.sqlite3")
        h.record_arb_check([], now=1000.0)
        h.record_arb_check([arb(back_age=120.0)], now=1001.0)
        h.record_arb_check([], now=1002.0)
        (r,) = arb_spell_rows(h.arb_spells(0, 2000))
        assert r["stale"]

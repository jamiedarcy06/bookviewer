"""EvTape.closing_idents: main markets of games about to start (rest_depth's warm tier)."""
from __future__ import annotations

from bookviewer.ev_tape import EvTape


def test_closing_idents_main_markets_of_imminent_games(tmp_path):
    tape = EvTape(tmp_path / "t.sqlite3")
    now = 1_800_000_000.0
    tape._matches = {"soon": ("A v B", now + 600, now), "later": ("C v D", now + 7200, now),
                     "gone": ("E v F", now - 60, now)}
    tape._rest = {
        ("kalshi", "K1|yes"): ("soon", "match_winner", "A"),
        ("kalshi", "K2|yes"): ("soon", "nba_line", "A -3.5"),
        ("kalshi", "K3|yes"): ("soon", "nba_total_points", "Over 220.5"),
        ("kalshi", "K4|yes"): ("soon", "nba_h1_line", "A -1.5"),
        ("kalshi", "K5|yes"): ("soon", "nba_player_points", "X Over 20.5"),
        ("kalshi", "K6|yes"): ("later", "match_winner", "C"),
        ("kalshi", "K7|yes"): ("gone", "match_winner", "E"),
    }
    got = tape.closing_idents(1200, now=now)
    assert got == {("soon", "match_winner", "A"), ("soon", "nba_line", "A -3.5"),
                   ("soon", "nba_total_points", "Over 220.5")}
    tape.close("test")


from bookviewer.ev_tape import closing_state


def test_closing_state_still_live_at_start():
    rows = [[1, "A", "a1"], [1, "B", "b1"], [5, "A", "a2"], [7, "Over 1.5", "o"], [8, "Over 1.5", None]]
    assert closing_state(rows) == ({"A": "a2", "B": "b1"}, None)


def test_closing_state_closed_out_before_start():
    # The whole market ended in one cycle before the stamped start (VT v SMU):
    # its closing line is the state just before, with when it left.
    rows = [[1, "A", "a1"], [1, "B", "b1"], [5, "A", "a2"], [9, "A", None], [9, "B", None]]
    assert closing_state(rows) == ({"A": "a2", "B": "b1"}, 9)


def test_closing_state_empty():
    assert closing_state([]) == ({}, None)


def test_closing_line_reads_the_db(tmp_path):
    tape = EvTape(tmp_path / "t.sqlite3")
    with tape._conn:
        tape._conn.execute("INSERT INTO matches VALUES ('m', 'nba', 'A v B', 100, 0, 0)")
        tape._conn.executemany("INSERT INTO tape VALUES (?, 'nba', 'm', 'match_winner', ?, ?)",
                               [(10, "A", '{"x":1}'), (10, "B", '{"x":2}'), (95, "A", None), (95, "B", None),
                                (120, "A", '{"x":9}')])
    assert tape.closing_line("m", "match_winner") == ({"A": {"x": 1}, "B": {"x": 2}}, 95)
    assert tape.market_at("m", "match_winner", 100) == {}  # why market_at isn't the close
    tape.close("test")


def test_closing_state_resets_at_each_run():
    # "X" was live when the server stopped and gone by the time it came back:
    # the new run never ends it, so it must not read as live at the close.
    rows = [[1, "X", "x"], [1, "A", "a1"], [50, "A", "a2"], [50, "B", "b2"]]
    assert closing_state(rows, resets=[40]) == ({"A": "a2", "B": "b2"}, None)
    # Market never came back after the restart: it left at the restart.
    assert closing_state([[1, "A", "a1"]], resets=[40]) == ({"A": "a1"}, 40)

"""ev_results: ESPN parsing and +EV bet settlement (pure; no network)."""
from bookviewer import ev_results as er
from bookviewer.ev_results import parse_box, parse_scoreboard_event, pnl, settle


def _event(home, away, hs, as_, hp, ap, status="STATUS_FINAL", completed=True):
    return {
        "id": "1", "date": "2026-11-05T00:00Z",
        "status": {"type": {"name": status, "completed": completed, "state": "post"}},
        "competitions": [{"competitors": [
            {"homeAway": "home", "team": {"displayName": home}, "score": str(hs),
             "linescores": [{"value": v} for v in hp]},
            {"homeAway": "away", "team": {"displayName": away}, "score": str(as_),
             "linescores": [{"value": v} for v in ap]},
        ]}],
    }


NBA = parse_scoreboard_event("nba", _event("Detroit Pistons", "Philadelphia 76ers", 106, 112,
                                           [21, 21, 33, 31], [29, 27, 35, 21]))
NBA_OT = parse_scoreboard_event("nba", _event("Detroit Pistons", "Philadelphia 76ers", 110, 108,
                                              [21, 21, 33, 25, 10], [29, 27, 35, 9, 8]))


def test_scoreboard_event_resolves_teams_and_key():
    assert NBA["match_key"] == "nba|DET|PHI"
    assert (NBA["home"], NBA["away"], NBA["home_score"], NBA["away_score"]) == ("DET", "PHI", 106, 112)
    assert NBA["status"] == "final"


def test_unresolved_side_is_skipped():
    assert parse_scoreboard_event("ncaab", _event("Duke Blue Devils", "Framingham State Rams", 90, 50, [40, 50], [20, 30])) is None


def test_postponed_voids():
    r = parse_scoreboard_event("nba", _event("Detroit Pistons", "Philadelphia 76ers", 0, 0, [], [],
                                             status="STATUS_POSTPONED", completed=False))
    assert settle("nba", "match_winner", "Detroit Pistons", r)["status"] == "void"


def test_game_markets():
    s = lambda ak, o, r=NBA: settle("nba", ak, o, r)["status"]
    assert s("match_winner", "Philadelphia 76ers") == "won"
    assert s("match_winner", "Detroit Pistons") == "lost"
    assert s("nba_line", "Detroit Pistons +6.5") == "won"
    assert s("nba_line", "Detroit Pistons +5.5") == "lost"
    assert s("nba_line", "Philadelphia 76ers -5.5") == "won"
    assert s("nba_line", "Detroit Pistons +6") == "push"
    assert s("nba_total_points", "Over 217.5") == "won"
    assert s("nba_total_points", "Under 217.5") == "lost"
    # 1st half: DET 42, PHI 56; 2nd half DET 64, PHI 56
    assert s("nba_h1_line", "Detroit Pistons +14.5") == "won"
    assert s("nba_h1_total_points", "Under 98.5") == "won"
    assert s("nba_h2_line", "Detroit Pistons -7.5") == "won"
    assert s("nba_q1_total_points", "Over 49.5") == "won"  # 50
    assert s("nba_team_total_points", "Detroit Pistons Over 105.5") == "won"
    assert s("nba_total_odd_even", "Even") == "won"
    assert s("nba_overtime", "No") == "won"


def test_overtime_counts_in_full_game_and_second_half_not_quarters():
    s = lambda ak, o: settle("nba", ak, o, NBA_OT)["status"]
    assert s("nba_overtime", "Yes") == "won"
    assert s("nba_total_points", "Over 217.5") == "won"  # 218 incl. OT
    assert s("nba_q4_line", "Detroit Pistons -15.5") == "won"  # Q4 25-9, OT excluded
    assert s("nba_h2_total_points", "Over 99.5") == "won"  # 35+... DET 68, PHI 52 = 120 incl. OT


def _bball_box():
    keys = ["minutes", "points", "threePointFieldGoalsMade-threePointFieldGoalsAttempted", "rebounds", "assists", "steals", "blocks"]
    return {
        "boxscore": {"players": [{
            "team": {"displayName": "Detroit Pistons"},
            "statistics": [{"keys": keys, "athletes": [
                {"athlete": {"id": "1", "displayName": "Cade Cunningham"}, "stats": ["36", "27", "3-8", "10", "11", "1", "0"]},
                {"athlete": {"id": "2", "displayName": "Tim Hardaway Jr."}, "stats": ["20", "8", "2-6", "2", "1", "0", "0"]},
                {"athlete": {"id": "3", "displayName": "Bench Guy"}, "stats": [], "didNotPlay": True},
            ]}],
        }]},
        "injuries": [{"team": {"displayName": "Detroit Pistons"},
                      "injuries": [{"athlete": {"displayName": "Jaden Ivey"}, "status": "Out"}]}],
    }


def test_basketball_player_props():
    r = dict(NBA, players=parse_box("nba", _bball_box()))
    s = lambda ak, o: settle("nba", ak, o, r)
    assert s("nba_player_points", "Cade Cunningham Over 25.5")["status"] == "won"
    assert s("nba_player_pra", "Cade Cunningham Over 47.5")["status"] == "won"  # 48
    assert s("nba_player_threes", "Cade Cunningham Over 2.5")["status"] == "won"
    assert s("nba_player_double_double", "Cade Cunningham Over 0.5")["status"] == "won"
    assert s("nba_player_triple_double", "Cade Cunningham Over 0.5")["status"] == "won"
    # suffix-insensitive name match
    assert s("nba_player_points", "Tim Hardaway Over 7.5")["status"] == "won"
    assert s("nba_player_points", "Bench Guy Over 0.5")["status"] == "void"
    assert s("nba_player_points", "Jaden Ivey Over 15.5")["status"] == "void"
    assert s("nba_player_points", "Nobody Known Over 15.5")["status"] == "unsettled"


def test_football_box():
    box = {"boxscore": {"players": [{"team": {"displayName": "Buffalo Bills"}, "statistics": [
        {"name": "passing", "keys": ["completions/passingAttempts", "passingYards", "passingTouchdowns", "interceptions"],
         "athletes": [{"athlete": {"id": "1", "displayName": "Josh Allen"}, "stats": ["22/30", "260", "2", "1"]}]},
        {"name": "rushing", "keys": ["rushingAttempts", "rushingYards", "rushingTouchdowns", "longRushing"],
         "athletes": [{"athlete": {"id": "1", "displayName": "Josh Allen"}, "stats": ["8", "41", "1", "15"]}]},
    ]}]}}
    res = parse_scoreboard_event("nfl", _event("Buffalo Bills", "Baltimore Ravens", 36, 10, [10, 6, 7, 13], [7, 0, 3, 0]))
    res["players"] = parse_box("nfl", box)
    s = lambda ak, o: settle("nfl", ak, o, res)["status"]
    assert s("nfl_player_pass_yards", "Josh Allen Over 249.5") == "won"
    assert s("nfl_player_pass_completions", "Josh Allen Under 22.5") == "won"
    assert s("nfl_player_touchdowns", "Josh Allen Over 0.5") == "won"
    assert s("nfl_player_pass_rush_yards", "Josh Allen Over 300.5") == "won"
    assert s("nfl_player_receptions", "Josh Allen Over 0.5") == "lost"  # in the box, no catches
    assert s("nfl_player_h1_pass_yards", "Josh Allen Over 100.5") == "unsettled"
    assert s("nfl_line", "Baltimore Ravens +25.5") == "lost"


def test_pnl():
    assert pnl("won", 2.1) == 2.1 - 1
    assert pnl("lost", 2.1) == -1
    assert pnl("void", 2.1) == 0
    assert pnl("unsettled", 2.1) is None


def test_materialize_and_archive(tmp_path):
    """Spells -> one bet per (market, outcome, book) per game, once the game
    has started; a game a book still has in the future waits."""
    from bookviewer.ev_history import EvHistory
    from bookviewer.ev_results import (
        _connect, archive, ensure_archive_schema, ensure_history_index, materialize, store_result,
    )
    hist_path, arch_path = tmp_path / "h.sqlite3", tmp_path / "a.sqlite3"
    h = EvHistory(hist_path)
    start = 1_000_000.0
    iso = "1970-01-12T13:46:40+00:00"  # == start

    def row(price, ev, fair=0.5, outcome="Detroit Pistons +6.5"):
        return {"sport": "nba", "key": "nba|DET|PHI", "match": "Detroit Pistons v Philadelphia 76ers",
                "start": iso, "align_key": "nba_line", "market": "Line", "outcome": outcome, "bookie": "tab",
                "price": price, "net_price": price, "fair_prob": fair, "ev": ev, "sources": ["pinnacle"]}

    h.record([row(2.1, 0.05)], now=start - 1000)
    h.record([row(2.0, -0.01)], now=start - 900)  # spell 1 closes after grace
    h.record([row(2.2, 0.10)], now=start - 800)   # spell 2, same bet
    h.record([], now=start - 700)
    h.close()
    ensure_archive_schema(arch_path)
    ensure_history_index(hist_path)
    hist, arch = _connect(hist_path, readonly=True), _connect(arch_path)
    assert materialize(hist, arch, now=start + 60) == 0  # inside SETTLE_MARGIN
    assert materialize(hist, arch, now=start + 600) == 1
    assert materialize(hist, arch, now=start + 900) == 0  # already archived
    res = parse_scoreboard_event("nba", _event("Detroit Pistons", "Philadelphia 76ers", 106, 112,
                                               [21, 21, 33, 31], [29, 27, 35, 21]))
    res["start_ts"] = start
    res["players"] = {}
    store_result(arch, res, start + 9000)
    data = archive(arch_path, since=None, now=start + 9000)
    (m,) = data["matches"]
    (b,) = m["bets"]
    assert b["spells"] == 2 and b["open_price"] == 2.1 and abs(b["peak_ev"] - 0.10) < 1e-9
    assert b["status"] == "won" and m["result"]["home_score"] == 106
    # The click-through's handles: first spell, first traced spell (2.1 @ 0.5
    # is +5%, traced at once); the raw depth stays out of the payload.
    assert b["spell_id"] == 1 and b["trace_id"] == 1 and "open_depth" not in b
    # Its path: the trace's ticks (state readings) from the first cycle, the
    # -1% reading and the book's disappearance kept as end markers.
    assert [(r[0] - start, r[3], r[5]) for r in b["path"]] == [
        (-1000, 0.05, -1), (-900, None, -1), (-800, 0.1, -1), (-700, None, -1)]
    assert b["iv"] and len(b["iv"]) == 2


def test_archive_schema_upgrade_rebuilds_old_games(tmp_path):
    """An archive from before spell_id/trace_id/open_depth gets the columns
    and its games cleared, so materialize rebuilds them with the new data."""
    import sqlite3

    from bookviewer.ev_results import ensure_archive_schema
    p = tmp_path / "a.sqlite3"
    c = sqlite3.connect(p)
    c.executescript(
        "CREATE TABLE games (id INTEGER PRIMARY KEY, sport TEXT NOT NULL, match_key TEXT NOT NULL, match TEXT NOT NULL,"
        " start_ts REAL NOT NULL, start_lo REAL NOT NULL, start_hi REAL NOT NULL, built_ts REAL NOT NULL);"
        "CREATE TABLE bets (game_id INTEGER NOT NULL, align_key TEXT NOT NULL, market TEXT NOT NULL, outcome TEXT NOT NULL,"
        " bookie TEXT NOT NULL, url TEXT, first_ts REAL, spells INTEGER, ev_seconds REAL, open_price REAL, open_net REAL,"
        " open_fair REAL, open_ev REAL, peak_ev REAL, peak_price REAL, traced INTEGER, close_price REAL, close_fair REAL);"
        "INSERT INTO games VALUES (1, 'nba', 'k', 'm', 1, 1, 1, 1);"
        "INSERT INTO bets (game_id, align_key, market, outcome, bookie) VALUES (1, 'a', 'b', 'c', 'd');"
    )
    c.commit()
    c.close()
    ensure_archive_schema(p)
    c = sqlite3.connect(p)
    cols = {r[1] for r in c.execute("PRAGMA table_info(bets)")}
    assert {"spell_id", "trace_id", "open_depth"} <= cols
    assert c.execute("SELECT count(*) FROM games").fetchone()[0] == 0
    c.close()
    ensure_archive_schema(p)  # idempotent


def test_rises_bet_at_first_crossing(tmp_path):
    """The archive bets at the first reading that reached the threshold, not
    the open: a bet opening at +2% that later touches +3.2% is bet at the
    +3.2% price under a 3% line, and at the open under a 1% line."""
    from bookviewer.ev_history import EvHistory
    from bookviewer.ev_results import _connect, archive, ensure_archive_schema, ensure_history_index, materialize
    hist_path, arch_path = tmp_path / "h.sqlite3", tmp_path / "a.sqlite3"
    h = EvHistory(hist_path)
    start = 1_000_000.0
    iso = "1970-01-12T13:46:40+00:00"

    def row(price, fair=0.5):
        return {"sport": "nba", "key": "nba|DET|PHI", "match": "Detroit Pistons v Philadelphia 76ers",
                "start": iso, "align_key": "nba_line", "market": "Line", "outcome": "Detroit Pistons +6.5",
                "bookie": "tab", "price": price, "net_price": price, "fair_prob": fair,
                "ev": price * fair - 1, "sources": ["pinnacle"]}

    for i, price in enumerate((2.04, 2.03, 2.064, 2.05, 2.08)):  # +2%, +1.5%, +3.2%, +2.5%, +4%
        h.record([row(price)], now=start - 1000 + 10 * i)
    h.record([], now=start - 700)
    h.close()
    ensure_archive_schema(arch_path)
    ensure_history_index(hist_path)
    assert materialize(_connect(hist_path, readonly=True), _connect(arch_path), now=start + 600) == 1
    (b,) = archive(arch_path, since=None, now=start + 9000)["matches"][0]["bets"]
    # Untraced below +3%: the open and each new max as point readings; the
    # +3.2% reading started the trace, so from there every tick (state).
    assert [(r[3] and round(r[3], 4), r[5]) for r in b["path"]] == [
        (0.02, 0), (0.032, -1), (0.025, -1), (0.04, -1), (None, -1)]
    assert [r[1] for r in b["path"]] == [2.04, 2.064, 2.05, 2.08, None]


def test_bet_rises_legacy_spells():
    """Spells from before `rises`: open exact, ticks exact from TRACE_EV up,
    an untraced spell's peak approximate."""
    from bookviewer.ev_results import APPROX_ALWAYS, bet_rises

    def sp(i, opened, open_ev, peak_ev, trace_ts=None, peak_ts=None, fair=0.5):
        return {"id": i, "opened_ts": opened, "open_price": (1 + open_ev) / fair, "open_net": (1 + open_ev) / fair,
                "open_fair": fair, "open_ev": open_ev, "peak_ev": peak_ev, "peak_price": (1 + peak_ev) / fair,
                "peak_fair": fair, "peak_ts": peak_ts or opened + 5, "trace_ts": trace_ts, "rises": None}

    spells = [sp(1, 100, 0.01, 0.02), sp(2, 200, 0.015, 0.05, trace_ts=230, peak_ts=260), sp(3, 400, 0.01, 0.01)]
    # The tick at 260 is the stored peak's own reading (float noise apart): exact wins.
    ticks = {2: [[230, 2.07, 2.07, 0.5, 0.035], [260, 2.1, 2.1, 0.5, 0.05 - 1e-12]]}
    r = bet_rises(spells, ticks)
    assert [(x[0], x[4], x[5]) for x in r] == [
        (100, 0.01, None), (105, 0.02, APPROX_ALWAYS), (230, 0.035, 0.03), (260, 0.05, None),
    ]


def test_complements_pair_each_market_shape():
    c = er.complements
    assert c("Over 220.5", ["Over 220.5", "Under 220.5", "Under 221.5"]) == ["Under 220.5"]
    assert c("LeBron James Over 25.5", ["LeBron James Under 25.5", "Anthony Davis Under 25.5"]) == ["LeBron James Under 25.5"]
    assert c("Boston Celtics -4.5", ["Boston Celtics -4.5", "Milwaukee Bucks +4.5", "Milwaukee Bucks +5.5"]) == ["Milwaukee Bucks +4.5"]
    assert c("Boston Celtics", ["Boston Celtics", "Milwaukee Bucks"]) == ["Milwaukee Bucks"]
    assert c("Odd", ["Odd", "Even"]) == ["Even"]

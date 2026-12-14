"""Polymarket US parsing (bookies/polymarket_us.py), on market shapes copied
from the live gateway (2026-11-04: PHI @ DET, JAX @ BAL, CBB/CFB teams)."""
from bookviewer.arb import after_fee_price, raw_price_for_net_price
from bookviewer.bookies.polymarket_us import categories_for, moneyline, resolve_team

PHI = {"id": 29, "name": "Philadelphia 76ers", "alias": "Philadelphia 76ers"}
DET = {"id": 23, "name": "Detroit Pistons", "alias": "Detroit Pistons"}
JAX = {"id": 62, "name": "Jacksonville Jaguars", "alias": "Jacksonville Jaguars"}
BAL = {"id": 50, "name": "Baltimore Ravens", "alias": "Baltimore Ravens"}


def q(v):
    return {"value": v, "currency": "USD"} if v is not None else None


def side(desc, long, team=None):
    s = {"description": desc, "long": long, "price": "0.99"}  # price is never read
    if team:
        s.update(team=team, teamId=team["id"])
    return s


def market(smt, sides, bid, ask, line=None, title="", status="MARKET_STATUS_OPEN"):
    return {
        "sportsMarketType": smt, "marketSides": sides, "bestBidQuote": q(bid), "bestAskQuote": q(ask),
        "line": line, "title": title, "status": status, "active": True, "closed": False, "archived": False,
    }


def by_key(cats):
    return {c.align_key: c for c in cats}


def outs(line):
    return [(o.label, round(1.0 / o.executable_price, 4)) for o in line.outcomes]


NBA_ML = market("basketball_team_full_game_winner",
                [side("76ers", True, PHI), side("Pistons", False, DET)], "0.45", "0.46")


def nba_teams():
    teams, line, a, b = moneyline("nba", NBA_ML)
    return teams, line, a, b


class TestMoneyline:
    def test_long_ask_and_short_ask_from_one_book(self):
        teams, line, a, b = nba_teams()
        assert (a, b) == ("Philadelphia 76ers", "Detroit Pistons")
        assert teams == {29: "Philadelphia 76ers", 23: "Detroit Pistons"}
        # long ask = bestAsk 0.46; short ask = 1 - bestBid = 0.55
        assert outs(line) == [("Philadelphia 76ers", 0.46), ("Detroit Pistons", 0.55)]

    def test_unresolved_team_leaves_game_unpaired(self):
        m = market("football_team_full_game_winner",
                   [side("Dragons", True, {"id": 1, "name": "Virginia-Lynchburg", "alias": "Dragons"}),
                    side("Bulldogs", False, {"id": 2, "name": "LA Tech", "alias": "Bulldogs"})], "0.1", "0.2")
        teams, line, a, b = moneyline("ncaaf", m)
        assert teams == {} and line is None and a == "Virginia-Lynchburg"


class TestCategories:
    def test_spread_labels_come_from_the_long_sides_own_handicap(self):
        teams = nba_teams()[0]
        cats = by_key(categories_for("nba", [
            market("basketball_team_full_game_spread", [side("+2.50", True, PHI), side("-2.50", False, DET)],
                   "0.50", "0.51", line=2.5),
            market("basketball_team_full_game_spread", [side("-1.50", True, PHI), side("+1.50", False, DET)],
                   "0.41", "0.43", line=-1.5),
        ], teams))
        lines = [outs(ln) for ln in cats["nba_line"].lines]
        assert lines == [
            [("Philadelphia 76ers +2.5", 0.51), ("Detroit Pistons -2.5", 0.50)],
            [("Philadelphia 76ers -1.5", 0.43), ("Detroit Pistons +1.5", 0.59)],
        ]

    def test_totals_team_totals_and_skips(self):
        teams = nba_teams()[0]
        cats = by_key(categories_for("nba", [
            market("basketball_team_full_game_total", [side("Over", True), side("Under", False)],
                   "0.94", "0.96", line=191.5),
            market("basketball_team_total_points", [side("Over", True, DET), side("Under", False, DET)],
                   "0.30", "0.35", line=110.5),
            # a whole line can push; an empty book; a resolved market: all dropped
            market("basketball_team_full_game_total", [side("Over", True), side("Under", False)],
                   "0.5", "0.6", line=200),
            market("basketball_team_full_game_total", [side("Over", True), side("Under", False)],
                   None, None, line=201.5),
            market("basketball_team_full_game_total", [side("Over", True), side("Under", False)],
                   "0.5", "0.6", line=202.5, status="MARKET_STATUS_RESOLVED"),
        ], teams))
        assert [outs(ln) for ln in cats["nba_total_points"].lines] == [[("Over 191.5", 0.96), ("Under 191.5", 0.06)]]
        assert outs(cats["nba_team_total_points"].lines[0]) == [
            ("Detroit Pistons Over 110.5", 0.35), ("Detroit Pistons Under 110.5", 0.70)]

    def test_player_milestone_is_over_n_minus_half(self):
        teams = nba_teams()[0]
        cats = by_key(categories_for("nba", [
            market("basketball_player_assists", [side("Yes", True, DET), side("No", False, DET)],
                   "0.76", "0.80", line=4, title="Cade Cunningham 4+ assists"),
            # title disagrees with line -> not trusted
            market("basketball_player_points", [side("Yes", True, PHI), side("No", False, PHI)],
                   "0.5", "0.6", line=11, title="Jaylen Brown 10+ points"),
        ], teams))
        assert outs(cats["nba_player_assists"].lines[0]) == [
            ("Cade Cunningham Over 3.5", 0.80), ("Cade Cunningham Under 3.5", 0.24)]
        assert "nba_player_points" not in cats

    def test_football_periods_scorers_and_yes_no(self):
        teams, *_ = moneyline("nfl", market("football_team_full_game_winner",
                                            [side("Jaguars", True, JAX), side("Ravens", False, BAL)], "0.8", "0.81"))
        cats = by_key(categories_for("nfl", [
            market("football_team_second_half_spread", [side("-10.50", True, JAX), side("+10.50", False, BAL)],
                   "0.21", "0.26", line=-10.5),
            market("football_game_fourth_quarter_total", [side("Over", True), side("Under", False)],
                   "0.6", "0.7", line=9.5),
            market("football_team_total_touchdowns", [side("Yes", True, BAL), side("No", False, BAL)],
                   "0.03", "0.30", line=2.5),
            market("football_game_overtime", [side("Yes", True), side("No", False)], "0.03", "0.06", line=0.5),
            market("football_player_first_touchdown", [side("Yes", True, BAL), side("No", False, BAL)],
                   "0.17", "0.19", title="Derrick Henry scores the first touchdown"),
            market("football_player_team_first_touchdown", [side("Yes", True, JAX), side("No", False, JAX)],
                   "0.2", "0.25", title="Travis Etienne scores their team’s first touchdown"),
            market("football_game_race_to_points", [side("Yes", True, BAL), side("No", False, BAL)],
                   "0.2", "0.3", line=28),  # not read
        ], teams))
        assert outs(cats["nfl_h2_line"].lines[0]) == [
            ("Jacksonville Jaguars -10.5", 0.26), ("Baltimore Ravens +10.5", 0.79)]
        assert outs(cats["nfl_q4_total_points"].lines[0]) == [("Over 9.5", 0.7), ("Under 9.5", 0.4)]
        assert outs(cats["nfl_team_total_touchdowns"].lines[0])[0] == ("Baltimore Ravens Over 2.5", 0.3)
        assert outs(cats["nfl_overtime"].lines[0]) == [("Yes", 0.06), ("No", 0.97)]
        assert outs(cats["nfl_player_first_td"].lines[0]) == [("Derrick Henry", 0.19)]
        assert outs(cats["nfl_player_team_first_td"].lines[0]) == [("Travis Etienne", 0.25)]
        assert not any("race" in k for k in cats)


class TestCollegeTeams:
    def test_poly_us_spellings(self):
        for sport in ("ncaab", "ncaaf"):
            assert resolve_team(sport, {"name": "Mich. State", "alias": "Spartans"}) == "Michigan State Spartans"
            assert resolve_team(sport, {"name": "K-State", "alias": "Wildcats"}) == "Kansas State Wildcats"
            assert resolve_team(sport, {"name": "NM State", "alias": "Aggies"}) == "New Mexico State Aggies"
            assert resolve_team(sport, {"name": "Miami (FL)", "alias": "Hurricanes"}) == "Miami Hurricanes"
        # non-D1 stays unresolved
        assert resolve_team("ncaaf", {"name": "Virginia-Lynchburg", "alias": "Dragons"}) is None


class TestFee:
    def test_taker_fee(self):
        # p = 0.5: cost 0.5 * (1 + 0.0695 * 0.5) = 0.517375
        assert abs(after_fee_price("polymarket_us", 2.0) - 1 / 0.517375) < 1e-9
        net = after_fee_price("polymarket_us", 2.5)
        assert abs(raw_price_for_net_price("polymarket_us", net) - 2.5) < 1e-6

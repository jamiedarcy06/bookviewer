"""NFL player-prop alignment (us_player_props) -- every label shape below was
copied from a live board on 2026-11-04 (Jacksonville @ Baltimore)."""
from __future__ import annotations

from bookviewer.bookies.betr import _us_outcome_label
from bookviewer.bookies.kalshi import KalshiClient
from bookviewer.bookies.pinnacle import PinnacleClient
from bookviewer.bookies.polymarket import _nfl_player_categories
from bookviewer.ev import find_ev
from bookviewer.props import PropCategory, PropLine, PropOutcome, build_outcome_rows, is_verified_market
from bookviewer.us_player_props import clean_player, normalize_categories, parse_threshold


def cat(key, *lines):
    return PropCategory(align_key=key, label=key, lines=[PropLine([PropOutcome(l, p) for l, p in line]) for line in lines])


def keyed(cats):
    return {c.align_key: c for c in cats}


def labels(c):
    return [[o.label for o in line.outcomes] for line in c.lines]


class TestNames:
    def test_team_suffix_and_comma_forms(self):
        assert clean_player("Mark Andrews (BAL)") == "Mark Andrews"
        assert clean_player("Rasheen Ali (Baltimore Ravens)") == "Rasheen Ali"
        assert clean_player("Ali, R") == "R Ali"
        assert clean_player("Thomas Jr., B") == "B Thomas Jr."

    def test_non_players_dropped(self):
        for raw in ("Baltimore Ravens D/St", "BAL Ravens D/ST", "Baltimore Defense", "Ravens Defence (Baltimore Ravens)",
                    "Any Other Player", "Any other Baltimore Ravens player", "No Touchdown"):
            assert clean_player(raw) is None, raw


class TestParse:
    def test_shapes(self):
        assert parse_threshold("J Fagnano Ovr 170.5 Ps Yds") == ("J Fagnano", "over", 170.5)
        assert parse_threshold("T Lawrence Und 1.5 Ps TD") == ("T Lawrence", "under", 1.5)
        assert parse_threshold("Derrick Henry Over +69.5") == ("Derrick Henry", "over", 69.5)
        assert parse_threshold("Trevor Lawrence 175+") == ("Trevor Lawrence", "over", 174.5)
        assert parse_threshold("B Tuten 15+ Rush Atts") == ("B Tuten", "over", 14.5)
        assert parse_threshold(" D. Henry Anytime ") == ("D. Henry", "over", 0.5)
        assert parse_threshold("Under 31.5", hint="Trevor Lawrence") == ("Trevor Lawrence", "under", 31.5)
        assert parse_threshold("Mark Andrews (BAL)", n=60) == ("Mark Andrews (BAL)", "over", 59.5)

    def test_surname_containing_over_is_not_a_marker(self):
        assert parse_threshold("Rodney Overton 50+") == ("Rodney Overton", "over", 49.5)


class TestBookRules:
    def test_sportsbet_per_player_markets(self):
        out = keyed(normalize_categories("sportsbet", "nfl", [
            cat("sportsbet_only:Derrick Henry - Rushing Yds", [("Derrick Henry Over +69.5", 1.87), ("Derrick Henry Under +69.5", 1.87)]),
            cat("sportsbet_only:Derrick Henry - Alt Rushing Yds", [("Derrick Henry 100+ Yards", 4.0), ("Derrick Henry 50+ Yards", 1.3)]),
            cat("sportsbet_only:Any Time Touchdown Scorer", [("Derrick Henry", 1.6), ("Baltimore Defense", 9.0)]),
            cat("sportsbet_only:Bhayshul Tuten - 2nd Qtr Rushing + Receiving Yds", [("Over 10.5", 1.9)]),
        ]))
        assert labels(out["nfl_player_rush_yards"]) == [
            ["Derrick Henry Over 69.5", "Derrick Henry Under 69.5"], ["Derrick Henry Over 99.5"], ["Derrick Henry Over 49.5"],
        ]
        # a defence leg is the team's D/ST, resolved (not dropped)
        assert labels(out["nfl_player_touchdowns"]) == [["Derrick Henry Over 0.5"], ["Baltimore Ravens D/ST Over 0.5"]]
        assert "sportsbet_only:Bhayshul Tuten - 2nd Qtr Rushing + Receiving Yds" in out  # quarter-scoped: not mapped

    def test_ladbrokes_team_first_td_not_1st_and_or_2nd(self):
        out = keyed(normalize_categories("ladbrokes", "nfl", [
            cat("ladbrokes_only:1st Baltimore Ravens Touchdown Scorer",
                [("Derrick Henry (Baltimore Ravens)", 5.0), ("No Baltimore Ravens Touchdown Scorer", 15.0)]),
            cat("ladbrokes_only:1st and 2nd Touchdown Scorer",
                [("Derrick Henry (Baltimore Ravens) To Score 1st AND 2nd TD", 41.0)]),
            cat("ladbrokes_only:1st or 2nd Touchdown Scorer",
                [("Derrick Henry (Baltimore Ravens) To Score 1st OR 2nd TD", 3.5)]),
        ]))
        assert [o.label for line in out["nfl_player_team_first_td"].lines for o in line.outcomes] == ["Derrick Henry"]
        assert "ladbrokes_only:1st and 2nd Touchdown Scorer" in out
        assert "ladbrokes_only:1st or 2nd Touchdown Scorer" in out

    def test_ladbrokes_player_in_market_name(self):
        out = keyed(normalize_categories("ladbrokes", "nfl", [
            cat("ladbrokes_only:QB Passing Yards O/U - Trevor Lawrence", [("Over 237.5", 1.87), ("Under 237.5", 1.87)]),
            cat("ladbrokes_only:QB Passing Yards Gap - Trevor Lawrence", [("Trevor Lawrence 151-200 Passing Yards", 3.0)]),
            cat("ladbrokes_only:To Have 60+ Receiving Yards", [("Zay Flowers (Baltimore Ravens)", 2.2)]),
            cat("ladbrokes_only:To Score 2+ TD's", [("Derrick Henry (Baltimore Ravens)", 5.0)]),
        ]))
        assert labels(out["nfl_player_pass_yards"]) == [["Trevor Lawrence Over 237.5", "Trevor Lawrence Under 237.5"]]
        assert labels(out["nfl_player_rec_yards"]) == [["Zay Flowers Over 59.5"]]
        assert labels(out["nfl_player_touchdowns"]) == [["Derrick Henry Over 1.5"]]
        assert "ladbrokes_only:QB Passing Yards Gap - Trevor Lawrence" in out  # a band, not a threshold

    def test_tab_named_ladders_and_abbreviations(self):
        out = keyed(normalize_categories("tab", "nfl", [
            cat("tab_only:70+ Rushing Yards", [("Derrick Henry (BAL)", 1.8)]),
            cat("tab_only:Passing Yards O/U", [("T Lawrence Ovr 240.5 Ps Yds", 1.87), ("T Lawrence Und 240.5 Ps Yds", 1.87)]),
            cat("tab_only:1st Touchdown Scorer", [("ABDULLAH Ameer (JAX)", 21.0), ("Any Other Player", 15.0)]),
        ]))
        assert labels(out["nfl_player_rush_yards"]) == [["Derrick Henry Over 69.5"]]
        assert labels(out["nfl_player_pass_yards"]) == [["T Lawrence Over 240.5", "T Lawrence Under 240.5"]]
        assert labels(out["nfl_player_first_td"]) == [["ABDULLAH Ameer"]]

    def test_tab_nba_ladders(self):
        # live NOP @ MIN, 2026-11-06
        out = keyed(normalize_categories("tab", "nba", [
            cat("tab_only:15+ Points", [("Zion Williamson (NOP)", 1.2), ("Rudy Gobert (MIN)", 2.5)]),
            cat("tab_only:1+ Threes", [("Ayo Dosunmu (MIN)", 1.07)]),
            cat("tab_only:20+ PRA", [("Ayo Dosunmu (MIN)", 1.05)]),
            cat("tab_only:5+ Assists and Rebounds", [("Derik Queen (NOP)", 1.02)]),
            cat("tab_only:15+ Points and Assists", [("Ayo Dosunmu (MIN)", 1.03)]),
            cat("tab_only:15+ Points and Rebounds", [("Zion Williamson (NOP)", 1.02)]),
            cat("tab_only:2+ Steals", [("LaMelo Ball (MIN)", 1.58)]),
            cat("tab_only:2+ Blocks", [("Rudy Gobert (MIN)", 1.75)]),
            cat("tab_only:10+ Rebounds", [("Rudy Gobert (MIN)", 1.3)]),
            cat("tab_only:10+ Assists", [("LaMelo Ball (MIN)", 2.0)]),
        ]))
        assert labels(out["nba_player_points"]) == [["Zion Williamson Over 14.5"], ["Rudy Gobert Over 14.5"]]
        assert labels(out["nba_player_threes"]) == [["Ayo Dosunmu Over 0.5"]]
        assert labels(out["nba_player_pra"]) == [["Ayo Dosunmu Over 19.5"]]
        assert labels(out["nba_player_reb_ast"]) == [["Derik Queen Over 4.5"]]
        assert labels(out["nba_player_pts_ast"]) == [["Ayo Dosunmu Over 14.5"]]
        assert labels(out["nba_player_pts_reb"]) == [["Zion Williamson Over 14.5"]]
        assert labels(out["nba_player_steals"]) == [["LaMelo Ball Over 1.5"]]
        assert labels(out["nba_player_blocks"]) == [["Rudy Gobert Over 1.5"]]
        assert labels(out["nba_player_rebounds"]) == [["Rudy Gobert Over 9.5"]]
        assert labels(out["nba_player_assists"]) == [["LaMelo Ball Over 9.5"]]
        assert not any(k.startswith("tab_only:") for k in out)

    def test_anytime_line_split_one_per_player(self):
        out = keyed(normalize_categories("pointsbet", "nfl", [
            cat("pointsbet_only:Anytime Touchdown Scorer", [("Mark Andrews", 3.5), ("Zay Flowers", 3.0), ("Baltimore Ravens D/St", 9.0)]),
        ]))
        assert labels(out["nfl_player_touchdowns"]) == [
            ["Mark Andrews Over 0.5"], ["Zay Flowers Over 0.5"], ["Baltimore Ravens D/ST Over 0.5"],
        ]

    def test_crownbet_and_betright(self):
        out = keyed(normalize_categories("crownbet", "nfl", [
            cat("crownbet_only:touchdowns - D. Henry", [("D. Henry 2+ Touchdowns", 5.0), (" D. Henry Anytime ", 1.6)]),
        ]))
        assert labels(out["nfl_player_touchdowns"]) == [["D. Henry Over 1.5"], ["D. Henry Over 0.5"]]
        out = keyed(normalize_categories("betright", "nfl", [
            cat("betright_only:Player Rush Yards", [("Derrick Henry 70+", 1.9)]),
            cat("betright_only:Match Player Score Last Touchdown For Home Team", [("Derrick Henry", 6.0)]),
        ]))
        assert labels(out["nfl_player_rush_yards"]) == [["Derrick Henry Over 69.5"]]
        assert "betright_only:Match Player Score Last Touchdown For Home Team" in out

    def test_kambi_criteria(self):
        out = keyed(normalize_categories("unibet", "nfl", [
            cat("unibet_only:Total Receptions by the Player - Including Overtime",
                [("Brenton Strange Over 3.5", 1.9), ("Brenton Strange Under 3.5", 1.9)]),
            cat("unibet_only:60+ Receiving Yards By The Player - First Half", [("Zay Flowers Over 59.5", 4.0)]),
            cat("unibet_only:Touchdown Scorer", [("Rasheen Ali Over 0.5", 5.0)]),
            cat("unibet_only:Player to score a Touchdown - 2nd Half Including Overtime", [("Rasheen Ali Over 0.5", 7.0)]),
        ]))
        assert labels(out["nfl_player_receptions"]) == [["Brenton Strange Over 3.5", "Brenton Strange Under 3.5"]]
        assert labels(out["nfl_player_h1_rec_yards"]) == [["Zay Flowers Over 59.5"]]
        assert labels(out["nfl_player_touchdowns"]) == [["Rasheen Ali Over 0.5"]]
        assert labels(out["nfl_player_h2_touchdowns"]) == [["Rasheen Ali Over 0.5"]]

    def test_other_sports_untouched_and_idempotent(self):
        cats = [cat("sportsbet_only:Derrick Henry - Rushing Yds", [("Derrick Henry Over +69.5", 1.87)])]
        assert normalize_categories("sportsbet", "mlb", cats) is cats
        once = normalize_categories("sportsbet", "nfl", cats)
        assert normalize_categories("sportsbet", "nfl", once) == once

    def test_scorer_markets_display_only(self):
        assert not is_verified_market("nfl_player_first_td")
        assert not is_verified_market("nfl_player_team_first_td")
        assert is_verified_market("nfl_player_rush_yards")


class TestClusteringAndEv:
    def _lines(self):
        books = {
            "pinnacle": normalize_categories("pinnacle", "nfl", [
                cat("nfl_player_rush_yards", [("Derrick Henry Over 69.5", 1.95), ("Derrick Henry Under 69.5", 1.87)],
                    [("Justice Hill Over 13.5", 1.90), ("Justice Hill Under 13.5", 1.90)]),
            ]),
            "sportsbet": normalize_categories("sportsbet", "nfl", [
                cat("sportsbet_only:Derrick Henry - Rushing Yds", [("Derrick Henry Over +69.5", 2.10), ("Derrick Henry Under +69.5", 1.70)]),
            ]),
            "tab": normalize_categories("tab", "nfl", [
                cat("tab_only:70+ Rushing Yards", [("Derrick Henry (BAL)", 2.00)]),
                cat("tab_only:Rushing Yards O/U", [("J Hill Over 13.5 Yds", 1.85), ("J Hill Under 13.5 Yds", 1.85)]),
            ]),
        }
        out = {}
        for bookie, cats in books.items():
            for c in cats:
                out.setdefault(c.align_key, {}).setdefault(bookie, []).extend(c.lines)
        return out

    def test_books_cluster_on_one_row(self):
        rows = build_outcome_rows(self._lines()["nfl_player_rush_yards"], ["pinnacle", "sportsbet", "tab"],
                                  "nfl_player_rush_yards", format_cells=False, sport="nfl")
        by_label = {r.label: r for r in rows}
        assert set(by_label["Derrick Henry Over 69.5"].prices) == {"pinnacle", "sportsbet", "tab"}
        assert set(by_label["Derrick Henry Under 69.5"].prices) == {"pinnacle", "sportsbet"}
        assert set(by_label["Justice Hill Over 13.5"].prices) == {"pinnacle", "tab"}

    def test_ev_on_player_prop(self):
        evs = find_ev(self._lines(), ["pinnacle", "sportsbet", "tab"], "nfl", min_ev=0.0)
        hits = {(r.outcome, r.bookie) for r in evs}
        assert ("Derrick Henry Over 69.5", "sportsbet") in hits  # 2.10 vs devigged ~1.92
        assert all(r.sources == ("pinnacle",) for r in evs)
        # Never pairs one player's Over with another player's Under.
        assert all("Henry" in r.outcome or "Hill" in r.outcome for r in evs)


class TestClients:
    def test_betr_reattaches_player(self):
        assert _us_outcome_label({"OutcomeName": "25+ Receiving Yards", "GroupByHeader": "Receiving Yards - Brenton Strange"}) \
            == "Brenton Strange 25+ Receiving Yards"
        assert _us_outcome_label({"OutcomeName": "Over 4.5", "GroupByHeader": "Total Touchdowns Over/Under +4.5"}) == "Over 4.5"

    def test_pinnacle_player_special(self):
        special = {
            "units": "Rushing Yards",
            "special": {"category": "Player Props", "description": "Bhayshul Tuten Total Rushing Yards"},
            "participants": [{"id": 1, "name": "Over"}, {"id": 2, "name": "Under"}],
        }
        market = {"type": "total", "period": 0, "prices": [
            {"participantId": 1, "points": 66.5, "price": -122}, {"participantId": 2, "points": 66.5, "price": -108}]}
        line = PinnacleClient._player_line(special, market)
        assert [o.label for o in line.outcomes] == ["Bhayshul Tuten Over 66.5", "Bhayshul Tuten Under 66.5"]

    def test_polymarket_siblings(self):
        def mk(smt, question, outcomes, line=None):
            return {"sportsMarketType": smt, "question": question, "outcomes": outcomes, "line": line, "active": True,
                    "closed": False, "archived": False, "bestBid": 0.45, "bestAsk": 0.47, "spread": 0.02}
        cats = keyed(_nfl_player_categories([{"markets": [
            mk("receiving_yards", "Brenton Strange: Receiving Yards O/U 35.5", '["Over", "Under"]', 35.5),
            mk("anytime_touchdowns", "Bhayshul Tuten: Anytime Touchdown", '["Yes", "No"]'),
            mk("first_touchdowns", "Will Derrick Henry score the first touchdown?", '["Yes", "No"]'),
        ]}]))
        assert labels(cats["nfl_player_rec_yards"]) == [["Brenton Strange Over 35.5", "Brenton Strange Under 35.5"]]
        assert labels(cats["nfl_player_touchdowns"]) == [["Bhayshul Tuten Over 0.5", "Bhayshul Tuten Under 0.5"]]
        assert labels(cats["nfl_player_first_td"]) == [["Derrick Henry"]]

    def test_kalshi_player_series(self):
        def mk(title, strike, stype="greater"):
            return {"yes_sub_title": title, "floor_strike": strike, "strike_type": stype, "status": "active",
                    "yes_bid_dollars": "0.48", "yes_ask_dollars": "0.49", "no_bid_dollars": "0.51", "no_ask_dollars": "0.52"}
        by_ticker = {
            "KXNFLRECYDS-26NOV05JACBAL": {"title": "x", "markets": [mk("Mark Andrews: 20+", 19.5)]},
            "KXNFLFIRSTTD-26NOV05JACBAL": {"title": "x", "markets": [mk("Mark Andrews", None, "structured")]},
        }
        cats = keyed(KalshiClient._player_categories(KalshiClient.__new__(KalshiClient), "nfl", "26NOV05JACBAL", by_ticker))
        assert labels(cats["nfl_player_rec_yards"]) == [["Mark Andrews Over 19.5", "Mark Andrews Under 19.5"]]
        assert labels(cats["nfl_player_first_td"]) == [["Mark Andrews"]]


class TestGameMarkets:
    def test_total_touchdowns_across_books(self):
        lad = keyed(normalize_categories("ladbrokes", "nfl", [cat("ladbrokes_only:Total Touchdowns (Over/Under)", [("Over 4.5", 1.9), ("Under 4.5", 1.9)])]))
        tab = keyed(normalize_categories("tab", "nfl", [cat("tab_only:Total Match Touchdowns", [("Total Touchdowns 5+", 1.9)])]))
        trd = keyed(normalize_categories("tradiebet", "nfl", [cat("tradiebet_only:Total Touchdowns Over/Under (Including Overtime) +4.5", [("Over 4.5", 1.9)])]))
        assert labels(lad["nfl_total_touchdowns"]) == [["Over 4.5", "Under 4.5"]]
        assert labels(tab["nfl_total_touchdowns"]) == [["Over 4.5"]]
        assert labels(trd["nfl_total_touchdowns"]) == [["Over 4.5"]]

    def test_team_from_market_name_or_category_label(self):
        lad = keyed(normalize_categories("ladbrokes", "nfl", [cat("ladbrokes_only:1st Half Baltimore Ravens Total", [("Over 7.5", 1.9), ("Under 7.5", 1.9)])]))
        assert labels(lad["nfl_h1_team_total_points"]) == [["Baltimore Ravens Over 7.5", "Baltimore Ravens Under 7.5"]]
        pb = PropCategory("pointsbet_only:HOMETEAM Total 1st Half", "Baltimore Ravens Total 1st Half",
                          [PropLine([PropOutcome("Over 4.5", 1.9), PropOutcome("Under 4.5", 1.9)])])
        out = keyed(normalize_categories("pointsbet", "nfl", [pb]))
        assert labels(out["nfl_h1_team_total_points"]) == [["Baltimore Ravens Over 4.5", "Baltimore Ravens Under 4.5"]]
        # No team anywhere: left namespaced rather than guessed.
        betr = keyed(normalize_categories("betr", "nfl", [cat("betr_only:Home Team Total Points Over/Under", [("Over 14.5", 1.9)])]))
        assert "betr_only:Home Team Total Points Over/Under" in betr

    def test_quarter_lines_and_totals(self):
        out = keyed(normalize_categories("tradiebet", "nfl", [
            cat("tradiebet_only:3rd Quarter Point Spread -2.5", [("Jacksonville Jaguars -2.5", 1.9), ("Baltimore Ravens +2.5", 1.9)]),
            cat("tradiebet_only:2nd Quarter Total Points Over/Under +13.5", [("Over 13.5", 1.9), ("Under 13.5", 1.9)]),
        ]))
        assert labels(out["nfl_q3_line"]) == [["Jacksonville Jaguars -2.5", "Baltimore Ravens +2.5"]]
        assert labels(out["nfl_q2_total_points"]) == [["Over 13.5", "Under 13.5"]]
        pm = keyed(normalize_categories("polymarket", "nfl", [cat("polymarket_only:q4_totals", [("Over 6.5", 1.9)])]))
        assert labels(pm["nfl_q4_total_points"]) == [["Over 6.5"]]

    def test_team_rows_resolve_across_spellings(self):
        lines = {
            "sportsbet": [PropLine([PropOutcome("BAL Ravens Over 6.5", 1.9), PropOutcome("BAL Ravens Under 6.5", 1.9)])],
            "pinnacle": [PropLine([PropOutcome("Baltimore Ravens Over 6.5", 1.95), PropOutcome("Baltimore Ravens Under 6.5", 1.85)])],
            "polymarket": [PropLine([PropOutcome("Ravens Over 6.5", 2.0), PropOutcome("Ravens Under 6.5", 2.0)])],
        }
        rows = build_outcome_rows(lines, ["pinnacle", "sportsbet", "polymarket"], "nfl_h1_team_total_points",
                                  format_cells=False, sport="nfl")
        assert len(rows) == 2 and all(set(r.prices) == {"pinnacle", "sportsbet", "polymarket"} for r in rows)

    def test_tradiebet_home_away_team_totals(self):
        from bookviewer.bookies.tradiebet import TradiebetClient
        from bookviewer.props import tradiebet_nfl_align_key
        names = [("Atlanta Falcons", "Atlanta Falcons"), ("Cincinnati Bengals", "Cincinnati Bengals")]
        payload = {"Markets": [{
            "MarketTypes": ["straight"], "Status": "Open",
            "Description": "1st Half Away Team Total Points Over/Under +13.5",
            "Outcomes": [{"Name": "Over 13.5", "Prices": [{"MarketType": "straight", "WinPrice": 1.9}]}],
        }]}
        client = TradiebetClient.__new__(TradiebetClient)
        cats = client._categories_from_payload(payload, names, tradiebet_nfl_align_key)
        out = keyed(normalize_categories("tradiebet", "nfl", cats))
        assert labels(out["nfl_h1_team_total_points"]) == [["Cincinnati Bengals Over 13.5"]]

    def test_kambi_quarter_player_tds(self):
        out = keyed(normalize_categories("tabtouch", "nfl", [
            cat("tabtouch_only:Player to score a Touchdown - Quarter 3", [("Bijan Robinson Over 0.5", 6.0)]),
        ]))
        assert labels(out["nfl_player_q3_touchdowns"]) == [["Bijan Robinson Over 0.5"]]


class TestBasketball:
    def test_sportsbet_ladbrokes_pointsbet(self):
        sb = keyed(normalize_categories("sportsbet", "nba", [
            cat("sportsbet_only:Joel Embiid - Points", [("Joel Embiid Over +19.5", 1.9), ("Joel Embiid Under +19.5", 1.9)]),
            cat("sportsbet_only:To Score 20+ Points", [("Joel Embiid", 1.9)]),
            cat("sportsbet_only:To Record 10+ Pts + Reb", [("Ausar Thompson", 2.5)]),
            cat("sportsbet_only:3+ Made Threes", [("Tyrese Maxey", 2.0)]),
            cat("sportsbet_only:To Record A Double Double", [("Joel Embiid", 1.5)]),
            cat("sportsbet_only:First Basket", [("Joel Embiid", 6.0)]),
        ]))
        assert labels(sb["nba_player_points"]) == [["Joel Embiid Over 19.5", "Joel Embiid Under 19.5"], ["Joel Embiid Over 19.5"]]
        assert labels(sb["nba_player_pts_reb"]) == [["Ausar Thompson Over 9.5"]]
        assert labels(sb["nba_player_threes"]) == [["Tyrese Maxey Over 2.5"]]
        assert labels(sb["nba_player_double_double"]) == [["Joel Embiid Over 0.5"]]
        assert labels(sb["nba_player_first_basket"]) == [["Joel Embiid"]]
        lad = keyed(normalize_categories("ladbrokes", "nba", [
            cat("ladbrokes_only:Player Rebounds O/U - Joel Embiid", [("Over 5.5", 1.9), ("Under 5.5", 1.9)]),
            cat("ladbrokes_only:Player to have 45+ PRA", [("Cade Cunningham (Detroit Pistons)", 2.0)]),
        ]))
        assert labels(lad["nba_player_rebounds"]) == [["Joel Embiid Over 5.5", "Joel Embiid Under 5.5"]]
        assert labels(lad["nba_player_pra"]) == [["Cade Cunningham Over 44.5"]]
        pb = keyed(normalize_categories("pointsbet", "nba", [
            cat("pointsbet_only:Alternate Points", [("Ausar Thompson To Score 10+ Points", 1.5)]),
            cat("pointsbet_only:Alternate Rebounds + Assists", [("Paul Reed To Get 8+", 1.8)]),
        ]))
        assert labels(pb["nba_player_points"]) == [["Ausar Thompson Over 9.5"]]
        assert labels(pb["nba_player_reb_ast"]) == [["Paul Reed Over 7.5"]]

    def test_kambi_basketball(self):
        out = keyed(normalize_categories("unibet", "nba", [
            cat("unibet_only:Points scored by the player - Including Overtime",
                [("Tyrese Maxey Over 22.5", 1.9), ("Tyrese Maxey Under 22.5", 1.9)]),
            cat("unibet_only:12+ Points Scored By The Player - Including Overtime", [("John Collins Over 11.5", 1.6)]),
            cat("unibet_only:To record a double-double - Including Overtime", [("Joel Embiid Over 1.5", 1.6)]),
        ]))
        assert labels(out["nba_player_points"]) == [["Tyrese Maxey Over 22.5", "Tyrese Maxey Under 22.5"], ["John Collins Over 11.5"]]
        assert labels(out["nba_player_double_double"]) == [["Joel Embiid Over 0.5"]]

    def test_college_runs_pro_rules(self):
        out = keyed(normalize_categories("sportsbet", "ncaab", [
            cat("sportsbet_only:Alternate Handicap 3", [("Northern Arizona +23.5", 1.9), ("UNLV -23.5", 1.9)]),
            cat("sportsbet_only:UNLV Alternate Total Points 4", [("Over 90.5", 1.9), ("Under 90.5", 1.9)]),
            cat("sportsbet_only:1st Half Alternate Total Points 4", [("Over 76.5", 1.9), ("Under 76.5", 1.9)]),
        ]))
        assert labels(out["ncaab_line"]) == [["Northern Arizona +23.5", "UNLV -23.5"]]
        assert labels(out["ncaab_team_total_points"]) == [["UNLV Over 90.5", "UNLV Under 90.5"]]
        assert labels(out["ncaab_h1_total_points"]) == [["Over 76.5", "Under 76.5"]]

    def test_pinnacle_ncaab_first_half(self):
        align = PinnacleClient._college_align(PinnacleClient.__new__(PinnacleClient), "ncaab")
        assert align("Regular", "spread", 1) == "ncaab_h1_line"
        assert align("Regular", "team_total", 1) == "ncaab_h1_team_total_points"
        assert align("Regular", "spread", 0) == "ncaab_line"


class TestNovig:
    def test_props_priced_from_catalog_bids(self):
        from bookviewer.bookies.novig import NovigClient

        client = NovigClient()
        market = {
            "marketId": "m1", "marketType": "POINTS", "description": "Cade Cunningham 24.5 POINTS", "strike": "24.5",
            "outcomes": [
                {"outcomeId": "o", "name": "Over 24.5", "bid": {"price": "0.48", "qty": 10000}},
                {"outcomeId": "u", "name": "Under 24.5", "bid": {"price": "0.49", "qty": 10000}},
            ],
        }
        cats = keyed(client._categories("nba", [market], "Detroit Pistons", "Philadelphia 76ers"))
        line = cats["nba_player_points"].lines[0]
        assert [o.label for o in line.outcomes] == ["Cade Cunningham Over 24.5", "Cade Cunningham Under 24.5"]
        # ask(Over) = 1 - bid(Under) = 0.51
        assert abs(line.outcomes[0].executable_price - 1 / 0.51) < 1e-9


class TestFourcoddsFair:
    def test_fourcodds_alone_gives_a_confident_fair(self):
        from bookviewer.bookies import _exchange as ex

        lines = {
            "nba_player_points": {
                "fourcodds": [ex.two_way_line("Tyrese Maxey Over 22.5", None, 0.50, "Tyrese Maxey Under 22.5", None, 0.54)],
                "ladbrokes": [PropLine([PropOutcome("Tyrese Maxey Over 22.5", 2.15), PropOutcome("Tyrese Maxey Under 22.5", 1.70)])],
            }
        }
        evs = find_ev(lines, ["fourcodds", "ladbrokes"], "nba", min_ev=0.0)
        hit = [r for r in evs if r.bookie == "ladbrokes" and "Over" in r.outcome]
        assert hit and hit[0].sources == ("fourcodds",)
        # predictfun's synthetic bid/ask: Over ask 0.50, bid 1 - 0.54 -> mid 0.48.
        assert abs(hit[0].fair_prob - 0.48) < 1e-9


def test_bluebet_nba_label_quirks():
    out = keyed(normalize_categories("betr", "nba", [
        cat("betr_only:Player Points", [("Ausar Thompson - 10+ Points", 1.9)]),
        cat("betr_only:Player points over under", [("Ausar Thompson - Over 10.5", 1.9), ("Ausar Thompson - Under 10.5", 1.9)]),
        cat("betr_only:Player double double", [("Ausar Thompson To Record A Double Double", 3.0)]),
    ]))
    assert labels(out["nba_player_points"]) == [["Ausar Thompson Over 9.5"], ["Ausar Thompson Over 10.5", "Ausar Thompson Under 10.5"]]
    assert labels(out["nba_player_double_double"]) == [["Ausar Thompson Over 0.5"]]

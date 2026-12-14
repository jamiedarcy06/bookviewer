"""Regression tests for Betright's MLB support: the SEPARATE
betright_mlb_align_key (not shared with tennis's betright_align_key -- a
real EventClass collision was caught live, see docs/betright_mlb.txt
section 4), the name-matched moneyline read (immune to Betr's
OutcomeId-position bug by construction, not luck), and the eventName-
derived team-name reattachment for team_total_runs."""
import unittest
from datetime import datetime, timezone

from bookviewer.bookies.betright import _MLB_PLAYER_PROP_OUTCOME_RE, _to_normalized_mlb, _MLB_TEAM_PREFIX_RE
from bookviewer.props import betright_align_key, betright_mlb_align_key


class TestBetrightMlbAlignKey(unittest.TestCase):
    def test_moneyline(self):
        self.assertEqual(betright_mlb_align_key("Money Line", "Money Line"), "match_winner")

    def test_run_line(self):
        self.assertEqual(betright_mlb_align_key("Run Line", "Run Line -1.5"), "game_run_line")

    def test_total_runs(self):
        self.assertEqual(
            betright_mlb_align_key("Total Runs Over/Under", "Total Runs Over/Under 6.5"),
            "game_total_runs",
        )

    def test_first_five_innings(self):
        self.assertEqual(
            betright_mlb_align_key("Run Line - After 5 Innings", "Run Line - After 5 Innings +1.5"),
            "first5_run_line",
        )
        self.assertEqual(
            betright_mlb_align_key(
                "Total Runs - After 5 Innings Over/Under", "Total Runs - After 5 Innings Over/Under +4.5"
            ),
            "first5_total_runs",
        )

    def test_home_and_away_team_total_runs_share_one_key(self):
        self.assertEqual(
            betright_mlb_align_key("Home Team Total Runs Over/Under", "Atlanta Braves Total Runs Over/Under 3.5"),
            "team_total_runs",
        )
        self.assertEqual(
            betright_mlb_align_key("Away Team Total Runs Over/Under", "San Diego Padres Total Runs Over/Under 2.5"),
            "team_total_runs",
        )

    def test_two_way_first_five_moneyline_is_deliberately_unmapped(self):
        self.assertEqual(
            betright_mlb_align_key("1st 5 Innings Money Line", "First 5 Innings Money Line"),
            "betright_only:First 5 Innings Money Line",
        )

    def test_the_real_collision_this_fixed(self):
        """The bug: MLB's "End Of Ninth Innings Result" (a 3-way home/draw/
        away scoreline market) carries eventClass "Match Result" -- the
        exact string tennis's moneyline uses. The MLB function must NOT
        inherit tennis's mapping for it."""
        self.assertEqual(betright_align_key("Match Result", "Match Result"), "match_winner")  # tennis: correct
        self.assertEqual(
            betright_mlb_align_key("Match Result", "End Of Ninth Innings Result"),
            "betright_only:End Of Ninth Innings Result",
        )  # MLB: must NOT be match_winner

    def test_unmapped_falls_back_to_namespaced_key(self):
        self.assertEqual(betright_mlb_align_key("Race To 3 Runs", "Race to 3 Runs"), "betright_only:Race to 3 Runs")

    def test_mlb_player_pitcher_props(self):
        """Verified live 2026-07-23. Each of these EventClasses is one
        player's own event (eventName "Player Hits - Ozzie Albies (ATL)"),
        whose Outcomes bundle that player's whole "N+" ladder together --
        see _MLB_PLAYER_PROP_OUTCOME_RE / bookies/betright.py."""
        self.assertEqual(betright_mlb_align_key("Player Hits", "Player Hits - Ozzie Albies (ATL)"), "player_hits")
        self.assertEqual(
            betright_mlb_align_key("Player Home-Runs", "Player Home-Runs - Ozzie Albies (ATL)"), "player_home_runs"
        )
        self.assertEqual(
            betright_mlb_align_key("Player Runs Batted In", "Player Runs Batted In - Ozzie Albies (ATL)"),
            "player_rbis",
        )
        self.assertEqual(betright_mlb_align_key("Player Doubles", "Player Doubles - Ozzie Albies (ATL)"), "player_doubles")
        self.assertEqual(betright_mlb_align_key("Player Singles", "Player Singles - Ozzie Albies (ATL)"), "player_singles")
        self.assertEqual(
            betright_mlb_align_key("Player Total Bases", "Player Total Bases - Ozzie Albies (ATL)"),
            "player_total_bases",
        )
        self.assertEqual(
            betright_mlb_align_key("Player Stolen Bases", "Player Stolen Bases - Ozzie Albies (ATL)"),
            "player_stolen_bases",
        )
        self.assertEqual(
            betright_mlb_align_key("Player Batters Struck Out", "Player Batters Struck Out - Chris Sale (ATL)"),
            "pitcher_strikeouts",
        )
        self.assertEqual(
            betright_mlb_align_key("Player Hits Allowed", "Player Hits Allowed - Chris Sale (ATL)"),
            "pitcher_hits_allowed",
        )
        self.assertEqual(
            betright_mlb_align_key("Player Walks Allowed", "Player Walks Allowed - Chris Sale (ATL)"),
            "pitcher_walks_allowed",
        )


class TestMlbPlayerPropOutcomeRegex(unittest.TestCase):
    def test_parses_player_and_threshold(self):
        match = _MLB_PLAYER_PROP_OUTCOME_RE.match("Ozzie Albies 1+")
        self.assertIsNotNone(match)
        self.assertEqual((match.group(1), match.group(2)), ("Ozzie Albies", "1"))

    def test_no_match_without_trailing_plus(self):
        self.assertIsNone(_MLB_PLAYER_PROP_OUTCOME_RE.match("Ozzie Albies"))


class TestMlbTeamPrefixRegex(unittest.TestCase):
    def test_extracts_team_name_from_event_name(self):
        match = _MLB_TEAM_PREFIX_RE.match("Atlanta Braves Total Runs Over/Under 3.5")
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), "Atlanta Braves")

    def test_no_match_for_unrelated_event_name(self):
        self.assertIsNone(_MLB_TEAM_PREFIX_RE.match("Money Line"))


class TestToNormalizedMlbMatchesByOutcomeObject(unittest.TestCase):
    def test_name_and_price_come_from_the_same_outcome_regardless_of_id_order(self):
        """Verified live: OutcomeId 1 is the HOME/second team ("Atlanta
        Braves"), same reversed order Betr's MLB client hit -- but
        Betright's design (side_a/odds_a from the SAME outcome object) was
        already immune, unlike Betr's original split-name-then-look-up-by-
        position approach."""
        master_event = {
            "masterEventId": 2028129,
            "masterCategoryId": 121,
            "categoryId": 2077,
            "minAdvertisedStartTimeUtc": "2026-07-23T16:15:00Z",
            "masterCategoryName": "USA",
            "markets": [
                {"eventName": "Money Line", "outcomeId": 1, "outcomeName": "Atlanta Braves", "price": 1.4},
                {"eventName": "Money Line", "outcomeId": 2, "outcomeName": "San Diego Padres", "price": 3.0},
            ],
        }
        event = _to_normalized_mlb(master_event, "MLB")
        self.assertEqual(event.side_a, "Atlanta Braves")
        self.assertAlmostEqual(event.odds_a, 1.4)
        self.assertEqual(event.side_b, "San Diego Padres")
        self.assertAlmostEqual(event.odds_b, 3.0)

    def test_no_money_line_market_returns_none(self):
        master_event = {
            "masterEventId": 1,
            "masterCategoryId": 121,
            "categoryId": 2077,
            "minAdvertisedStartTimeUtc": "2026-07-23T16:15:00Z",
            "markets": [],
        }
        self.assertIsNone(_to_normalized_mlb(master_event, "MLB"))


class TestMatchUrlSportGating(unittest.TestCase):
    def test_returns_none_for_mlb(self):
        from bookviewer.bookies.betright import BetrightClient
        from bookviewer.models import NormalizedEvent

        event = NormalizedEvent(
            bookie="betright",
            event_id="2028129|121|2077",
            sport="mlb",
            competition="MLB",
            start_time=datetime(2026, 7, 23, tzinfo=timezone.utc),
            side_a="Atlanta Braves",
            side_b="San Diego Padres",
            odds_a=1.4,
            odds_b=3.0,
            region="USA",
        )
        self.assertIsNone(BetrightClient().match_url(event))

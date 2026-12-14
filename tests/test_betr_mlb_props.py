"""Regression tests for Betr's MLB support: the align_key mapping (shared
with tennis -- zero collision), the name-matched (not position-matched)
moneyline read that fixed a real bug this rollout caught before it shipped,
and the EventName-derived team-name reattachment for team_total_runs -- see
docs/betr_mlb.txt."""
import unittest

from bookviewer.bookies.betr import BetrClient, _MLB_PLAYER_PROP_OUTCOME_RE, _MLB_TEAM_NAMES_RE
from bookviewer.props import betr_align_key


class TestBetrMlbAlignKey(unittest.TestCase):
    def test_moneyline(self):
        self.assertEqual(betr_align_key("Money Line"), "match_winner")

    def test_run_line(self):
        self.assertEqual(betr_align_key("Run Line"), "game_run_line")

    def test_total_runs(self):
        self.assertEqual(betr_align_key("Total Runs Over/Under"), "game_total_runs")

    def test_first_five_innings(self):
        self.assertEqual(betr_align_key("1st 5 Innings Run Line"), "first5_run_line")
        self.assertEqual(betr_align_key("1st 5 Innings Total Runs"), "first5_total_runs")

    def test_extra_innings(self):
        self.assertEqual(betr_align_key("Extra Innings"), "extra_innings")

    def test_home_and_away_team_total_runs_share_one_key(self):
        self.assertEqual(betr_align_key("Home Team Total Runs Over/Under"), "team_total_runs")
        self.assertEqual(betr_align_key("Away Team Total Runs Over/Under"), "team_total_runs")

    def test_two_way_first_five_moneyline_is_deliberately_unmapped(self):
        """No Tie outcome (unlike Kalshi's 3-way KXMLBF5/TabTouch's "Lead
        After 5 Innings") -- but no other bookie ships a comparable 2-way
        shape yet, so left namespaced rather than inventing a lone key."""
        self.assertEqual(betr_align_key("1st 5 Innings Money Line"), "betr_only:1st 5 Innings Money Line")

    def test_unmapped_falls_back_to_namespaced_key(self):
        self.assertEqual(betr_align_key("Race to 3 Runs"), "betr_only:Race to 3 Runs")

    def test_tennis_vocabulary_is_unaffected(self):
        self.assertEqual(betr_align_key("Match Result"), "match_winner")
        self.assertEqual(betr_align_key("Set Handicap"), "match_set_handicap")

    def test_mlb_player_pitcher_props(self):
        """Verified live 2026-07-23 -- see docs/betr_mlb.txt section 3b."""
        self.assertEqual(betr_align_key("Player hits"), "player_hits")
        self.assertEqual(betr_align_key("Player home-runs"), "player_home_runs")
        self.assertEqual(betr_align_key("Player runs batted in"), "player_rbis")
        self.assertEqual(betr_align_key("Player Doubles"), "player_doubles")
        self.assertEqual(betr_align_key("Player Singles"), "player_singles")
        self.assertEqual(betr_align_key("Player stolen bases"), "player_stolen_bases")
        self.assertEqual(betr_align_key("Player batters struck out"), "pitcher_strikeouts")
        self.assertEqual(betr_align_key("Player hits allowed"), "pitcher_hits_allowed")
        self.assertEqual(betr_align_key("Player walks allowed"), "pitcher_walks_allowed")


class TestMlbPlayerPropOutcomeRegex(unittest.TestCase):
    def test_parses_player_and_threshold(self):
        match = _MLB_PLAYER_PROP_OUTCOME_RE.search("Player hits - Austin Riley 1+ (Match)")
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), "Austin Riley")
        self.assertEqual(match.group(2), "1")

    def test_works_for_abbreviated_pitcher_name(self):
        match = _MLB_PLAYER_PROP_OUTCOME_RE.search("Player batters struck out - C. Sale 5+ (Match)")
        self.assertEqual((match.group(1), match.group(2)), ("C. Sale", "5"))


class TestMlbTeamNamesRegex(unittest.TestCase):
    def test_extracts_away_and_home_from_event_name_suffix(self):
        match = _MLB_TEAM_NAMES_RE.search(
            "Home Team Total Runs Over/Under +4.5 (San Diego Padres @ Atlanta Braves)"
        )
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), "San Diego Padres")  # away
        self.assertEqual(match.group(2), "Atlanta Braves")  # home

    def test_no_match_when_no_suffix_present(self):
        self.assertIsNone(_MLB_TEAM_NAMES_RE.search("Money Line"))


class TestToNormalizedMlbMatchesByName(unittest.TestCase):
    def test_moneyline_matched_by_outcome_name_not_position(self):
        """The bug this fixed: OutcomeId 1 was "Atlanta Braves" (the HOME/
        second team) on a real match, not side_a -- a positional read the
        way the tennis client does it would have silently swapped the
        prices. Reproduces that exact live shape."""
        master_event = {
            "MasterEventId": 2130782,
            "MasterEventName": "San Diego Padres @ Atlanta Braves",
            "MinAdvertisedStartTime": "2026-07-23T16:15:00.0000000Z",
            "MasterCategoryName": "United States of America",
            "Markets": [
                {"MarketTypeCode": "WIN", "OutcomeId": 1, "OutcomeName": "Atlanta Braves", "Price": 1.39},
                {"MarketTypeCode": "WIN", "OutcomeId": 2, "OutcomeName": "San Diego Padres", "Price": 3.0},
            ],
        }
        event = BetrClient._to_normalized_mlb(master_event, "MLB")
        self.assertEqual(event.side_a, "San Diego Padres")
        self.assertEqual(event.side_b, "Atlanta Braves")
        self.assertAlmostEqual(event.odds_a, 3.0)  # side_a (San Diego) gets ITS OWN price
        self.assertAlmostEqual(event.odds_b, 1.39)  # side_b (Atlanta) gets ITS OWN price

    def test_non_at_separated_name_is_rejected(self):
        master_event = {"MasterEventId": 1, "MasterEventName": "MLB Futures 2026", "Markets": []}
        self.assertIsNone(BetrClient._to_normalized_mlb(master_event, "MLB Futures"))


class TestMatchUrlSportGating(unittest.TestCase):
    def test_returns_none_for_mlb_instead_of_a_tennis_url(self):
        from datetime import datetime, timezone

        from bookviewer.models import NormalizedEvent

        event = NormalizedEvent(
            bookie="betr",
            event_id="2130782",
            sport="mlb",
            competition="MLB",
            start_time=datetime(2026, 7, 23, tzinfo=timezone.utc),
            side_a="San Diego Padres",
            side_b="Atlanta Braves",
            odds_a=3.0,
            odds_b=1.39,
            region="United States of America",
        )
        self.assertIsNone(BetrClient().match_url(event))

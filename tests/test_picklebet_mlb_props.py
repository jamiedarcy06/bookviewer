"""Regression tests for Picklebet's MLB support: the align_key mapping
(shared with tennis -- zero collision), the _moneyline_sides suffix fix for
a real bug this rollout caught (MLB's outcome type is FRANCHISE_HOME/
FRANCHISE_AWAY, not tennis's PLAYER_HOME/PLAYER_AWAY), and the team-name
reattachment for team_total_runs -- see docs/picklebet_mlb.txt."""
import unittest

from bookviewer.bookies.picklebet import _MLB_PLAYER_PROP_RE, _MLB_TEAM_TOTAL_NAME_RE, _moneyline_sides
from bookviewer.props import picklebet_align_key


class TestPicklebetMlbAlignKey(unittest.TestCase):
    def test_run_line(self):
        self.assertEqual(picklebet_align_key("HANDICAP_INC_EI", None), "game_run_line")

    def test_total_runs(self):
        self.assertEqual(picklebet_align_key("TOTAL_INC_EI", None), "game_total_runs")

    def test_home_and_away_team_total_share_one_key(self):
        self.assertEqual(picklebet_align_key("HOME_TOTAL_INC_EI", None), "team_total_runs")
        self.assertEqual(picklebet_align_key("AWAY_TOTAL_INC_EI", None), "team_total_runs")

    def test_extra_innings(self):
        self.assertEqual(picklebet_align_key("WILL_THERE_BE_EI", None), "extra_innings")

    def test_unmapped_falls_back_to_namespaced_key(self):
        self.assertEqual(picklebet_align_key("INNINGSN_WIN_LOSE_DRAW", None), "picklebet_only:INNINGSN_WIN_LOSE_DRAW")

    def test_tennis_vocabulary_is_unaffected(self):
        self.assertEqual(picklebet_align_key("TOTAL_GAMES", None), "match_total_games")

    def test_mlb_player_pitcher_props(self):
        """Verified live 2026-07-23 (Atlanta Braves v San Diego Padres) --
        see docs/picklebet_mlb.txt. PLAYER_NUMBEROFEVENTSRUN is Picklebet's
        own naming quirk for HOME RUNS specifically, not runs scored."""
        self.assertEqual(picklebet_align_key("PLAYER_NUMBEROFEVENTS_HIT", None), "player_hits")
        self.assertEqual(picklebet_align_key("PLAYER_NUMBEROFEVENTSRUN", None), "player_home_runs")
        self.assertEqual(picklebet_align_key("PLAYER_NUMBEROFEVENTS_RUNBATTEDIN", None), "player_rbis")
        self.assertEqual(picklebet_align_key("PLAYER_NUMBEROFEVENTS_TOTALBASES", None), "player_total_bases")
        self.assertEqual(picklebet_align_key("PLAYER_NUMBEROFEVENTS_DOUBLE", None), "player_doubles")
        self.assertEqual(picklebet_align_key("PLAYER_NUMBEROFEVENTS_SINGLE", None), "player_singles")
        self.assertEqual(picklebet_align_key("PLAYER_NUMBEROFEVENTS_STOLENBASE", None), "player_stolen_bases")
        self.assertEqual(picklebet_align_key("PLAYER_NUMBEROFEVENTS_BATTERSTRUCKOUT", None), "pitcher_strikeouts")
        self.assertEqual(picklebet_align_key("PLAYER_NUMBEROFEVENTS_HITALLOWED", None), "pitcher_hits_allowed")
        self.assertEqual(picklebet_align_key("PLAYER_NUMBEROFEVENTS_WALKALLOWED", None), "pitcher_walks_allowed")


class TestMlbPlayerPropRegex(unittest.TestCase):
    """_MLB_PLAYER_PROP_RE reads the player name and win-only threshold off
    an outcome's own `abbreviation` field ("Jim Jarvis 1+") -- see
    docs/picklebet_mlb.txt."""

    def test_parses_name_and_threshold(self):
        match = _MLB_PLAYER_PROP_RE.match("Jim Jarvis 1+")
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), "Jim Jarvis")
        self.assertEqual(match.group(2), "1")

    def test_parses_multi_digit_threshold(self):
        match = _MLB_PLAYER_PROP_RE.match("Chris Sale 12+")
        self.assertEqual((match.group(1), match.group(2)), ("Chris Sale", "12"))

    def test_no_match_without_trailing_plus(self):
        self.assertIsNone(_MLB_PLAYER_PROP_RE.match("Jim Jarvis"))


class TestMoneylineSidesSuffixMatch(unittest.TestCase):
    def test_matches_franchise_home_away_the_mlb_outcome_type(self):
        """The bug this fixed: the original exact-match on "PLAYER_HOME"/
        "PLAYER_AWAY" never matched MLB's "FRANCHISE_HOME"/"FRANCHISE_AWAY"
        outcome types, so every MLB event would have shown no moneyline at
        all. Fixed by matching the _HOME/_AWAY suffix instead."""
        main_market = {
            "outcomes": {
                "a": {"type": "FRANCHISE_HOME", "name": "Detroit Tigers", "odds": 1.44, "active": True},
                "b": {"type": "FRANCHISE_AWAY", "name": "Kansas City Royals", "odds": 2.5, "active": True},
            }
        }
        sides = _moneyline_sides(main_market)
        self.assertIsNotNone(sides)
        home, away = sides
        self.assertEqual(home["name"], "Detroit Tigers")
        self.assertEqual(away["name"], "Kansas City Royals")

    def test_still_matches_tennis_player_home_away(self):
        """Regression guard: the suffix-based fix must not break tennis,
        whose outcome types already end in _HOME/_AWAY."""
        main_market = {
            "outcomes": {
                "a": {"type": "PLAYER_HOME", "name": "Daniel Merida", "odds": 1.5, "active": True},
                "b": {"type": "PLAYER_AWAY", "name": "Damir Dzumhur", "odds": 2.5, "active": True},
            }
        }
        sides = _moneyline_sides(main_market)
        self.assertIsNotNone(sides)
        home, away = sides
        self.assertEqual(home["name"], "Daniel Merida")
        self.assertEqual(away["name"], "Damir Dzumhur")

    def test_missing_home_or_away_returns_none(self):
        main_market = {"outcomes": {"a": {"type": "FRANCHISE_HOME", "name": "Detroit Tigers", "odds": 1.44, "active": True}}}
        self.assertIsNone(_moneyline_sides(main_market))


class TestMlbTeamTotalNameRegex(unittest.TestCase):
    def test_extracts_team_name(self):
        match = _MLB_TEAM_TOTAL_NAME_RE.match("Detroit Tigers total (incl. extra innings)")
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), "Detroit Tigers")

    def test_no_match_for_unrelated_name(self):
        self.assertIsNone(_MLB_TEAM_TOTAL_NAME_RE.match("Total (incl. extra innings)"))

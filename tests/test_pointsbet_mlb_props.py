"""Regression tests for PointsBet's MLB support: the align_key mapping
(shared with tennis -- verified zero collision in both directions), the
money_line_event_class fix for a real bug this rollout caught (MLB's
moneyline eventClass differs from tennis's, so the overview grid silently
showed no prices until this was parameterized), the team-name
reattachment for team_total_runs, and the player/pitcher-prop markets,
which DO need MLB-specific handling: every one of them bundles every
player's own outcomes into one market document, which `_split_lines`
(tuned for tennis's two-DIFFERENT-subjects-share-a-line handicaps) would
wrongly pack into one shared line -- see _mlb_player_prop_lines and
docs/pointsbet_mlb.txt."""
import unittest

from bookviewer.bookies.pointsbet import (
    _MLB_TEAM_TOTAL_NAME_RE,
    _mlb_player_prop_lines,
    _split_lines,
    _to_normalized,
)
from bookviewer.props import POINTSBET_MLB_PLAYER_PROP_EVENT_CLASSES, pointsbet_align_key


def _outcome(name: str, points: float = 0.0, price: float = 1.9, key: str | None = None) -> dict:
    outcome = {"name": name, "points": points, "price": price}
    if key is not None:
        outcome["key"] = key
    return outcome


class TestPointsbetMlbAlignKey(unittest.TestCase):
    def test_moneyline(self):
        self.assertEqual(pointsbet_align_key("Moneyline OF", "Moneyline"), "match_winner")

    def test_run_line_and_its_alternate_share_one_key(self):
        self.assertEqual(pointsbet_align_key("Run Line", "Run Line"), "game_run_line")
        self.assertEqual(pointsbet_align_key("Alternate Run Line", "Alternate Run Line"), "game_run_line")

    def test_total_runs_and_its_alternate_share_one_key(self):
        self.assertEqual(pointsbet_align_key("Total Runs OF", "Total Runs"), "game_total_runs")
        self.assertEqual(pointsbet_align_key("Alternate Total Runs OF", "Alternate Total Runs"), "game_total_runs")

    def test_team_total_runs(self):
        self.assertEqual(
            pointsbet_align_key("Total Runs - HOMETEAM OF", "Atlanta Braves Total Runs"), "team_total_runs"
        )
        self.assertEqual(
            pointsbet_align_key("Total Runs - AWAYTEAM OF", "San Diego Padres Total Runs"), "team_total_runs"
        )

    def test_first_five_innings(self):
        self.assertEqual(
            pointsbet_align_key("Run Line - First 5 Innings OF", "Run Line - First 5 Innings"),
            "first5_run_line",
        )
        self.assertEqual(
            pointsbet_align_key("Total Runs - First 5 Innings OF", "Total Runs - First 5 Innings"),
            "first5_total_runs",
        )

    def test_two_way_first_five_moneyline_is_deliberately_unmapped(self):
        self.assertEqual(
            pointsbet_align_key("Moneyline - First 5 Innings OF", "Moneyline - First 5 Innings"),
            "pointsbet_only:Moneyline - First 5 Innings OF",
        )

    def test_whole_game_three_way_moneyline_is_a_different_market_not_an_alt_spelling(self):
        self.assertEqual(
            pointsbet_align_key("Moneyline - 3-Way OF", "Moneyline - 3-Way"),
            "pointsbet_only:Moneyline - 3-Way OF",
        )

    def test_tennis_vocabulary_is_unaffected(self):
        self.assertEqual(pointsbet_align_key("Match Result", "Match Result"), "match_winner")


class TestMlbTeamTotalNameRegex(unittest.TestCase):
    def test_extracts_team_name(self):
        match = _MLB_TEAM_TOTAL_NAME_RE.match("San Diego Padres Total Runs")
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), "San Diego Padres")


class TestAlternateRunLineSplitsCorrectly(unittest.TestCase):
    def test_alternate_run_line_ladder_splits_into_separate_lines(self):
        """Verified live: one "Alternate Run Line" market flattens 8 alt
        lines x 2 sides into 16 outcomes -- the exact shape _split_lines
        was already built for tennis's OddsFactory ladders. No MLB-specific
        splitting logic was added; this just confirms it generalizes."""
        outcomes = [
            _outcome("Atlanta Braves -1.5", -1.5, 1.83),
            _outcome("San Diego Padres +1.5", 1.5, 2.0),
            _outcome("Atlanta Braves -2.5", -2.5, 2.4),
            _outcome("San Diego Padres +2.5", 2.5, 1.55),
        ]
        lines = _split_lines(outcomes)
        self.assertEqual(len(lines), 2)
        pairs = {frozenset(o["name"] for o in line) for line in lines}
        self.assertEqual(
            pairs,
            {
                frozenset({"Atlanta Braves -1.5", "San Diego Padres +1.5"}),
                frozenset({"Atlanta Braves -2.5", "San Diego Padres +2.5"}),
            },
        )


class TestToNormalizedMlbMoneylineEventClass(unittest.TestCase):
    def test_uses_mlb_moneyline_event_class_not_tennis_default(self):
        """The bug this fixed: MLB's moneyline eventClass is "Moneyline
        OF", not tennis's "Match Result" -- money_line_event_class must
        actually be threaded through, not silently default to tennis's."""
        event = {
            "homeTeam": "Atlanta Braves",
            "awayTeam": "San Diego Padres",
            "key": "2819857",
            "competitionName": "MLB",
            "startsAt": "2026-07-23T16:15:00Z",
            "fixedOddsMarkets": [
                {
                    "eventClass": "Moneyline OF",
                    "isOpenForBetting": True,
                    "outcomes": [
                        {"key": "1", "price": 1.4, "isOpenForBetting": True},
                        {"key": "2", "price": 3.0, "isOpenForBetting": True},
                    ],
                }
            ],
        }
        normalized = _to_normalized(event, sport="mlb", money_line_event_class="Moneyline OF")
        self.assertIsNotNone(normalized)
        self.assertAlmostEqual(normalized.odds_a, 1.4)
        self.assertAlmostEqual(normalized.odds_b, 3.0)

    def test_wrong_event_class_leaves_odds_none(self):
        event = {
            "homeTeam": "Atlanta Braves",
            "awayTeam": "San Diego Padres",
            "key": "2819857",
            "competitionName": "MLB",
            "startsAt": "2026-07-23T16:15:00Z",
            "fixedOddsMarkets": [
                {
                    "eventClass": "Match Result",  # tennis's label -- not MLB's
                    "isOpenForBetting": True,
                    "outcomes": [
                        {"key": "1", "price": 1.4, "isOpenForBetting": True},
                        {"key": "2", "price": 3.0, "isOpenForBetting": True},
                    ],
                }
            ],
        }
        normalized = _to_normalized(event, sport="mlb", money_line_event_class="Moneyline OF")
        self.assertIsNotNone(normalized)
        self.assertIsNone(normalized.odds_a)
        self.assertIsNone(normalized.odds_b)


class TestPointsbetMlbPlayerPropAlignKey(unittest.TestCase):
    """Verified live 2026-07-23 -- see docs/pointsbet_mlb.txt."""

    def test_bundled_player_prop_event_classes(self):
        self.assertEqual(pointsbet_align_key("Player Hits OF", "Player Hits"), "player_hits")
        self.assertEqual(pointsbet_align_key("Player Hits Single", "Player Hits Single"), "player_singles")
        self.assertEqual(pointsbet_align_key("Player Hits Double", "Player Hits Double"), "player_doubles")
        self.assertEqual(pointsbet_align_key("Player Hits Triple", "Player Hits Triple"), "player_triples")
        self.assertEqual(
            pointsbet_align_key("Player Runs Batted In OF", "Player Runs Batted In"), "player_rbis"
        )
        self.assertEqual(pointsbet_align_key("Player Stolen Bases OF", "Player Stolen Bases"), "player_stolen_bases")
        self.assertEqual(pointsbet_align_key("Player home runs OF", "Player Home Runs"), "player_home_runs")
        self.assertEqual(pointsbet_align_key("Player 2+ Home Runs", "Player 2+ Home Runs"), "player_home_runs")
        self.assertEqual(
            pointsbet_align_key("Player Hits + Runs + RBIs", "Player Hits + Runs + RBIs"), "player_hits_runs_rbis"
        )
        self.assertEqual(pointsbet_align_key("Pitcher Strikeouts OF", "Pitcher Strikeouts"), "pitcher_strikeouts")
        self.assertEqual(
            pointsbet_align_key("Alternate Pitcher Strikeouts", "Alternate Pitcher Strikeouts"), "pitcher_strikeouts"
        )

    def test_pitcher_to_record_the_win_is_deliberately_unmapped(self):
        """A starting-pitcher-matchup proposition, not a count-stat
        threshold -- a different shape from every other key here, no
        confirmed equivalent vocabulary yet."""
        self.assertEqual(
            pointsbet_align_key("Pitcher To Record The Win OF", "Pitcher To Record The Win"),
            "pointsbet_only:Pitcher To Record The Win OF",
        )

    def test_all_player_prop_event_classes_are_flagged_as_bundled(self):
        for event_class in (
            "Player Hits OF",
            "Player Hits Single",
            "Player Hits Double",
            "Player Hits Triple",
            "Player Runs Batted In OF",
            "Player Stolen Bases OF",
            "Player home runs OF",
            "Player 2+ Home Runs",
            "Player Hits + Runs + RBIs",
            "Pitcher Strikeouts OF",
            "Alternate Pitcher Strikeouts",
        ):
            with self.subTest(event_class=event_class):
                self.assertIn(event_class, POINTSBET_MLB_PLAYER_PROP_EVENT_CLASSES)


class TestMlbPlayerPropLines(unittest.TestCase):
    def test_over_under_pair_for_the_same_player_shares_one_line(self):
        outcomes = [
            {"name": "A. Riley Over 0.5", "points": 0.5, "price": 1.44},
            {"name": "A. Riley Under 0.5", "points": 0.5, "price": 2.55},
        ]
        lines = _mlb_player_prop_lines(outcomes)
        self.assertEqual(len(lines), 1)
        self.assertEqual({o.label for o in lines[0].outcomes}, {"A. Riley Over 0.5", "A. Riley Under 0.5"})

    def test_different_players_never_share_a_line(self):
        """The critical safety property _split_lines would get wrong here:
        two different players' Over 0.5 outcomes, bundled in one market,
        must never end up on the same PropLine."""
        outcomes = [
            {"name": "A. Riley Over 0.5", "points": 0.5, "price": 1.44},
            {"name": "D. Baldwin Over 0.5", "points": 0.5, "price": 1.36},
        ]
        lines = _mlb_player_prop_lines(outcomes)
        self.assertEqual(len(lines), 2)
        for line in lines:
            self.assertEqual(len(line.outcomes), 1)

    def test_win_only_ladder_rung_normalises_to_over_notation(self):
        """"Chris Sale 3+" (points already 2.5, the correct N-0.5 threshold)
        becomes "Chris Sale Over 2.5", same convention every other bookie's
        own "N+" text lands on via mlb_player_over_label."""
        outcomes = [{"name": "Chris Sale 3+", "points": 2.5, "price": 1.02}]
        lines = _mlb_player_prop_lines(outcomes)
        self.assertEqual(lines[0].outcomes[0].label, "Chris Sale Over 2.5")

    def test_different_ladder_rungs_for_the_same_player_stay_on_separate_lines(self):
        outcomes = [
            {"name": "Michael Harris Ii 2+", "points": 1.5, "price": 41.0},
            {"name": "Michael Harris Ii 3+", "points": 2.5, "price": 90.0},
        ]
        lines = _mlb_player_prop_lines(outcomes)
        self.assertEqual(len(lines), 2)

"""Regression tests for Kalshi's MLB support: the align_key mapping
(props.kalshi_mlb_align_key), the ladder-market label derivation (each
market's own Yes/No pair is a verified mathematical complement -- see
kalshi_mlb_align_key's docstring and docs/kalshi_mlb.txt for the live sweep
this was built from), and the abbreviated-team-name matching against other
bookies' full names."""
import unittest

from bookviewer.bookies.kalshi import (
    KalshiClient,
    _ladder_line,
    _mlb_ladder_labels,
    _opponent,
    _teams_from_title,
)
from bookviewer.props import kalshi_mlb_align_key
from bookviewer.text_normalize import names_match


class TestKalshiMlbAlignKey(unittest.TestCase):
    def test_moneyline(self):
        self.assertEqual(kalshi_mlb_align_key("KXMLBGAME"), "match_winner")

    def test_run_line(self):
        self.assertEqual(kalshi_mlb_align_key("KXMLBSPREAD"), "game_run_line")

    def test_total_runs(self):
        self.assertEqual(kalshi_mlb_align_key("KXMLBTOTAL"), "game_total_runs")

    def test_nrfi(self):
        self.assertEqual(kalshi_mlb_align_key("KXMLBRFI"), "nrfi")

    def test_extra_innings(self):
        self.assertEqual(kalshi_mlb_align_key("KXMLBEXTRAS"), "extra_innings")

    def test_first_five_run_line(self):
        self.assertEqual(kalshi_mlb_align_key("KXMLBF5SPREAD"), "first5_run_line")

    def test_first_five_total_runs(self):
        self.assertEqual(kalshi_mlb_align_key("KXMLBF5TOTAL"), "first5_total_runs")

    def test_team_total_runs(self):
        self.assertEqual(kalshi_mlb_align_key("KXMLBTEAMTOTAL"), "team_total_runs")

    def test_first_five_winner_is_deliberately_unmapped(self):
        """Three-way (team/team/Tie) -- no two-way key fits, so it must stay
        namespaced rather than being force-fit into one."""
        self.assertEqual(kalshi_mlb_align_key("KXMLBF5"), "kalshi_only:KXMLBF5")

    def test_unknown_series_falls_back_to_namespaced_key(self):
        self.assertEqual(kalshi_mlb_align_key("KXMLBSOMETHINGNEW"), "kalshi_only:KXMLBSOMETHINGNEW")


class TestTeamsFromTitle(unittest.TestCase):
    def test_parses_full_team_names_ahead_of_series_suffix(self):
        self.assertEqual(_teams_from_title("Kansas City vs Detroit: Spread"), ("Kansas City", "Detroit"))

    def test_malformed_title_returns_none_rather_than_guessing(self):
        self.assertIsNone(_teams_from_title("Kansas City at Detroit"))


class TestOpponent(unittest.TestCase):
    def test_returns_the_other_team(self):
        self.assertEqual(_opponent("Detroit", ("Kansas City", "Detroit")), "Kansas City")
        self.assertEqual(_opponent("Kansas City", ("Kansas City", "Detroit")), "Detroit")

    def test_no_teams_or_no_exact_match_returns_none(self):
        self.assertIsNone(_opponent("Detroit", None))
        self.assertIsNone(_opponent("Detroit Tigers", ("Kansas City", "Detroit")))  # not an exact match


class TestMlbLadderLabels(unittest.TestCase):
    def test_rfi_and_extras_are_bare_yes_no(self):
        self.assertEqual(_mlb_ladder_labels("KXMLBRFI", {}, None), ("Yes", "No"))
        self.assertEqual(_mlb_ladder_labels("KXMLBEXTRAS", {}, None), ("Yes", "No"))

    def test_total_runs_reads_floor_strike_not_text(self):
        market = {"floor_strike": 2.5, "yes_sub_title": "Over 2.5 runs scored"}
        self.assertEqual(_mlb_ladder_labels("KXMLBTOTAL", market, None), ("Over 2.5", "Under 2.5"))

    def test_team_total_parses_team_and_strike_from_text(self):
        market = {"yes_sub_title": "Detroit over 1.5 runs scored"}
        self.assertEqual(
            _mlb_ladder_labels("KXMLBTEAMTOTAL", market, None),
            ("Detroit Over 1.5", "Detroit Under 1.5"),
        )

    def test_spread_derives_opponent_from_title_teams(self):
        market = {"yes_sub_title": "Detroit wins by over 1.5 runs"}
        teams = ("Kansas City", "Detroit")
        self.assertEqual(
            _mlb_ladder_labels("KXMLBSPREAD", market, teams),
            ("Detroit -1.5", "Kansas City +1.5"),
        )

    def test_first_five_spread_uses_the_different_text_shape(self):
        """KXMLBF5SPREAD's text has no "wins by" -- a signed number directly
        after the team name -- verified live, distinct from KXMLBSPREAD."""
        market = {"yes_sub_title": "Detroit -2.5 first 5 innings"}
        teams = ("Kansas City", "Detroit")
        self.assertEqual(
            _mlb_ladder_labels("KXMLBF5SPREAD", market, teams),
            ("Detroit -2.5", "Kansas City +2.5"),
        )

    def test_spread_without_resolvable_opponent_returns_none(self):
        market = {"yes_sub_title": "Detroit wins by over 1.5 runs"}
        self.assertIsNone(_mlb_ladder_labels("KXMLBSPREAD", market, None))

    def test_unrecognised_series_returns_none(self):
        self.assertIsNone(_mlb_ladder_labels("KXMLBSOMETHINGNEW", {}, None))


class TestLadderLine(unittest.TestCase):
    def test_builds_two_outcomes_from_yes_and_no_sides_of_one_market(self):
        market = {
            "yes_bid_dollars": "0.48",
            "yes_ask_dollars": "0.49",
            "no_bid_dollars": "0.51",
            "no_ask_dollars": "0.52",
        }
        line = _ladder_line(market, "Detroit -1.5", "Kansas City +1.5")
        labels = [o.label for o in line.outcomes]
        self.assertEqual(labels, ["Detroit -1.5", "Kansas City +1.5"])
        # yes mid = 0.485 -> price 1/0.485; no mid = 0.515 -> price 1/0.515
        self.assertAlmostEqual(line.outcomes[0].price, 1 / 0.485, places=4)
        self.assertAlmostEqual(line.outcomes[1].price, 1 / 0.515, places=4)

    def test_missing_side_drops_that_outcome_not_the_whole_line(self):
        market = {"yes_bid_dollars": "0.48", "yes_ask_dollars": "0.49"}  # no no_bid/no_ask
        line = _ladder_line(market, "Over 2.5", "Under 2.5")
        self.assertEqual([o.label for o in line.outcomes], ["Over 2.5"])


class TestBuildLineReusedForThreeWayF5(unittest.TestCase):
    def test_first_five_winner_builds_a_three_outcome_line(self):
        """KXMLBF5's mutually_exclusive shape (team/team/Tie, each its own
        yes-framed binary market) reuses the same _build_line the moneyline
        uses -- verified it isn't hardcoded to exactly 2 markets."""
        markets = [
            {"market_type": "binary", "yes_sub_title": "Kansas City", "yes_bid_dollars": "0.22", "yes_ask_dollars": "0.24"},
            {"market_type": "binary", "yes_sub_title": "Detroit", "yes_bid_dollars": "0.55", "yes_ask_dollars": "0.57"},
            {"market_type": "binary", "yes_sub_title": "Tie", "yes_bid_dollars": "0.12", "yes_ask_dollars": "0.14"},
        ]
        line = KalshiClient._build_line(markets)
        self.assertEqual([o.label for o in line.outcomes], ["Kansas City", "Detroit", "Tie"])


class TestAbbreviatedTeamNameMatching(unittest.TestCase):
    """Kalshi truncates multi-team cities to a trailing initial ("Los Angeles
    D" for Dodgers). Verified live against text_normalize.names_match (built
    for tennis's truncated/initial names) that these correctly match their
    full-name counterparts and correctly do NOT cross-match the wrong
    same-city team -- see docs/kalshi_mlb.txt section 4."""

    def test_abbreviated_names_match_their_full_counterparts(self):
        pairs = [
            ("Los Angeles D", "Los Angeles Dodgers"),
            ("Los Angeles A", "Los Angeles Angels"),
            ("Chicago W", "Chicago White Sox"),
            ("Chicago C", "Chicago Cubs"),
            ("New York M", "New York Mets"),
            ("New York Y", "New York Yankees"),
        ]
        for kalshi_name, full_name in pairs:
            with self.subTest(kalshi_name=kalshi_name, full_name=full_name):
                self.assertTrue(names_match(kalshi_name, full_name))

    def test_abbreviated_names_do_not_cross_match_the_wrong_same_city_team(self):
        pairs = [
            ("Los Angeles D", "Los Angeles Angels"),
            ("Los Angeles A", "Los Angeles Dodgers"),
            ("Chicago W", "Chicago Cubs"),
            ("Chicago C", "Chicago White Sox"),
            ("New York M", "New York Yankees"),
            ("New York Y", "New York Mets"),
        ]
        for kalshi_name, wrong_full_name in pairs:
            with self.subTest(kalshi_name=kalshi_name, wrong_full_name=wrong_full_name):
                self.assertFalse(names_match(kalshi_name, wrong_full_name))

"""Regression tests for Tradiebet's MLB support: the SEPARATE
tradiebet_mlb_align_key (a real EventClass-style collision was caught live
and fixed BEFORE it shipped, learning from betright_mlb_align_key's "Match
Result" trap -- see docs/tradiebet_mlb.txt section 4), and confirming the
existing name-abbreviation machinery is a harmless no-op for MLB's already-
full team names."""
import unittest

from bookviewer.bookies.tradiebet import _full_name_label
from bookviewer.props import tradiebet_align_key, tradiebet_mlb_align_key


class TestTradiebetMlbAlignKey(unittest.TestCase):
    def test_moneyline(self):
        self.assertEqual(tradiebet_mlb_align_key("Money Line"), "match_winner")

    def test_run_line(self):
        self.assertEqual(tradiebet_mlb_align_key("Run Line +1.5"), "game_run_line")

    def test_total_runs(self):
        self.assertEqual(tradiebet_mlb_align_key("Total Runs Over/Under +7.5"), "game_total_runs")

    def test_first_five_innings_checked_before_the_bare_prefixes(self):
        """"Run Line - After 5 Innings +1.5" must not be swallowed by the
        bare "Run Line" prefix, and likewise for Total Runs."""
        self.assertEqual(tradiebet_mlb_align_key("Run Line - After 5 Innings +1.5"), "first5_run_line")
        self.assertEqual(
            tradiebet_mlb_align_key("Total Runs - After 5 Innings Over/Under +4.5"),
            "first5_total_runs",
        )

    def test_the_real_collision_this_fixed(self):
        """The bug caught before it shipped: MLB also has a "Match Result"
        market, but it's a THREE-way (team/Draw/team, a real draw-before-
        extra-innings concept) -- the MLB function must NOT inherit
        tennis's match_winner mapping for it. MLB's real two-way moneyline
        is the differently-named "Money Line" market instead."""
        self.assertEqual(tradiebet_align_key("Match Result"), "match_winner")  # tennis: correct, 2-way
        self.assertEqual(
            tradiebet_mlb_align_key("Match Result"), "tradiebet_only:Match Result"
        )  # MLB: must NOT be match_winner (it's 3-way)

    def test_three_way_first_inning_result_is_unmapped(self):
        self.assertEqual(tradiebet_mlb_align_key("1st Innings Result"), "tradiebet_only:1st Innings Result")

    def test_odd_even_is_unmapped(self):
        self.assertEqual(
            tradiebet_mlb_align_key("Game Total Runs (Odd/Even)"), "tradiebet_only:Game Total Runs (Odd/Even)"
        )


class TestFullNameLabelIsNoOpForMlb(unittest.TestCase):
    def test_short_equals_full_leaves_label_unchanged(self):
        """MLB's Competitors already carry the full team name, so
        short == full for every competitor -- verified this still returns
        the label untouched rather than needing special-casing."""
        names = [("Atlanta Braves", "Atlanta Braves"), ("San Diego Padres", "San Diego Padres")]
        self.assertEqual(_full_name_label("Atlanta Braves -1.5", names), "Atlanta Braves -1.5")
        self.assertEqual(_full_name_label("San Diego Padres +1.5", names), "San Diego Padres +1.5")

    def test_bare_over_under_outcome_unaffected(self):
        names = [("Atlanta Braves", "Atlanta Braves"), ("San Diego Padres", "San Diego Padres")]
        self.assertEqual(_full_name_label("Over 7.5", names), "Over 7.5")

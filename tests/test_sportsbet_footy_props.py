"""Sportsbet AFL + NRL support: the two align_key functions and the shared
footy line/total/player builders, tested against synthetic selection dicts in
the exact shape a live SportsCard returns (verified live 2026-07-24 -- see
docs/sportsbet_afl.txt / docs/sportsbet_nrl.txt). Pure logic, no network."""
import unittest

from bookviewer.bookies.sportsbet import (
    _footy_alt_total_lines,
    _footy_line_outcomes,
    _footy_nplus_lines,
    _footy_player_ou_outcomes,
    _footy_total_outcomes,
)
from bookviewer.props import (
    sportsbet_afl_align_key,
    sportsbet_afl_nplus,
    sportsbet_nrl_align_key,
)


def _sel(name, price, uH=None, dH=None, status="A"):
    d = {"name": name, "price": {"winPrice": price}, "statusCode": status}
    if uH is not None:
        d["unformattedHandicap"] = uH
    if dH is not None:
        d["displayHandicap"] = dH
    return d


class TestAflAlignKey(unittest.TestCase):
    def test_core_markets(self):
        self.assertEqual(sportsbet_afl_align_key("Head to Head"), "match_winner")
        self.assertEqual(sportsbet_afl_align_key("Line"), "afl_line")
        self.assertEqual(sportsbet_afl_align_key("Total Game Points - Over/Under"), "afl_total_points")

    def test_player_over_under_markets(self):
        self.assertEqual(sportsbet_afl_align_key("Tom Sparrow - Disposals"), "afl_player_disposals")
        self.assertEqual(sportsbet_afl_align_key("Max Gawn - Fantasy Points"), "afl_player_fantasy")

    def test_win_only_ladders(self):
        self.assertEqual(sportsbet_afl_align_key("20+ Disposals"), "afl_player_disposals")
        self.assertEqual(sportsbet_afl_align_key("1+ Goal"), "afl_player_goals")
        self.assertEqual(sportsbet_afl_align_key("2+ Goals"), "afl_player_goals")
        self.assertEqual(sportsbet_afl_align_key("3+ Marks"), "afl_player_marks")
        self.assertEqual(sportsbet_afl_align_key("90+ Fantasy Points"), "afl_player_fantasy")

    def test_quarter_and_combo_variants_stay_namespaced(self):
        """A narrower proposition (quarter-scoped, combined, "Most X") must not
        be read as the whole-match player stat -- it would fabricate false
        cross-bookie alignment."""
        for name in ("1+ Goal - 2nd Quarter", "Most Disposals Gr1", "Melbourne Most Disposals",
                     "1st Goal - Melbourne", "1st Goal - 2nd Quarter", "2nd Goal",
                     "Either Player 2+ Goals", "10+ Hitouts"):
            with self.subTest(name=name):
                self.assertEqual(sportsbet_afl_align_key(name), f"sportsbet_only:{name}")

    def test_whole_match_first_last_goal_align(self):
        # Sportsbet spells whole-match first/last goalscorer "1st Goal"/"Last Goal";
        # these align (display-only) while the scoped variants above stay namespaced.
        self.assertEqual(sportsbet_afl_align_key("1st Goal"), "afl_first_goal")
        self.assertEqual(sportsbet_afl_align_key("Last Goal"), "afl_last_goal")

    def test_margin_and_total_goals_align_with_partition_guards(self):
        self.assertEqual(sportsbet_afl_align_key("Winning Margin"), "afl_margin_25")
        self.assertEqual(sportsbet_afl_align_key("Winning Margin Spread"), "afl_margin_20band")
        self.assertEqual(sportsbet_afl_align_key("Exact Winning Margin"), "afl_margin_exact")
        self.assertEqual(sportsbet_afl_align_key("Total Goals - Over/Under"), "afl_total_goals")
        self.assertEqual(sportsbet_afl_align_key("Carlton - Total Goals O/U"), "afl_team_total_goals")
        # Sportsbet's Super Margin caps at 90-99 (different partition from
        # Betright/Ladbrokes' 100+) and the quarter goal-totals stay namespaced.
        for name in ("Super Margin", "2-Point Winning Margin Spread",
                     "Melbourne Goals - 1st Qtr O/U", "Total Match Points"):
            with self.subTest(name=name):
                self.assertEqual(sportsbet_afl_align_key(name), f"sportsbet_only:{name}")

    def test_nplus_threshold_extraction(self):
        self.assertEqual(sportsbet_afl_nplus("20+ Disposals"), 20)
        self.assertEqual(sportsbet_afl_nplus("1+ Goal"), 1)
        self.assertIsNone(sportsbet_afl_nplus("Tom Sparrow - Disposals"))  # O/U form
        self.assertIsNone(sportsbet_afl_nplus("1+ Goal - 2nd Quarter"))  # namespaced


class TestNrlAlignKey(unittest.TestCase):
    def test_core_markets(self):
        self.assertEqual(sportsbet_nrl_align_key("Head to Head"), "match_winner")
        self.assertEqual(sportsbet_nrl_align_key("Line"), "nrl_line")
        self.assertEqual(sportsbet_nrl_align_key("Total Match Points"), "nrl_total_points")
        self.assertEqual(sportsbet_nrl_align_key("Alternative Total Match Points"), "nrl_total_points")

    def test_totals_family(self):
        self.assertEqual(sportsbet_nrl_align_key("Total Tries"), "nrl_total_tries")
        self.assertEqual(sportsbet_nrl_align_key("Alternative Total Tries"), "nrl_total_tries")
        self.assertEqual(sportsbet_nrl_align_key("1st Half Points"), "nrl_first_half_total_points")
        self.assertEqual(sportsbet_nrl_align_key("2nd Half Points"), "nrl_second_half_total_points")

    def test_team_totals(self):
        self.assertEqual(sportsbet_nrl_align_key("Newcastle Knights Total Points"), "nrl_team_total_points")
        self.assertEqual(sportsbet_nrl_align_key("Sydney Roosters Total Tries"), "nrl_team_total_tries")

    def test_team_half_total_aligns_but_alt_exact_namespaced(self):
        """Per-(team, half) totals now align; Alternative/Exact team variants
        still stay under their own header."""
        self.assertEqual(
            sportsbet_nrl_align_key("Newcastle Knights 1st Half Total Points"),
            "nrl_team_first_half_total_points",
        )
        self.assertEqual(sportsbet_nrl_align_key("1st Half Tries"), "nrl_first_half_total_tries")
        for name in ("Newcastle Knights Alternative Points",
                     "Newcastle Knights - Exact Total Points"):
            with self.subTest(name=name):
                self.assertEqual(sportsbet_nrl_align_key(name), f"sportsbet_only:{name}")

    def test_player_markets(self):
        self.assertEqual(sportsbet_nrl_align_key("Sam Walker Points Scored"), "nrl_player_points")
        self.assertEqual(sportsbet_nrl_align_key("1+ Try"), "nrl_player_tries")
        self.assertEqual(sportsbet_nrl_align_key("3+ Tries"), "nrl_player_tries")

    def test_multiway_and_combos_stay_namespaced(self):
        for name in ("Big Win Little Win", "Exact Minute of 1st Try", "Try Scorer - Quinella",
                     "Head to Head / Total Points Double", "Margin Try Combo"):
            with self.subTest(name=name):
                self.assertEqual(sportsbet_nrl_align_key(name), f"sportsbet_only:{name}")

    def test_deferred_category_additions(self):
        # Coverage-sweep (deferred pass): race-to-N family, band + exact margins,
        # HT/FT double.
        self.assertEqual(sportsbet_nrl_align_key("Race to 20 Points"), "nrl_race_to_20")
        self.assertEqual(sportsbet_nrl_align_key("Race to 10 Points"), "nrl_race_to_10")
        self.assertEqual(sportsbet_nrl_align_key("Half Time/Full Time"), "nrl_half_time_full_time")
        self.assertEqual(sportsbet_nrl_align_key("Winning Margin"), "nrl_margin")
        self.assertEqual(sportsbet_nrl_align_key("Winning Margin 2"), "nrl_margin")
        self.assertEqual(sportsbet_nrl_align_key("Alternate Winning Margin 1"), "nrl_margin")
        self.assertEqual(sportsbet_nrl_align_key("Exact Winning Margin"), "nrl_margin_exact")


class TestFootyBuilders(unittest.TestCase):
    def test_line_uses_signed_display_handicap(self):
        sels = [_sel("Melbourne", 1.90, uH=-1.5, dH="-1.5"), _sel("Geelong Cats", 1.90, uH=-1.5, dH="+1.5")]
        outs = _footy_line_outcomes(sels)
        self.assertEqual([o.label for o in outs], ["Melbourne -1.5", "Geelong Cats +1.5"])

    def test_total_appends_unsigned_line(self):
        sels = [_sel("Over", 1.86, uH=176.5, dH="+176.5"), _sel("Under", 1.90, uH=176.5, dH="+176.5")]
        outs = _footy_total_outcomes(sels)
        self.assertEqual([o.label for o in outs], ["Over 176.5", "Under 176.5"])

    def test_team_total_prefixes_the_team(self):
        """A per-team total's selections are bare Over/Under; without the team
        prefix every team's total would collapse into one empty-subject row."""
        sels = [_sel("Over", 2.0, uH=18.5), _sel("Under", 1.75, uH=18.5)]
        outs = _footy_total_outcomes(sels, subject="Newcastle Knights")
        self.assertEqual(
            [o.label for o in outs],
            ["Newcastle Knights Over 18.5", "Newcastle Knights Under 18.5"],
        )

    def test_player_over_under_keeps_player_in_selection(self):
        sels = [_sel("Tom Sparrow Over", 1.83, uH=25.5), _sel("Tom Sparrow Under", 1.90, uH=25.5)]
        outs = _footy_player_ou_outcomes(sels)
        self.assertEqual([o.label for o in outs], ["Tom Sparrow Over 25.5", "Tom Sparrow Under 25.5"])

    def test_alt_total_groups_over_under_by_magnitude(self):
        sels = [_sel("Over (28.5)", 1.08), _sel("Under (28.5)", 7.0),
                _sel("Over (30.5)", 1.13), _sel("Under (30.5)", 5.0)]
        lines = _footy_alt_total_lines(sels)
        pairs = {tuple(sorted(o.label for o in ln.outcomes)) for ln in lines}
        self.assertEqual(pairs, {("Over 28.5", "Under 28.5"), ("Over 30.5", "Under 30.5")})

    def test_nplus_splits_each_player_into_its_own_over_line(self):
        """Every selection is its own single-outcome line -- unrelated players
        in one market must never look like complementary legs."""
        sels = [_sel("Ed Langdon", 1.44), _sel("Max Gawn", 1.22)]
        lines = _footy_nplus_lines(sels, 20)
        self.assertTrue(all(len(ln.outcomes) == 1 for ln in lines))
        self.assertEqual(
            [ln.outcomes[0].label for ln in lines],
            ["Ed Langdon Over 19.5", "Max Gawn Over 19.5"],
        )

    def test_suspended_selections_dropped(self):
        sels = [_sel("Over", 1.9, uH=45.5), _sel("Under", 1.9, uH=45.5, status="S")]
        outs = _footy_total_outcomes(sels)
        self.assertEqual([o.label for o in outs], ["Over 45.5"])


if __name__ == "__main__":
    unittest.main()

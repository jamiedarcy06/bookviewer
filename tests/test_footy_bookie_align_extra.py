"""Per-bookie AFL/NRL align-key mapping tests (pure logic, no network) for the
six bookies added in the second footy wave: betfair, crownbet, tradiebet,
picklebet, palmerbet, playup. Same role as test_footy_bookie_align.py -- they
guard the hand-verified market->key mappings, and especially the correctness
guards that stop a 3-way (draw-bearing) or a non-Over/Under band market from
reaching a verified key and fabricating a false arb.

Every mapping here was confirmed against a live market sweep on 2026-07-24.
"""
import unittest

from bookviewer.props import (
    betfair_afl_align_key,
    betfair_nrl_align_key,
    crownbet_afl_align_key,
    crownbet_footy_player_split,
    crownbet_nrl_align_key,
    palmerbet_afl_align_key,
    palmerbet_footy_nplus_threshold,
    palmerbet_footy_team_total_subject,
    palmerbet_nrl_align_key,
    palmerbet_nrl_points_outcome,
    picklebet_afl_align_key,
    picklebet_nrl_align_key,
    playup_afl_align_key,
    playup_footy_name_threshold,
    playup_footy_selection_split,
    playup_footy_team_total_subject,
    playup_nrl_align_key,
    tradiebet_afl_align_key,
    tradiebet_nrl_align_key,
    tradiebet_nrl_team_side,
    tradiebet_nrl_tries_threshold,
)


class TestBetfair(unittest.TestCase):
    def test_core_markets_by_market_type(self):
        self.assertEqual(betfair_afl_align_key("MATCH_ODDS", "Match Odds"), "match_winner")
        self.assertEqual(betfair_afl_align_key("HANDICAP", "Handicap"), "afl_line")
        self.assertEqual(betfair_afl_align_key("COMBINED_TOTAL", "Total Points"), "afl_total_points")
        self.assertEqual(betfair_nrl_align_key("MATCH_ODDS", "Head To Head"), "match_winner")
        self.assertEqual(betfair_nrl_align_key("HANDICAP", "Handicap"), "nrl_line")
        self.assertEqual(betfair_nrl_align_key("COMBINED_TOTAL", "Total Points"), "nrl_total_points")

    def test_afl_player_markets_by_name(self):
        self.assertEqual(betfair_afl_align_key("UNDIFFERENTIATED", "Player Disposals - Tom Sparrow"), "afl_player_disposals")
        self.assertEqual(betfair_afl_align_key("UNDIFFERENTIATED", "Goals - Tom Sparrow"), "afl_player_goals")

    def test_nrl_tryscorer(self):
        self.assertEqual(betfair_nrl_align_key("TO_SCORE", "To Score A Try"), "nrl_player_tries")

    def test_three_way_regular_time_stays_namespaced(self):
        """NRL's SPECIAL "Regular Time Match Odds" is a 3-way with a Draw -- it
        must never reach match_winner (backing both teams loses on a draw)."""
        self.assertTrue(betfair_nrl_align_key("SPECIAL", "Regular Time Match Odds").startswith("betfair_only:"))
        # A market type not in the map namespaces rather than guessing.
        self.assertTrue(betfair_afl_align_key("WINNING_MARGIN", "Winning Margin").startswith("betfair_only:"))


class TestCrownbet(unittest.TestCase):
    def test_core_markets(self):
        self.assertEqual(crownbet_afl_align_key("head to head"), "match_winner")
        self.assertEqual(crownbet_afl_align_key("total score 176.5"), "afl_total_points")
        self.assertEqual(crownbet_afl_align_key("handicap 7.5"), "afl_line")
        self.assertEqual(crownbet_afl_align_key("player goals Nathan O'Driscoll"), "afl_player_goals")
        self.assertEqual(crownbet_nrl_align_key("match winner"), "match_winner")
        self.assertEqual(crownbet_nrl_align_key("total points 40.5"), "nrl_total_points")
        self.assertEqual(crownbet_nrl_align_key("total tries 5.5"), "nrl_total_tries")
        self.assertEqual(crownbet_nrl_align_key("handicap 7.5"), "nrl_line")
        self.assertEqual(crownbet_nrl_align_key("match player try anytime"), "nrl_player_tries")
        self.assertEqual(crownbet_nrl_align_key("match player tries 2+"), "nrl_player_tries")

    def test_three_way_handicap_never_becomes_line(self):
        """The 3-way "handicap N-way" (with a Handicap Tie) must stay namespaced,
        not collide with the 2-way "handicap N" points line."""
        self.assertTrue(crownbet_afl_align_key("handicap 3-way 7.5").startswith("crownbet_only:"))
        self.assertTrue(crownbet_nrl_align_key("handicap 3-way -8").startswith("crownbet_only:"))

    def test_exotics_namespaced(self):
        # "first goal scorer" is an AFL market word -- never an NRL align key.
        self.assertTrue(crownbet_nrl_align_key("first goal scorer").startswith("crownbet_only:"))
        # The one-sided per-team "N+" margin ladders stay namespaced (different
        # shape from the whole-match band ranges).
        self.assertTrue(crownbet_nrl_align_key("home team winning margin").startswith("crownbet_only:"))

    def test_deferred_category_additions(self):
        # Coverage-sweep (deferred pass): band margin ranges and HT/FT now align.
        self.assertEqual(crownbet_nrl_align_key("match winning margin range 25+ bands"), "nrl_margin")
        self.assertEqual(crownbet_nrl_align_key("match winning margin range 13 bands"), "nrl_margin")
        self.assertEqual(crownbet_nrl_align_key("half-time/full-time"), "nrl_half_time_full_time")

    def test_player_split_parsing(self):
        self.assertEqual(crownbet_footy_player_split("Nathan Fyfe (Anytime)"), ("Nathan Fyfe", 1))
        self.assertEqual(crownbet_footy_player_split("Nathan Fyfe 2+ Goals"), ("Nathan Fyfe", 2))
        self.assertEqual(crownbet_footy_player_split("Nathan Fyfe Anytime (Match)"), ("Nathan Fyfe", 1))
        self.assertEqual(crownbet_footy_player_split("Player tries - Dylan Brown score anytime (Match)"), ("Dylan Brown", 1))
        self.assertEqual(crownbet_footy_player_split("Player tries - Dylan Brown 3+ (Match)"), ("Dylan Brown", 3))
        self.assertIsNone(crownbet_footy_player_split("some garbage"))


class TestTradiebet(unittest.TestCase):
    def test_core_markets(self):
        self.assertEqual(tradiebet_afl_align_key("Match Result"), "match_winner")
        self.assertEqual(tradiebet_afl_align_key("Match Handicap +1.5"), "afl_line")
        self.assertEqual(tradiebet_afl_align_key("Total Match Points Over/Under 176.5"), "afl_total_points")
        self.assertEqual(tradiebet_nrl_align_key("Match Winner (2 Way Including Overtime)"), "match_winner")
        self.assertEqual(tradiebet_nrl_align_key("Match Handicap -7.5"), "nrl_line")
        self.assertEqual(tradiebet_nrl_align_key("Total Match Points Over/Under 46.5"), "nrl_total_points")
        self.assertEqual(tradiebet_nrl_align_key("Total Match Tries Over/Under 8.5"), "nrl_total_tries")
        self.assertEqual(tradiebet_nrl_align_key("1st Half Total Points Over/Under 21.5"), "nrl_first_half_total_points")

    def test_nrl_team_totals_before_generic_total(self):
        self.assertEqual(tradiebet_nrl_align_key("Home Team Total Match Points Over/Under 19.5"), "nrl_team_total_points")
        self.assertEqual(tradiebet_nrl_align_key("Away Team Total Tries Over/Under 3.5"), "nrl_team_total_tries")
        self.assertEqual(tradiebet_nrl_team_side("Home Team Total Match Points Over/Under 19.5"), "home")
        self.assertEqual(tradiebet_nrl_team_side("Away Team Total Tries Over/Under 3.5"), "away")

    def test_nrl_tryscorer_thresholds(self):
        self.assertEqual(tradiebet_nrl_align_key("Anytime Tryscorer"), "nrl_player_tries")
        self.assertEqual(tradiebet_nrl_tries_threshold("Anytime Tryscorer"), 1)
        self.assertEqual(tradiebet_nrl_tries_threshold("Player to Score 2 Tries"), 2)
        self.assertEqual(tradiebet_nrl_tries_threshold("Player to Score 3 Tries"), 3)
        self.assertIsNone(tradiebet_nrl_tries_threshold("Match Result"))

    def test_three_way_results_never_match_winner(self):
        # The load-bearing invariant: a 3-way result (with a Draw leg) must never
        # collapse into the 2-way match_winner. It may map to a dedicated 3-way
        # NRL key (nrl_first_half_result / nrl_second_half_result) or stay
        # namespaced, but never match_winner.
        for name in (
            "Half-time Result (With Draw)",
            "1st Half Result (3 Way)",
            "1st Quarter Result",
            "2nd Half Result",
        ):
            with self.subTest(name=name):
                self.assertNotEqual(tradiebet_nrl_align_key(name), "match_winner")
                self.assertNotEqual(tradiebet_afl_align_key(name), "match_winner")
                # AFL side maps none of these -- all stay namespaced.
                self.assertTrue(tradiebet_afl_align_key(name).startswith("tradiebet_only:"))
        # The two the coverage sweep aligned to the dedicated 3-way NRL keys.
        self.assertEqual(tradiebet_nrl_align_key("1st Half Result (3 Way)"), "nrl_first_half_result")
        self.assertEqual(tradiebet_nrl_align_key("2nd Half Result"), "nrl_second_half_result")
        # The ones it did NOT align stay namespaced.
        self.assertTrue(tradiebet_nrl_align_key("Half-time Result (With Draw)").startswith("tradiebet_only:"))
        self.assertTrue(tradiebet_nrl_align_key("1st Quarter Result").startswith("tradiebet_only:"))


class TestPicklebet(unittest.TestCase):
    def test_core_markets_by_market_type(self):
        self.assertEqual(picklebet_afl_align_key("HANDICAP_TOTALPOINTS"), "afl_line")
        self.assertEqual(picklebet_afl_align_key("MATCH_OVERUNDER_TOTALPOINTS"), "afl_total_points")
        self.assertEqual(picklebet_afl_align_key("PLAYER_NUMBEROFEVENTS_DISPOSAL"), "afl_player_disposals")
        self.assertEqual(picklebet_afl_align_key("PLAYER_NUMBEROFEVENTS_GOAL"), "afl_player_goals")
        self.assertEqual(picklebet_nrl_align_key("HANDICAP_TOTALPOINTS"), "nrl_line")
        self.assertEqual(picklebet_nrl_align_key("MATCH_OVERUNDER_TOTALPOINTS"), "nrl_total_points")
        self.assertEqual(picklebet_nrl_align_key("FIRST_HALF_TOTAL"), "nrl_first_half_total_points")
        self.assertEqual(picklebet_nrl_align_key("PLAYER_NUMBEROFEVENTS_TRY_1"), "nrl_player_tries")
        self.assertEqual(picklebet_nrl_align_key("PLAYER_NUMBEROFEVENTS_TRY_3"), "nrl_player_tries")

    def test_three_way_and_exotics_namespaced(self):
        # Whole-match 3-way (WIN_LOSE_DRAW) must not become match_winner; the
        # margin-range ladder stays namespaced (uncertain per-book partition).
        for market_type in ("WIN_LOSE_DRAW", "MATCH_TOTAL_POINTS_MARGIN_RANGES"):
            with self.subTest(market_type=market_type):
                self.assertTrue(picklebet_nrl_align_key(market_type).startswith("picklebet_only:"))
                self.assertNotEqual(picklebet_nrl_align_key(market_type), "match_winner")

    def test_deferred_category_additions(self):
        self.assertEqual(picklebet_nrl_align_key("HALF_TIME_FULL_TIME"), "nrl_half_time_full_time")


class TestPalmerbet(unittest.TestCase):
    def test_core_markets(self):
        self.assertEqual(palmerbet_afl_align_key("Match Result"), "match_winner")
        self.assertEqual(palmerbet_afl_align_key("Line"), "afl_line")
        self.assertEqual(palmerbet_afl_align_key("Total Score"), "afl_total_points")
        self.assertEqual(palmerbet_nrl_align_key("Match Result"), "match_winner")
        self.assertEqual(palmerbet_nrl_align_key("Line"), "nrl_line")
        self.assertEqual(palmerbet_nrl_align_key("Total Score"), "nrl_total_points")
        self.assertEqual(palmerbet_nrl_align_key("Total Tries"), "nrl_total_tries")
        self.assertEqual(palmerbet_nrl_align_key("1st Half Points"), "nrl_first_half_total_points")
        self.assertEqual(palmerbet_nrl_align_key("2nd Half Points"), "nrl_second_half_total_points")

    def test_afl_player_shapes(self):
        # 2-way "{Player} - Disposals" and win-only "To Get N or More Disposals"
        # both route to the same key (they arb against each other).
        self.assertEqual(palmerbet_afl_align_key("Bailey Smith - Disposals"), "afl_player_disposals")
        self.assertEqual(palmerbet_afl_align_key("To Get 20 or More Disposals"), "afl_player_disposals")
        self.assertEqual(palmerbet_afl_align_key("Player To Get 15+ Kicks"), "afl_player_kicks")
        self.assertEqual(palmerbet_afl_align_key("20+ Fantasy Points"), "afl_player_fantasy")
        self.assertEqual(palmerbet_footy_nplus_threshold("To Get 20 or More Disposals"), 20)
        self.assertEqual(palmerbet_footy_nplus_threshold("Player To Get 15+ Kicks"), 15)
        self.assertIsNone(palmerbet_footy_nplus_threshold("Bailey Smith - Disposals"))

    def test_team_totals_and_bands(self):
        self.assertEqual(palmerbet_afl_align_key("Melbourne - Total Points"), "afl_team_total_points")
        self.assertEqual(palmerbet_nrl_align_key("Brisbane Broncos Total Points"), "nrl_team_total_points")
        self.assertEqual(palmerbet_nrl_align_key("Brisbane Broncos Total Tries"), "nrl_team_total_tries")
        self.assertEqual(palmerbet_footy_team_total_subject("Melbourne - Total Points", "afl_team_total_points"), "Melbourne")
        self.assertEqual(
            palmerbet_footy_team_total_subject("Brisbane Broncos Total Points", "nrl_team_total_points"),
            "Brisbane Broncos",
        )
        # Multi-way bands and hitouts (no key) and team+half must stay namespaced.
        self.assertTrue(palmerbet_afl_align_key("Total Match Points").startswith("palmerbet_only:"))
        self.assertTrue(palmerbet_afl_align_key("Player To Get 15+ Hitouts").startswith("palmerbet_only:"))
        self.assertTrue(palmerbet_nrl_align_key("Brisbane Broncos 1st Half Total Points").startswith("palmerbet_only:"))

    def test_nrl_player_points_and_tries(self):
        self.assertEqual(palmerbet_nrl_align_key("Reece Walsh Points Scored"), "nrl_player_points")
        self.assertEqual(palmerbet_nrl_align_key("Anytime Tryscorer"), "nrl_player_tries")
        self.assertEqual(palmerbet_nrl_align_key("To Score 2 or More Tries"), "nrl_player_tries")
        self.assertEqual(palmerbet_nrl_points_outcome("Reece Walsh to Score 4+ Points"), ("Reece Walsh", 4))
        self.assertIsNone(palmerbet_nrl_points_outcome("Over 3.5"))

    def test_exotics_namespaced(self):
        for name in ("First Goalscorer", "Winning Margin", "Half Time/Full Time"):
            self.assertTrue(palmerbet_nrl_align_key(name).startswith("palmerbet_only:"))


class TestPlayup(unittest.TestCase):
    def test_core_markets(self):
        self.assertEqual(playup_afl_align_key("Head To Head"), "match_winner")
        self.assertEqual(playup_afl_align_key("Match Line"), "afl_line")
        self.assertEqual(playup_afl_align_key("Alternate Line"), "afl_line")
        self.assertEqual(playup_afl_align_key("Total Points Over/Under"), "afl_total_points")
        self.assertEqual(playup_nrl_align_key("Head To Head"), "match_winner")
        self.assertEqual(playup_nrl_align_key("Match Line"), "nrl_line")
        self.assertEqual(playup_nrl_align_key("Total Points Over/Under"), "nrl_total_points")
        self.assertEqual(playup_nrl_align_key("Total Tries Over/Under"), "nrl_total_tries")
        self.assertEqual(playup_nrl_align_key("1st Half Total Points Over/Under"), "nrl_first_half_total_points")
        self.assertEqual(playup_nrl_align_key("2nd Half Total Points Over/Under"), "nrl_second_half_total_points")

    def test_afl_player_markets(self):
        self.assertEqual(playup_afl_align_key("To Have 20+ Disposals"), "afl_player_disposals")
        self.assertEqual(playup_afl_align_key("Player kicks Nathan Fyfe"), "afl_player_kicks")
        self.assertEqual(playup_afl_align_key("Player Marks Max Gawn"), "afl_player_marks")
        self.assertEqual(playup_afl_align_key("To Score 2+ Goals"), "afl_player_goals")
        self.assertEqual(playup_afl_align_key("Any Time Goal Scorer"), "afl_player_goals")
        self.assertEqual(playup_afl_align_key("To Have 90+ AFL Fantasy Points"), "afl_player_fantasy")

    def test_pick_the_player_exotics_namespaced(self):
        """A "Most Disposals" pick-the-player exotic carries a stat word but is
        neither a threshold nor a "Player {stat}" market -- must stay namespaced."""
        self.assertTrue(playup_afl_align_key("Most Disposals").startswith("playup_only:"))
        # Whole-match "First Try Scorer" now aligns (display-only key); the
        # scoped/combo/insurance siblings must still stay namespaced.
        self.assertEqual(playup_nrl_align_key("First Try Scorer"), "nrl_first_tryscorer")
        for scoped in (
            "First Try Scorer Insurance",
            "First Try Scorer in Both Halves",
            "First Try Scorer Canberra Raiders",
            "First, Second or Third Try Scorer",
            "2nd Half First Try Scorer",
        ):
            with self.subTest(scoped=scoped):
                self.assertTrue(playup_nrl_align_key(scoped).startswith("playup_only:"))

    def test_whole_match_first_last_goalscorer_align(self):
        # Whole-match first/last goalscorer align (display-only); scoped/combo/
        # insurance variants stay namespaced.
        self.assertEqual(playup_afl_align_key("First Goal Scorer"), "afl_first_goal")
        self.assertEqual(playup_afl_align_key("Last Goalscorer"), "afl_last_goal")
        for name in ("First Goalscorer Insurance", "First, Second or Third Goalscorer",
                     "Second Goal Scorer", "Second Half - First Goal Scorer"):
            with self.subTest(name=name):
                self.assertTrue(playup_afl_align_key(name).startswith("playup_only:"))

    def test_nrl_team_totals_and_players(self):
        self.assertEqual(playup_nrl_align_key("Total Brisbane Broncos Points Over/Under"), "nrl_team_total_points")
        self.assertEqual(playup_nrl_align_key("Total Brisbane Broncos Tries Over/Under"), "nrl_team_total_tries")
        self.assertEqual(playup_footy_team_total_subject("Total Brisbane Broncos Points Over/Under"), "Brisbane Broncos")
        self.assertIsNone(playup_footy_team_total_subject("Total Points Over/Under"))
        self.assertEqual(playup_nrl_align_key("Anytime Try Scorer"), "nrl_player_tries")
        self.assertEqual(playup_nrl_align_key("Player to Score 2+ Tries"), "nrl_player_tries")
        self.assertEqual(playup_nrl_align_key("Player Points Scored"), "nrl_player_points")

    def test_threshold_helpers(self):
        self.assertEqual(playup_footy_name_threshold("To Have 20+ Disposals"), 20)
        self.assertEqual(playup_footy_name_threshold("Any Time Goal Scorer"), 1)
        self.assertIsNone(playup_footy_name_threshold("Player kicks Nathan Fyfe"))
        self.assertEqual(playup_footy_selection_split("Nathan Fyfe 15+ Kicks"), ("Nathan Fyfe", 15))
        self.assertEqual(playup_footy_selection_split("Reece Walsh 4+ Points"), ("Reece Walsh", 4))
        self.assertIsNone(playup_footy_selection_split("bare name"))


if __name__ == "__main__":
    unittest.main()

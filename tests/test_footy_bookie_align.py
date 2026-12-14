"""Per-bookie AFL/NRL align-key mapping tests (pure logic, no network) for the
six bookies whose footy support was added: pinnacle, ladbrokes, tab, pointsbet,
betr (sportsbet has its own file). These guard the hand-verified market->key
mappings -- the load-bearing "same key across bookies => arb-comparable" contract
-- against a careless edit, the same role the MLB per-bookie tests play.

Every mapping here was confirmed against a live market sweep on 2026-07-24.
"""
import unittest

from bookviewer.bookies.ladbrokes import LadbrokesClient
from bookviewer.props import (
    betr_afl_align_key,
    betr_nrl_align_key,
    betr_nrl_tries_threshold,
    betright_afl_align_key,
    betright_nrl_align_key,
    betright_nrl_tries_threshold,
    ladbrokes_afl_align_key,
    ladbrokes_nrl_align_key,
    pinnacle_afl_align_key,
    pinnacle_nrl_align_key,
    pointsbet_afl_align_key,
    pointsbet_footy_player_threshold,
    pointsbet_nrl_align_key,
    tab_afl_align_key,
    tab_afl_player_threshold,
    tab_nrl_align_key,
    tab_nrl_player_threshold,
    tabtouch_afl_align_key,
    tabtouch_nrl_align_key,
    unibet_afl_align_key,
    unibet_nrl_align_key,
)


class TestPinnacle(unittest.TestCase):
    def test_regular_period0_maps_the_three_core_markets(self):
        self.assertEqual(pinnacle_afl_align_key("Regular", "moneyline", 0), "match_winner")
        self.assertEqual(pinnacle_afl_align_key("Regular", "spread", 0), "afl_line")
        self.assertEqual(pinnacle_afl_align_key("Regular", "total", 0), "afl_total_points")
        self.assertEqual(pinnacle_nrl_align_key("Regular", "spread", 0), "nrl_line")
        self.assertEqual(pinnacle_nrl_align_key("Regular", "total", 0), "nrl_total_points")
        self.assertEqual(pinnacle_nrl_align_key("Regular", "team_total", 0), "nrl_team_total_points")

    def test_period_scoped_markets_stay_namespaced(self):
        """A non-whole-game period must never be read as the whole-game line."""
        self.assertTrue(pinnacle_afl_align_key("Regular", "spread", 1).startswith("pinnacle_only:"))
        self.assertTrue(pinnacle_nrl_align_key("Regular", "total", 2).startswith("pinnacle_only:"))


class TestLadbrokes(unittest.TestCase):
    def test_core_markets(self):
        self.assertEqual(ladbrokes_afl_align_key("Line"), "afl_line")
        self.assertEqual(ladbrokes_afl_align_key("Total Points"), "afl_total_points")
        self.assertEqual(ladbrokes_nrl_align_key("Line"), "nrl_line")
        self.assertEqual(ladbrokes_nrl_align_key("Total Points"), "nrl_total_points")
        self.assertEqual(ladbrokes_nrl_align_key("Total Match Tries"), "nrl_total_tries")

    def test_afl_player_ladders(self):
        self.assertEqual(ladbrokes_afl_align_key("To Have 20+ Disposals"), "afl_player_disposals")
        self.assertEqual(ladbrokes_afl_align_key("To Have 10+ Kicks"), "afl_player_kicks")
        self.assertEqual(ladbrokes_afl_align_key("To Have 80+ AFL Fantasy Points"), "afl_player_fantasy")

    def test_afl_goal_ladder(self):
        # The whole-match anytime kicker + "To Kick N+ Goals" rungs -> the
        # single goals key, with the threshold the client converts to Over N-0.5.
        threshold = LadbrokesClient._footy_player_threshold
        self.assertEqual(ladbrokes_afl_align_key("Player Goals - Anytime Goal Kicker"), "afl_player_goals")
        self.assertEqual(threshold("Player Goals - Anytime Goal Kicker"), 1)
        for n in (2, 3, 8):
            name = f"Player Goals - To Kick {n}+ Goals"
            with self.subTest(name=name):
                self.assertEqual(ladbrokes_afl_align_key(name), "afl_player_goals")
                self.assertEqual(threshold(name), n)

    def test_afl_goal_scoped_and_combo_variants_stay_namespaced(self):
        # Same "Player Goals - " prefix, but quarter/half-scoped or spread across
        # periods -- not the whole-match single-player ladder, so namespaced.
        for name in (
            "Player Goals - First Half Anytime Goal Kicker",
            "Player Goals - First Quarter Anytime Goal Kicker",
            "Player Goals - To Kick a Goal in Both Halves",
            "Player Goals - To Kick a Goal in Every Quarter",
            "To Kick 4+ Goals Combined (Trios)",
            "Most Goals",
            # Team/quarter-scoped goal-kicker variants stay namespaced -- only the
            # bare whole-match "First/Last Goal Kicker" aligns (see below).
            "First Goal Kicker - Melbourne",
            "First Goal Kicker - 2nd Quarter",
            "First Goal Kicker in Any Quarter",
            "Last Goal Kicker - 1st Quarter",
            "1st, 2nd or 3rd Goal Kicker",
        ):
            with self.subTest(name=name):
                self.assertTrue(ladbrokes_afl_align_key(name).startswith("ladbrokes_only:"))

    def test_afl_whole_match_first_last_goal_kicker_align(self):
        # The bare whole-match markets align (display-only) across books; Ladbrokes
        # spells them "Goal Kicker".
        self.assertEqual(ladbrokes_afl_align_key("First Goal Kicker"), "afl_first_goal")
        self.assertEqual(ladbrokes_afl_align_key("Last Goal Kicker"), "afl_last_goal")

    def test_afl_margins_and_total_goals_align_with_guards(self):
        self.assertEqual(ladbrokes_afl_align_key("Winning Margin 1-24"), "afl_margin_25")
        self.assertEqual(ladbrokes_afl_align_key("Winning Margin 1-39"), "afl_margin_40")
        self.assertEqual(ladbrokes_afl_align_key("10 Point Winning Margin"), "afl_margin_10band")
        self.assertEqual(ladbrokes_afl_align_key("Exact Winning Margin"), "afl_margin_exact")
        self.assertEqual(ladbrokes_afl_align_key("Total Goals"), "afl_total_goals")
        self.assertEqual(ladbrokes_afl_align_key("Total Goals Fremantle"), "afl_team_total_goals")
        # "Exact Winning Margin II" (2pt bands) and every "(Bands)" total-goals
        # multiway are DIFFERENT partitions -> namespaced (no fabricated arb).
        for name in ("Exact Winning Margin II", "20 Point Winning Margin", "Total Goals (Bands)",
                     "Total Goals Fremantle (Bands)"):
            with self.subTest(name=name):
                self.assertTrue(ladbrokes_afl_align_key(name).startswith("ladbrokes_only:"))

    def test_nrl_team_total_vs_bands(self):
        self.assertEqual(ladbrokes_nrl_align_key("Total Points Newcastle Knights"), "nrl_team_total_points")
        # The whole-game band/odd-even variants also start "Total Points " but
        # must NOT be read as a team total.
        for name in ("Total Points (Bands)", "Total Points (Bands) II", "Total Points - Odd / Even"):
            with self.subTest(name=name):
                self.assertTrue(ladbrokes_nrl_align_key(name).startswith("ladbrokes_only:"))

    def test_nrl_try_ladders(self):
        self.assertEqual(ladbrokes_nrl_align_key("Anytime Try Scorer"), "nrl_player_tries")
        self.assertEqual(ladbrokes_nrl_align_key("To Score a Hat-Trick"), "nrl_player_tries")
        self.assertEqual(ladbrokes_nrl_align_key("To Score 2 or More Tries"), "nrl_player_tries")

    def test_combos_and_halves_stay_namespaced(self):
        for name in ("1st Half Line", "Race To 15", "Total Goals (Bands)", "Either Player to Kick 2+ Goals (Duos)"):
            with self.subTest(name=name):
                self.assertTrue(ladbrokes_afl_align_key(name).startswith("ladbrokes_only:"))


class TestTab(unittest.TestCase):
    def test_afl(self):
        self.assertEqual(tab_afl_align_key("Head To Head"), "match_winner")
        self.assertEqual(tab_afl_align_key("Line"), "afl_line")
        self.assertEqual(tab_afl_align_key("Total Points Over/Under"), "afl_total_points")
        self.assertEqual(tab_afl_align_key("20+ Disposals"), "afl_player_disposals")
        self.assertEqual(tab_afl_align_key("To Kick A Goal"), "afl_player_goals")
        self.assertEqual(tab_afl_align_key("To Kick 3+ Goals"), "afl_player_goals")
        self.assertEqual(tab_afl_align_key("4+ Marks"), "afl_player_marks")
        self.assertEqual(tab_afl_align_key("6+ Tackles"), "afl_player_tackles")

    def test_afl_thresholds(self):
        self.assertEqual(tab_afl_player_threshold("20+ Disposals"), 20)
        self.assertEqual(tab_afl_player_threshold("To Kick A Goal"), 1)
        self.assertEqual(tab_afl_player_threshold("To Kick 3+ Goals"), 3)

    def test_afl_multiway_namespaced(self):
        # "Super Margin"/"Exact Winning Margin"/"Winning Margin (60pt)" are margin
        # schemes whose band sets aren't verified-equal to another book's, so they
        # stay namespaced -- unlike the two coarse cuts asserted below.
        for bo in ("Super Margin", "Exact Winning Margin", "Winning Margin (60pt)",
                   "Most Disposals Group A", "25+ Disposals/1+ Goal", "Total Match Points"):
            with self.subTest(bo=bo):
                self.assertTrue(tab_afl_align_key(bo).startswith("tab_only:"))

    def test_afl_coarse_winning_margin_cuts_align(self):
        # The 1-39/40+ and 1-24/25+ cuts align (display-only) across books.
        self.assertEqual(tab_afl_align_key("Margin"), "afl_margin_40")
        self.assertEqual(tab_afl_align_key("Margin (1-24)"), "afl_margin_25")

    def test_nrl(self):
        self.assertEqual(tab_nrl_align_key("Head To Head"), "match_winner")
        self.assertEqual(tab_nrl_align_key("Line"), "nrl_line")
        self.assertEqual(tab_nrl_align_key("Total Points Over/Under"), "nrl_total_points")
        self.assertEqual(tab_nrl_align_key("Total Tries Over/Under"), "nrl_total_tries")
        self.assertEqual(tab_nrl_align_key("Home Total Points O/U"), "nrl_team_total_points")
        self.assertEqual(tab_nrl_align_key("Away Tries Over/Under"), "nrl_team_total_tries")
        self.assertEqual(tab_nrl_align_key("To Score a Try"), "nrl_player_tries")
        self.assertEqual(tab_nrl_align_key("To Score 2+ Tries"), "nrl_player_tries")

    def test_nrl_thresholds(self):
        self.assertEqual(tab_nrl_player_threshold("To Score a Try"), 1)
        self.assertEqual(tab_nrl_player_threshold("To Score 2+ Tries"), 2)

    def test_nrl_bucket_markets_namespaced(self):
        """The exact-points/bucket variants ("Total Match Points",
        "Total Match Tries") must not be read as the O/U totals."""
        for bo in ("Total Match Points", "Total Exact Points", "Total Match Tries", "Home Total Points"):
            with self.subTest(bo=bo):
                self.assertTrue(tab_nrl_align_key(bo).startswith("tab_only:"))


class TestPointsbet(unittest.TestCase):
    def test_afl(self):
        self.assertEqual(pointsbet_afl_align_key("Match Result"), "match_winner")
        self.assertEqual(pointsbet_afl_align_key("Line"), "afl_line")
        self.assertEqual(pointsbet_afl_align_key("Total Points Over/Under"), "afl_total_points")
        self.assertEqual(pointsbet_afl_align_key("Player Disposals Over/Under"), "afl_player_disposals")
        self.assertEqual(pointsbet_afl_align_key("Pick Your Own Tackles"), "afl_player_tackles")
        self.assertEqual(pointsbet_afl_align_key("To Kick Goals"), "afl_player_goals")

    def test_afl_pick_your_own_line_is_not_the_main_line(self):
        self.assertTrue(pointsbet_afl_align_key("Pick Your Own Line").startswith("pointsbet_only:"))

    def test_nrl(self):
        self.assertEqual(pointsbet_nrl_align_key("Line"), "nrl_line")
        self.assertEqual(pointsbet_nrl_align_key("Total Match Points Over/Under"), "nrl_total_points")
        self.assertEqual(pointsbet_nrl_align_key("Team Points Over/Under"), "nrl_team_total_points")
        self.assertEqual(pointsbet_nrl_align_key("Anytime Tryscorer"), "nrl_player_tries")
        self.assertEqual(pointsbet_nrl_align_key("To Score 2+ Tries"), "nrl_player_tries")

    def test_nrl_bare_player_thresholds(self):
        self.assertEqual(pointsbet_footy_player_threshold("Anytime Tryscorer"), 1)
        self.assertEqual(pointsbet_footy_player_threshold("To Score 3+ Tries"), 3)
        # AFL "{Player} N+" and O/U markets carry their own line -> None.
        self.assertIsNone(pointsbet_footy_player_threshold("Pick Your Own Tackles"))
        self.assertIsNone(pointsbet_footy_player_threshold("Player Disposals Over/Under"))


class TestBetr(unittest.TestCase):
    def test_afl_non_moneyline_classes(self):
        self.assertEqual(betr_afl_align_key("Total Match Points"), "afl_total_points")
        self.assertEqual(betr_afl_align_key("Player Totals - Disposals"), "afl_player_disposals")
        self.assertEqual(betr_afl_align_key("Player marks"), "afl_player_marks")
        self.assertEqual(betr_afl_align_key("Player tackles"), "afl_player_tackles")

    def test_nrl_non_moneyline_classes(self):
        self.assertEqual(betr_nrl_align_key("Total Match Points Over/Under"), "nrl_total_points")
        self.assertEqual(betr_nrl_align_key("Total Match Tries Over/Under"), "nrl_total_tries")
        self.assertEqual(betr_nrl_align_key("Home Team Total Match Points Over/Under"), "nrl_team_total_points")
        self.assertEqual(betr_nrl_align_key("Away Team Total Tries Over/Under"), "nrl_team_total_tries")
        self.assertEqual(betr_nrl_align_key("Match player points"), "nrl_player_points")
        self.assertEqual(betr_nrl_align_key("Anytime Tryscorer"), "nrl_player_tries")

    def test_betr_3way_and_margins_namespaced(self):
        """The DNB moneyline is handled by MarketTypeCode in the client, not
        here; a 3-way winner or a margin market must stay betr_only so it can
        never be arbed as a 2-way."""
        for ec in ("Match Winner (3 Way)", "Winning Margin", "1st Quarter Result (3-way)"):
            with self.subTest(ec=ec):
                self.assertTrue(betr_afl_align_key(ec).startswith("betr_only:"))

    def test_betr_tries_thresholds(self):
        self.assertEqual(betr_nrl_tries_threshold("Anytime Tryscorer"), 1)
        self.assertEqual(betr_nrl_tries_threshold("Player to Score 2 Tries"), 2)
        self.assertEqual(betr_nrl_tries_threshold("Hat-trick (Players)"), 3)


class TestKambi(unittest.TestCase):
    """Unibet + TabTouch share one align function per sport -- the wrappers
    must agree (same platform, same criteria)."""

    def test_afl_core(self):
        for fn in (unibet_afl_align_key, tabtouch_afl_align_key):
            self.assertEqual(fn("Regular Time"), "match_winner")
            self.assertEqual(fn("Handicap"), "afl_line")
            self.assertEqual(fn("Total Points"), "afl_total_points")
            self.assertEqual(fn("Player to get at least 20 Disposals"), "afl_player_disposals")
            self.assertEqual(fn("Player to score at least 3 Goals"), "afl_player_goals")

    def test_afl_scoped_handicap_not_the_line(self):
        """"Handicap - Quarter 1"/"- 1st Half" must NOT be read as the
        whole-match line (exact-match the bare "Handicap")."""
        for name in ("Handicap - Quarter 1", "Handicap - 1st Half", "Half Time"):
            self.assertTrue(unibet_afl_align_key(name).startswith("unibet_only:"))

    def test_nrl_core(self):
        for fn in (unibet_nrl_align_key, tabtouch_nrl_align_key):
            self.assertEqual(fn("Including Overtime"), "match_winner")
            self.assertEqual(fn("Handicap - Including Overtime"), "nrl_line")
            self.assertEqual(fn("Total Points - Including Overtime"), "nrl_total_points")
            self.assertEqual(fn("Total Tries - Including Overtime"), "nrl_total_tries")
            self.assertEqual(fn("Total Points - 1st Half"), "nrl_first_half_total_points")
            self.assertEqual(fn("Total Points by Newcastle Knights - Including Overtime"), "nrl_team_total_points")
            self.assertEqual(fn("Total Tries by Sydney Roosters - Including Overtime"), "nrl_team_total_tries")

    def test_nrl_try_scorer_deliberately_namespaced(self):
        """The all-players-in-one-offer "Try Scorer" would forge a false
        many-leg market on nrl_player_tries -- must stay namespaced."""
        self.assertTrue(unibet_nrl_align_key("Try Scorer").startswith("unibet_only:"))

    def test_nrl_team_half_totals_align(self):
        # Per-(team, half) totals now align (the team is reattached from the
        # criterion via KAMBI_NRL_TEAM_TOTAL_PREFIXES).
        self.assertEqual(
            unibet_nrl_align_key("Total Points by Newcastle Knights - 2nd Half"),
            "nrl_team_second_half_total_points",
        )
        self.assertEqual(
            unibet_nrl_align_key("Total Tries by Newcastle Knights - 1st Half"),
            "nrl_team_first_half_total_tries",
        )
        # The whole-match team total keeps its own key.
        self.assertEqual(
            unibet_nrl_align_key("Total Points by Newcastle Knights - Including Overtime"),
            "nrl_team_total_points",
        )


class TestBetright(unittest.TestCase):
    def test_afl(self):
        self.assertEqual(betright_afl_align_key("Total Match Points Over/Under"), "afl_total_points")
        self.assertEqual(betright_afl_align_key("Player Disposals"), "afl_player_disposals")
        self.assertEqual(betright_afl_align_key("Player Goals"), "afl_player_goals")

    def test_afl_moneyline_blob_not_mapped(self):
        """The bundled 200+ outcome "Draw No Bet" event must NOT be read as a
        clean match_winner (the client reads the 2-way from the Category feed
        instead)."""
        self.assertTrue(betright_afl_align_key("Draw No Bet").startswith("betright_only:"))

    def test_nrl(self):
        self.assertEqual(betright_nrl_align_key("Total Match Points Over/Under"), "nrl_total_points")
        self.assertEqual(betright_nrl_align_key("Total Match Tries Over/Under"), "nrl_total_tries")
        self.assertEqual(betright_nrl_align_key("Home Team Total Match Points Over/Under"), "nrl_team_total_points")
        self.assertEqual(betright_nrl_align_key("Away Team Total Tries Over/Under"), "nrl_team_total_tries")
        self.assertEqual(betright_nrl_align_key("Anytime Tryscorer"), "nrl_player_tries")
        self.assertEqual(betright_nrl_align_key("Match Player Points"), "nrl_player_points")

    def test_nrl_tries_thresholds(self):
        self.assertEqual(betright_nrl_tries_threshold("Anytime Tryscorer"), 1)
        self.assertEqual(betright_nrl_tries_threshold("Player To Score 2 Tries"), 2)
        self.assertEqual(betright_nrl_tries_threshold("Hat-trick (Players)"), 3)


if __name__ == "__main__":
    unittest.main()

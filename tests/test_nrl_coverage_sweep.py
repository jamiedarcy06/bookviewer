"""Cross-bookie NRL market-coverage sweep (train fixture Canberra Raiders v
Wests Tigers, verified live 2026-07-24; re-verified on North Queensland Cowboys
v Brisbane Broncos).

Locks in the six display-only NRL keys the sweep added -- first tryscorer, the
3-way per-half result, the per-half points handicap, and first team to score --
by asserting each bookie's real market string maps to the right key, that the
scoped/combo/2-way siblings that must NOT collapse into them stay namespaced,
and that none of the six is ever treated as arb-verified.
"""
import unittest

from bookviewer.props import (
    is_verified_market,
    build_outcome_rows,
    label_for,
    category_sort_key,
    normalize_nrl_margin_label,
    normalize_nrl_htft_label,
    split_line_total_ladder,
    extract_point,
    PropLine,
    PropOutcome,
    betr_nrl_align_key,
    betright_nrl_align_key,
    crownbet_nrl_align_key,
    ladbrokes_nrl_align_key,
    picklebet_nrl_align_key,
    playup_nrl_align_key,
    pointsbet_nrl_align_key,
    sportsbet_nrl_align_key,
    tab_nrl_align_key,
    tradiebet_nrl_align_key,
    unibet_nrl_align_key,
    tabtouch_nrl_align_key,
)


class TestFirstTryscorer(unittest.TestCase):
    def test_whole_match_first_tryscorer_aligns(self):
        self.assertEqual(betr_nrl_align_key("First Tryscorer"), "nrl_first_tryscorer")
        self.assertEqual(betright_nrl_align_key("First Tryscorer"), "nrl_first_tryscorer")
        self.assertEqual(crownbet_nrl_align_key("first tryscorer"), "nrl_first_tryscorer")
        self.assertEqual(playup_nrl_align_key("First Try Scorer"), "nrl_first_tryscorer")
        self.assertEqual(pointsbet_nrl_align_key("First Tryscorer"), "nrl_first_tryscorer")
        self.assertEqual(sportsbet_nrl_align_key("1st Try"), "nrl_first_tryscorer")
        self.assertEqual(tab_nrl_align_key("1st Try Scorer"), "nrl_first_tryscorer")
        self.assertEqual(tradiebet_nrl_align_key("First Tryscorer"), "nrl_first_tryscorer")

    def test_scoped_and_combo_siblings_namespaced(self):
        # Team-scoped / half-scoped / exacta / combo variants must never collapse
        # into the whole-match first tryscorer.
        for fn, name in (
            (betr_nrl_align_key, "First Tryscorer 2nd Half"),
            (betr_nrl_align_key, "Home Team First Tryscorer"),
            (betr_nrl_align_key, "First Tryscorer Exacta"),
            (betright_nrl_align_key, "Canberra Raiders First Tryscorer"),
            (betright_nrl_align_key, "Second Half First Tryscorer"),
            (crownbet_nrl_align_key, "first tryscorer - home team"),
            (playup_nrl_align_key, "First Try Scorer Insurance"),
            (playup_nrl_align_key, "First Try Scorer Canberra Raiders"),
            (sportsbet_nrl_align_key, "1st Try - 2nd Half"),
            (sportsbet_nrl_align_key, "1st Try - Canberra Raiders"),
            (tab_nrl_align_key, "1st Try Scorer 2nd Half"),
            (tradiebet_nrl_align_key, "2nd Half First Tryscorer"),
        ):
            with self.subTest(name=name):
                self.assertNotEqual(fn(name), "nrl_first_tryscorer")
                self.assertIn("_only:", fn(name))


class TestHalfResult(unittest.TestCase):
    def test_three_way_half_result_aligns(self):
        self.assertEqual(betr_nrl_align_key("Half-Time Result"), "nrl_first_half_result")
        self.assertEqual(betright_nrl_align_key("First Half Result"), "nrl_first_half_result")
        self.assertEqual(ladbrokes_nrl_align_key("1st Half Betting"), "nrl_first_half_result")
        self.assertEqual(playup_nrl_align_key("1st Half Winner"), "nrl_first_half_result")
        self.assertEqual(picklebet_nrl_align_key("FIRST_HALF_WIN_LOSE_DRAW"), "nrl_first_half_result")
        self.assertEqual(sportsbet_nrl_align_key("1st Half Head to Head"), "nrl_first_half_result")
        self.assertEqual(tab_nrl_align_key("1st Half Result"), "nrl_first_half_result")
        self.assertEqual(tradiebet_nrl_align_key("1st Half Result (3 Way)"), "nrl_first_half_result")
        self.assertEqual(unibet_nrl_align_key("Half Time (3-way)"), "nrl_first_half_result")
        # 2nd half
        self.assertEqual(betr_nrl_align_key("Second Half Result"), "nrl_second_half_result")
        self.assertEqual(tab_nrl_align_key("2nd Half Result"), "nrl_second_half_result")
        self.assertEqual(tradiebet_nrl_align_key("2nd Half Result"), "nrl_second_half_result")
        self.assertEqual(unibet_nrl_align_key("2nd Half (3-way)"), "nrl_second_half_result")

    def test_two_way_draw_no_bet_half_markets_never_map_to_result(self):
        # The 2-way (draw-no-bet) half markets are a DIFFERENT proposition and
        # must stay namespaced -- collapsing them with the 3-way result would put
        # a draw-refunds price on the same row as a draw-loses one.
        for fn, name in (
            (betr_nrl_align_key, "Half-Time Result 2-Way"),
            (tab_nrl_align_key, "1st Half Head to Head"),
            (tab_nrl_align_key, "2nd Half Head to Head"),
            (pointsbet_nrl_align_key, "1st Half Head To Head"),
            (ladbrokes_nrl_align_key, "1st Half Match Betting"),
            (unibet_nrl_align_key, "Half Time"),
            (unibet_nrl_align_key, "2nd Half"),
        ):
            with self.subTest(name=name):
                key = fn(name)
                self.assertNotIn("result", key)
                self.assertNotEqual(key, "match_winner")

    def test_three_way_clusters_the_draw_leg(self):
        # The Draw leg and the varied team spellings all cluster into exactly
        # three rows across books.
        lines = {
            "betr": [PropLine([PropOutcome("Canberra Raiders", 2.1), PropOutcome("Draw", 3.0), PropOutcome("Wests Tigers", 2.4)])],
            "tab": [PropLine([PropOutcome("Canberra", 2.05), PropOutcome("Draw", 3.1), PropOutcome("Wests Tigers", 2.5)])],
        }
        rows = build_outcome_rows(lines, ["betr", "tab"], "nrl_first_half_result")
        self.assertEqual(len(rows), 3)
        for r in rows:
            self.assertEqual(sorted(r.prices.keys()), ["betr", "tab"])


class TestHalfLineAndFirstToScore(unittest.TestCase):
    def test_half_handicap_aligns(self):
        self.assertEqual(betr_nrl_align_key("1st Half Handicap"), "nrl_first_half_line")
        self.assertEqual(betright_nrl_align_key("First Half Handicap -7.5"), "nrl_first_half_line")
        self.assertEqual(betright_nrl_align_key("Second Half Handicap -8.5"), "nrl_second_half_line")
        self.assertEqual(ladbrokes_nrl_align_key("1st Half Handicap"), "nrl_first_half_line")
        self.assertEqual(ladbrokes_nrl_align_key("2nd Half Handicap"), "nrl_second_half_line")
        self.assertEqual(playup_nrl_align_key("1st Half Line"), "nrl_first_half_line")
        self.assertEqual(pointsbet_nrl_align_key("1st Half Line"), "nrl_first_half_line")
        self.assertEqual(sportsbet_nrl_align_key("1st Half 2-Way Handicap"), "nrl_first_half_line")
        self.assertEqual(sportsbet_nrl_align_key("2-Way 2nd Half Handicap"), "nrl_second_half_line")
        self.assertEqual(tab_nrl_align_key("1st Half Line"), "nrl_first_half_line")
        self.assertEqual(tab_nrl_align_key("2nd Half Line"), "nrl_second_half_line")
        self.assertEqual(tradiebet_nrl_align_key("1st Half Handicap +7.5"), "nrl_first_half_line")
        # Kambi's align input is the criterion "Handicap - 1st/2nd Half" (the
        # sheet displays "Line - 1st Half" from a different label field).
        self.assertEqual(unibet_nrl_align_key("Handicap - 1st Half"), "nrl_first_half_line")
        self.assertEqual(unibet_nrl_align_key("Handicap - 2nd Half"), "nrl_second_half_line")
        self.assertEqual(tabtouch_nrl_align_key("Handicap - 1st Half"), "nrl_first_half_line")

    def test_kambi_three_way_line_never_maps_to_two_way_line(self):
        # Kambi's "3-Way Handicap - 1st Half" carries a Draw leg at the same line
        # -- a different market from the 2-way "Handicap - 1st Half"; must not merge.
        self.assertNotEqual(unibet_nrl_align_key("3-Way Handicap - 1st Half"), "nrl_first_half_line")
        self.assertIn("_only:", unibet_nrl_align_key("3-Way Handicap - 1st Half"))

    def test_first_to_score_aligns(self):
        self.assertEqual(betr_nrl_align_key("First Team to Score"), "nrl_first_to_score")
        self.assertEqual(betright_nrl_align_key("First Team To Score"), "nrl_first_to_score")
        self.assertEqual(ladbrokes_nrl_align_key("First Team To Score"), "nrl_first_to_score")
        self.assertEqual(tab_nrl_align_key("1st Team to Score"), "nrl_first_to_score")
        self.assertEqual(tradiebet_nrl_align_key("First Team To Score"), "nrl_first_to_score")
        self.assertEqual(sportsbet_nrl_align_key("Team to Score First"), "nrl_first_to_score")
        self.assertEqual(
            unibet_nrl_align_key("First Team to Score - Including Overtime"), "nrl_first_to_score"
        )

    def test_first_to_score_try_sibling_namespaced(self):
        # "Team to Score 1st TRY" is a 3-way (with a Neither leg) and a different
        # proposition -- must not collapse into the 2-way first-points market.
        for fn, name in (
            (sportsbet_nrl_align_key, "Team to Score 1st Try"),
            (ladbrokes_nrl_align_key, "First Team To Score A Try"),
        ):
            with self.subTest(name=name):
                self.assertNotEqual(fn(name), "nrl_first_to_score")


class TestNotArbVerified(unittest.TestCase):
    def test_all_six_sweep_keys_are_display_only(self):
        for key in (
            "nrl_first_tryscorer",
            "nrl_first_half_result",
            "nrl_second_half_result",
            "nrl_first_half_line",
            "nrl_second_half_line",
            "nrl_first_to_score",
        ):
            with self.subTest(key=key):
                self.assertFalse(is_verified_market(key))

    def test_preexisting_nrl_keys_stay_arb_verified(self):
        # The sweep must not have disturbed the already-verified two-way keys.
        for key in ("nrl_line", "nrl_total_points", "nrl_team_total_points", "nrl_total_tries"):
            with self.subTest(key=key):
                self.assertTrue(is_verified_market(key))


# ---------------------------------------------------------------------------
# Deferred-category pass: HT/FT, winning margin, race-to-N.
# ---------------------------------------------------------------------------
class TestHalfTimeFullTime(unittest.TestCase):
    def test_maps_team_name_books(self):
        self.assertEqual(betr_nrl_align_key("Half-time/Full-time"), "nrl_half_time_full_time")
        self.assertEqual(betright_nrl_align_key("Half-Time/Full-Time"), "nrl_half_time_full_time")
        self.assertEqual(crownbet_nrl_align_key("half-time/full-time"), "nrl_half_time_full_time")
        self.assertEqual(ladbrokes_nrl_align_key("Half-Time / Full-Time Double"), "nrl_half_time_full_time")
        self.assertEqual(picklebet_nrl_align_key("HALF_TIME_FULL_TIME"), "nrl_half_time_full_time")
        self.assertEqual(playup_nrl_align_key("Half Time/Full Time Double"), "nrl_half_time_full_time")
        self.assertEqual(pointsbet_nrl_align_key("Half-Time/Full-Time"), "nrl_half_time_full_time")
        self.assertEqual(sportsbet_nrl_align_key("Half Time/Full Time"), "nrl_half_time_full_time")
        self.assertEqual(tab_nrl_align_key("Half/Full Double"), "nrl_half_time_full_time")
        self.assertEqual(tradiebet_nrl_align_key("Half-Time/Full-Time"), "nrl_half_time_full_time")

    def test_tab_htft_margin_double_not_mapped(self):
        # "Halftime/Fulltime Margin" is a margin-double, not the result-double.
        self.assertNotEqual(tab_nrl_align_key("Halftime/Fulltime Margin"), "nrl_half_time_full_time")
        self.assertIn("_only:", tab_nrl_align_key("Halftime/Fulltime Margin"))

    def test_normalizer_orders_the_pair(self):
        cs = ["Canberra Raiders", "Wests Tigers"]
        ab, oab = normalize_nrl_htft_label("Canberra Raiders/Wests Tigers", cs)
        ba, oba = normalize_nrl_htft_label("Wests Tigers/Canberra Raiders", cs)
        self.assertEqual(ab, "Canberra Raiders / Wests Tigers")
        self.assertEqual(ba, "Wests Tigers / Canberra Raiders")
        self.assertNotEqual(oab, oba)  # ordered pair -- A/B must not equal B/A
        # Separator + spelling variants normalise to the same thing.
        self.assertEqual(normalize_nrl_htft_label("Canberra - Wests Tigers", cs)[0], "Canberra Raiders / Wests Tigers")
        self.assertEqual(normalize_nrl_htft_label("Canberra/draw", cs)[0], "Canberra Raiders / Draw")

    def test_normalizer_declines_kambi_codes_and_missing_sides(self):
        cs = ["Canberra Raiders", "Wests Tigers"]
        self.assertEqual(normalize_nrl_htft_label("2/1", cs), ("2/1", None))
        self.assertEqual(normalize_nrl_htft_label("X/2", cs), ("X/2", None))
        self.assertEqual(normalize_nrl_htft_label("Canberra/Wests Tigers", []), ("Canberra/Wests Tigers", None))

    def test_clustering_keeps_ordered_pairs_distinct(self):
        cs = ["Canberra Raiders", "Wests Tigers"]
        lines = {
            "betr": [PropLine([
                PropOutcome("Canberra Raiders/Wests Tigers", 5.0),
                PropOutcome("Wests Tigers/Canberra Raiders", 6.0),
            ])],
            "sportsbet": [PropLine([
                PropOutcome("Canberra Raiders - Wests Tigers", 5.5),
                PropOutcome("Wests Tigers - Canberra Raiders", 6.5),
            ])],
        }
        rows = build_outcome_rows(lines, ["betr", "sportsbet"], "nrl_half_time_full_time", canonical_subjects=cs)
        self.assertEqual(len(rows), 2)  # A/B and B/A -- not merged into one
        for r in rows:
            self.assertEqual(sorted(r.prices.keys()), ["betr", "sportsbet"])


class TestWinningMargin(unittest.TestCase):
    def test_band_and_exact_mappings(self):
        self.assertEqual(betr_nrl_align_key("Winning Margin"), "nrl_margin")
        self.assertEqual(betright_nrl_align_key("Alternate Margin"), "nrl_margin")
        self.assertEqual(betright_nrl_align_key("Super Margin"), "nrl_margin")
        self.assertEqual(crownbet_nrl_align_key("match winning margin range 51 bands"), "nrl_margin")
        self.assertEqual(ladbrokes_nrl_align_key("10 Point Winning Margin"), "nrl_margin")
        self.assertEqual(ladbrokes_nrl_align_key("Exact Winning Margin"), "nrl_margin_exact")
        self.assertEqual(playup_nrl_align_key("Winning Margin III"), "nrl_margin")
        self.assertEqual(playup_nrl_align_key("Winning Margin Exact"), "nrl_margin_exact")
        self.assertEqual(pointsbet_nrl_align_key("Team Win Margin Bands (10 Point Bands)"), "nrl_margin")
        self.assertEqual(pointsbet_nrl_align_key("Team Exact Win Margins"), "nrl_margin_exact")
        self.assertEqual(tab_nrl_align_key("Super Margin"), "nrl_margin")
        self.assertEqual(unibet_nrl_align_key("Winning Margin 10pt - Regular Time"), "nrl_margin")
        self.assertEqual(tabtouch_nrl_align_key("Winning Margin - Regular Time"), "nrl_margin")

    def test_non_whole_match_margins_namespaced(self):
        # Half-scoped, one-sided ladders and the 3-way tri-bet stay namespaced.
        self.assertIn("_only:", crownbet_nrl_align_key("home team winning margin"))
        self.assertIn("_only:", unibet_nrl_align_key("Win 5+ Margin - Regular Time"))
        self.assertIn("_only:", tab_nrl_align_key("1st Half Margin"))
        self.assertIn("_only:", ladbrokes_nrl_align_key("First Try Scorer / Margin Double"))

    def test_normalizer_canonicalises_bands(self):
        for raw, want in (
            ("Canberra Raiders 1-12", "Canberra Raiders 1-12"),
            ("Canberra Raiders 13+", "Canberra Raiders 13+"),
            ("Canberra by 1-6", "Canberra 1-6"),
            ("Canberra Raiders to win by 51 or more", "Canberra Raiders 51+"),
            ("Canberra Raiders 1 To 5", "Canberra Raiders 1-5"),
            ("Canberra Raiders By 49+ Points", "Canberra Raiders 49+"),
            ("Canberra Raiders By Exactly 5 Points", "Canberra Raiders 5"),
            ("Canberra Raiders by 30+", "Canberra Raiders 30+"),
            ("Draw", "Draw"),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(normalize_nrl_margin_label(raw), want)

    def test_same_band_clusters_across_partitions(self):
        # A "1-12" band clusters whatever books priced it, regardless of how
        # each bands the rest; "13+" and "13-18" never collapse.
        lines = {
            "betright": [PropLine([  # 1-12 / 13+
                PropOutcome("Canberra Raiders 1-12", 2.0), PropOutcome("Canberra Raiders 13+", 1.5),
            ])],
            "tab": [PropLine([  # 6pt bands
                PropOutcome("Canberra by 1-6", 4.0), PropOutcome("Canberra by 7-12", 3.0),
                PropOutcome("Canberra by 13-18", 3.5),
            ])],
            "pointsbet": [PropLine([  # also 1-12 / 13+
                PropOutcome("Canberra Raiders By 1-12 Points", 2.1),
            ])],
        }
        rows = build_outcome_rows(lines, ["betright", "tab", "pointsbet"], "nrl_margin")
        by_label = {r.label: sorted(r.prices.keys()) for r in rows}
        self.assertEqual(by_label.get("Canberra Raiders 1-12"), ["betright", "pointsbet"])
        self.assertIn("Canberra Raiders 13+", by_label)
        self.assertIn("Canberra 13-18", by_label)
        self.assertNotEqual(by_label["Canberra Raiders 13+"], by_label.get("Canberra 13-18"))


class TestRaceToN(unittest.TestCase):
    def test_per_threshold_family(self):
        self.assertEqual(betright_nrl_align_key("Race to 10 Points"), "nrl_race_to_10")
        self.assertEqual(ladbrokes_nrl_align_key("Race To 20 Points"), "nrl_race_to_20")
        self.assertEqual(pointsbet_nrl_align_key("Race to 15 Points"), "nrl_race_to_15")
        self.assertEqual(sportsbet_nrl_align_key("Race to 40 Points"), "nrl_race_to_40")
        self.assertEqual(tab_nrl_align_key("Race to 10"), "nrl_race_to_10")
        self.assertEqual(
            unibet_nrl_align_key("First to 30 Points (Draw: Neither Team to Reach 30) – Including Overtime"),
            "nrl_race_to_30",
        )

    def test_tries_and_half_variants_excluded(self):
        # Tries race and half-scoped first-to stay namespaced (not points/whole).
        self.assertIn("_only:", betright_nrl_align_key("Race To 3 Tries"))
        self.assertIn(
            "_only:",
            unibet_nrl_align_key("First to 15 Points - 1st Half (Draw: Neither Team to Reach 15)"),
        )

    def test_label_sort_and_not_verified(self):
        self.assertEqual(label_for("nrl_race_to_20", "x"), "Race to 20 Points")
        self.assertFalse(is_verified_market("nrl_race_to_10"))
        self.assertLess(category_sort_key("nrl_race_to_10"), category_sort_key("nrl_race_to_20"))


class TestAuditFixes(unittest.TestCase):
    """Full-board audit pass: string-mismatch fixes and the half / team-half
    total families (all clean 2-way O/U -> arb-verified)."""

    def test_half_total_points_string_fixes(self):
        # These strings never matched before (wrong "Match"/case/spelling).
        self.assertEqual(betright_nrl_align_key("1st Half Total Points Over/Under"), "nrl_first_half_total_points")
        self.assertEqual(betright_nrl_align_key("2nd Half Total Points Over/Under"), "nrl_second_half_total_points")
        self.assertEqual(pointsbet_nrl_align_key("1st Half Total Points Over/Under"), "nrl_first_half_total_points")
        self.assertEqual(pointsbet_nrl_align_key("2nd Half Total Points Over/Under"), "nrl_second_half_total_points")
        self.assertEqual(tab_nrl_align_key("1st Half Total Points O/U"), "nrl_first_half_total_points")
        self.assertEqual(tab_nrl_align_key("2nd Half Total Points O/U"), "nrl_second_half_total_points")
        self.assertEqual(betr_nrl_align_key("2nd Half Total Points Over/Under"), "nrl_second_half_total_points")
        self.assertEqual(playup_nrl_align_key("1st Half Total Points"), "nrl_first_half_total_points")
        self.assertEqual(tradiebet_nrl_align_key("2nd Half Total Points Over/Under +26.5"), "nrl_second_half_total_points")

    def test_betright_half_handicap_and_race_string_fixes(self):
        # eventClass is "1st Half Handicap" / "2nd Half Handicap (No Draw)" and
        # "Race To N Points" (capital T) -- none matched the old code.
        self.assertEqual(betright_nrl_align_key("1st Half Handicap"), "nrl_first_half_line")
        self.assertEqual(betright_nrl_align_key("2nd Half Handicap (No Draw)"), "nrl_second_half_line")
        self.assertEqual(betright_nrl_align_key("Race To 10 Points"), "nrl_race_to_10")

    def test_half_total_tries(self):
        self.assertEqual(betright_nrl_align_key("First Half Total Tries Under/Over"), "nrl_first_half_total_tries")
        self.assertEqual(betright_nrl_align_key("Second Half Total Tries Under/Over"), "nrl_second_half_total_tries")
        self.assertEqual(pointsbet_nrl_align_key("Total 1st Half Tries Over/Under"), "nrl_first_half_total_tries")
        self.assertEqual(tab_nrl_align_key("1st Half Total Tries Over/Under"), "nrl_first_half_total_tries")
        self.assertEqual(unibet_nrl_align_key("Total Tries - 1st Half"), "nrl_first_half_total_tries")
        self.assertEqual(sportsbet_nrl_align_key("1st Half Tries"), "nrl_first_half_total_tries")

    def test_team_half_totals_align(self):
        self.assertEqual(tab_nrl_align_key("1st Half Home Points O/U"), "nrl_team_first_half_total_points")
        self.assertEqual(tab_nrl_align_key("1st Half Away Tries Over/Under"), "nrl_team_first_half_total_tries")
        self.assertEqual(unibet_nrl_align_key("Total Points by Canberra Raiders - 1st Half"), "nrl_team_first_half_total_points")
        self.assertEqual(unibet_nrl_align_key("Total Tries by Canberra Raiders - 2nd Half"), "nrl_team_second_half_total_tries")
        self.assertEqual(ladbrokes_nrl_align_key("1st Half Canberra Raiders Total Points"), "nrl_team_first_half_total_points")
        self.assertEqual(sportsbet_nrl_align_key("Canberra Raiders 1st Half Total Points"), "nrl_team_first_half_total_points")
        self.assertEqual(playup_nrl_align_key("1st Half Canberra Raiders Total Points"), "nrl_team_first_half_total_points")
        self.assertEqual(betr_nrl_align_key("First half home team tries under/over"), "nrl_team_first_half_total_tries")

    def test_whole_match_gaps(self):
        # ladbrokes team total tries (team-first naming), playup O/U spellings.
        self.assertEqual(ladbrokes_nrl_align_key("Canberra Raiders Total Tries"), "nrl_team_total_tries")
        self.assertIn("_only:", ladbrokes_nrl_align_key("Canberra Raiders Exact Total Tries"))
        self.assertEqual(playup_nrl_align_key("Total Tries O/U"), "nrl_total_tries")
        self.assertEqual(playup_nrl_align_key("Alternate Total Points O/U"), "nrl_total_points")
        self.assertEqual(playup_nrl_align_key("Canberra Raiders Total Tries O/U"), "nrl_team_total_tries")
        self.assertEqual(playup_nrl_align_key("Home Team Handicap +12.5"), "nrl_line")
        self.assertEqual(pointsbet_nrl_align_key("Home Team Tries Over/Under"), "nrl_team_total_tries")
        self.assertEqual(picklebet_nrl_align_key("HOME_TOTAL"), "nrl_team_total_points")

    def test_new_total_keys_are_arb_verified(self):
        # Clean 2-way Over/Under -> arb-verified (unlike the display-only keys).
        for key in ("nrl_first_half_total_tries", "nrl_second_half_total_tries",
                    "nrl_team_first_half_total_points", "nrl_team_second_half_total_tries"):
            with self.subTest(key=key):
                self.assertTrue(is_verified_market(key))


class TestDeferredNotArbVerified(unittest.TestCase):
    def test_display_only(self):
        for key in ("nrl_half_time_full_time", "nrl_margin", "nrl_margin_exact", "nrl_race_to_10"):
            with self.subTest(key=key):
                self.assertFalse(is_verified_market(key))


# ---------------------------------------------------------------------------
# Third pass: alternate/pick-your-own line & total ladders -> the main verified
# keys, and last tryscorer.
# ---------------------------------------------------------------------------
class TestAlternateLineTotalLadders(unittest.TestCase):
    def test_pick_your_own_and_alternate_map_to_main_keys(self):
        # PointsBet's "Alternate Total Match Points" and every book's pick-your-
        # own ladder are the SAME market as Total/Line -> the main verified keys.
        self.assertEqual(pointsbet_nrl_align_key("Alternate Total Match Points"), "nrl_total_points")
        self.assertEqual(pointsbet_nrl_align_key("Pick Your Own Line"), "nrl_line")
        self.assertEqual(sportsbet_nrl_align_key("Pick Your Own Line"), "nrl_line")
        self.assertEqual(tab_nrl_align_key("Pick Your Own Line"), "nrl_line")
        self.assertEqual(tab_nrl_align_key("Pick Your Own Total"), "nrl_total_points")
        # They land on the ARB-VERIFIED key (splitting keeps them arb-safe).
        self.assertTrue(is_verified_market("nrl_line"))
        self.assertTrue(is_verified_market("nrl_total_points"))

    def test_line_total_combos_stay_namespaced(self):
        # The line/total DOUBLE combos are not the line/total market.
        self.assertIn("_only:", pointsbet_nrl_align_key("Line/Total Doubles"))
        self.assertIn("_only:", pointsbet_nrl_align_key("Alternate Line/Total Double"))
        self.assertIn("_only:", tab_nrl_align_key("Line/Total Double $2"))

    def test_ladder_splitter_pairs_by_value(self):
        # A flat ladder splits into one 2-leg PropLine per value -- both handicap
        # directions and totals -- so no flat many-leg PropLine reaches the
        # verified key's arb detection.
        O = PropOutcome
        handicap = split_line_total_ladder([
            O("Canberra -14.5", 1.5), O("Wests Tigers +14.5", 2.5),
            O("Canberra -2.5", 1.8), O("Wests Tigers +2.5", 2.0),
            O("Wests Tigers -1.5", 1.9), O("Canberra +1.5", 1.9),  # opposite direction
        ])
        self.assertTrue(all(len(l.outcomes) == 2 for l in handicap))
        self.assertEqual(len(handicap), 3)
        totals = split_line_total_ladder([
            O("Over 64.5", 1.9), O("Under 64.5", 1.9), O("Over 50.5", 1.5), O("Under 50.5", 2.5),
        ])
        self.assertEqual(len(totals), 2)
        self.assertTrue(all(len(l.outcomes) == 2 for l in totals))

    def test_ladder_never_pairs_two_same_sign_favourites(self):
        # Regression: a symmetric pick-your-own quotes BOTH teams at -23.5 AND
        # +23.5. Two favourites (-23.5, -23.5) must NEVER end up in one PropLine
        # -- that fabricated a 348% "arb" live. Each -N pairs with the OTHER
        # team's +N only.
        O = PropOutcome
        rows = split_line_total_ladder([
            O("Gold Coast Titans -23.5", 9.5), O("St. George Dragons -23.5", 8.5),
            O("Gold Coast Titans +23.5", 1.06), O("St. George Dragons +23.5", 1.05),
        ])
        for line in rows:
            if len(line.outcomes) == 2:
                pts = [extract_point(o.label) for o in line.outcomes]
                self.assertLess(pts[0] * pts[1], 0, f"same-sign pair: {[o.label for o in line.outcomes]}")
                subs = {o.label.rsplit(" ", 1)[0] for o in line.outcomes}
                self.assertEqual(len(subs), 2, "a leg was paired with the same team")

    def test_split_ladder_clusters_with_main_line_no_flat_leg(self):
        # The alternate ladder's -14.5 pair clusters with a main Line's -14.5,
        # and every PropLine is 2-leg (the poison guard: a flat many-leg PropLine
        # would make build_outcome_rows drop the real line market).
        cs = ["Canberra", "Wests Tigers"]
        main = [PropLine([PropOutcome("Canberra -14.5", 1.9), PropOutcome("Wests Tigers +14.5", 1.9)])]
        alt = split_line_total_ladder([
            PropOutcome("Canberra -13.5", 2.0), PropOutcome("Wests Tigers +13.5", 1.8),
            PropOutcome("Canberra -14.5", 1.95), PropOutcome("Wests Tigers +14.5", 1.85),
        ])
        rows = build_outcome_rows({"sportsbet": main, "pointsbet": alt}, ["sportsbet", "pointsbet"], "nrl_line", canonical_subjects=cs)
        by = {r.label: sorted(r.prices.keys()) for r in rows}
        self.assertEqual(by.get("Canberra -14.5"), ["pointsbet", "sportsbet"])  # clustered across books


class TestLastTryscorer(unittest.TestCase):
    def test_whole_match_last_tryscorer_aligns(self):
        self.assertEqual(betr_nrl_align_key("Last Tryscorer"), "nrl_last_tryscorer")
        self.assertEqual(betright_nrl_align_key("Last Tryscorer"), "nrl_last_tryscorer")
        self.assertEqual(playup_nrl_align_key("Last Try Scorer"), "nrl_last_tryscorer")
        self.assertEqual(pointsbet_nrl_align_key("Last Tryscorer"), "nrl_last_tryscorer")
        self.assertEqual(sportsbet_nrl_align_key("Last Try"), "nrl_last_tryscorer")
        self.assertEqual(tab_nrl_align_key("Last Try Scorer"), "nrl_last_tryscorer")
        self.assertEqual(tradiebet_nrl_align_key("Last Tryscorer"), "nrl_last_tryscorer")
        self.assertFalse(is_verified_market("nrl_last_tryscorer"))

    def test_scoped_last_tryscorer_namespaced(self):
        for fn, name in (
            (playup_nrl_align_key, "Last Try Scorer Canberra Raiders"),
            (playup_nrl_align_key, "1st Half Last Try Scorer"),
            (sportsbet_nrl_align_key, "Last Try - Canberra Raiders"),
            (tab_nrl_align_key, "Last Home Tryscorer"),
        ):
            with self.subTest(name=name):
                self.assertNotEqual(fn(name), "nrl_last_tryscorer")
                self.assertIn("_only:", fn(name))


if __name__ == "__main__":
    unittest.main()

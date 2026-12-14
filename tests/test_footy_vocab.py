"""Shared AFL/NRL align-key vocabulary tests -- the sport-neutral half of the
rollout: that the new keys are registered, arb-verified, and routed through
the handicap/total label machinery, and that build_outcome_rows clusters and
arb-detects them the same way it does the MLB run line / total.

These are pure-logic (no network): they exercise props.py directly, the same
way test_arb / the MLB prop tests do.
"""
import unittest

from bookviewer.props import (
    PropCategory,
    PropLine,
    PropOutcome,
    _is_handicap_key,
    _is_total_key,
    build_outcome_rows,
    category_sort_key,
    is_verified_market,
    label_for,
    n_plus_over_label,
)

AFL_KEYS = [
    "afl_line",
    "afl_total_points",
    "afl_player_disposals",
    "afl_player_goals",
    "afl_player_marks",
    "afl_player_tackles",
    "afl_player_kicks",
    "afl_player_handballs",
    "afl_player_clearances",
    "afl_player_fantasy",
]
NRL_KEYS = [
    "nrl_line",
    "nrl_total_points",
    "nrl_team_total_points",
    "nrl_first_half_total_points",
    "nrl_second_half_total_points",
    "nrl_total_tries",
    "nrl_team_total_tries",
    "nrl_player_tries",
    "nrl_player_points",
    "nrl_player_tackles",
    "nrl_player_run_metres",
]


class TestVocabularyRegistered(unittest.TestCase):
    def test_every_new_key_has_a_friendly_label(self):
        for key in AFL_KEYS + NRL_KEYS:
            with self.subTest(key=key):
                # label_for returns the fallback only for unknown keys, so a
                # real label means the key is in _LABELS.
                self.assertNotEqual(label_for(key, fallback="__missing__"), "__missing__")

    def test_every_new_key_is_arb_verified(self):
        """Unlike tennis's scoreline keys, every AFL/NRL key is a plain
        two-way (or per-player two-way) proposition, so all must pass
        is_verified_market -- otherwise a real cross-bookie arb on them would
        never be flagged."""
        for key in AFL_KEYS + NRL_KEYS + ["match_winner"]:
            with self.subTest(key=key):
                self.assertTrue(is_verified_market(key))

    def test_new_keys_sort_stably(self):
        for key in AFL_KEYS + NRL_KEYS:
            with self.subTest(key=key):
                self.assertIsInstance(category_sort_key(key), tuple)


class TestSuffixMachinery(unittest.TestCase):
    def test_line_keys_are_handicaps(self):
        self.assertTrue(_is_handicap_key("afl_line"))
        self.assertTrue(_is_handicap_key("nrl_line"))

    def test_points_and_tries_totals_are_totals(self):
        for key in ("afl_total_points", "nrl_total_points", "nrl_team_total_points",
                    "nrl_total_tries", "nrl_team_total_tries", "nrl_first_half_total_points"):
            with self.subTest(key=key):
                self.assertTrue(_is_total_key(key))

    def test_namespaced_fallbacks_never_match_suffix_machinery(self):
        """A {bookie}_only: fallback carries a raw market name (spaces/caps),
        so it must never be read as a handicap or total -- otherwise its
        outcomes would be re-ordered/re-labelled as a verified line."""
        for raw in ("sportsbet_only:Pick Your Line", "sportsbet_only:Line",
                    "sportsbet_only:Total Match Points", "sportsbet_only:Alternative Total Tries"):
            with self.subTest(raw=raw):
                self.assertFalse(_is_handicap_key(raw))
                self.assertFalse(_is_total_key(raw))


class TestNPlusLabel(unittest.TestCase):
    def test_n_or_more_is_over_n_minus_half(self):
        self.assertEqual(n_plus_over_label("Ed Langdon", 20), "Ed Langdon Over 19.5")
        self.assertEqual(n_plus_over_label("Sam Walker", 6), "Sam Walker Over 5.5")
        self.assertEqual(n_plus_over_label("Bradman Best", 1), "Bradman Best Over 0.5")


def _line(*outcomes):
    return PropLine(outcomes=[PropOutcome(label=lbl, price=p) for lbl, p in outcomes])


class TestLineClustering(unittest.TestCase):
    def test_afl_line_pairs_opposite_sides_and_arbs(self):
        """Two bookies' Line markets: back the favourite -1.5 on one and the
        dog +1.5 on the other; juiced enough to be a real arb."""
        sb = _line(("Melbourne -1.5", 1.90), ("Geelong Cats +1.5", 1.90))
        tab = _line(("Melbourne -1.5", 2.10), ("Geelong Cats +1.5", 2.10))
        rows = build_outcome_rows(
            {"sportsbet": [sb], "tab": [tab]}, ["sportsbet", "tab"], "afl_line"
        )
        self.assertEqual(len(rows), 2)  # exactly the two complementary sides
        self.assertTrue(all(r.arb for r in rows))
        self.assertEqual({r.arb_tier for r in rows}, {"green"})

    def test_different_lines_do_not_cluster_or_arb(self):
        """A -1.5 line and a -2.5 line are different bets -- they must not
        pair, so no false arb can form across mismatched handicaps."""
        sb = _line(("Melbourne -1.5", 1.90), ("Geelong Cats +1.5", 1.90))
        tab = _line(("Melbourne -2.5", 2.50), ("Geelong Cats +2.5", 1.60))
        rows = build_outcome_rows(
            {"sportsbet": [sb], "tab": [tab]}, ["sportsbet", "tab"], "afl_line"
        )
        self.assertFalse(any(r.arb for r in rows))


class TestTotalClustering(unittest.TestCase):
    def test_over_under_same_line_arbs(self):
        sb = _line(("Over 45.5", 1.95), ("Under 45.5", 1.95))
        tab = _line(("Over 45.5", 2.05), ("Under 45.5", 2.05))
        rows = build_outcome_rows(
            {"sportsbet": [sb], "tab": [tab]}, ["sportsbet", "tab"], "nrl_total_points"
        )
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(r.arb for r in rows))

    def test_win_only_rung_can_arb_against_an_explicit_over_under_line(self):
        """The point of routing win-only "N+" ladders and explicit Over/Under
        lines through one key: a bookie pricing only the win-only Over side of
        a player's line can still arb against another bookie's Under, once the
        thresholds coincide. The verified 2-way is vouched for by the bookie
        that DID bundle Over+Under on one line."""
        # Bookie A: only the win-only Over rung (its own single-outcome line).
        a = PropLine(outcomes=[PropOutcome(label=n_plus_over_label("Tom Sparrow", 26), price=2.30)])
        # Bookie B: the explicit Over/Under pair at 25.5 (== 26+), one line.
        b = _line(("Tom Sparrow Over 25.5", 1.80), ("Tom Sparrow Under 25.5", 2.40))
        rows = build_outcome_rows(
            {"betr": [a], "sportsbet": [b]}, ["betr", "sportsbet"], "afl_player_disposals"
        )
        over = next(r for r in rows if "Over 25.5" in r.label)
        under = next(r for r in rows if "Under 25.5" in r.label)
        # Over: best of A(2.30)/B(1.80) = 2.30; Under only on B (2.40).
        # 1/2.30 + 1/2.40 = 0.4348 + 0.4167 = 0.8514 < 1 -> arb.
        self.assertTrue(over.arb)
        self.assertTrue(under.arb)

    def test_two_different_players_never_cluster(self):
        """Two players' Over rows at the same threshold must stay distinct --
        clustering keys on subject as well as (marker, point)."""
        sb = PropLine(outcomes=[
            PropOutcome(label="Tom Sparrow Over 19.5", price=1.9),
            PropOutcome(label="Ed Langdon Over 19.5", price=1.9),
        ])
        rows = build_outcome_rows({"sportsbet": [sb]}, ["sportsbet"], "afl_player_disposals")
        labels = {r.label for r in rows}
        self.assertIn("Tom Sparrow Over 19.5", labels)
        self.assertIn("Ed Langdon Over 19.5", labels)
        # And a bundle of two different players is NOT a verified 2-way market.
        self.assertFalse(any(r.arb for r in rows))


DISPLAY_ONLY_AFL_KEYS = ["afl_first_goal", "afl_last_goal",
                         "afl_margin_25", "afl_margin_40", "afl_margin_20band",
                         "afl_margin_10band", "afl_margin_exact"]


class TestDisplayOnlyKeys(unittest.TestCase):
    """First/last goalscorer and the coarse winning-margin cuts are aligned for
    side-by-side display but must NEVER be arb-verified (goalscorer player lists
    aren't exhaustive; margin draw-handling varies across books)."""

    def test_registered_but_not_arb_verified(self):
        for key in DISPLAY_ONLY_AFL_KEYS:
            with self.subTest(key=key):
                self.assertNotEqual(label_for(key, fallback="__missing__"), "__missing__")
                self.assertFalse(is_verified_market(key))

    def test_first_goalscorer_bare_names_cluster_but_dont_arb(self):
        # Two books' first-goalscorer markets (bare player names, some team-tagged)
        # cluster per player; even a 2-outcome book can't make it a verified market.
        a = _line(("Kysaiah Pickett", 6.0), ("Max Gawn", 8.0))
        b = _line(("Kysaiah Pickett (MEL)", 6.5), ("Max Gawn (Melbourne)", 7.5))
        rows = build_outcome_rows({"tab": [a], "ladbrokes": [b]}, ["tab", "ladbrokes"], "afl_first_goal")
        by = {r.label: r for r in rows}
        pickett = next(r for r in rows if "Pickett" in r.label)
        self.assertEqual(len(pickett.prices), 2)  # clustered across both books
        self.assertFalse(any(r.arb for r in rows))  # display-only, never arbed


class TestMarginNormalization(unittest.TestCase):
    def test_canonicalises_every_native_phrasing(self):
        from bookviewer.props import normalize_afl_margin_label as n
        self.assertEqual(n("Melbourne to win by 1-24"), "Melbourne 1-24")
        self.assertEqual(n("Geelong to win by 25 or more"), "Geelong 25+")
        self.assertEqual(n("Melbourne by 1-39"), "Melbourne 1-39")
        self.assertEqual(n("Melbourne Win By 40+"), "Melbourne 40+")
        self.assertEqual(n("Geelong Cats 1-24"), "Geelong Cats 1-24")  # already canonical
        self.assertEqual(n("Melbourne 60+"), "Melbourne 60+")
        self.assertEqual(n("Head To Head - Draw"), "Draw")
        self.assertEqual(n("Draw"), "Draw")

    def test_coarse_cut_bands_cluster_across_phrasings(self):
        # Three books spelling the 1-24/25+ cut differently must land on the same
        # four band rows + Draw. One book omits Draw (Crownbet's shape) -- its Draw
        # cell is simply absent, the row still forms from the others.
        lad = _line(("Melbourne to win by 1-24", 2.4), ("Melbourne to win by 25+", 3.0),
                    ("Geelong to win by 1-24", 2.5), ("Geelong to win by 25+", 3.1), ("Draw", 26.0))
        betr = _line(("Melbourne 1-24", 2.3), ("Melbourne 25+", 3.1),
                     ("Geelong Cats 1-24", 2.6), ("Geelong Cats 25+", 3.0), ("Draw", 27.0))
        crown = _line(("Melbourne 1-24", 2.35), ("Melbourne Win By 25+", 3.05),
                      ("Geelong 1-24", 2.55), ("Geelong Win By 25+", 3.05))  # no Draw
        rows = build_outcome_rows(
            {"ladbrokes": [lad], "betr": [betr], "crownbet": [crown]},
            ["ladbrokes", "betr", "crownbet"], "afl_margin_25")
        by_label = {r.label: r for r in rows}
        # Melbourne 1-24 clusters across all three books.
        mel_low = next(r for r in rows if r.label == "Melbourne 1-24")
        self.assertEqual(set(mel_low.prices), {"ladbrokes", "betr", "crownbet"})
        # The two Melbourne bands stay distinct (1-24 vs 25+).
        self.assertIn("Melbourne 25+", by_label)
        self.assertNotEqual(mel_low.prices, by_label["Melbourne 25+"].prices)
        # Draw only on the two books that priced it.
        draw = next(r for r in rows if r.label == "Draw")
        self.assertEqual(set(draw.prices), {"ladbrokes", "betr"})
        # Display-only: no arb flagged even though the bands are MECE.
        self.assertFalse(any(r.arb for r in rows))

    def test_different_teams_never_cluster(self):
        rows = build_outcome_rows(
            {"a": [_line(("Melbourne 1-24", 2.0), ("Geelong 1-24", 2.0))]},
            ["a"], "afl_margin_25")
        self.assertEqual(len({r.label for r in rows}), 2)

    def test_per_point_exact_margin_clusters_across_phrasings(self):
        # Ladbrokes "to win by 30" and Sportsbet "by 30" land on the same row.
        lad = _line(("Melbourne to win by 30", 21.0), ("Melbourne to win by 31", 22.0), ("Draw", 26.0))
        sb = _line(("Melbourne by 30", 20.0), ("Melbourne by 31", 23.0), ("Draw", 27.0))
        rows = build_outcome_rows({"ladbrokes": [lad], "sportsbet": [sb]},
                                  ["ladbrokes", "sportsbet"], "afl_margin_exact")
        by30 = next(r for r in rows if r.label == "Melbourne 30")
        self.assertEqual(set(by30.prices), {"ladbrokes", "sportsbet"})
        self.assertTrue(any(r.label == "Melbourne 31" for r in rows))  # distinct point
        self.assertFalse(any(r.arb for r in rows))  # display-only


class TestTotalGoals(unittest.TestCase):
    """Whole-match/per-team Total GOALS O/U is a clean two-way total, so unlike
    the goalscorer/margin keys it IS arb-verified (clusters + arbs like
    afl_total_points)."""

    def test_registered_and_arb_verified_and_is_total(self):
        for key in ("afl_total_goals", "afl_team_total_goals"):
            with self.subTest(key=key):
                self.assertNotEqual(label_for(key, fallback="__x__"), "__x__")
                self.assertTrue(is_verified_market(key))
                self.assertTrue(_is_total_key(key))

    def test_over_under_clusters_and_arbs(self):
        # Best Over 2.10 (sb), best Under 2.10 (tab): 1/2.10+1/2.10=0.952<1 -> arb.
        a = _line(("Over 27.5", 2.10), ("Under 27.5", 1.75))
        b = _line(("Over 27.5", 1.75), ("Under 27.5", 2.10))
        rows = build_outcome_rows({"sportsbet": [a], "tab": [b]}, ["sportsbet", "tab"], "afl_total_goals")
        self.assertTrue(all(set(r.prices) == {"sportsbet", "tab"} for r in rows))
        self.assertTrue(all(r.arb for r in rows))

    def test_team_totals_cluster_per_team(self):
        t1 = _line(("Melbourne Over 14.5", 1.9), ("Melbourne Under 14.5", 1.9),
                   ("Geelong Cats Over 12.5", 1.9), ("Geelong Cats Under 12.5", 1.9))
        t2 = _line(("Melbourne Over 14.5", 1.95), ("Geelong Over 12.5", 1.9))  # "Geelong" bridges "Geelong Cats"
        rows = build_outcome_rows({"sportsbet": [t1], "ladbrokes": [t2]},
                                  ["sportsbet", "ladbrokes"], "afl_team_total_goals")
        mel_over = next(r for r in rows if r.label == "Melbourne Over 14.5")
        gee_over = next(r for r in rows if "Over 12.5" in r.label)
        self.assertEqual(set(mel_over.prices), {"sportsbet", "ladbrokes"})
        self.assertEqual(set(gee_over.prices), {"sportsbet", "ladbrokes"})


if __name__ == "__main__":
    unittest.main()

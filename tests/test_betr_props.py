"""Regression tests for betr_align_key -- Betr tags each market with a fixed
EventClass enum string, so the key is a direct table lookup (plus a couple
of substring rules for the per-player total markets). Values below are real
EventClass strings captured live (see docs/betr.txt / conversation history)."""
import unittest

from bookviewer.props import betr_align_key


class TestBetrAlignKey(unittest.TestCase):
    def test_match_and_set_markets(self):
        self.assertEqual(betr_align_key("Match Result"), "match_winner")
        self.assertEqual(betr_align_key("First Set Winner"), "set1_winner")
        self.assertEqual(betr_align_key("Second Set Winner"), "set2_winner")

    def test_first_set_correct_score_aligned(self):
        """Per-player scoreline market (outcomes "Daniel Merida 6-3") --
        aligns across bookies with Ladbrokes' "Set 1 Correct Score",
        Sportsbet's "Correct Score 1st Set" and TAB's "Set Correct Score"."""
        self.assertEqual(betr_align_key("First Set Correct Score"), "set1_correct_score")
        self.assertEqual(betr_align_key("Second Set Correct Score"), "set2_correct_score")

    def test_parenthesized_combo_variant_stays_unaligned(self):
        """Betr also exposes a combo scoreline market whose EventClass tacks
        the matchup on in parens -- an exact-string mismatch with the plain
        per-player market, so it correctly stays namespaced rather than
        being pulled into set1_correct_score."""
        self.assertEqual(
            betr_align_key("First Set Correct Score (Daniel Merida v Damir Dzumhur)"),
            "betr_only:First Set Correct Score (Daniel Merida v Damir Dzumhur)",
        )

    def test_set_betting_maps_to_shared_scoreline_key(self):
        """"Set Betting" ("Antonia Ruzic 2-0") is the whole-match set scoreline
        every book offers -- aligns with Betfair/TAB/Sportsbet/Ladbrokes/Kalshi."""
        self.assertEqual(betr_align_key("Set Betting"), "match_set_betting")

    def test_unmapped_market_falls_back_to_namespaced_key(self):
        self.assertEqual(betr_align_key("Winning Margin"), "betr_only:Winning Margin")


if __name__ == "__main__":
    unittest.main()

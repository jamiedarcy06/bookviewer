"""Regression tests for ladbrokes_align_key and the sign/label helpers in
bookviewer/bookies/ladbrokes.py -- Ladbrokes embeds the market category
(and, for set-scoped markets, the set number) directly in the market
`name` string, much like Sportsbet, but with its own vocabulary and one
extra wrinkle: a per-player, per-set total ("Andrea Pellegrino Set 3 Total
Games 4.5") would otherwise false-match the generic whole-match
"<player> Total Games <n>" pattern. Every market name below is verified
live (see docs/ladbrokes.txt) -- not invented."""
import unittest

from bookviewer.bookies.ladbrokes import (
    _PLAYER_TOTAL_GAMES_NAME_RE,
    _sets_count_labels,
    _signed_handicap_label,
)
from bookviewer.props import ladbrokes_align_key


class TestLadbrokesAlignKey(unittest.TestCase):
    def test_match_winner(self):
        self.assertEqual(ladbrokes_align_key("Match Betting"), "match_winner")

    def test_match_set_handicap(self):
        self.assertEqual(ladbrokes_align_key("Set Handicap"), "match_set_handicap")

    def test_match_games_handicap(self):
        self.assertEqual(ladbrokes_align_key("Games Handicap"), "match_games_handicap")

    def test_match_total_sets(self):
        self.assertEqual(ladbrokes_align_key("Total Sets"), "match_total_sets")

    def test_match_total_games(self):
        self.assertEqual(ladbrokes_align_key("Total Games 21.5"), "match_total_games")

    def test_player_games_won(self):
        self.assertEqual(ladbrokes_align_key("Maria Sakkari Total Games 11.5"), "player_games_won")
        self.assertEqual(ladbrokes_align_key("Barbora Krejcikova Total Games 12.5"), "player_games_won")

    def test_set_winner(self):
        self.assertEqual(ladbrokes_align_key("Set 1 Result"), "set1_winner")
        self.assertEqual(ladbrokes_align_key("Set 2 Result"), "set2_winner")

    def test_set_games_handicap(self):
        self.assertEqual(ladbrokes_align_key("Set 3 Handicap"), "set3_games_handicap")

    def test_set_total_games(self):
        self.assertEqual(ladbrokes_align_key("Set 1 Total Games 8.5"), "set1_total_games")
        self.assertEqual(ladbrokes_align_key("Set 3 Total Games 9.5"), "set3_total_games")

    def test_set_total_games_bare_bucket_not_aligned(self):
        """"Set 1 Total Games" with no trailing number is a 3-way bucket
        ("6-8 Games"/"9-10 games"/"11 or more games"), not an Over/Under
        line -- must not collide with the numbered "Set 1 Total Games 8.5"
        form above."""
        self.assertEqual(
            ladbrokes_align_key("Set 1 Total Games"), "ladbrokes_only:Set 1 Total Games"
        )

    def test_per_player_per_set_total_games_not_aligned(self):
        """Observed live on an in-play match -- must not false-match the
        whole-match player_games_won pattern just because it also ends in
        "Total Games <n>"."""
        self.assertEqual(
            ladbrokes_align_key("Andrea Pellegrino Set 3 Total Games 4.5"),
            "ladbrokes_only:Andrea Pellegrino Set 3 Total Games 4.5",
        )

    def test_set_correct_score_aligned(self):
        """Per-player scoreline market ("Barbora Krejcikova 6-4") -- aligns
        across bookies with Sportsbet's "Correct Score 1st Set", Betr's
        "First Set Correct Score" and TAB's "Set Correct Score"."""
        self.assertEqual(ladbrokes_align_key("Set 1 Correct Score"), "set1_correct_score")
        self.assertEqual(ladbrokes_align_key("Set 3 Correct Score"), "set3_correct_score")

    def test_score_after_games_aligned(self):
        """Per-set "score after N games" scoreline checkpoint ("Ayla Aksu 4-2")
        -- aligns across bookies with Palmerbet/Sportsbet "1st Set Score after 6
        games" and PlayUp "Set 1 Score after 6 Games". Set and games-played both
        in the key so after-2/4/6 never collapse together."""
        self.assertEqual(ladbrokes_align_key("Set 1 score after 6 games"), "set1_score_after_6")
        self.assertEqual(ladbrokes_align_key("Set 1 score after 2 games"), "set1_score_after_2")
        self.assertEqual(ladbrokes_align_key("Set 2 score after 4 games"), "set2_score_after_4")

    def test_other_set_scoped_markets_not_aligned(self):
        self.assertEqual(ladbrokes_align_key("Set 1 Tie Break"), "ladbrokes_only:Set 1 Tie Break")
        self.assertEqual(
            ladbrokes_align_key("Set 3 Game 10 Winner"), "ladbrokes_only:Set 3 Game 10 Winner"
        )

    def test_set_betting_maps_to_shared_scoreline_key(self):
        self.assertEqual(ladbrokes_align_key("Set Betting"), "match_set_betting")

    def test_unmapped_market_falls_back_to_namespaced_key(self):
        self.assertEqual(ladbrokes_align_key("Set 1 Tie Break"), "ladbrokes_only:Set 1 Tie Break")
        self.assertEqual(
            ladbrokes_align_key("Barbora Krejcikova to win a set"),
            "ladbrokes_only:Barbora Krejcikova to win a set",
        )


class TestPlayerTotalGamesNameRegex(unittest.TestCase):
    def test_extracts_player_name(self):
        match = _PLAYER_TOTAL_GAMES_NAME_RE.match("Maria Sakkari Total Games 11.5")
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), "Maria Sakkari")

    def test_does_not_match_set_scoped_form(self):
        """Callers must check the per-set exclusion (see
        ladbrokes_align_key) before this regex, since it would otherwise
        happily match "Andrea Pellegrino Set 3" as the "player" name."""
        match = _PLAYER_TOTAL_GAMES_NAME_RE.match("Andrea Pellegrino Set 3 Total Games 4.5")
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), "Andrea Pellegrino Set 3")


class TestSignedHandicapLabel(unittest.TestCase):
    """See docs/ladbrokes.txt section 5 -- HOME's own signed line is the
    market's `handicap` field negated; AWAY's is the field as-is. Verified
    live against two matches' odds direction, not assumed from the field
    name."""

    def test_home_gets_negated_field(self):
        self.assertEqual(_signed_handicap_label("Barbora Krejcikova", "HOME", -1.5), "Barbora Krejcikova +1.5")
        self.assertEqual(_signed_handicap_label("Barbora Krejcikova", "HOME", 1.5), "Barbora Krejcikova -1.5")

    def test_away_gets_field_as_is(self):
        self.assertEqual(_signed_handicap_label("Maria Sakkari", "AWAY", -1.5), "Maria Sakkari -1.5")
        self.assertEqual(_signed_handicap_label("Maria Sakkari", "AWAY", 1.5), "Maria Sakkari +1.5")


class TestSetsCountLabels(unittest.TestCase):
    def test_translates_bo3_pair_to_over_under_threshold(self):
        entrants = {
            "a": {"name": "2 Sets"},
            "b": {"name": "3 sets"},
        }
        self.assertEqual(
            _sets_count_labels(["a", "b"], entrants),
            {"a": "Under 2.5", "b": "Over 2.5"},
        )

    def test_refuses_to_guess_when_shape_is_not_a_clean_pair(self):
        """A hypothetical 3-way Bo5 shape (never observed live -- see
        docs/ladbrokes.txt) must not be force-fitted into one Over/Under
        line."""
        entrants = {
            "a": {"name": "3 Sets"},
            "b": {"name": "4 Sets"},
            "c": {"name": "5 sets"},
        }
        self.assertIsNone(_sets_count_labels(["a", "b", "c"], entrants))

    def test_refuses_to_guess_on_unrecognised_entrant_name(self):
        entrants = {"a": {"name": "2 Sets"}, "b": {"name": "Draw"}}
        self.assertIsNone(_sets_count_labels(["a", "b"], entrants))


if __name__ == "__main__":
    unittest.main()

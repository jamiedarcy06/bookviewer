"""Regression tests for TAB's "Player Total Games Over/Under" proposition
labels -- see bookviewer/bookies/tab.py for the full story. TAB's own
proposition text for this one market uses a short code that's neither the
full display name used everywhere else ("Daniel Merida Aguilar") nor even
a *consistent* abbreviation of it: "AguilarD" keeps the surname whole,
"KrneevaA" drops a vowel out of "Korneeva". Both cases below are real
values captured live (see docs/tab.txt / conversation history), not
invented."""
import unittest

from bookviewer.bookies.tab import _attribute_player_total_games
from bookviewer.props import tab_align_key


class TestAttributePlayerTotalGames(unittest.TestCase):
    def test_surname_kept_whole_glued_to_initial(self):
        contestants = [{"name": "Aguilar D", "position": "HOME"}, {"name": "Dzumhur", "position": "AWAY"}]
        self.assertEqual(
            _attribute_player_total_games("AguilarD Over 12.5 Games", contestants),
            "Aguilar D Over 12.5 Games",
        )

    def test_vowel_dropped_surname_recovered_via_contestants(self):
        """"Krneeva" (proposition text) vs "Korneeva" (real surname) --
        recovering this by parsing the proposition text alone isn't
        possible, which is why the fix keys off `contestants` instead."""
        contestants = [{"name": "Sakkari", "position": "HOME"}, {"name": "Korneeva A", "position": "AWAY"}]
        self.assertEqual(
            _attribute_player_total_games("KrneevaA Over 11.5 Games", contestants),
            "Korneeva A Over 11.5 Games",
        )

    def test_unambiguous_surname_only_left_alone(self):
        contestants = [{"name": "Sakkari", "position": "HOME"}, {"name": "Korneeva A", "position": "AWAY"}]
        self.assertEqual(
            _attribute_player_total_games("Sakkari Over 12.5 Games", contestants),
            "Sakkari Over 12.5 Games",
        )

    def test_already_spaced_form_left_alone(self):
        contestants = [{"name": "Rublev A", "position": "HOME"}, {"name": "Tabilo A", "position": "AWAY"}]
        self.assertEqual(
            _attribute_player_total_games("Rublev A Over 15.5 Games", contestants),
            "Rublev A Over 15.5 Games",
        )

    def test_shared_first_letter_bails_out_rather_than_guess(self):
        """If both contestants' surnames start with the same letter, the
        one-letter signal can't disambiguate -- refuse to guess (leave the
        raw, unmatched label) rather than risk attributing the market to
        the wrong player, same precedent as matching.py's ambiguous
        handling."""
        contestants = [{"name": "Sinner", "position": "HOME"}, {"name": "Shapovalov D", "position": "AWAY"}]
        self.assertEqual(
            _attribute_player_total_games("SinnerJ Over 20.5 Games", contestants),
            "SinnerJ Over 20.5 Games",
        )

    def test_no_over_under_marker_left_alone(self):
        self.assertEqual(_attribute_player_total_games("Handicap Draw", []), "Handicap Draw")


class TestTabAlignKey(unittest.TestCase):
    """tab_align_key -- the set number lives only in the internal market
    `name` (a bare "S{n}" token). All names below are real values captured
    live (see docs/tab.txt)."""

    def test_set_correct_score_intentionally_not_aligned(self):
        """Unlike Betr/Ladbrokes/Sportsbet, TAB's per-player scoreline market
        is deliberately left namespaced -- its "Surname Initial" outcome
        labels ("Aguilar D 6-4") can't cluster with the other bookies'
        "Given Surname" form AND the lone initial would wrongly merge that
        player's rows into a same-first-letter opponent (see the comment in
        props.tab_align_key). Left as tab_only so its rows still render
        intact under their own header."""
        self.assertEqual(
            tab_align_key("Set Correct Score", "ATP Umg AguilarD-Dzumhur SetScore Set1"),
            "tab_only:Set Correct Score",
        )

    def test_correct_score_sibling_markets_also_unaligned(self):
        """TAB's grouped, combo, and next-game correct-score markets are
        different outcome spaces again -- each its own betOption, none
        aligned."""
        self.assertEqual(
            tab_align_key("Grouped Set Correct Score", "ATP Umg AgD-Dzm GrpSetCS Set1"),
            "tab_only:Grouped Set Correct Score",
        )
        self.assertEqual(
            tab_align_key("Head To Head/First Set Correct Score", "ATP Umg AgrD-Dzmr H2H1SCS"),
            "tab_only:Head To Head/First Set Correct Score",
        )
        self.assertEqual(
            tab_align_key("Next Game Correct Score", "ATP Bst Rublev A-Tabilo A NxGmCS S1 G4"),
            "tab_only:Next Game Correct Score",
        )

    def test_bare_set_markets_still_align(self):
        """Regression guard: the set markets that DO align key off the bare
        "S{n}" token in the name."""
        self.assertEqual(tab_align_key("Set Winner", "ATP Umg AgrD-Dzmr S1 SetWnr"), "set1_winner")
        self.assertEqual(
            tab_align_key("Set Total Games Over/Under", "ATP Umg AgrD-Dzmr S1 SetTGOU 10.5"),
            "set1_total_games",
        )

    def test_ordinal_set_winner_spelling_aligns(self):
        """TAB ships the per-set winner under two betOption spellings, and this
        one carries the set number *itself* -- its `name` has no "S{n}" token to
        find ("TFM Bli Kwsi-Tgci 1stSetWn"). Reported live on Kawahashi v
        Taguchi, where TAB's first-set winner sat alone under a tab_only: key
        while nine other bookies priced the same market."""
        self.assertEqual(tab_align_key("1st Set Winner", "TFM Bli Kwsi-Tgci 1stSetWn"), "set1_winner")
        self.assertEqual(tab_align_key("2nd Set Winner", "TFM Bli Kwsi-Tgci 2ndSetWn"), "set2_winner")

    def test_set_scoped_markets_without_a_set_number_stay_unaligned(self):
        """"Next Set Winner" names no particular set, so it cannot be aligned
        to any set{n}_winner -- it must stay namespaced rather than be guessed
        onto set 1."""
        self.assertEqual(
            tab_align_key("Next Set Winner", "ATP Umg AgrD-Dzmr NxtSetWnr"), "tab_only:Next Set Winner"
        )


if __name__ == "__main__":
    unittest.main()

"""Regression tests for sportsbet_align_key -- Sportsbet embeds the market
category (and, for set-level markets, the set number) directly in the
market `name` string rather than exposing separate type/period fields the
way Pinnacle does or a small fixed enum the way Betr does, so the key has
to be parsed out of real observed name strings. Every case below is a name
verified live against a real match's full market-grouping sweep (see
docs/sportsbet.txt) -- not invented."""
import unittest

from bookviewer.bookies.sportsbet import _PLAYER_TOTAL_GAMES_NAME_RE, _translate_sets_counts
from bookviewer.props import PropOutcome, sportsbet_align_key


class TestSportsbetAlignKey(unittest.TestCase):
    def test_match_winner(self):
        self.assertEqual(sportsbet_align_key("Match Betting"), "match_winner")

    def test_set1_winner_uses_its_own_distinct_name(self):
        """Sportsbet names set 1's winner market "To Win 1st Set", not "Set
        1 Winner" like every later set -- an inconsistency in Sportsbet's
        own naming, not a bug in the parser."""
        self.assertEqual(sportsbet_align_key("To Win 1st Set"), "set1_winner")

    def test_later_set_winner(self):
        self.assertEqual(sportsbet_align_key("Set 2 Winner"), "set2_winner")

    def test_set_total_games(self):
        self.assertEqual(sportsbet_align_key("Set 1 Total Games Over/Under 9.5"), "set1_total_games")

    def test_set_games_handicap(self):
        self.assertEqual(sportsbet_align_key("Set 1 Game Handicap -1.5"), "set1_games_handicap")

    def test_match_set_handicap(self):
        self.assertEqual(sportsbet_align_key("Alternative Set Handicap 1.5"), "match_set_handicap")

    def test_match_total_sets(self):
        self.assertEqual(sportsbet_align_key("Total Sets 2.5"), "match_total_sets")
        self.assertEqual(sportsbet_align_key("Total Sets"), "match_total_sets")

    def test_match_games_handicap(self):
        self.assertEqual(sportsbet_align_key("Game Handicap -3.5"), "match_games_handicap")
        self.assertEqual(sportsbet_align_key("Alternative Game Handicap 1 -4.5"), "match_games_handicap")

    def test_match_total_games(self):
        self.assertEqual(sportsbet_align_key("Total Match Games 21.5"), "match_total_games")
        self.assertEqual(sportsbet_align_key("Alternative Total Games 5 18.5"), "match_total_games")

    def test_bare_match_total_games_name_aligns(self):
        """A minority of events name the whole-match games total "Match
        Total Games" (no line in the name -- its selections carry it) rather
        than "Total Match Games". Missing this spelling left Sportsbet's
        Total Games alone under a sportsbet_only: key on Mazzola v Spiteri
        while six other bookies priced the same market."""
        self.assertEqual(sportsbet_align_key("Match Total Games"), "match_total_games")

    def test_three_way_markets_never_share_a_two_way_align_key(self):
        """Sportsbet's 3-way siblings carve the exact-line result out into
        their own third leg, so their legs mean something different from the
        identically-labelled 2-way ones: 3-way "Over 20" excludes a 20-game
        match, 2-way "Over 20" doesn't. Betfair quotes integer lines on its
        own totals ladder, so aligning these put two different bets in one
        row live (Muller v Navone) -- they stay namespaced, which also keeps
        is_verified_market from arbing them."""
        self.assertEqual(
            sportsbet_align_key("Total Match Games 3-Way 22"), "sportsbet_only:Total Match Games 3-Way"
        )
        self.assertEqual(sportsbet_align_key("Game Handicap 3-Way"), "sportsbet_only:Game Handicap 3-Way")
        self.assertEqual(
            sportsbet_align_key("Set 2 Total Games 3 Way"), "sportsbet_only:Set 2 Total Games 3 Way"
        )
        self.assertEqual(
            sportsbet_align_key("Set 2 Game Handicap 3 Way -2"), "sportsbet_only:Set 2 Game Handicap 3 Way"
        )

    def test_three_way_ladder_rungs_share_one_category(self):
        """The namespaced key stops at the 3-way token so a whole ladder
        gathers under one category instead of fragmenting into one category
        per line."""
        self.assertEqual(
            sportsbet_align_key("Total Match Games 3-Way 19"),
            sportsbet_align_key("Total Match Games 3-Way 23"),
        )

    def test_player_games_won_distinguished_from_match_total_games(self):
        """A per-player total ("Daniel Merida Total Games 12.5") must not
        collide with the match-wide "Total Match Games"/"Alternative Total
        Games" markets -- those are checked first precisely so this general
        "<name> Total Games <n>" pattern only catches what's left over."""
        self.assertEqual(sportsbet_align_key("Daniel Merida Total Games 12.5"), "player_games_won")
        self.assertEqual(sportsbet_align_key("Damir Dzumhur Total Games 11.5"), "player_games_won")

    def test_player_total_games_name_extracted_from_market_name(self):
        """Sportsbet's per-player Total Games *selections* are just "Over
        12.5"/"Under 12.5" -- no player identity at all, unlike every other
        bookie. The market's own name is the only place the player shows
        up ("Daniel Merida Total Games 12.5"), and it has to be re-attached
        to the outcome label (see sportsbet.py's ingest()) or these rows
        can never align with anyone else's."""
        match = _PLAYER_TOTAL_GAMES_NAME_RE.match("Daniel Merida Total Games 12.5")
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), "Daniel Merida")
        match = _PLAYER_TOTAL_GAMES_NAME_RE.match("Damir Dzumhur Total Games 11.5")
        self.assertEqual(match.group(1), "Damir Dzumhur")

    def test_set_correct_score_per_player(self):
        """The per-player scoreline market ("Correct Score 1st Set", outcomes
        like "Daniel Merida 6-4") aligns across bookies -- Betr calls it
        "First Set Correct Score", Ladbrokes "Set 1 Correct Score", TAB "Set
        Correct Score" -- so they must all resolve to the same key."""
        self.assertEqual(sportsbet_align_key("Correct Score 1st Set"), "set1_correct_score")
        self.assertEqual(sportsbet_align_key("Correct Score 2nd Set"), "set2_correct_score")

    def test_reversed_correct_score_spelling_also_aligns(self):
        """Sportsbet names the same market the other way round on some events
        ("Set 1 Correct Score", outcomes "Sofya Lansere 6-0"). The two spellings
        are mutually exclusive per match, so this can't double up a category."""
        self.assertEqual(sportsbet_align_key("Set 1 Correct Score"), "set1_correct_score")
        self.assertEqual(sportsbet_align_key("Set 3 Correct Score"), "set3_correct_score")

    def test_correct_score_sibling_markets_stay_unaligned(self):
        """Sportsbet's other set-1 scoreline markets are different outcome
        spaces (7 "any player" scorelines, or 3 grouped ranges) and must NOT
        be pulled into the per-player set1_correct_score key -- lining them
        up would silently compare non-equivalent markets."""
        self.assertEqual(
            sportsbet_align_key("Set 1 Correct Score Any Player"),
            "sportsbet_only:Set 1 Correct Score Any Player",
        )
        self.assertEqual(
            sportsbet_align_key("Set 1 Correct Score Groups Any Player"),
            "sportsbet_only:Set 1 Correct Score Groups Any Player",
        )

    def test_unmapped_market_falls_back_to_namespaced_key(self):
        self.assertEqual(sportsbet_align_key("BYO Sportsbet - Featured"), "sportsbet_only:BYO Sportsbet - Featured")

    def test_set_betting_maps_but_its_lookalike_siblings_do_not(self):
        """"Set Betting" ("Mayar Sherif 2-0") is the shared whole-match set
        scoreline. The match is deliberately exact: Sportsbet's "1st Set Score
        after N games" markets also carry "2-0"-shaped outcomes but are a
        completely different proposition -- they map to their own per-checkpoint
        score-after key, never to match_set_betting."""
        self.assertEqual(sportsbet_align_key("Set Betting"), "match_set_betting")
        self.assertEqual(sportsbet_align_key("1st Set Score after 2 games"), "set1_score_after_2")

    def test_score_after_games_checkpoints(self):
        """The per-set "score after N games" scoreline checkpoint: the set and
        the games-played number both go into the key so after-2/4/6 never
        collapse together (a 4-2 can't happen after 2 games). Aligned for
        side-by-side display with Ladbrokes/Palmerbet/PlayUp; not arb-verified."""
        self.assertEqual(sportsbet_align_key("1st Set Score after 6 games"), "set1_score_after_6")
        self.assertEqual(sportsbet_align_key("2nd Set Score after 4 games"), "set2_score_after_4")
        # The grouped "Double Chance" sibling is a different outcome space and
        # must NOT be pulled into the score-after key.
        self.assertEqual(
            sportsbet_align_key("1st Set Score Double Chance"),
            "sportsbet_only:1st Set Score Double Chance",
        )


class TestSportsbetSetsCountTranslation(unittest.TestCase):
    """Sportsbet prices its whole-match set total under two names with two
    selection shapes: "Total Sets 2.5" already quotes "Over 2.5"/"Under 2.5",
    while the bare "Total Sets" quotes exhaustive counts ("2 Sets"/"3 Sets").
    Untranslated, the second shape's rows sat alone while every other bookie's
    Over/Under 2.5 lined up without it (seen live on Mazzola v Spiteri)."""

    @staticmethod
    def _outcomes(*labels):
        return [PropOutcome(label=label, price=2.0) for label in labels]

    def test_counts_translated_to_threshold(self):
        outcomes, align_key = _translate_sets_counts(
            self._outcomes("2 Sets", "3 Sets"), "match_total_sets", "Total Sets"
        )
        self.assertEqual([o.label for o in outcomes], ["Under 2.5", "Over 2.5"])
        self.assertEqual(align_key, "match_total_sets")

    def test_translated_outcomes_keep_their_prices(self):
        priced = [PropOutcome(label="2 Sets", price=1.36), PropOutcome(label="3 Sets", price=2.80)]
        outcomes, _ = _translate_sets_counts(priced, "match_total_sets", "Total Sets")
        self.assertEqual([o.price for o in outcomes], [1.36, 2.80])

    def test_over_under_selections_pass_through_untouched(self):
        """The "Total Sets 2.5" spelling needs no translation and must not be
        pushed to a namespaced key just because it isn't count-shaped."""
        given = self._outcomes("Over 2.5", "Under 2.5")
        outcomes, align_key = _translate_sets_counts(given, "match_total_sets", "Total Sets 2.5")
        self.assertEqual([o.label for o in outcomes], ["Over 2.5", "Under 2.5"])
        self.assertEqual(align_key, "match_total_sets")

    def test_untranslatable_count_shape_is_namespaced_not_guessed(self):
        """Counts that aren't two-differing-by-one can't be reduced to one
        Over/Under line -- better unaligned than lined up wrongly."""
        for labels in (("2 Sets", "3 Sets", "4 Sets"), ("3 Sets", "5 Sets"), ("2 Sets",)):
            with self.subTest(labels=labels):
                outcomes, align_key = _translate_sets_counts(
                    self._outcomes(*labels), "match_total_sets", "Total Sets"
                )
                self.assertEqual([o.label for o in outcomes], list(labels))
                self.assertEqual(align_key, "sportsbet_only:Total Sets")

    def test_best_of_five_counts_translate_to_their_own_threshold(self):
        outcomes, align_key = _translate_sets_counts(
            self._outcomes("4 Sets", "5 Sets"), "match_total_sets", "Total Sets"
        )
        self.assertEqual([o.label for o in outcomes], ["Under 4.5", "Over 4.5"])
        self.assertEqual(align_key, "match_total_sets")


if __name__ == "__main__":
    unittest.main()

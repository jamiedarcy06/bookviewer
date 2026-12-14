"""Regression tests for pointsbet_align_key plus the two pieces of
bookies/pointsbet.py that reshape PointsBet's payload before the shared
machinery sees it: the surname-first name flip and the market-into-lines
split.

Every string below is a real value captured live off api.au.pointsbet.com --
including the pairs that differ only because PointsBet resells two upstream
feeds with different market vocabularies (see docs/pointsbet.txt).
"""
import unittest

from bookviewer.bookies.pointsbet import _display_name, _split_lines, _to_normalized
from bookviewer.props import pointsbet_align_key


def _outcome(name: str, points: float = 0.0, price: float = 1.9) -> dict:
    return {"name": name, "points": points, "price": price}


class TestPointsbetAlignKey(unittest.TestCase):
    def test_match_level_markets(self):
        self.assertEqual(pointsbet_align_key("Match Result", "Match Result"), "match_winner")
        self.assertEqual(pointsbet_align_key("Set Betting", "Set Betting"), "match_set_betting")
        self.assertEqual(pointsbet_align_key("Total Sets Over/Under", "Total Sets Over/Under"), "match_total_sets")

    def test_both_feeds_wording_for_the_same_market(self):
        """The whole-match handicaps arrive under a different eventClass, and a
        different eventName, depending on which upstream feed priced the event --
        both must land on the same shared key or the two halves of PointsBet's
        own schedule would compare against different bookies."""
        self.assertEqual(pointsbet_align_key("Sets Handicap", "Sets Handicap"), "match_set_handicap")
        self.assertEqual(pointsbet_align_key("Set Handicap", "Set Handicap"), "match_set_handicap")
        self.assertEqual(pointsbet_align_key("Games Handicap", "Handicap Games"), "match_games_handicap")
        self.assertEqual(pointsbet_align_key("Games Handicap", "Games Handicap"), "match_games_handicap")
        self.assertEqual(pointsbet_align_key("Total Games", "Total Games Over/Under"), "match_total_games")
        self.assertEqual(pointsbet_align_key("Total Games", "Total Games"), "match_total_games")

    def test_set_number_read_from_event_name_on_both_feeds(self):
        """One feed templates the set number out of eventClass entirely ("Set X
        Winner") and one spells it into both fields -- eventName is the only
        field carrying a real set number on both, so that's what's parsed."""
        self.assertEqual(pointsbet_align_key("Set X Winner", "Set 1 Winner"), "set1_winner")
        self.assertEqual(pointsbet_align_key("Set X Winner", "Set 2 Winner"), "set2_winner")
        self.assertEqual(pointsbet_align_key("1st Set Winner", "1st Set Winner"), "set1_winner")
        self.assertEqual(pointsbet_align_key("2nd Set Winner", "2nd Set Winner"), "set2_winner")
        self.assertEqual(pointsbet_align_key("Set X Total Games", "Set 1 Total Games"), "set1_total_games")
        self.assertEqual(pointsbet_align_key("1st Set Total Games", "1st Set Total Games"), "set1_total_games")
        self.assertEqual(pointsbet_align_key("Set X Game Handicap", "Set 1 Game Handicap"), "set1_games_handicap")

    def test_set_correct_score_spelled_three_ways(self):
        self.assertEqual(pointsbet_align_key("Set X Correct Score", "Set 1 Correct Score"), "set1_correct_score")
        self.assertEqual(
            pointsbet_align_key("First Set Correct Score", "First Set Correct Score"), "set1_correct_score"
        )
        self.assertEqual(
            pointsbet_align_key("Second Set Correct Score", "Second Set Correct Score"), "set2_correct_score"
        )

    def test_player_total_games_maps_regardless_of_which_player(self):
        self.assertEqual(
            pointsbet_align_key("Player A Total Games", "Vit Kopriva Match Total Games"), "player_games_won"
        )
        self.assertEqual(
            pointsbet_align_key("Player B Total Games", "Ignacio Buse Match Total Games"), "player_games_won"
        )

    def test_to_win_a_set_stays_namespaced_per_player(self):
        """Yes/No proposition with no confirmed equivalent in the shared
        vocabulary. Namespaced on eventClass rather than eventName so the two
        players' versions stay separate categories instead of merging into one
        pair of indistinguishable "Yes"/"No" rows."""
        self.assertEqual(
            pointsbet_align_key("Player A To Win A Set", "Vit Kopriva To Win A Set"),
            "pointsbet_only:Player A To Win A Set",
        )
        self.assertEqual(
            pointsbet_align_key("Player B To Win A Set", "Ignacio Buse To Win A Set"),
            "pointsbet_only:Player B To Win A Set",
        )

    def test_unmapped_set_market_namespaces_on_the_name_not_the_template(self):
        """An unrecognised set-scoped market on the templated feed must not key
        on "Set X ..." -- that would merge set 1's and set 2's versions of it
        into a single category holding both sets' rows interleaved."""
        self.assertEqual(
            pointsbet_align_key("Set X Tie Break", "Set 1 Tie Break"), "pointsbet_only:Set 1 Tie Break"
        )
        self.assertEqual(
            pointsbet_align_key("Set X Tie Break", "Set 2 Tie Break"), "pointsbet_only:Set 2 Tie Break"
        )

    def test_unmapped_match_market_namespaces_on_event_class(self):
        """A class that genuinely identifies its own market keys on the class,
        which stays stable while the name carries a player or a line."""
        self.assertEqual(
            pointsbet_align_key("Will There Be A Tiebreak?", "Will There Be A Tiebreak?"),
            "pointsbet_only:Will There Be A Tiebreak?",
        )
        self.assertEqual(
            pointsbet_align_key("Winner/Total Double", "Winner/Total Double"),
            "pointsbet_only:Winner/Total Double",
        )

    def test_numbered_template_classes_namespace_on_the_name(self):
        """"Numbered ..." and "(Set Number, Game Number)" are templates in the
        same way "Set X ..." is -- one class shared by every set's and every
        game's version of the market, with the real numbers only in the name.
        Keying on the class merged them all into one interleaved category
        (verified live: eventClass "Numbered Set Winner" carried both "Set
        Winner (Set 1)" and "Set Winner (Set 2)" as lines of one category)."""
        game_winner = "Numbered Service Game Winner (Set Number, Game Number)"
        self.assertEqual(
            pointsbet_align_key(game_winner, "Game Winner (Set 1, Game 4)"),
            "pointsbet_only:Game Winner (Set 1, Game 4)",
        )
        self.assertEqual(
            pointsbet_align_key(game_winner, "Game Winner (Set 2, Game 6)"),
            "pointsbet_only:Game Winner (Set 2, Game 6)",
        )
        self.assertEqual(
            pointsbet_align_key("Will Numbered Set Go To Tie Break? (Set Number)", "Will Set Go To Tie Break? (Set 2)"),
            "pointsbet_only:Will Set Go To Tie Break? (Set 2)",
        )

    def test_parenthesised_set_number_feed_maps_to_the_shared_vocabulary(self):
        """A third naming convention seen live: the set number is parenthesised
        at the END of the name, under a "Numbered ..." class."""
        self.assertEqual(
            pointsbet_align_key("Numbered Set Winner", "Set Winner (Set 2)"), "set2_winner"
        )
        self.assertEqual(
            pointsbet_align_key("Numbered Set Correct Score", "Set Correct Score (Set 1)"),
            "set1_correct_score",
        )
        self.assertEqual(
            pointsbet_align_key(
                "Numbered Set Total Games Over/Under", "Set Total Games Over / Under (Set 1) 8.5"
            ),
            "set1_total_games",
        )
        self.assertEqual(
            pointsbet_align_key("Numbered Set Game Handicap", "Set Game Handicap (Set 2) -1.5"),
            "set2_games_handicap",
        )

    def test_game_level_siblings_never_reach_the_set_vocabulary(self):
        """The game-scoped markets parenthesise their set the same way; they are
        different markets and must stay namespaced."""
        for event_class, event_name in [
            ("Numbered Service Game Winner (Set Number, Game Number)", "Game Winner (Set 2, Game 6)"),
            ("Numbered Game Correct Score (Set Number, Game Number)", "Game Score (Set 2, Game 6)"),
            ("Will Numbered Set Go To Tie Break? (Set Number)", "Will Set Go To Tie Break? (Set 2)"),
        ]:
            with self.subTest(event_name=event_name):
                self.assertTrue(pointsbet_align_key(event_class, event_name).startswith("pointsbet_only:"))


class TestDisplayName(unittest.TestCase):
    def test_surname_first_is_flipped(self):
        self.assertEqual(_display_name("Kopriva, Vit"), "Vit Kopriva")
        self.assertEqual(_display_name("Niklas-salminen, Patrik"), "Patrik Niklas-salminen")

    def test_already_natural_order_left_alone(self):
        """The other feed writes the same field with no comma at all."""
        self.assertEqual(_display_name("Mayar Sherif"), "Mayar Sherif")
        self.assertEqual(_display_name("MILA BASTIANELLI"), "MILA BASTIANELLI")

    def test_doubles_pairs_flipped_per_player(self):
        self.assertEqual(
            _display_name("Dev, S D Prajwal / Sinha, Nitin Kumar"),
            "S D Prajwal Dev / Nitin Kumar Sinha",
        )
        self.assertEqual(_display_name("Hipfl N / Kopp S"), "Hipfl N / Kopp S")
        self.assertEqual(
            _display_name("Damir Abdusamadov / Abdulaziz Usmonjonov"),
            "Damir Abdusamadov / Abdulaziz Usmonjonov",
        )


class TestSplitLines(unittest.TestCase):
    def test_moneyline_stays_one_line(self):
        """Both outcomes carry points 0.0 and neither is an Over/Under -- they
        must stay bundled, since that bundling is what lets build_outcome_rows
        treat the pair as a complete market and price an arb across it."""
        legs = _split_lines([_outcome("Vit Kopriva"), _outcome("Ignacio Buse")])
        self.assertEqual([[o["name"] for o in line] for line in legs], [["Vit Kopriva", "Ignacio Buse"]])

    def test_totals_ladder_split_per_threshold(self):
        """One market, three thresholds -- captured live as a single "Total
        Games Over/Under" market on the templated feed."""
        legs = _split_lines(
            [
                _outcome("Over 22.5", 22.5),
                _outcome("Under 22.5", 22.5),
                _outcome("Over 21.5", 21.5),
                _outcome("Under 21.5", 21.5),
                _outcome("Over 23.5", 23.5),
                _outcome("Under 23.5", 23.5),
            ]
        )
        self.assertEqual(
            [[o["name"] for o in line] for line in legs],
            [["Over 22.5", "Under 22.5"], ["Over 21.5", "Under 21.5"], ["Over 23.5", "Under 23.5"]],
        )

    def test_handicap_ladder_split_per_line_including_both_directions(self):
        """The +1.5 and -1.5 halves of a handicap share abs(points), so the
        line value alone can't separate them -- the repeated player is what
        does. Real "Set 1 Game Handicap" payload."""
        legs = _split_lines(
            [
                _outcome("Vit Kopriva +1.5", 1.5),
                _outcome("Ignacio Buse -1.5", -1.5),
                _outcome("Vit Kopriva +2.5", 2.5),
                _outcome("Ignacio Buse -2.5", -2.5),
                _outcome("Vit Kopriva -1.5", -1.5),
                _outcome("Ignacio Buse +1.5", 1.5),
            ]
        )
        self.assertEqual(
            [[o["name"] for o in line] for line in legs],
            [
                ["Vit Kopriva +1.5", "Ignacio Buse -1.5"],
                ["Vit Kopriva +2.5", "Ignacio Buse -2.5"],
                ["Vit Kopriva -1.5", "Ignacio Buse +1.5"],
            ],
        )

    def test_player_totals_keep_their_two_sides_together(self):
        """Over/Under of one player's games total: no player named in either
        outcome (the name lives on the market and is re-attached afterwards),
        so the Over/Under side is what keeps them apart."""
        legs = _split_lines([_outcome("Over 11.5", 11.5), _outcome("Under 11.5", 11.5)])
        self.assertEqual([[o["name"] for o in line] for line in legs], [["Over 11.5", "Under 11.5"]])


class TestToNormalized(unittest.TestCase):
    def _event(self, **overrides) -> dict:
        event = {
            "key": "2815936",
            "homeTeam": "Kopriva, Vit",
            "awayTeam": "Buse, Ignacio",
            "competitionName": "ATP Kitzbuhel",
            "localeName": "Austria",
            "startsAt": "2026-07-20T12:30:00Z",
            "isLive": False,
            "fixedOddsMarkets": [
                {
                    "eventClass": "Match Result",
                    "eventName": "Match Result",
                    "isOpenForBetting": True,
                    "outcomes": [
                        {"key": "1", "name": "Vit Kopriva", "price": 2.45, "isOpenForBetting": True},
                        {"key": "2", "name": "Ignacio Buse", "price": 1.53, "isOpenForBetting": True},
                    ],
                }
            ],
        }
        event.update(overrides)
        return event

    def test_moneyline_outcome_keys_map_to_home_and_away(self):
        """Outcome key "1" is homeTeam and "2" is awayTeam -- checked against
        every live event carrying the market (218 of them), no exceptions."""
        event = _to_normalized(self._event())
        self.assertEqual((event.side_a, event.odds_a), ("Vit Kopriva", 2.45))
        self.assertEqual((event.side_b, event.odds_b), ("Ignacio Buse", 1.53))

    def test_outright_dropped(self):
        """Futures ("Wimbledon Men's 2027 Outrights") are listed in the same
        tennis feed as real matches; the empty awayTeam is what separates them."""
        self.assertIsNone(
            _to_normalized(
                self._event(homeTeam="Wimbledon Men's 2027 Outrights", awayTeam="", fixedOddsMarkets=[])
            )
        )

    def test_missing_moneyline_leaves_odds_blank(self):
        """Seen live on in-play events whose only open market is something
        else entirely -- the event still belongs in the grid, just unpriced."""
        event = _to_normalized(self._event(fixedOddsMarkets=[]))
        self.assertEqual((event.odds_a, event.odds_b), (None, None))
        self.assertEqual(event.side_a, "Vit Kopriva")


if __name__ == "__main__":
    unittest.main()

"""Regression tests for unibet_align_key plus the label rebuilding in
bookies/unibet.py that has to happen before Kambi's outcomes can cluster
with any other bookie's.

Every string below is a real value captured live off
ap.offering-api.kambicdn.com -- including the game- and point-level market
names that look almost exactly like the set-level ones they must not be
aligned with (see docs/unibet.txt section 5).
"""
import unittest

from bookviewer.bookies.unibet import UnibetClient, _competition, _to_normalized
from bookviewer.props import unibet_align_key

_LABEL = UnibetClient._label


def _outcome(outcome_type: str, label: str, line: int | None = None, **extra) -> dict:
    outcome = {"type": outcome_type, "label": label, "odds": 1900, "status": "OPEN"}
    if line is not None:
        outcome["line"] = line
    outcome.update(extra)
    return outcome


class TestUnibetAlignKey(unittest.TestCase):
    def test_match_level_markets(self):
        self.assertEqual(unibet_align_key("Match Odds"), "match_winner")
        self.assertEqual(unibet_align_key("Set Handicap"), "match_set_handicap")
        self.assertEqual(unibet_align_key("Set Betting"), "match_set_betting")
        self.assertEqual(unibet_align_key("Total Sets"), "match_total_sets")
        self.assertEqual(unibet_align_key("Game Handicap"), "match_games_handicap")
        self.assertEqual(unibet_align_key("Total Games"), "match_total_games")

    def test_set_scoped_markets(self):
        self.assertEqual(unibet_align_key("Set 1"), "set1_winner")
        self.assertEqual(unibet_align_key("Set 3"), "set3_winner")
        self.assertEqual(unibet_align_key("Total Games - Set 1"), "set1_total_games")
        self.assertEqual(unibet_align_key("Game Handicap - Set 2"), "set2_games_handicap")
        self.assertEqual(unibet_align_key("Correct Score - Set 2"), "set2_correct_score")

    def test_player_games_won_regardless_of_player(self):
        self.assertEqual(unibet_align_key("Total games won by Paula Badosa"), "player_games_won")
        self.assertEqual(unibet_align_key("Total games won by Nikoloz Basilashvili"), "player_games_won")

    def test_game_level_lookalikes_never_align_to_the_set_level_market(self):
        """The one real trap in Kambi's vocabulary: deep in-play it reuses the
        same words one level further down the match. Aligning any of these to
        its set-level near-twin would put two unrelated propositions on the
        same comparison row and let the arb detector read across them."""
        self.assertEqual(unibet_align_key("Set 1 - Game 5"), "unibet_only:Set 1 - Game 5")
        self.assertEqual(
            unibet_align_key("Correct Score - Set 2, Game 9"),
            "unibet_only:Correct Score - Set 2, Game 9",
        )
        self.assertEqual(
            unibet_align_key("Total Points - Set 1, Game 5"),
            "unibet_only:Total Points - Set 1, Game 5",
        )
        self.assertEqual(
            unibet_align_key("Point 4 - Set 1, Game 8"), "unibet_only:Point 4 - Set 1, Game 8"
        )

    def test_unmapped_set_scoped_markets_stay_namespaced_per_set(self):
        """Namespacing on the full criterion label keeps set 1's and set 2's
        versions of an unrecognised market as separate categories instead of
        interleaving their rows."""
        self.assertEqual(
            unibet_align_key("Total Break Points - Set 1"), "unibet_only:Total Break Points - Set 1"
        )
        self.assertEqual(
            unibet_align_key("Total Break Points - Set 2"), "unibet_only:Total Break Points - Set 2"
        )

    def test_per_player_propositions_stay_separate_categories(self):
        """Kambi names the player in the criterion itself, so the two players'
        versions can't merge into one pair of indistinguishable Yes/No rows."""
        self.assertEqual(
            unibet_align_key("Tiago Torres to win at least one set"),
            "unibet_only:Tiago Torres to win at least one set",
        )
        self.assertEqual(
            unibet_align_key("Nikoloz Basilashvili to win their first Service Game"),
            "unibet_only:Nikoloz Basilashvili to win their first Service Game",
        )


class TestOutcomeLabels(unittest.TestCase):
    HOME, AWAY = "Tiago Torres", "Nikoloz Basilashvili"

    def _label(self, outcome, player_prefix=None, name_scoreline=False):
        return _LABEL(outcome, self.HOME, self.AWAY, player_prefix, name_scoreline)

    def test_moneyline_label_passes_through(self):
        self.assertEqual(self._label(_outcome("OT_ONE", "Tiago Torres")), "Tiago Torres")

    def test_handicap_appends_its_own_signed_line(self):
        """A single Game Handicap offer carries the underdog at +2.5 and the
        favourite at -2.5 -- the line is already signed per outcome."""
        self.assertEqual(self._label(_outcome("OT_ONE", "Tiago Torres", 2500)), "Tiago Torres +2.5")
        self.assertEqual(
            self._label(_outcome("OT_TWO", "Nikoloz Basilashvili", -2500)), "Nikoloz Basilashvili -2.5"
        )

    def test_over_under_built_from_the_type_code(self):
        self.assertEqual(self._label(_outcome("OT_OVER", "Over", 23500)), "Over 23.5")
        self.assertEqual(self._label(_outcome("OT_UNDER", "Under", 23500)), "Under 23.5")

    def test_player_total_reattaches_the_name_from_the_market(self):
        """"Total games won by Paula Badosa" prices a bare "Over"/"Under"; the
        clustering keys off the label alone, so without the prefix the two
        players' ladders would collapse into each other."""
        self.assertEqual(
            self._label(_outcome("OT_OVER", "Over", 12500), player_prefix="Paula Badosa"),
            "Paula Badosa Over 12.5",
        )

    def test_scorelines_named_from_the_structured_score_fields(self):
        """Kambi's set betting and per-set correct score are anonymous
        home-away scorelines; every other bookie labels them with the winner,
        which is what makes them line up."""
        set_betting = [
            _outcome("OT_UNTYPED", "2-1", homeScore=2, awayScore=1),
            _outcome("OT_UNTYPED", "0-2", homeScore=0, awayScore=2),
        ]
        self.assertEqual(
            [self._label(o, name_scoreline=True) for o in set_betting],
            ["Tiago Torres 2-1", "Nikoloz Basilashvili 2-0"],
        )
        correct_score = [
            _outcome("OT_UNTYPED", "6-4", homeScore=6, awayScore=4),
            _outcome("OT_UNTYPED", "6-7", homeScore=6, awayScore=7),
        ]
        self.assertEqual(
            [self._label(o, name_scoreline=True) for o in correct_score],
            ["Tiago Torres 6-4", "Nikoloz Basilashvili 7-6"],
        )

    def test_scoreline_naming_only_applies_to_the_two_verified_markets(self):
        """Game-level correct score ("W-40") is a unibet_only: market whose
        scores mean something else entirely -- it must keep Kambi's own label."""
        self.assertEqual(self._label(_outcome("OT_UNTYPED", "W-40")), "W-40")

    def test_positional_three_way_labels_get_the_names_back(self):
        """"Most Aces" prices "1"/"X"/"2" and names nobody."""
        outcomes = [_outcome("OT_ONE", "1"), _outcome("OT_CROSS", "X"), _outcome("OT_TWO", "2")]
        self.assertEqual(
            [self._label(o) for o in outcomes], ["Tiago Torres", "Draw", "Nikoloz Basilashvili"]
        )


class TestCompetition(unittest.TestCase):
    def test_tour_and_venue_joined(self):
        """Kambi splits the tournament across two path levels; joined back into
        the "WTA Hamburg" form the rest of the app quotes."""
        event = {
            "path": [
                {"name": "Tennis"},
                {"name": "ITF Women Qual."},
                {"name": "Kursumlijska Banja"},
            ]
        }
        self.assertEqual(_competition(event), "ITF Women Qual. Kursumlijska Banja")


class TestToNormalized(unittest.TestCase):
    def _entry(self, event_overrides=None, bet_offers=None) -> dict:
        event = {
            "id": 1028445905,
            "homeName": "Krystyna Pochtovyk",
            "awayName": "Carolina Gasparini",
            "start": "2026-07-20T07:09:00Z",
            "state": "STARTED",
            "tags": ["MATCH", "OFFERED_LIVE"],
            "path": [{"name": "Tennis"}, {"name": "ITF Women Qual."}, {"name": "Kursumlijska Banja"}],
        }
        event.update(event_overrides or {})
        offers = [
            {
                "criterion": {"englishLabel": "Match Odds", "label": "Win"},
                "betOfferType": {"englishName": "Match"},
                "outcomes": [
                    _outcome("OT_TWO", "Carolina Gasparini", odds=9500),
                    _outcome("OT_ONE", "Krystyna Pochtovyk", odds=1030),
                ],
            }
        ]
        return {"event": event, "betOffers": offers if bet_offers is None else bet_offers}

    def test_odds_read_by_type_not_by_position(self):
        """odds are decimal x1000, and some events list OT_TWO first -- the
        type code is what says which side an outcome belongs to."""
        event = _to_normalized(self._entry())
        self.assertEqual((event.side_a, event.odds_a), ("Krystyna Pochtovyk", 1.03))
        self.assertEqual((event.side_b, event.odds_b), ("Carolina Gasparini", 9.5))
        self.assertTrue(event.is_live)

    def test_suspended_outcome_leaves_that_side_blank(self):
        """A SUSPENDED outcome carries no `odds` key at all."""
        offers = [
            {
                "criterion": {"englishLabel": "Match Odds", "label": "Win"},
                "betOfferType": {"englishName": "Match"},
                "outcomes": [
                    _outcome("OT_ONE", "Krystyna Pochtovyk", odds=1030),
                    {"type": "OT_TWO", "label": "Carolina Gasparini", "status": "SUSPENDED"},
                ],
            }
        ]
        event = _to_normalized(self._entry(bet_offers=offers))
        self.assertEqual((event.odds_a, event.odds_b), (1.03, None))

    def test_non_match_event_dropped(self):
        """Outrights live in the same tennis listing; the "MATCH" tag is what
        separates an ordinary head-to-head fixture from them."""
        self.assertIsNone(
            _to_normalized(self._entry({"tags": ["OUTRIGHT"], "awayName": ""}, bet_offers=[]))
        )

    def test_missing_moneyline_leaves_odds_blank(self):
        event = _to_normalized(self._entry(bet_offers=[]))
        self.assertEqual((event.odds_a, event.odds_b), (None, None))
        self.assertEqual(event.side_a, "Krystyna Pochtovyk")

    def test_prematch_state_is_not_live(self):
        event = _to_normalized(self._entry({"state": "NOT_STARTED"}))
        self.assertFalse(event.is_live)


if __name__ == "__main__":
    unittest.main()

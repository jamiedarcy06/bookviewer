"""Regression tests for tabtouch_align_key plus the label rebuilding in
bookies/tabtouch.py that has to happen before Kambi's outcomes can cluster
with any other bookie's.

TabTouch is the same Kambi white-label platform as Unibet (see
docs/tabtouch.txt section 1), and every string below is a real value
captured live off ap.offering-api.kambicdn.com's `rwwawa` brand during a
full 182-event board sweep -- including the game- and point-level market
names that look almost exactly like the set-level ones they must not be
aligned with (see docs/tabtouch.txt section 5).
"""
import unittest

from bookviewer.bookies.tabtouch import TabtouchClient, _competition, _to_normalized
from bookviewer.props import tabtouch_align_key

_LABEL = TabtouchClient._label


def _outcome(outcome_type: str, label: str, line: int | None = None, **extra) -> dict:
    outcome = {"type": outcome_type, "label": label, "odds": 1900, "status": "OPEN"}
    if line is not None:
        outcome["line"] = line
    outcome.update(extra)
    return outcome


class TestTabtouchAlignKey(unittest.TestCase):
    def test_match_level_markets(self):
        self.assertEqual(tabtouch_align_key("Match Odds"), "match_winner")
        self.assertEqual(tabtouch_align_key("Set Handicap"), "match_set_handicap")
        self.assertEqual(tabtouch_align_key("Set Betting"), "match_set_betting")
        self.assertEqual(tabtouch_align_key("Total Sets"), "match_total_sets")
        self.assertEqual(tabtouch_align_key("Game Handicap"), "match_games_handicap")
        self.assertEqual(tabtouch_align_key("Total Games"), "match_total_games")

    def test_set_scoped_markets(self):
        self.assertEqual(tabtouch_align_key("Set 1"), "set1_winner")
        self.assertEqual(tabtouch_align_key("Set 3"), "set3_winner")
        self.assertEqual(tabtouch_align_key("Total Games - Set 1"), "set1_total_games")
        self.assertEqual(tabtouch_align_key("Game Handicap - Set 2"), "set2_games_handicap")
        self.assertEqual(tabtouch_align_key("Correct Score - Set 1"), "set1_correct_score")

    def test_player_games_won_regardless_of_player(self):
        self.assertEqual(tabtouch_align_key("Total games won by Hugo Gaston"), "player_games_won")
        self.assertEqual(tabtouch_align_key("Total games won by Titouan Droguet"), "player_games_won")

    def test_game_level_lookalikes_never_align_to_the_set_level_market(self):
        """The one real trap in Kambi's vocabulary, hit on TabTouch's own board
        sweep: deep in-play it reuses the same words one level further down the
        match. Aligning any of these to its set-level near-twin would put two
        unrelated propositions on the same comparison row and let the arb
        detector read across them."""
        self.assertEqual(tabtouch_align_key("Set 2 - Game 2"), "tabtouch_only:Set 2 - Game 2")
        self.assertEqual(
            tabtouch_align_key("Correct Score - Set 1, Game 6"),
            "tabtouch_only:Correct Score - Set 1, Game 6",
        )
        self.assertEqual(
            tabtouch_align_key("Total Points - Set 1, Game 5"),
            "tabtouch_only:Total Points - Set 1, Game 5",
        )
        self.assertEqual(
            tabtouch_align_key("Point 1 - Set 2, Game 1"), "tabtouch_only:Point 1 - Set 2, Game 1"
        )
        self.assertEqual(
            tabtouch_align_key("Deuce in Set 2 - Game 2"), "tabtouch_only:Deuce in Set 2 - Game 2"
        )

    def test_unmapped_set_scoped_markets_stay_namespaced_per_set(self):
        """Namespacing on the full criterion label keeps set 1's and set 2's
        versions of an unrecognised market as separate categories instead of
        interleaving their rows."""
        self.assertEqual(
            tabtouch_align_key("Total Break Points - Set 1"), "tabtouch_only:Total Break Points - Set 1"
        )
        self.assertEqual(tabtouch_align_key("Total Number of Tiebreaks"), "tabtouch_only:Total Number of Tiebreaks")

    def test_per_player_propositions_stay_separate_categories(self):
        """Kambi names the player in the criterion itself, so the two players'
        versions can't merge into one pair of indistinguishable Yes/No rows."""
        self.assertEqual(
            tabtouch_align_key("Hugo Gaston to win at least one set"),
            "tabtouch_only:Hugo Gaston to win at least one set",
        )
        self.assertEqual(
            tabtouch_align_key("Titouan Droguet to win their first Service Game"),
            "tabtouch_only:Titouan Droguet to win their first Service Game",
        )


class TestOutcomeLabels(unittest.TestCase):
    HOME, AWAY = "Hugo Gaston", "Titouan Droguet"

    def _label(self, outcome, player_prefix=None, name_scoreline=False):
        return _LABEL(outcome, self.HOME, self.AWAY, player_prefix, name_scoreline)

    def test_moneyline_label_passes_through(self):
        self.assertEqual(self._label(_outcome("OT_ONE", "Hugo Gaston")), "Hugo Gaston")

    def test_handicap_appends_its_own_signed_line(self):
        """A single Game Handicap offer carries the underdog at +1.5 and the
        favourite at -1.5 -- the line is already signed per outcome."""
        self.assertEqual(self._label(_outcome("OT_ONE", "Hugo Gaston", 1500)), "Hugo Gaston +1.5")
        self.assertEqual(self._label(_outcome("OT_TWO", "Titouan Droguet", -1500)), "Titouan Droguet -1.5")

    def test_over_under_built_from_the_type_code(self):
        self.assertEqual(self._label(_outcome("OT_OVER", "Over", 22500)), "Over 22.5")
        self.assertEqual(self._label(_outcome("OT_UNDER", "Under", 22500)), "Under 22.5")

    def test_player_total_reattaches_the_name_from_the_market(self):
        self.assertEqual(
            self._label(_outcome("OT_OVER", "Over", 12500), player_prefix="Hugo Gaston"),
            "Hugo Gaston Over 12.5",
        )

    def test_scorelines_named_from_the_structured_score_fields_as_strings(self):
        """TabTouch's homeScore/awayScore arrive as STRINGS (observed live,
        e.g. "2"/"0"), unlike a plain int -- cast to int before comparing, since
        a tiebreak score can reach double digits where string comparison would
        sort "10" before "9"."""
        set_betting = [
            _outcome("OT_UNTYPED", "2-0", homeScore="2", awayScore="0"),
            _outcome("OT_UNTYPED", "1-2", homeScore="1", awayScore="2"),
        ]
        self.assertEqual(
            [self._label(o, name_scoreline=True) for o in set_betting],
            ["Hugo Gaston 2-0", "Titouan Droguet 2-1"],
        )

    def test_double_digit_scoreline_sorts_numerically_not_lexicographically(self):
        outcome = _outcome("OT_UNTYPED", "10-8", homeScore="10", awayScore="8")
        self.assertEqual(self._label(outcome, name_scoreline=True), "Hugo Gaston 10-8")

    def test_scoreline_naming_only_applies_to_the_two_verified_markets(self):
        """Game-level correct score is a tabtouch_only: market whose scores mean
        something else entirely -- it must keep Kambi's own label."""
        self.assertEqual(self._label(_outcome("OT_UNTYPED", "W-40")), "W-40")

    def test_positional_three_way_labels_get_the_names_back(self):
        outcomes = [_outcome("OT_ONE", "1"), _outcome("OT_CROSS", "X"), _outcome("OT_TWO", "2")]
        self.assertEqual([self._label(o) for o in outcomes], ["Hugo Gaston", "Draw", "Titouan Droguet"])


class TestCompetition(unittest.TestCase):
    def test_tour_and_venue_joined(self):
        event = {
            "path": [
                {"name": "Tennis"},
                {"name": "ATP"},
                {"name": "Estoril"},
            ]
        }
        self.assertEqual(_competition(event), "ATP Estoril")


class TestToNormalized(unittest.TestCase):
    def _entry(self, event_overrides=None, bet_offers=None) -> dict:
        event = {
            "id": 1028468676,
            "homeName": "Hugo Gaston",
            "awayName": "Titouan Droguet",
            "start": "2026-07-22T11:00:00Z",
            "state": "NOT_STARTED",
            "tags": ["MATCH", "OFFERED_LIVE"],
            "path": [{"name": "Tennis"}, {"name": "ATP"}, {"name": "Estoril"}],
        }
        event.update(event_overrides or {})
        offers = [
            {
                "criterion": {"englishLabel": "Match Odds", "label": "Win"},
                "betOfferType": {"englishName": "Match"},
                "outcomes": [
                    _outcome("OT_ONE", "Hugo Gaston", odds=2450),
                    _outcome("OT_TWO", "Titouan Droguet", odds=1550),
                ],
            }
        ]
        return {"event": event, "betOffers": offers if bet_offers is None else bet_offers}

    def test_odds_read_by_type_not_by_position(self):
        event = _to_normalized(self._entry())
        self.assertEqual((event.side_a, event.odds_a), ("Hugo Gaston", 2.45))
        self.assertEqual((event.side_b, event.odds_b), ("Titouan Droguet", 1.55))
        self.assertFalse(event.is_live)

    def test_suspended_outcome_leaves_that_side_blank(self):
        offers = [
            {
                "criterion": {"englishLabel": "Match Odds", "label": "Win"},
                "betOfferType": {"englishName": "Match"},
                "outcomes": [
                    _outcome("OT_ONE", "Hugo Gaston", odds=2450),
                    {"type": "OT_TWO", "label": "Titouan Droguet", "status": "SUSPENDED"},
                ],
            }
        ]
        event = _to_normalized(self._entry(bet_offers=offers))
        self.assertEqual((event.odds_a, event.odds_b), (2.45, None))

    def test_non_match_event_dropped(self):
        """Tournament outright futures ("US Open 2026" / Finishing Position)
        live in the same tennis listing; the "MATCH" tag is what separates an
        ordinary head-to-head fixture from them."""
        self.assertIsNone(
            _to_normalized(self._entry({"tags": ["VISUALIZATION"], "awayName": ""}, bet_offers=[]))
        )

    def test_missing_moneyline_leaves_odds_blank(self):
        event = _to_normalized(self._entry(bet_offers=[]))
        self.assertEqual((event.odds_a, event.odds_b), (None, None))
        self.assertEqual(event.side_a, "Hugo Gaston")

    def test_live_state_is_live(self):
        event = _to_normalized(self._entry({"state": "STARTED"}))
        self.assertTrue(event.is_live)


if __name__ == "__main__":
    unittest.main()

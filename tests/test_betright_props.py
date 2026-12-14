"""Regression tests for betright_align_key plus bookies/betright.py's two
payload-shaping helpers: _to_normalized (Category master event -> moneyline
NormalizedEvent) and fetch_match_props' pass-through of MasterEventEvents.

Every string below is a real value captured live off next-api.betright.com.au
on 2026-07-22 (see docs/betright.txt) -- the whole-board sweep behind the
market vocabulary, and the "Hugo Gaston v Titouan Droguet" fixture behind the
detail shapes.
"""
import unittest
from unittest.mock import patch

import requests

from bookviewer.bookies.betright import BetrightClient, _to_normalized
from bookviewer.props import betright_align_key, build_outcome_rows, is_verified_market


class TestBetrightAlignKey(unittest.TestCase):
    def test_match_level_markets(self):
        self.assertEqual(betright_align_key("Match Result", "Match Result"), "match_winner")
        self.assertEqual(betright_align_key("Set Betting", "Set Betting"), "match_set_betting")
        self.assertEqual(
            betright_align_key("Handicap Games", "Games Handicap +4.5"), "match_games_handicap"
        )
        self.assertEqual(
            betright_align_key("Total Games Over/Under", "Total Games Over/Under +20.5"),
            "match_total_games",
        )

    def test_set_scoped_markets_read_the_ordinal_word_from_the_class(self):
        self.assertEqual(betright_align_key("First Set Winner", "First Set Winner"), "set1_winner")
        self.assertEqual(betright_align_key("Second Set Winner", "Second Set Winner"), "set2_winner")
        self.assertEqual(
            betright_align_key("First Set Total Games Over/Under", "First Set Total Games Over/Under +10.5"),
            "set1_total_games",
        )
        self.assertEqual(
            betright_align_key("Second Set Total Games Over/Under", "Second Set Total Games Over/Under +8.5"),
            "set2_total_games",
        )
        self.assertEqual(
            betright_align_key("First Set Correct Score", "First Set Correct Score"), "set1_correct_score"
        )
        self.assertEqual(
            betright_align_key("Second Set Correct Score", "Second Set Correct Score"), "set2_correct_score"
        )

    def test_ordinal_parser_covers_best_of_five(self):
        """No best-of-5 fixture was on the board at capture time (all Bo3), but
        the parser must cover Third..Fifth for the Grand Slam case."""
        self.assertEqual(betright_align_key("Third Set Winner", "Third Set Winner"), "set3_winner")
        self.assertEqual(betright_align_key("Fifth Set Winner", "Fifth Set Winner"), "set5_winner")

    def test_player_to_win_a_set_namespaces_on_the_name_not_the_class(self):
        """The class "Player To Win A Set" is shared by BOTH players' Yes/No
        markets; keying on it would merge them into one indistinguishable
        category, so it must namespace on the eventName that names the player."""
        self.assertEqual(
            betright_align_key("Player To Win A Set", "Hugo Gaston To Win A Set"),
            "betright_only:Hugo Gaston To Win A Set",
        )
        self.assertEqual(
            betright_align_key("Player To Win A Set", "Titouan Droguet To Win A Set"),
            "betright_only:Titouan Droguet To Win A Set",
        )

    def test_other_unmapped_markets_namespace(self):
        self.assertEqual(
            betright_align_key("Total Games Odd Or Even", "Total Games Odd/Even"),
            "betright_only:Total Games Odd/Even",
        )

    def test_double_chance_matches_set_prefix_but_falls_through_to_namespaced(self):
        """"First Set Score Double Chance" matches the "First Set ..." prefix,
        but "Score Double Chance" isn't a mapped set market -- it must NOT be
        forced into a set{n}_ key, it must namespace and render unpaired."""
        key = betright_align_key("First Set Score Double Chance", "First Set Score Double Chance")
        self.assertEqual(key, "betright_only:First Set Score Double Chance")

    def test_arb_gating_of_the_mapped_keys(self):
        """The clean two-way markets are arb-verified; the scoreline ones align
        for display only. Guards that this client's keys sit on the right side
        of is_verified_market."""
        for key in ("match_winner", "match_games_handicap", "match_total_games", "set1_winner", "set1_total_games"):
            self.assertTrue(is_verified_market(key), key)
        for key in ("match_set_betting", "set1_correct_score", "set2_correct_score"):
            self.assertFalse(is_verified_market(key), key)


def _match_result(outcome_id: int, name: str, price: float) -> dict:
    return {
        "eventId": 60783157,
        "eventName": "Match Result",
        "outcomeId": outcome_id,
        "outcomeName": name,
        "marketTypeCode": "WIN",
        "price": price,
        "points": 0.0,
    }


class TestToNormalized(unittest.TestCase):
    def _master_event(self, **overrides) -> dict:
        event = {
            "masterEventId": 2031861,
            "masterEventName": "Hugo Gaston v Titouan Droguet",
            "masterEventClassName": "Match",
            "masterCategoryId": 363,
            "categoryId": 3648,
            "masterCategoryName": "Portugal",
            "minAdvertisedStartTimeUtc": "2026-07-22T11:00:00Z",
            "maxAdvertisedStartTimeUtc": "2026-07-22T11:00:00Z",
            "markets": [
                _match_result(1, "Hugo Gaston", 2.48),
                _match_result(2, "Titouan Droguet", 1.54),
            ],
        }
        event.update(overrides)
        return event

    def test_outcome_ids_map_to_side_a_and_b(self):
        """outcomeId 1 = side A, 2 = side B -- checked across the whole live
        board, no exceptions. Names come from the outcomes, not a " v " split."""
        event = _to_normalized(self._master_event(), "ATP Estoril")
        self.assertEqual((event.side_a, event.odds_a), ("Hugo Gaston", 2.48))
        self.assertEqual((event.side_b, event.odds_b), ("Titouan Droguet", 1.54))
        # event_id packs masterEventId|masterCategoryId|categoryId for match_url;
        # the masterEventId stays first so fetch_match_props reads it straight off.
        self.assertEqual(event.event_id, "2031861|363|3648")
        self.assertEqual(event.competition, "ATP Estoril")
        self.assertEqual(event.region, "Portugal")

    def test_futures_without_match_result_dropped(self):
        """A Futures/outright master event has markets:[] -- no Match Result, so
        no moneyline, so it isn't a fixture for the grid."""
        self.assertIsNone(
            _to_normalized(self._master_event(markets=[], masterEventClassName="Futures"), "Estoril Outrights")
        )

    def test_suspended_price_leaves_that_side_blank_but_keeps_the_event(self):
        """A price of 0.0 (or anything <= 1.0) is a suspended outcome, not real
        odds -- it becomes None, but the event still belongs in the grid so it
        can match its counterpart on other bookies."""
        event = _to_normalized(
            self._master_event(markets=[_match_result(1, "Hugo Gaston", 0.0), _match_result(2, "Titouan Droguet", 1.54)]),
            "ATP Estoril",
        )
        self.assertIsNone(event.odds_a)
        self.assertEqual((event.side_b, event.odds_b), ("Titouan Droguet", 1.54))
        self.assertEqual(event.side_a, "Hugo Gaston")


class TestCrossBookieAlignment(unittest.TestCase):
    """The whole point of the align keys: BetRight's games-handicap ladder
    lines up outcome-for-outcome with another bookie's, and its scoreline
    Set Betting stays aligned-but-not-arb-verified. Uses the real labels from
    the Hugo Gaston fixture; a second "bookie" here just re-labels the same
    bets to prove the clustering pairs them by label, not by source."""

    def test_games_handicap_ladder_pairs_by_signed_line(self):
        from bookviewer.props import PropLine, PropOutcome

        br = [PropLine([PropOutcome("Hugo Gaston +4.5", 1.46), PropOutcome("Titouan Droguet -4.5", 2.72)])]
        other = [PropLine([PropOutcome("Hugo Gaston +4.5", 1.50), PropOutcome("Titouan Droguet -4.5", 2.60)])]
        rows = build_outcome_rows({"betright": br, "betr": other}, ["betright", "betr"], "match_games_handicap")
        # One row per outcome, each priced by both -- the +4.5 and -4.5 clustered.
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertIn("betright", row.prices)
            self.assertIn("betr", row.prices)


class TestFetchTennisEventsToleratesOneDeadCategory(unittest.TestCase):
    """Caught live 2026-07-22: a categoryId MasterCategory listed as holding
    a real "Match" master event 400'd on the follow-up Category call moments
    later (the tournament closing/moving between the two calls -- an
    inherent race against a live board). Before this fix, fetch_tennis_events
    had no try/except around the per-category fetch, so raise_for_status()
    propagating out of ONE tournament's Category call killed the whole
    board -- every other tournament's fixtures lost too, not just the dead
    one. Same "one bad X must not lose the whole sweep" contract every other
    per-item loop in this app already holds to (see playup.py's group skip)."""

    def _category_payload(self, category_id: int, event_name: str) -> dict:
        return {
            "masterCategories": [
                {
                    "categories": [
                        {
                            "categoryId": category_id,
                            "categoryName": "ATP Estoril",
                            "masterEvents": [
                                {
                                    "masterEventId": category_id * 10,
                                    "masterEventName": event_name,
                                    "masterEventClassName": "Match",
                                    "masterCategoryId": 1,
                                    "categoryId": category_id,
                                    "masterCategoryName": "Portugal",
                                    "minAdvertisedStartTimeUtc": "2026-07-22T11:00:00Z",
                                    "maxAdvertisedStartTimeUtc": "2026-07-22T11:00:00Z",
                                    "markets": [
                                        _match_result(1, "Player A", 1.50),
                                        _match_result(2, "Player B", 2.50),
                                    ],
                                }
                            ],
                        }
                    ]
                }
            ]
        }

    def test_one_dead_category_is_skipped_not_fatal(self):
        client = BetrightClient()
        # _tennis_category_ids reads categoryId off each category -- give it two.
        discovery = {
            "masterCategories": [
                {
                    "categories": [
                        {"categoryId": 1, "masterEvents": [{"masterEventClassName": "Match"}]},
                        {"categoryId": 2, "masterEvents": [{"masterEventClassName": "Match"}]},
                    ]
                }
            ]
        }

        def fake_get(path, params):
            if path == "MasterCategory":
                return discovery
            category_id = params["categoryId"]
            if category_id == 1:
                raise requests.HTTPError("400 Client Error: Bad Request")
            return self._category_payload(category_id, "Player A v Player B")

        with patch.object(client, "_get", side_effect=fake_get):
            events = client.fetch_tennis_events()

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].side_a, "Player A")


if __name__ == "__main__":
    unittest.main()

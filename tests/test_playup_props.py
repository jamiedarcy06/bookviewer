"""Regression tests for playup_align_key plus bookies/playup.py's two
payload-shaping helpers: _to_normalized (a sport_events entry -> moneyline
NormalizedEvent) and _selection_label (the Over/Under line rebuild).

Every value below is a real one captured live off wg-api.nextbet.com.au on
2026-07-22 (see docs/playup.txt) -- the "Jennifer Ruggeri v Lola Radivojevic"
WTA Palermo fixture (sport_events id 175264).
"""
import unittest

from bookviewer.bookies.playup import _index, _selection_label, _to_normalized
from bookviewer.props import build_outcome_rows, is_verified_market, playup_align_key


class TestPlayupAlignKey(unittest.TestCase):
    def test_match_level_markets_key_on_type_id(self):
        self.assertEqual(playup_align_key(919, "Head To Head"), "match_winner")
        self.assertEqual(playup_align_key(920, "Set Betting"), "match_set_betting")
        self.assertEqual(playup_align_key(922, "Total Sets 2.5"), "match_total_sets")

    def test_set_scoped_markets_read_the_ordinal_from_the_name(self):
        self.assertEqual(playup_align_key(929, "1st Set Winner"), "set1_winner")
        self.assertEqual(playup_align_key(929, "2nd Set Winner"), "set2_winner")
        self.assertEqual(playup_align_key(930, "1st Set Total Games"), "set1_total_games")
        self.assertEqual(playup_align_key(935, "1st Set Correct Score"), "set1_correct_score")
        self.assertEqual(playup_align_key(935, "2nd Set Correct Score"), "set2_correct_score")

    def test_ordinal_parser_covers_best_of_five(self):
        """The capture was all Bo3, but the parser must reach set 3-5 for the
        Grand Slam case (nextbet spells them "3rd"/"4th"/"5th Set ...")."""
        self.assertEqual(playup_align_key(929, "3rd Set Winner"), "set3_winner")
        self.assertEqual(playup_align_key(929, "5th Set Winner"), "set5_winner")

    def test_player_specific_markets_namespace_on_the_name(self):
        """type 955 ("To Win A Set?") ships once per player; keying on the type
        id would merge both players' Yes/No into one indistinguishable category,
        so it must namespace on the name that names the player."""
        self.assertEqual(
            playup_align_key(955, "Jennifer Ruggeri To Win A Set"),
            "playup_only:Jennifer Ruggeri To Win A Set",
        )
        self.assertEqual(
            playup_align_key(955, "Lola Radivojevic To Win A Set"),
            "playup_only:Lola Radivojevic To Win A Set",
        )

    def test_total_sets_exact_stays_unmapped(self):
        """type 956 ("Total Sets Exact", "2 Sets"/"3 Sets") carries the same
        information as the 922 Over/Under total but a different outcome shape --
        left unmapped so it can't double up match_total_sets within one bookie."""
        self.assertEqual(playup_align_key(956, "Total Sets Exact"), "playup_only:Total Sets Exact")

    def test_score_after_games_keyed_off_the_name(self):
        """PlayUp ships one type.id PER checkpoint (938/940/941 for after 2/4/6,
        live-verified) with the set number only in the name, so both the set and
        the games-played number are read out of the name -- keeping after-2/4/6
        as disjoint keys and reaching a set-2 checkpoint whose type.id was never
        captured. Aligns with Ladbrokes/Palmerbet/Sportsbet."""
        self.assertEqual(playup_align_key(941, "Set 1 Score after 6 Games"), "set1_score_after_6")
        self.assertEqual(playup_align_key(938, "Set 1 Score after 2 Games"), "set1_score_after_2")
        self.assertEqual(playup_align_key(999, "Set 2 Score after 4 Games"), "set2_score_after_4")

    def test_arb_gating_of_the_mapped_keys(self):
        for key in ("match_winner", "match_total_sets", "set1_winner", "set1_total_games"):
            self.assertTrue(is_verified_market(key), key)
        for key in ("match_set_betting", "set1_correct_score", "set2_correct_score", "set1_score_after_6"):
            self.assertFalse(is_verified_market(key), key)


class TestSelectionLabel(unittest.TestCase):
    def test_over_under_rebuilds_from_the_market_line(self):
        # A set's Total Games selection names the side with a trailing "Games"
        # word that extract_point can't read -- rebuilt off the market's line.
        self.assertEqual(_selection_label("Under 9.5 Games", 9.5), "Under 9.5")
        self.assertEqual(_selection_label("Over 9.5 Games", 9.5), "Over 9.5")
        # Total Sets already gives a clean form; rebuild is a harmless no-op.
        self.assertEqual(_selection_label("Over 2.5", 2.5), "Over 2.5")

    def test_non_ou_labels_pass_through(self):
        self.assertEqual(_selection_label("Jennifer Ruggeri", None), "Jennifer Ruggeri")
        self.assertEqual(_selection_label("Jennifer Ruggeri 2-1", None), "Jennifer Ruggeri 2-1")


def _sport_event(**overrides) -> tuple[dict, dict]:
    """The real 175264 sport_events entry + its primary-market-group `included`
    objects, as the competition sweep returns them (moneyline only)."""
    event = {
        "type": "sport_events",
        "id": "175264",
        "attributes": {
            "name": "Jennifer Ruggeri v Lola Radivojevic",
            "start_time": "2026-07-22T15:00:00+00:00",
            "competition": {"id": 65, "name": "Palermo"},
            "participants": [
                {"id": 3760, "name": "Lola Radivojevic", "is_home": False},
                {"id": 25527, "name": "Jennifer Ruggeri", "is_home": True},
            ],
        },
        "relationships": {
            "primary_market_group": {"data": {"type": "event_market_groups", "id": "175264-35"}}
        },
    }
    event["attributes"].update(overrides.get("attributes", {}))
    included = overrides.get(
        "included",
        [
            {
                "type": "event_market_groups",
                "id": "175264-35",
                "relationships": {"markets": {"data": [{"type": "markets", "id": "2705525"}]}},
            },
            {
                "type": "markets",
                "id": "2705525",
                "attributes": {"name": "Head To Head", "type": {"id": 919, "name": "Head To Head"}},
                "relationships": {
                    "selections": {
                        "data": [
                            {"type": "selections", "id": "12203139"},
                            {"type": "selections", "id": "12203141"},
                        ]
                    }
                },
            },
            {
                "type": "selections",
                "id": "12203139",
                "attributes": {"name": "Jennifer Ruggeri", "d_price": 2.8, "participant_id": 25527, "tradable": True},
            },
            {
                "type": "selections",
                "id": "12203141",
                "attributes": {"name": "Lola Radivojevic", "d_price": 1.42, "participant_id": 3760, "tradable": True},
            },
        ],
    )
    return event, {"data": [event], "included": included}


class TestToNormalized(unittest.TestCase):
    def test_home_away_and_prices_come_from_participants_and_selections(self):
        event, payload = _sport_event()
        normalized = _to_normalized(event, _index(payload))
        # side A = home (Jennifer Ruggeri), matched to its Head To Head selection
        # by participant_id -- not by splitting the " v " name.
        self.assertEqual((normalized.side_a, normalized.odds_a), ("Jennifer Ruggeri", 2.8))
        self.assertEqual((normalized.side_b, normalized.odds_b), ("Lola Radivojevic", 1.42))
        self.assertEqual(normalized.event_id, "175264")
        self.assertEqual(normalized.competition, "Palermo")
        self.assertEqual(normalized.bookie, "playup")

    def test_outright_without_participants_is_dropped(self):
        event, payload = _sport_event(attributes={"participants": []})
        self.assertIsNone(_to_normalized(event, _index(payload)))

    def test_suspended_side_keeps_the_name_but_no_price(self):
        _, payload = _sport_event()
        # Suspend Jennifer Ruggeri's selection (tradable false).
        for obj in payload["included"]:
            if obj["id"] == "12203139":
                obj["attributes"]["tradable"] = False
        event = payload["data"][0]
        normalized = _to_normalized(event, _index(payload))
        self.assertEqual(normalized.side_a, "Jennifer Ruggeri")
        self.assertIsNone(normalized.odds_a)
        self.assertEqual((normalized.side_b, normalized.odds_b), ("Lola Radivojevic", 1.42))


class TestCrossBookieAlignment(unittest.TestCase):
    """The point of the align keys: PlayUp's rebuilt set Total Games line clusters
    outcome-for-outcome with another bookie's, and is arb-eligible."""

    def test_set_total_games_pairs_by_line(self):
        from bookviewer.props import PropLine, PropOutcome

        pu = [PropLine([PropOutcome("Over 9.5", 2.15), PropOutcome("Under 9.5", 1.65)])]
        other = [PropLine([PropOutcome("Over 9.5", 2.05), PropOutcome("Under 9.5", 1.72)])]
        rows = build_outcome_rows({"playup": pu, "betr": other}, ["playup", "betr"], "set1_total_games")
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertIn("playup", row.prices)
            self.assertIn("betr", row.prices)


if __name__ == "__main__":
    unittest.main()

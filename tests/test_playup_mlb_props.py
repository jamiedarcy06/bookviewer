"""Regression tests for PlayUp's MLB support: the numeric type.id align_key
mapping (a single id space shared across sports on this backend, verified to
carry none of the string-keyed "Match Result" collision risk other bookies
hit), _to_normalized's per-sport Head To Head type.id fix (a real bug caught
live: baseball's Head To Head is type.id 646, not tennis's 919 -- reusing 919
unchanged would have returned every MLB event with no price at all), and the
team-name reattachment the per-team total market needs.

Every value below is a real one captured live off wg-api.nextbet.com.au on
2026-07-23 -- the Atlanta Braves v San Diego Padres fixture (sport_events id
177686). See docs/playup_mlb.txt.
"""
import unittest

from bookviewer.bookies.playup import (
    _MLB_HEAD_TO_HEAD_TYPE_ID,
    _MLB_TEAM_TOTAL_NAME_RE,
    _TENNIS_HEAD_TO_HEAD_TYPE_ID,
    _index,
    _to_normalized,
    _to_outcome,
)
from bookviewer.props import is_verified_market, playup_align_key


class TestPlayupMlbAlignKey(unittest.TestCase):
    def test_whole_game_and_first5_markets(self):
        self.assertEqual(playup_align_key(646, "Head To Head"), "match_winner")
        self.assertEqual(playup_align_key(647, "Line"), "game_run_line")
        self.assertEqual(playup_align_key(670, "Total Runs Over/Under"), "game_total_runs")
        self.assertEqual(playup_align_key(663, "1st Five Innings Line"), "first5_run_line")
        self.assertEqual(playup_align_key(671, "1st Five Innings Total Runs O/U"), "first5_total_runs")

    def test_team_total_runs(self):
        self.assertEqual(playup_align_key(653, "San Diego Padres Runs U/O 2.5"), "team_total_runs")
        self.assertEqual(playup_align_key(653, "Atlanta Braves Runs U/O 4.5"), "team_total_runs")

    def test_seven_innings_and_3way_variants_stay_unmapped(self):
        """Seven innings has no equivalent in the shared vocabulary at all
        (first5_* here specifically means five); the 3-way handicaps have no
        two-way counterpart to align against."""
        self.assertEqual(
            playup_align_key(680, "1st Seven Innings Line"), "playup_only:1st Seven Innings Line"
        )
        self.assertEqual(
            playup_align_key(654, "1st Seven Innings Total Runs O/U"),
            "playup_only:1st Seven Innings Total Runs O/U",
        )
        self.assertEqual(
            playup_align_key(682, "1st Five Innings Handicap 3-way"),
            "playup_only:1st Five Innings Handicap 3-way",
        )

    def test_mlb_type_ids_never_collide_with_tennis_map(self):
        """The load-bearing property of this bookie's align_key design: unlike
        every string-keyed bookie, market type.id is one numeric space shared
        across sports on this backend -- MLB's ids (646/647/653/663/670/671)
        must not appear in the tennis-only maps, or playup_align_key would
        silently reclassify a tennis market."""
        from bookviewer.props import _PLAYUP_MATCH_TYPE_MAP, _PLAYUP_SET_TYPE_MAP

        mlb_ids = {646, 647, 653, 663, 670, 671}
        self.assertFalse(mlb_ids & set(_PLAYUP_MATCH_TYPE_MAP))
        self.assertFalse(mlb_ids & set(_PLAYUP_SET_TYPE_MAP))

    def test_tennis_vocabulary_is_unaffected(self):
        self.assertEqual(playup_align_key(919, "Head To Head"), "match_winner")

    def test_arb_gating_of_the_mapped_keys(self):
        for key in (
            "game_run_line",
            "game_total_runs",
            "first5_run_line",
            "first5_total_runs",
            "team_total_runs",
        ):
            self.assertTrue(is_verified_market(key), key)


class TestMlbTeamTotalNameRegex(unittest.TestCase):
    def test_extracts_team_name(self):
        match = _MLB_TEAM_TOTAL_NAME_RE.match("San Diego Padres Runs U/O 2.5")
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), "San Diego Padres")

    def test_no_match_for_unrelated_name(self):
        self.assertIsNone(_MLB_TEAM_TOTAL_NAME_RE.match("Total Runs Over/Under"))


class TestToOutcomeTeamPrefix(unittest.TestCase):
    def test_team_prefix_reattached_to_the_rebuilt_ou_label(self):
        """The bug this fixes: type.id 653's own selections are bare "Under 2.5
        Runs"/"Over 2.5 Runs" with no team name at all -- without reattachment
        every MLB per-team-total row would render anonymous and could never
        align with (or worse, could wrongly merge with) another team's row at
        the same line."""
        raw = {"attributes": {"name": "Under 2.5 Runs", "d_price": 2.15, "tradable": True}}
        outcome = _to_outcome(raw, 2.5, team_prefix="San Diego Padres")
        self.assertEqual((outcome.label, outcome.price), ("San Diego Padres Under 2.5", 2.15))

    def test_no_prefix_leaves_label_unchanged(self):
        raw = {"attributes": {"name": "Atlanta Braves -1.5", "d_price": 1.83, "tradable": True}}
        outcome = _to_outcome(raw, -1.5)
        self.assertEqual((outcome.label, outcome.price), ("Atlanta Braves -1.5", 1.83))


def _mlb_sport_event(**overrides) -> tuple[dict, dict]:
    """The real 177686 sport_events entry + its primary-market-group `included`
    objects (moneyline only), as the MLB competition sweep returns them."""
    event = {
        "type": "sport_events",
        "id": "177686",
        "attributes": {
            "name": "Atlanta Braves v San Diego Padres",
            "start_time": "2026-07-23T16:15:00+00:00",
            "competition": {"id": 82, "name": "MLB"},
            "participants": [
                {"id": 624, "name": "San Diego Padres", "is_home": False},
                {"id": 1010, "name": "Atlanta Braves", "is_home": True},
            ],
        },
        "relationships": {
            "primary_market_group": {"data": {"type": "event_market_groups", "id": "177686-135"}}
        },
    }
    event["attributes"].update(overrides.get("attributes", {}))
    included = overrides.get(
        "included",
        [
            {
                "type": "event_market_groups",
                "id": "177686-135",
                "relationships": {"markets": {"data": [{"type": "markets", "id": "2745533"}]}},
            },
            {
                "type": "markets",
                "id": "2745533",
                "attributes": {"name": "Head To Head", "type": {"id": 646, "name": "Head To Head"}},
                "relationships": {
                    "selections": {
                        "data": [
                            {"type": "selections", "id": "12375840"},
                            {"type": "selections", "id": "12375841"},
                        ]
                    }
                },
            },
            {
                "type": "selections",
                "id": "12375840",
                "attributes": {"name": "Atlanta Braves", "d_price": 1.38, "participant_id": 1010, "tradable": True},
            },
            {
                "type": "selections",
                "id": "12375841",
                "attributes": {"name": "San Diego Padres", "d_price": 3.1, "participant_id": 624, "tradable": True},
            },
        ],
    )
    return event, {"data": [event], "included": included}


class TestToNormalizedMlb(unittest.TestCase):
    def test_reads_the_mlb_head_to_head_type_id(self):
        """The bug this fixes: without passing head_to_head_type_id=646, the
        default (919, tennis's id) would never match this market and both
        sides would come back with a None price."""
        event, payload = _mlb_sport_event()
        normalized = _to_normalized(
            event, _index(payload), sport="mlb", head_to_head_type_id=_MLB_HEAD_TO_HEAD_TYPE_ID
        )
        self.assertEqual(normalized.sport, "mlb")
        self.assertEqual((normalized.side_a, normalized.odds_a), ("Atlanta Braves", 1.38))
        self.assertEqual((normalized.side_b, normalized.odds_b), ("San Diego Padres", 3.1))
        self.assertEqual(normalized.competition, "MLB")

    def test_default_type_id_finds_nothing_on_an_mlb_market(self):
        """Regression guard for the bug itself: calling with the tennis default
        against baseball's 646 market must yield no prices, not a lucky match."""
        event, payload = _mlb_sport_event()
        normalized = _to_normalized(event, _index(payload))  # default sport/type id
        self.assertEqual(normalized.sport, "tennis")
        self.assertIsNone(normalized.odds_a)
        self.assertIsNone(normalized.odds_b)

    def test_tennis_head_to_head_constant_is_919(self):
        self.assertEqual(_TENNIS_HEAD_TO_HEAD_TYPE_ID, 919)


if __name__ == "__main__":
    unittest.main()

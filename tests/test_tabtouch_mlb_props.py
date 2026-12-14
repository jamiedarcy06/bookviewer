"""Regression tests for TabTouch's MLB support: the shared Kambi MLB
align_key mapping (tabtouch_mlb_align_key, also used by unibet_mlb_align_key
-- see props.py's _kambi_mlb_align_key), and the _is_closed fix for a real
bug caught during this rollout that affects tennis too -- `closed` is a
scheduled-close timestamp, not a boolean (see docs/tabtouch_mlb.txt
section 3)."""
import unittest
from datetime import datetime, timedelta, timezone

from bookviewer.bookies.tabtouch import _is_closed, _to_normalized
from bookviewer.props import tabtouch_mlb_align_key, unibet_mlb_align_key


class TestTabtouchMlbAlignKey(unittest.TestCase):
    def test_moneyline(self):
        self.assertEqual(tabtouch_mlb_align_key("Moneyline"), "match_winner")

    def test_run_line(self):
        self.assertEqual(tabtouch_mlb_align_key("Run Line"), "game_run_line")

    def test_total_runs(self):
        self.assertEqual(tabtouch_mlb_align_key("Total Runs"), "game_total_runs")

    def test_first_five_innings_total(self):
        self.assertEqual(tabtouch_mlb_align_key("Total Runs - First 5 Innings"), "first5_total_runs")

    def test_team_total_runs(self):
        self.assertEqual(tabtouch_mlb_align_key("Total Runs by Atlanta Braves"), "team_total_runs")

    def test_three_way_first_five_winner_is_deliberately_unmapped(self):
        self.assertEqual(tabtouch_mlb_align_key("Lead After 5 Innings"), "tabtouch_only:Lead After 5 Innings")

    def test_draw_no_bet_first_five_is_deliberately_unmapped(self):
        """Has no run line at all (a push-on-tie winner market) -- a
        genuinely different proposition from first5_run_line's handicap
        shape, not just different wording for the same bet."""
        self.assertEqual(
            tabtouch_mlb_align_key("Draw No Bet - First 5 Innings"),
            "tabtouch_only:Draw No Bet - First 5 Innings",
        )

    def test_unmapped_falls_back_to_namespaced_key(self):
        self.assertEqual(tabtouch_mlb_align_key("Total Runs Odd/Even"), "tabtouch_only:Total Runs Odd/Even")

    def test_unibet_wrapper_shares_the_same_map_with_its_own_namespace(self):
        """Both bookies are the same Kambi platform -- confirms the shared
        _kambi_mlb_align_key backs both wrappers identically."""
        self.assertEqual(unibet_mlb_align_key("Moneyline"), "match_winner")
        self.assertEqual(unibet_mlb_align_key("Total Runs Odd/Even"), "unibet_only:Total Runs Odd/Even")


class TestIsClosed(unittest.TestCase):
    def test_none_closed_field_is_open(self):
        self.assertFalse(_is_closed({"closed": None}))

    def test_suspended_true_is_closed(self):
        self.assertTrue(_is_closed({"suspended": True, "closed": None}))

    def test_future_closed_timestamp_is_still_open(self):
        """The bug this fixed: a scheduled-but-not-yet-passed close time was
        being treated as already closed, silently dropping every offer on
        a match fetched a few hours ahead of its start -- caught live where
        this happened to ALL 416 betOffers of one real MLB match at once."""
        future = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat().replace("+00:00", "Z")
        self.assertFalse(_is_closed({"closed": future}))

    def test_past_closed_timestamp_is_closed(self):
        past = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
        self.assertTrue(_is_closed({"closed": past}))

    def test_unparseable_closed_value_is_treated_as_closed(self):
        self.assertTrue(_is_closed({"closed": "not-a-timestamp"}))


class TestToNormalizedMlbMoneylineCriterion(unittest.TestCase):
    def test_uses_the_moneyline_criterion_label_not_match_odds(self):
        """MLB's moneyline criterion is "Moneyline", not tennis's "Match
        Odds" -- money_line_criterion must actually be threaded through, not
        just accepted and ignored."""
        far_future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat().replace("+00:00", "Z")
        entry = {
            "event": {
                "id": 1,
                "tags": ["MATCH"],
                "homeName": "Atlanta Braves",
                "awayName": "San Diego Padres",
                "start": far_future,
                "path": [{"name": "Baseball"}, {"name": "MLB"}],
                "state": "NOT_STARTED",
            },
            "betOffers": [
                {
                    "criterion": {"englishLabel": "Moneyline"},
                    "closed": None,
                    "outcomes": [
                        {"type": "OT_ONE", "status": "OPEN", "odds": 1380},
                        {"type": "OT_TWO", "status": "OPEN", "odds": 3000},
                    ],
                }
            ],
        }
        event = _to_normalized(entry, sport="mlb", money_line_criterion="Moneyline")
        self.assertIsNotNone(event)
        self.assertEqual(event.sport, "mlb")
        self.assertAlmostEqual(event.odds_a, 1.38)
        self.assertAlmostEqual(event.odds_b, 3.0)

    def test_wrong_criterion_leaves_odds_none(self):
        far_future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat().replace("+00:00", "Z")
        entry = {
            "event": {
                "id": 1,
                "tags": ["MATCH"],
                "homeName": "Atlanta Braves",
                "awayName": "San Diego Padres",
                "start": far_future,
                "path": [{"name": "Baseball"}, {"name": "MLB"}],
                "state": "NOT_STARTED",
            },
            "betOffers": [
                {
                    "criterion": {"englishLabel": "Match Odds"},  # tennis's label -- not MLB's
                    "closed": None,
                    "outcomes": [
                        {"type": "OT_ONE", "status": "OPEN", "odds": 1380},
                        {"type": "OT_TWO", "status": "OPEN", "odds": 3000},
                    ],
                }
            ],
        }
        event = _to_normalized(entry, sport="mlb", money_line_criterion="Moneyline")
        self.assertIsNotNone(event)
        self.assertIsNone(event.odds_a)
        self.assertIsNone(event.odds_b)

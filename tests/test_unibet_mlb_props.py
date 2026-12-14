"""Regression tests for Unibet's MLB support: the shared Kambi MLB
align_key mapping (unibet_mlb_align_key, same map TabTouch uses -- see
props.py's _kambi_mlb_align_key), the _is_closed fix (same bug as
TabTouch's, confirmed independently on Unibet's own data before it
shipped), and the "Handicap - First 5 Innings" criterion found during this
rollout and added to the shared map -- see docs/unibet_mlb.txt."""
import unittest
from datetime import datetime, timedelta, timezone

from bookviewer.bookies.unibet import _is_closed, _to_normalized
from bookviewer.props import tabtouch_mlb_align_key, unibet_mlb_align_key


class TestUnibetMlbAlignKey(unittest.TestCase):
    def test_moneyline(self):
        self.assertEqual(unibet_mlb_align_key("Moneyline"), "match_winner")

    def test_run_line(self):
        self.assertEqual(unibet_mlb_align_key("Run Line"), "game_run_line")

    def test_total_runs(self):
        self.assertEqual(unibet_mlb_align_key("Total Runs"), "game_total_runs")

    def test_first_five_innings_total(self):
        self.assertEqual(unibet_mlb_align_key("Total Runs - First 5 Innings"), "first5_total_runs")

    def test_first_five_innings_run_line_found_on_unibet(self):
        """Worded "Handicap - First 5 Innings", not "Run Line - First 5
        Innings" -- missed on the original TabTouch sweep, found here,
        added to the shared map so both bookies benefit."""
        self.assertEqual(unibet_mlb_align_key("Handicap - First 5 Innings"), "first5_run_line")
        self.assertEqual(tabtouch_mlb_align_key("Handicap - First 5 Innings"), "first5_run_line")

    def test_team_total_runs(self):
        self.assertEqual(unibet_mlb_align_key("Total Runs by Atlanta Braves"), "team_total_runs")

    def test_unmapped_falls_back_to_namespaced_key(self):
        self.assertEqual(unibet_mlb_align_key("Lead After 5 Innings"), "unibet_only:Lead After 5 Innings")


class TestIsClosed(unittest.TestCase):
    """Same bug, same fix as tabtouch.py's -- confirmed independently on
    Unibet's own live data (identical field shape: None, or a scheduled
    close TIMESTAMP, not a boolean) before this shipped."""

    def test_none_closed_field_is_open(self):
        self.assertFalse(_is_closed({"closed": None}))

    def test_suspended_true_is_closed(self):
        self.assertTrue(_is_closed({"suspended": True, "closed": None}))

    def test_future_closed_timestamp_is_still_open(self):
        future = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat().replace("+00:00", "Z")
        self.assertFalse(_is_closed({"closed": future}))

    def test_past_closed_timestamp_is_closed(self):
        past = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
        self.assertTrue(_is_closed({"closed": past}))


class TestToNormalizedMlbMoneylineCriterion(unittest.TestCase):
    def test_uses_the_moneyline_criterion_label_not_match_odds(self):
        far_future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat().replace("+00:00", "Z")
        entry = {
            "event": {
                "id": 1024787931,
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
                        {"type": "OT_ONE", "status": "OPEN", "odds": 1400},
                        {"type": "OT_TWO", "status": "OPEN", "odds": 3050},
                    ],
                }
            ],
        }
        event = _to_normalized(entry, sport="mlb", money_line_criterion="Moneyline")
        self.assertIsNotNone(event)
        self.assertEqual(event.sport, "mlb")
        self.assertAlmostEqual(event.odds_a, 1.4)
        self.assertAlmostEqual(event.odds_b, 3.05)


class TestUnibetMlbPlayerPitcherProps(unittest.TestCase):
    """Verified live 2026-07-23 -- see props.py's _KAMBI_MLB_CRITERION_MAP /
    _KAMBI_MLB_LADDER_ONLY_RE and bookies/unibet.py's participant-field
    reattachment. Confirmed identical on TabTouch (same Kambi platform)."""

    def test_over_under_form_stats(self):
        for align_key_fn in (unibet_mlb_align_key, tabtouch_mlb_align_key):
            self.assertEqual(
                align_key_fn(
                    "Total Hits by the Player - Including Extra Innings "
                    "(Listed player must be in starting lineup for bets to stand)"
                ),
                "player_hits",
            )
            self.assertEqual(
                align_key_fn(
                    "Total RBI by the Player - Including Extra Innings "
                    "(Listed player must be in starting lineup for bets to stand)"
                ),
                "player_rbis",
            )
            self.assertEqual(
                align_key_fn(
                    "Total Bases Recorded by the Player - Including Extra Innings "
                    "(Listed player must be in starting lineup for bets to stand)"
                ),
                "player_total_bases",
            )
            self.assertEqual(
                align_key_fn(
                    "Total Stolen Bases by the Player - Including Extra Innings "
                    "(Listed player must be in starting lineup for bets to stand)"
                ),
                "player_stolen_bases",
            )
            self.assertEqual(
                align_key_fn(
                    "Strikeouts thrown by the Player - Including Extra Innings "
                    "(Listed player must be in starting lineup for bets to stand)"
                ),
                "pitcher_strikeouts",
            )
            self.assertEqual(
                align_key_fn(
                    "Total Outs Recorded by the Player - Including Extra Innings "
                    "(Listed player must be in starting lineup for bets to stand)"
                ),
                "pitcher_outs_recorded",
            )

    def test_yes_no_ladder_form_stats_no_over_under_equivalent_exists(self):
        for align_key_fn in (unibet_mlb_align_key, tabtouch_mlb_align_key):
            self.assertEqual(
                align_key_fn(
                    "Player to Hit a Home Run - Including Extra Innings "
                    "(Listed player must be in starting lineup for bets to stand)"
                ),
                "player_home_runs",
            )
            self.assertEqual(
                align_key_fn(
                    "Player to hit 2 or more Home Runs - Including Extra Innings "
                    "(Listed player must be in starting lineup for bets to stand)"
                ),
                "player_home_runs",
            )
            self.assertEqual(
                align_key_fn(
                    "1+ Doubles by the Player - Including Extra Innings "
                    "(Listed player must be in starting lineup for bets to stand)"
                ),
                "player_doubles",
            )
            self.assertEqual(
                align_key_fn(
                    "3+ Runs Scored by the Player - Including Extra Innings "
                    "(Listed player must be in starting lineup for bets to stand)"
                ),
                "player_runs",
            )
            self.assertEqual(
                align_key_fn(
                    "2+ Hits, Runs & RBIs Recorded by the Player - Including Extra Innings "
                    "(Listed player must be in starting lineup for bets to stand)"
                ),
                "player_hits_runs_rbis",
            )

    def test_redundant_n_plus_hits_ladder_left_unmapped(self):
        """Deliberately NOT aligned to player_hits -- it's a redundant
        duplicate of the Over/Under "Total Hits by the Player" criterion for
        the same player/threshold; mapping both would let one bookie's two
        different criteria clobber one cell's price (see props.py's
        _KAMBI_MLB_CRITERION_MAP comment)."""
        criterion = (
            "2+ Hits by the Player - Including Extra Innings "
            "(Listed player must be in starting lineup for bets to stand)"
        )
        self.assertEqual(unibet_mlb_align_key(criterion), f"unibet_only:{criterion}")


class TestUnibetLabelBuildsOverFromYesNoLadder(unittest.TestCase):
    def test_yes_no_with_line_becomes_over_under_minus_half(self):
        from bookviewer.bookies.unibet import UnibetClient

        outcome = {"type": "OT_YES", "label": "Yes", "line": 2000}
        label = UnibetClient._label(outcome, "Home", "Away", "Austin Riley", False, yes_no_ladder=True)
        self.assertEqual(label, "Austin Riley Over 1.5")

    def test_no_becomes_under(self):
        from bookviewer.bookies.unibet import UnibetClient

        outcome = {"type": "OT_NO", "label": "No", "line": 2000}
        label = UnibetClient._label(outcome, "Home", "Away", "Austin Riley", False, yes_no_ladder=True)
        self.assertEqual(label, "Austin Riley Under 1.5")

    def test_yes_no_without_the_ladder_flag_falls_through_to_generic_line_suffix(self):
        """Guards against a future non-prop Yes/No market that happens to
        carry a `line` from being silently reinterpreted as an Over/Under
        threshold -- it must fall to the pre-existing generic "label +N.N"
        construction instead (unchanged from before this rollout)."""
        from bookviewer.bookies.unibet import UnibetClient

        outcome = {"type": "OT_YES", "label": "Yes", "line": 2000}
        label = UnibetClient._label(outcome, "Home", "Away", None, False, yes_no_ladder=False)
        self.assertEqual(label, "Yes +2.0")

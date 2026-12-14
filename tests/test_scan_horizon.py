"""Regression tests for the background-scan horizon (see
web/datastore.py::DEFAULT_SCAN_HORIZON_HOURS, _within_scan_horizon,
DataStore.set_scan_horizon, _push_scan_targets).

A match starting further out than the horizon is excluded from the rotating
per-match _Scanner's targets (real request-volume savings -- see
_push_scan_targets' docstring for why bulk bookies are unaffected) and
flagged via board_snapshot()["scan_disabled"] so the Overview can grey its
title. The moneyline poll and the on-demand detail-sheet fetch are never
gated by this -- only the background market sweep.
"""
import unittest
from datetime import datetime, timedelta, timezone

from bookviewer.models import NormalizedEvent
from bookviewer.web.datastore import DEFAULT_SCAN_HORIZON_HOURS, DataStore


def _event(bookie: str, event_id: str, start_time: datetime, side_a: str, side_b: str) -> NormalizedEvent:
    return NormalizedEvent(
        bookie=bookie,
        event_id=event_id,
        sport="tennis",
        competition="ATP Test Open",
        start_time=start_time,
        side_a=side_a,
        side_b=side_b,
        odds_a=1.5,
        odds_b=2.5,
    )


class TestScanHorizon(unittest.TestCase):
    def setUp(self) -> None:
        # betr/ladbrokes are both per-match bookies (no fetch_all_props
        # override), so each gets a rotating _Scanner -- the thing the
        # horizon actually gates. A bulk bookie (Kalshi/Pinnacle/...) would
        # have no scanner to check against; see _push_scan_targets' docstring.
        self.store = DataStore()

    def _build_two_matches(self, soon_delta: timedelta, far_delta: timedelta) -> None:
        # _within_scan_horizon compares against the REAL wall clock
        # (datetime.now), so the fixture times must be relative to it too --
        # not a fixed timestamp, which would drift out of sync with "now" by
        # however long has passed since this test was written.
        now = datetime.now(timezone.utc)
        soon = now + soon_delta
        far = now + far_delta
        self.store._latest_events = {
            "betr": [
                _event("betr", "betr-soon", soon, "Player Soon A", "Player Soon B"),
                _event("betr", "betr-far", far, "Player Far A", "Player Far B"),
            ],
            "ladbrokes": [
                _event("ladbrokes", "ladbrokes-soon", soon, "Player Soon A", "Player Soon B"),
                _event("ladbrokes", "ladbrokes-far", far, "Player Far A", "Player Far B"),
            ],
        }
        self.store._recompute_match()

    def _key_for(self, side_a_substring: str) -> str:
        return next(
            g.key for g in self.store._matched
            if side_a_substring in g.events["betr"].side_a
        )

    def test_default_horizon_excludes_a_match_more_than_36h_out(self):
        self._build_two_matches(timedelta(hours=2), timedelta(hours=48))
        disabled = self.store.board_snapshot()["scan_disabled"]
        self.assertNotIn(self._key_for("Soon"), disabled)
        self.assertIn(self._key_for("Far"), disabled)

    def test_started_match_is_never_excluded_even_at_a_zero_hour_horizon(self):
        self._build_two_matches(timedelta(hours=-1), timedelta(hours=48))
        self.store.set_scan_horizon(0.0, True)
        disabled = self.store.board_snapshot()["scan_disabled"]
        self.assertNotIn(self._key_for("Soon"), disabled)

    def test_disabling_the_horizon_scans_everything(self):
        self._build_two_matches(timedelta(hours=2), timedelta(hours=200))
        self.store.set_scan_horizon(DEFAULT_SCAN_HORIZON_HOURS, False)
        self.assertEqual(self.store.board_snapshot()["scan_disabled"], set())

    def test_narrowing_the_horizon_takes_effect_immediately_not_on_next_tick(self):
        self._build_two_matches(timedelta(hours=10), timedelta(hours=48))
        self.assertNotIn(self._key_for("Soon"), self.store.board_snapshot()["scan_disabled"])
        self.store.set_scan_horizon(5.0, True)
        self.assertIn(self._key_for("Soon"), self.store.board_snapshot()["scan_disabled"])

    def test_excluded_match_is_dropped_from_the_rotating_scanners_targets(self):
        self._build_two_matches(timedelta(hours=2), timedelta(hours=48))
        scanner = self.store._scanners["betr"]
        self.assertIn("betr-soon", scanner._targets)
        self.assertNotIn("betr-far", scanner._targets)

    def test_on_demand_detail_fetch_is_never_gated_by_the_horizon(self):
        """web/app.py::_trigger_detail_fetch fetches every bookie in the group
        unconditionally -- it never consults scan_disabled/horizon state at
        all, so opening a far-off match's detail sheet always fetches live."""
        self._build_two_matches(timedelta(hours=2), timedelta(hours=200))
        far_group = self.store.group_for(self._key_for("Far"))
        self.assertIsNotNone(far_group)
        self.assertEqual(set(far_group.events), {"betr", "ladbrokes"})


if __name__ == "__main__":
    unittest.main()

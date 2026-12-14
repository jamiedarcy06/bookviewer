"""Regression tests for the detail sheet's bottom status bar showing every
bookie (see web/app.py::_bookie_status_list) and the in-flight fetch tracking
that feeds its "fetching..." state (see DataStore.mark_fetch_started/_done/
fetching_for).

Caught live, two rounds:

  1. A bookie that lists a fixture but has posted no markets for it yet
     (CrownBet on a doubles match still ~30min from start) was simply absent
     from the status bar -- indistinguishable from "doesn't have this match
     at all". And since each bookie's detail fetch runs detached in the
     background (see web/app.py::_trigger_detail_fetch), a slow one can stay
     in flight for a while with no visible progress meanwhile unless it's
     reflected here.

  2. After fixing #1, a DIFFERENT bug surfaced: a bookie whose own per-match
     props fetch keeps coming back empty but whose moneyline poll succeeds
     still shows a real Match Winner row via the live-moneyline fallback
     (props.moneyline_category_from_event / _with_moneyline_fallback) -- but
     that row is never written into the detail-props cache `stamps` is built
     from, so a status check based on `stamps` alone reported it as "no
     data" while the sheet visibly showed a price for it. Fixed by deciding
     ok/no_data off the actual (post-fallback) `props_by_bookie`, not stamps.
"""
import unittest
from datetime import datetime, timezone

from bookviewer.models import NormalizedEvent
from bookviewer.props import PropCategory, PropLine, PropOutcome
from bookviewer.web.app import _bookie_status_list
from bookviewer.web.datastore import DataStore


def _event(bookie: str, event_id: str = "e1") -> NormalizedEvent:
    return NormalizedEvent(
        bookie=bookie,
        event_id=event_id,
        sport="tennis",
        competition="ATP Test Open",
        start_time=datetime(2026, 7, 24, 12, 0, tzinfo=timezone.utc),
        side_a="Player One",
        side_b="Player Two",
        odds_a=1.5,
        odds_b=2.5,
    )


def _category(align_key: str = "match_winner") -> PropCategory:
    return PropCategory(
        align_key=align_key, label=align_key,
        lines=[PropLine(outcomes=[PropOutcome(label="A", price=2.0)])],
    )


class TestBookieStatusList(unittest.TestCase):
    def setUp(self) -> None:
        self.store = DataStore()  # real bookie_order, no network started (no .start())

    def _group_with(self, *bookies: str):
        self.store._latest_events = {b: [_event(b)] for b in bookies}
        self.store._recompute_match()
        return next(iter(self.store._matched))

    def test_bookie_not_carrying_the_fixture_is_not_listed(self):
        group = self._group_with("betr")
        statuses = {s["id"]: s["state"] for s in _bookie_status_list(self.store, group, {}, {})}
        # betr itself is listed; every other registered bookie is not.
        self.assertNotEqual(statuses["betr"], "not_listed")
        other = next(b for b in self.store.bookie_order if b != "betr")
        self.assertEqual(statuses[other], "not_listed")

    def test_listed_bookie_with_nothing_to_show_and_not_fetching_is_no_data(self):
        group = self._group_with("betr")
        statuses = {s["id"]: s for s in _bookie_status_list(self.store, group, {}, {})}
        self.assertEqual(statuses["betr"]["state"], "no_data")

    def test_listed_bookie_with_categories_is_ok_with_its_stamp(self):
        group = self._group_with("betr")
        ts = datetime(2026, 7, 24, 11, 55, tzinfo=timezone.utc)
        props_by_bookie = {"betr": [_category()]}
        statuses = {s["id"]: s for s in _bookie_status_list(self.store, group, props_by_bookie, {"betr": ts})}
        self.assertEqual(statuses["betr"]["state"], "ok")
        self.assertEqual(statuses["betr"]["updated"], ts.timestamp())

    def test_moneyline_fallback_only_bookie_is_ok_not_no_data(self):
        """Regression for the second bug: a bookie present in props_by_bookie
        purely via the live-moneyline fallback (nothing in the detail-props
        cache, hence absent from `stamps`) must still read "ok" -- it IS
        showing a price on the sheet."""
        group = self._group_with("betr")
        props_by_bookie = {"betr": [_category()]}  # stands in for the fallback category
        statuses = {s["id"]: s for s in _bookie_status_list(self.store, group, props_by_bookie, {})}
        self.assertEqual(statuses["betr"]["state"], "ok")

    def test_moneyline_fallback_only_bookie_shows_its_last_moneyline_poll_age(self):
        """With no cache stamp to offer, the age shown should fall back to
        when this bookie's moneyline itself last refreshed (DataStore.
        last_update_for) -- not be silently blank."""
        group = self._group_with("betr")
        poll_ts = datetime(2026, 7, 24, 11, 59, tzinfo=timezone.utc)
        self.store._last_update["betr"] = poll_ts
        props_by_bookie = {"betr": [_category()]}
        statuses = {s["id"]: s for s in _bookie_status_list(self.store, group, props_by_bookie, {})}
        self.assertEqual(statuses["betr"]["updated"], poll_ts.timestamp())

    def test_in_flight_fetch_reports_fetching_even_with_data_already_cached(self):
        """fetching must win over existing data -- the whole point is to show
        that a NEW fetch is under way, not to hide behind old data."""
        group = self._group_with("betr")
        self.store.mark_fetch_started(group.key, "betr")
        ts = datetime(2026, 7, 24, 11, 0, tzinfo=timezone.utc)
        props_by_bookie = {"betr": [_category()]}
        statuses = {s["id"]: s for s in _bookie_status_list(self.store, group, props_by_bookie, {"betr": ts})}
        self.assertEqual(statuses["betr"]["state"], "fetching")

    def test_fetching_still_carries_the_last_known_age(self):
        """The bar shows "fetching... (last: Xs)" -- fetching must not
        suppress `updated` when a previous stamp exists."""
        group = self._group_with("betr")
        self.store.mark_fetch_started(group.key, "betr")
        ts = datetime(2026, 7, 24, 11, 0, tzinfo=timezone.utc)
        statuses = {s["id"]: s for s in _bookie_status_list(self.store, group, {}, {"betr": ts})}
        self.assertEqual(statuses["betr"]["state"], "fetching")
        self.assertEqual(statuses["betr"]["updated"], ts.timestamp())

    def test_mark_fetch_done_clears_the_fetching_state(self):
        group = self._group_with("betr")
        self.store.mark_fetch_started(group.key, "betr")
        self.store.mark_fetch_done(group.key, "betr")
        statuses = {s["id"]: s for s in _bookie_status_list(self.store, group, {}, {})}
        self.assertEqual(statuses["betr"]["state"], "no_data")

    def test_fetching_is_scoped_per_match_key(self):
        """Marking a bookie fetching for one match must not bleed into another
        match's status -- each key tracks its own in-flight set."""
        self.store.mark_fetch_started("other-match-key", "betr")
        group = self._group_with("betr")
        statuses = {s["id"]: s for s in _bookie_status_list(self.store, group, {}, {})}
        self.assertNotEqual(statuses["betr"]["state"], "fetching")


if __name__ == "__main__":
    unittest.main()

"""Regression tests for DataStore.merge_detail_props' per-category cache
(see web/datastore.py).

Caught live: PlayUp's fetch_match_props can succeed overall yet still omit
one category it normally reports (a single dead market group inside that
one call -- see bookies/playup.py). Before this cache was keyed per
(bookie, align_key), a "successful" fetch that merely omitted a category
was indistinguishable from that category being genuinely withdrawn, and
overwrote the whole bookie's cached category list -- so a market that was
showing a moment ago would vanish outright on the next refresh. These tests
pin the fix: an omitted category is kept (marked stale, not deleted) unless
it's missing long enough to cross DETAIL_STALE_SECONDS, or its bookie has
actually left the match.
"""
import unittest
from datetime import datetime, timezone

from bookviewer.models import NormalizedEvent
from bookviewer.props import PropCategory, PropLine, PropOutcome
from bookviewer.web.datastore import DETAIL_STALE_SECONDS, DataStore


def category(align_key: str, price: float = 2.0) -> PropCategory:
    return PropCategory(
        align_key=align_key,
        label=align_key,
        lines=[PropLine(outcomes=[PropOutcome(label="A", price=price)])],
    )


def _event(bookie: str, event_id: str = "e1") -> NormalizedEvent:
    return NormalizedEvent(
        bookie=bookie,
        event_id=event_id,
        sport="tennis",
        competition="ATP Test Open",
        start_time=datetime(2026, 7, 23, 12, 0, tzinfo=timezone.utc),
        side_a="Player One",
        side_b="Player Two",
        odds_a=1.5,
        odds_b=2.5,
    )


def playup_group(*extra_bookies: str) -> dict[str, NormalizedEvent]:
    events = {"playup": _event("playup")}
    events.update({b: _event(b) for b in extra_bookies})
    return events


class TestPartialFetchDoesNotDropCategories(unittest.TestCase):
    def setUp(self) -> None:
        self.store = DataStore()

    def test_omitted_category_is_kept_not_deleted(self):
        """A bookie's fetch that comes back thinner than before (one category
        missing, the rest present) must not erase the missing one -- that's
        indistinguishable from it being withdrawn."""
        self.store.merge_detail_props(
            "m1", {"playup": [category("match_winner"), category("match_set_exacta")]}, playup_group()
        )
        props, _stamps, stale = self.store.merge_detail_props(
            "m1", {"playup": [category("match_winner")]}, playup_group()
        )
        keys = {c.align_key for c in props["playup"]}
        self.assertEqual(keys, {"match_winner", "match_set_exacta"})
        self.assertIn(("playup", "match_set_exacta"), stale)
        self.assertNotIn(("playup", "match_winner"), stale)

    def test_reappearing_category_clears_staleness(self):
        self.store.merge_detail_props(
            "m1", {"playup": [category("match_winner"), category("match_set_exacta")]}, playup_group()
        )
        self.store.merge_detail_props("m1", {"playup": [category("match_winner")]}, playup_group())
        _props, _stamps, stale = self.store.merge_detail_props(
            "m1", {"playup": [category("match_winner"), category("match_set_exacta")]}, playup_group()
        )
        self.assertEqual(stale, {})

    def test_whole_bookie_fetch_failure_marks_every_cached_category_stale(self):
        self.store.merge_detail_props(
            "m1", {"playup": [category("match_winner"), category("match_set_exacta")]}, playup_group()
        )
        props, _stamps, stale = self.store.merge_detail_props("m1", {"playup": None}, playup_group())
        self.assertEqual({c.align_key for c in props["playup"]}, {"match_winner", "match_set_exacta"})
        self.assertEqual(
            {k for k in stale if k[0] == "playup"},
            {("playup", "match_winner"), ("playup", "match_set_exacta")},
        )

    def test_bookie_leaving_the_match_prunes_its_categories(self):
        self.store.merge_detail_props("m1", {"playup": [category("match_winner")]}, playup_group())
        props, _stamps, stale = self.store.merge_detail_props("m1", {}, set())
        self.assertNotIn("playup", props)
        self.assertFalse(any(k[0] == "playup" for k in stale))

    def test_a_category_missing_past_the_staleness_ttl_is_finally_dropped(self):
        from datetime import datetime, timedelta

        self.store.merge_detail_props(
            "m1", {"playup": [category("match_winner"), category("match_set_exacta")]}, playup_group()
        )
        # Backdate the cache entry as if DETAIL_STALE_SECONDS had elapsed with
        # no reconfirmation, rather than sleeping the test.
        cache = self.store._detail_props["m1"]
        cat, _ts = cache[("playup", "match_set_exacta")]
        cache[("playup", "match_set_exacta")] = (
            cat,
            datetime.now() - timedelta(seconds=DETAIL_STALE_SECONDS + 1),
        )
        props, _stamps, stale = self.store.merge_detail_props(
            "m1", {"playup": [category("match_winner")]}, playup_group()
        )
        self.assertEqual({c.align_key for c in props["playup"]}, {"match_winner"})
        self.assertNotIn(("playup", "match_set_exacta"), stale)


class TestColdCacheFallsBackToScannerSweep(unittest.TestCase):
    """Caught live under combined tennis+MLB load: a bookie the background
    scanner had already swept perfectly good recent prices for could still
    render every cell blank on a match's FIRST live detail-view open, purely
    because that on-demand per-match fetch hit a rate limit/timeout before
    the 8s deadline and _detail_props had no prior entry to fall back on --
    see merge_detail_props' docstring."""

    def setUp(self) -> None:
        self.store = DataStore()

    def test_timed_out_fetch_with_cold_cache_uses_scanner_props(self):
        event = _event("sportsbet", "evt1")
        self.store._props["sportsbet"] = {"evt1": [category("match_winner", price=1.5)]}
        scanned_at = datetime.now()
        self.store._scanned[("sportsbet", "evt1")] = scanned_at

        props, stamps, _stale = self.store.merge_detail_props(
            "m1", {"sportsbet": None}, {"sportsbet": event}
        )

        self.assertEqual({c.align_key for c in props["sportsbet"]}, {"match_winner"})
        self.assertEqual(stamps["sportsbet"], scanned_at)

    def test_does_not_override_an_already_warm_cache(self):
        """Once a live fetch has succeeded for this match/bookie once, later
        timeouts must keep using the normal reconfirm/age-out rules, not
        silently reset to whatever the scanner has (which could be a
        different, older snapshot than the detail cache's own last-good)."""
        event = _event("sportsbet", "evt1")
        self.store.merge_detail_props("m1", {"sportsbet": [category("match_winner", price=2.0)]}, {"sportsbet": event})
        self.store._props["sportsbet"] = {"evt1": [category("match_winner", price=1.5)]}

        props, _stamps, stale = self.store.merge_detail_props("m1", {"sportsbet": None}, {"sportsbet": event})

        self.assertEqual(props["sportsbet"][0].lines[0].outcomes[0].price, 2.0)
        self.assertIn(("sportsbet", "match_winner"), stale)

    def test_no_scanner_data_either_leaves_it_blank_rather_than_guessing(self):
        event = _event("sportsbet", "evt1")
        props, stamps, _stale = self.store.merge_detail_props(
            "m1", {"sportsbet": None}, {"sportsbet": event}
        )
        self.assertNotIn("sportsbet", props)
        self.assertNotIn("sportsbet", stamps)


if __name__ == "__main__":
    unittest.main()

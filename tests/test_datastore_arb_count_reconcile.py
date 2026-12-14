"""Regression test for a healed Overview arb count getting silently reverted
(see web/datastore.py::DataStore._merged_count_props).

Caught live: opening an MLB match's detail sheet fetched every bookie live and
found real arbs, healing the Overview's [n/m] via reconcile_counts -- but the
Overview kept snapping back to a stale, near-empty count within seconds. Root
cause: the rotating per-match _Scanner hadn't reached one of the match's
bookies yet (its rotation cadence, or the scan horizon, can leave a bookie
unswept for a while), so DataStore._props never held that bookie's markets.
_recompute_counts built its per-match props straight from self._props, so the
very next coordinator tick -- triggered by any OTHER bookie's ordinary
poll/scan marking the match dirty, which happens constantly -- recomputed the
count from that incomplete data and overwrote the just-healed value right back
down, discarding what the live detail fetch had just found.
"""
import unittest
from datetime import datetime, timezone

from bookviewer.arb_scan import ArbCounts, ArbSummary, count_and_describe_batch
from bookviewer.matching import MatchedEvent
from bookviewer.models import NormalizedEvent
from bookviewer.props import PropCategory, PropLine, PropOutcome
from bookviewer.web.datastore import DataStore


def run_line_category(fav_price: float, dog_price: float) -> PropCategory:
    line = PropLine(
        outcomes=[
            PropOutcome(label="Team A -1.5", price=fav_price),
            PropOutcome(label="Team B +1.5", price=dog_price),
        ]
    )
    return PropCategory(align_key="game_run_line", label="Run Line", lines=[line])


def _event(bookie: str, event_id: str) -> NormalizedEvent:
    return NormalizedEvent(
        bookie=bookie,
        event_id=event_id,
        sport="mlb",
        competition="MLB Test",
        start_time=datetime(2026, 7, 25, 0, 0, tzinfo=timezone.utc),
        side_a="Team A",
        side_b="Team B",
        odds_a=1.9,
        odds_b=1.95,
    )


class TestArbCountSurvivesUnrelatedRecompute(unittest.TestCase):
    def setUp(self) -> None:
        self.store = DataStore(sport="mlb")
        events = {"pinnacle": _event("pinnacle", "a1"), "sportsbet": _event("sportsbet", "b1")}
        self.group = MatchedEvent(key="k1", events=events)
        self.store._matched = [self.group]
        self.store._matched_by_key = {"k1": self.group}
        # The rotating scanner has only reached pinnacle for this match so far --
        # sportsbet's rotation hasn't cycled to it yet.
        self.store._props["pinnacle"] = {"a1": [run_line_category(2.10, 1.60)]}

    def test_healed_count_is_not_reverted_by_a_later_unrelated_recompute(self):
        # The user opens the detail sheet: its live per-match fetch reaches
        # both bookies and finds a real arb, caching it in _detail_props and
        # healing the Overview's count via reconcile_counts.
        self.store.merge_detail_props(
            "k1",
            {"pinnacle": [run_line_category(2.10, 1.60)], "sportsbet": [run_line_category(1.70, 2.30)]},
            self.group.events,
        )
        merged = self.store._merged_count_props("k1", self.group)
        counts, summary = count_and_describe_batch({"k1": merged}, self.store.bookie_order)["k1"]
        self.assertEqual(counts.total, 1)
        self.store.reconcile_counts("k1", counts, summary)
        self.assertEqual(self.store._arb_counts["k1"].total, 1)

        # An unrelated tick -- e.g. pinnacle's own next poll/scan marking this
        # match dirty again, nothing to do with sportsbet -- must not silently
        # drop sportsbet's just-fetched market and revert the healed count.
        self.store._count_dirty.add("k1")
        self.store._recompute_counts()

        self.assertEqual(self.store._arb_counts["k1"].total, 1)
        self.assertIsNotNone(self.store._arb_summaries.get("k1"))

    def test_merged_count_props_keeps_a_bookie_only_known_via_detail_cache(self):
        """The scanner cache alone is missing sportsbet entirely; the merged
        view used for counting must still include it once the detail sheet
        has confirmed it live."""
        self.store.merge_detail_props(
            "k1",
            {"pinnacle": [run_line_category(2.10, 1.60)], "sportsbet": [run_line_category(1.70, 2.30)]},
            self.group.events,
        )
        merged = self.store._merged_count_props("k1", self.group)
        self.assertEqual(set(merged), {"pinnacle", "sportsbet"})


class TestFresherSourceWinsPerCategory(unittest.TestCase):
    """The merged count view must take whichever cache confirmed each category
    more recently -- not blanket-prefer the detail cache.

    Caught live: the swept Overview count kept reverting to a stale, wrong
    value for a match whose detail sheet had been opened a while ago. A bulk
    bookie's board sweep refreshes self._props every tick, but a now-stale
    price left in self._detail_props by that old detail open was overriding the
    much fresher scan price for the same market -- turning a Total Runs line
    that had ticked back into a usable arb, and a Stolen Bases arb whose books
    the sweep had since refreshed, invisible to the count.
    """

    def setUp(self) -> None:
        self.store = DataStore(sport="mlb")
        events = {"pinnacle": _event("pinnacle", "a1"), "sportsbet": _event("sportsbet", "b1")}
        self.group = MatchedEvent(key="k1", events=events)
        self.store._matched = [self.group]
        self.store._matched_by_key = {"k1": self.group}
        self.old = datetime(2026, 7, 25, 0, 0)
        self.new = datetime(2026, 7, 25, 1, 0)

    def _stale_detail(self, category_by_bookie):
        # A non-arbing snapshot left behind by an earlier detail-sheet open.
        self.store._detail_props["k1"] = {
            (bookie, cat.align_key): (cat, self.old)
            for bookie, cat in category_by_bookie.items()
        }

    def _fresh_scan(self, category_by_bookie):
        for bookie, cat in category_by_bookie.items():
            event_id = self.group.events[bookie].event_id
            self.store._props[bookie] = {event_id: [cat]}
            self.store._scanned[(bookie, event_id)] = self.new

    def test_fresh_scan_beats_stale_detail(self):
        # Detail cache (old): does not arb. Best A 1.70, best B 1.60 -> >1.
        self._stale_detail(
            {"pinnacle": run_line_category(1.50, 1.60), "sportsbet": run_line_category(1.70, 1.55)}
        )
        # Scan cache (new): arbs. Best A 2.10, best B 2.30 -> <1.
        self._fresh_scan(
            {"pinnacle": run_line_category(2.10, 1.60), "sportsbet": run_line_category(1.70, 2.30)}
        )
        merged = self.store._merged_count_props("k1", self.group)
        counts, _ = count_and_describe_batch({"k1": merged}, self.store.bookie_order)["k1"]
        self.assertEqual(counts.total, 1)

    def test_fresh_detail_still_beats_stale_scan(self):
        # The other direction: a per-match bookie the sweep reached long ago,
        # then refreshed live by a recent detail open, must use the detail price.
        # Scan (old): does not arb.
        for bookie, cat in {
            "pinnacle": run_line_category(1.50, 1.60),
            "sportsbet": run_line_category(1.70, 1.55),
        }.items():
            event_id = self.group.events[bookie].event_id
            self.store._props[bookie] = {event_id: [cat]}
            self.store._scanned[(bookie, event_id)] = self.old
        # Detail (new): arbs.
        self.store._detail_props["k1"] = {
            (bookie, cat.align_key): (cat, self.new)
            for bookie, cat in {
                "pinnacle": run_line_category(2.10, 1.60),
                "sportsbet": run_line_category(1.70, 2.30),
            }.items()
        }
        merged = self.store._merged_count_props("k1", self.group)
        counts, _ = count_and_describe_batch({"k1": merged}, self.store.bookie_order)["k1"]
        self.assertEqual(counts.total, 1)


if __name__ == "__main__":
    unittest.main()

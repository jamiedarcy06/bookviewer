"""The coordinator recounts only matches whose count inputs actually changed
(see web/datastore.py::DataStore._on_props_ready and _recompute_match).

Caught live 2026-10-15: every bulk bookie tick dirtied every match it swept,
and every moneyline price move re-matched and then dirtied EVERY match with
props -- so the whole tennis board's arb scan re-ran back to back, ~2s a pass
under GIL contention. Identical re-deliveries and price-only re-matches must
now leave the dirty set alone, while a real change still recounts.
"""
import unittest
from datetime import datetime, timezone

from bookviewer.matching import MatchedEvent
from bookviewer.models import NormalizedEvent
from bookviewer.props import PropCategory, PropLine, PropOutcome
from bookviewer.web.datastore import DataStore


def _category(price_a: float, price_b: float) -> PropCategory:
    line = PropLine(
        outcomes=[PropOutcome(label="Team A -1.5", price=price_a), PropOutcome(label="Team B +1.5", price=price_b)]
    )
    return PropCategory(align_key="game_run_line", label="Run Line", lines=[line])


def _event(bookie: str, event_id: str, odds_a: float = 1.9) -> NormalizedEvent:
    return NormalizedEvent(
        bookie=bookie,
        event_id=event_id,
        sport="mlb",
        competition="MLB Test",
        start_time=datetime(2026, 7, 25, 0, 0, tzinfo=timezone.utc),
        side_a="Team A",
        side_b="Team B",
        odds_a=odds_a,
        odds_b=1.95,
    )


class TestPropsDirtyTracking(unittest.TestCase):
    def setUp(self) -> None:
        self.store = DataStore(sport="mlb")
        events = {"pinnacle": _event("pinnacle", "a1"), "tab": _event("tab", "b1")}
        self.group = MatchedEvent(key="k1", events=events)
        self.store._matched = [self.group]
        self.store._matched_by_key = {"k1": self.group}
        now = datetime.now()
        self.store._on_props_ready("pinnacle", {"a1": [_category(2.1, 1.6)]}, {"a1": now})
        self.store._count_dirty.clear()

    def test_identical_redelivery_is_not_dirty_but_ages_advance(self):
        self.store._scanned_at["k1"] = datetime(2000, 1, 1)
        later = datetime.now()
        self.store._on_props_ready("pinnacle", {"a1": [_category(2.1, 1.6)]}, {"a1": later})
        self.assertEqual(self.store._count_dirty, set())
        self.assertEqual(self.store._scanned_at["k1"], later)

    def test_changed_price_is_dirty(self):
        self.store._on_props_ready("pinnacle", {"a1": [_category(2.2, 1.6)]}, {"a1": datetime.now()})
        self.assertEqual(self.store._count_dirty, {"k1"})

    def test_cleared_removal_is_dirty_even_with_identical_props(self):
        self.store._removed_cells["k1"] = {("game_run_line", "Team A -1.5", "pinnacle")}
        self.store._on_props_ready("pinnacle", {"a1": [_category(2.1, 1.6)]}, {"a1": datetime.now()})
        self.assertEqual(self.store._count_dirty, {"k1"})
        self.assertNotIn("k1", self.store._removed_cells)


class TestRematchDirtyTracking(unittest.TestCase):
    def setUp(self) -> None:
        self.store = DataStore(sport="mlb")
        self.store._props["pinnacle"] = {"a1": [_category(2.1, 1.6)]}

    def _rematch(self, events: dict[str, list[NormalizedEvent]]) -> set[str]:
        self.store._latest_events = events
        self.store._count_dirty.clear()
        self.store._recompute_match()
        return set(self.store._count_dirty)

    def test_price_only_rematch_does_not_recount(self):
        first = self._rematch({"pinnacle": [_event("pinnacle", "a1")], "tab": [_event("tab", "b1")]})
        self.assertEqual(len(first), 1)  # brand-new group: counted once
        again = self._rematch({"pinnacle": [_event("pinnacle", "a1", odds_a=2.4)], "tab": [_event("tab", "b1")]})
        self.assertEqual(again, set())

    def test_book_joining_the_group_recounts(self):
        self._rematch({"pinnacle": [_event("pinnacle", "a1")], "tab": [_event("tab", "b1")]})
        joined = self._rematch(
            {
                "pinnacle": [_event("pinnacle", "a1")],
                "tab": [_event("tab", "b1")],
                "unibet": [_event("unibet", "c1")],
            }
        )
        self.assertEqual(len(joined), 1)


if __name__ == "__main__":
    unittest.main()

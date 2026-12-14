"""Regression tests for the detail sheet's moneyline fallback: the Match
Winner row should never be blank for a bookie already listing this match,
even when that bookie's own per-match props fetch didn't supply a
match_winner category this cycle -- see props.moneyline_category_from_event
and web/app.py::_with_moneyline_fallback.
"""
import unittest
from datetime import datetime, timezone

from bookviewer.models import NormalizedEvent
from bookviewer.props import PropCategory, PropLine, PropOutcome, moneyline_category_from_event
from bookviewer.web.app import _with_moneyline_fallback


def _event(bookie: str, odds_a=1.5, odds_b=2.5, executable_a=None, executable_b=None) -> NormalizedEvent:
    return NormalizedEvent(
        bookie=bookie,
        event_id="e1",
        sport="tennis",
        competition="ATP Test Open",
        start_time=datetime(2026, 7, 23, 12, 0, tzinfo=timezone.utc),
        side_a="Player One",
        side_b="Player Two",
        odds_a=odds_a,
        odds_b=odds_b,
        executable_odds_a=executable_a,
        executable_odds_b=executable_b,
    )


def _category(align_key: str) -> PropCategory:
    return PropCategory(
        align_key=align_key, label=align_key,
        lines=[PropLine(outcomes=[PropOutcome(label="A", price=2.0)])],
    )


class TestMoneylineCategoryFromEvent(unittest.TestCase):
    def test_builds_a_two_way_match_winner_category(self):
        category = moneyline_category_from_event(_event("betr"))
        self.assertEqual(category.align_key, "match_winner")
        outcomes = category.lines[0].outcomes
        self.assertEqual([o.label for o in outcomes], ["Player One", "Player Two"])
        self.assertEqual([o.price for o in outcomes], [1.5, 2.5])

    def test_carries_executable_price_through_for_order_book_exchanges(self):
        category = moneyline_category_from_event(
            _event("polymarket", odds_a=1.5, odds_b=2.5, executable_a=1.4, executable_b=2.6)
        )
        outcomes = category.lines[0].outcomes
        self.assertEqual(outcomes[0].executable_price, 1.4)
        self.assertEqual(outcomes[1].executable_price, 2.6)

    def test_none_when_either_side_is_suspended(self):
        self.assertIsNone(moneyline_category_from_event(_event("betr", odds_a=None)))
        self.assertIsNone(moneyline_category_from_event(_event("betr", odds_b=None)))


class TestWithMoneylineFallback(unittest.TestCase):
    def test_fills_a_blank_bookie_from_the_live_moneyline(self):
        """A bookie whose per-match props fetch returned nothing at all for
        this match (failed, or not yet swept) still gets a Match Winner row,
        sourced from the group's own NormalizedEvent."""
        group_events = {"betr": _event("betr")}
        out = _with_moneyline_fallback({}, group_events)
        self.assertEqual({c.align_key for c in out["betr"]}, {"match_winner"})

    def test_does_not_touch_a_bookie_that_already_has_match_winner(self):
        """A bookie's own props fetch already supplied a match_winner category
        -- the fallback must not add a second, conflicting one."""
        existing = [_category("match_winner")]
        group_events = {"betr": _event("betr")}
        out = _with_moneyline_fallback({"betr": existing}, group_events)
        self.assertEqual(out["betr"], existing)

    def test_leaves_other_categories_for_that_bookie_untouched(self):
        existing = [_category("match_set_handicap")]
        group_events = {"betr": _event("betr")}
        out = _with_moneyline_fallback({"betr": existing}, group_events)
        keys = {c.align_key for c in out["betr"]}
        self.assertEqual(keys, {"match_set_handicap", "match_winner"})

    def test_skips_a_bookie_whose_moneyline_is_itself_suspended(self):
        """No usable moneyline to fall back on -- stays blank rather than
        inventing a one-legged market."""
        group_events = {"betr": _event("betr", odds_a=None)}
        out = _with_moneyline_fallback({}, group_events)
        self.assertNotIn("betr", out)

    def test_does_not_mutate_the_input_dict(self):
        existing = [_category("match_set_handicap")]
        props_by_bookie = {"betr": existing}
        group_events = {"betr": _event("betr")}
        _with_moneyline_fallback(props_by_bookie, group_events)
        self.assertEqual(props_by_bookie["betr"], existing)  # unchanged, no match_winner appended in place


if __name__ == "__main__":
    unittest.main()

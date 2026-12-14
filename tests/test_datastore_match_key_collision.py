"""Regression test for DataStore._recompute_match's handling of two
DIFFERENT real-world fixtures colliding on the same match_key (see
web/datastore.py).

matching.py's match_key is deliberately name-tokens-only, with no date or
time component -- its own docstring: "Stable identity for a real-world
match, independent of bookie/id... Used as the UI row key and to track
open detail tabs across poll cycles." That's the right call for keeping an
open detail tab's identity stable while its own bookies' prices refresh,
but it means two GENUINELY DIFFERENT matches between similarly-named
players (e.g. a stale/rescheduled contract on one bookie for a different
day, still sitting on that bookie's board, colliding with today's real
match every other bookie has) can produce two separate MatchedEvent groups
with the identical key.

Caught live: a lone-bookie leftover group (one bookie, a different day's
contract) was silently overwriting a group every other bookie -- including
one just added -- had correctly matched into, in the plain
`{g.key: g for g in matched}` dict _recompute_match used to build
_matched_by_key. The Overview grid looked right (it renders from the full
`matched` list, unaffected), but /api/match?key=... (which reads
_matched_by_key) served the sparse, wrong group -- so clicking into a
correctly-matched row opened a detail sheet with almost nothing in it.
"""
import unittest
from datetime import datetime, timedelta, timezone

from bookviewer.models import NormalizedEvent
from bookviewer.web.datastore import DataStore


def _event(bookie: str, event_id: str, start_time: datetime) -> NormalizedEvent:
    return NormalizedEvent(
        bookie=bookie,
        event_id=event_id,
        sport="tennis",
        competition="ATP Test Open",
        start_time=start_time,
        side_a="Alejandro Tabilo",
        side_b="Tiago Torres",
        odds_a=1.5,
        odds_b=2.5,
    )


class TestMatchKeyCollisionPrefersTheRicherGroup(unittest.TestCase):
    def test_richer_group_wins_regardless_of_bookie_iteration_order(self):
        day_two = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
        day_one = day_two - timedelta(hours=30)  # outside the 18h matching window from day_two

        store = DataStore()
        # A lone leftover on one bookie for a different day -- forms its own
        # single-bookie group (nothing else is within 18h of it).
        # Three bookies all agreeing on TODAY's real fixture -- forms a
        # separate, richer group with the SAME match_key (identical names).
        #
        # Dict insertion order matters here and is deliberately NOT
        # "stale bookie first": a plain {g.key: g for g in matched}
        # comprehension (the pre-fix code) picks whichever group
        # match_events_only happens to emit last, which is order-sensitive
        # -- verified live, sweeping every permutation of these four
        # bookies' insertion order: "stale entry first" happens to produce
        # the right answer by accident, every other ordering picks the
        # wrong, sparse group. This ordering (stale entry NOT first) is one
        # that reliably reproduced the bug pre-fix.
        store._latest_events = {
            "polymarket": [_event("polymarket", "POLY-REAL", day_two)],
            "kalshi": [_event("kalshi", "KALSHI-STALE-DAY-ONE", day_one)],
            "betfair": [_event("betfair", "BETFAIR-REAL", day_two)],
            "bet365": [_event("bet365", "BET365-REAL", day_two)],
        }

        store._recompute_match()

        # Both groups exist in the full list (the Overview grid's source).
        group_sizes = [len(g.bookies) for g in store._matched]
        self.assertIn(3, group_sizes)
        self.assertIn(1, group_sizes)

        # But the key lookup (/api/match's source) must resolve to the
        # richer, 3-bookie group -- not whichever happened to iterate last.
        key = next(g.key for g in store._matched if len(g.bookies) == 3)
        resolved = store.group_for(key)
        self.assertIsNotNone(resolved)
        self.assertEqual(len(resolved.bookies), 3)
        self.assertEqual(resolved.bookies, frozenset({"polymarket", "betfair", "bet365"}))


if __name__ == "__main__":
    unittest.main()

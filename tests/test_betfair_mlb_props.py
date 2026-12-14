"""Regression tests for Betfair's MLB support: betfair_mlb_align_key (a
DELIBERATELY separate function from betfair_align_key -- COMBINED_TOTAL and
HANDICAP are the same marketType codes tennis's own match_total_games/
match_games_handicap use, but mean runs, not games, for baseball; sharing
the function directly would have silently mislabelled the unit), and
_to_normalized's `sport` param plus the sport-gated match_url slug.

Every value below is a real one captured live off api.betfair.com on
2026-07-23 -- the San Diego Padres @ Atlanta Braves market (id 1.260320524).
See docs/betfair_mlb.txt.
"""
import unittest
from datetime import datetime, timezone

from bookviewer.bookies.betfair import BetfairClient
from bookviewer.models import NormalizedEvent
from bookviewer.props import betfair_align_key, betfair_mlb_align_key, is_verified_market


class TestBetfairMlbAlignKey(unittest.TestCase):
    def test_mlb_markets(self):
        self.assertEqual(betfair_mlb_align_key("MATCH_ODDS"), "match_winner")
        self.assertEqual(betfair_mlb_align_key("COMBINED_TOTAL"), "game_total_runs")
        self.assertEqual(betfair_mlb_align_key("HANDICAP"), "game_run_line")

    def test_unmapped_falls_back_to_namespaced_mlb_key(self):
        self.assertEqual(betfair_mlb_align_key("SET_WINNER"), "betfair_only:mlb:SET_WINNER")

    def test_arb_gating_of_the_mapped_keys(self):
        for key in ("match_winner", "game_run_line", "game_total_runs"):
            self.assertTrue(is_verified_market(key), key)

    def test_the_collision_this_caught_before_shipping(self):
        """COMBINED_TOTAL/HANDICAP mean a completely different unit (runs,
        not games) for baseball than they do for tennis -- the two functions
        must disagree on these two codes, proving betfair_mlb_align_key is
        genuinely doing something different, not a redundant duplicate."""
        self.assertNotEqual(betfair_align_key("COMBINED_TOTAL"), betfair_mlb_align_key("COMBINED_TOTAL"))
        self.assertNotEqual(betfair_align_key("HANDICAP"), betfair_mlb_align_key("HANDICAP"))
        # MATCH_ODDS is the one code that's genuinely the same concept both
        # sports (a plain two-way moneyline) -- the two functions should
        # agree here, unlike the two above.
        self.assertEqual(betfair_align_key("MATCH_ODDS"), betfair_mlb_align_key("MATCH_ODDS"))


def _runner(selection_id: int, name: str) -> dict:
    return {"selectionId": selection_id, "runnerName": name}


def _book_runner(selection_id: int, back: float, lay: float | None = None) -> dict:
    ex = {"availableToBack": [{"price": back, "size": 100.0}]}
    if lay is not None:
        ex["availableToLay"] = [{"price": lay, "size": 100.0}]
    return {"selectionId": selection_id, "ex": ex}


class TestToNormalizedMlb(unittest.TestCase):
    def _market(self) -> dict:
        return {
            "marketId": "1.260320524",
            "marketName": "Moneyline",
            "event": {"id": "35851818", "name": "San Diego Padres @ Atlanta Braves", "openDate": "2026-07-23T16:15:00.000Z"},
            "competition": {"name": "Major League Baseball"},
            "runners": [_runner(29177, "San Diego Padres"), _runner(7100960, "Atlanta Braves")],
        }

    def _book(self) -> dict:
        return {
            "status": "OPEN",
            "inplay": False,
            "runners": [_book_runner(29177, 3.25, 3.4), _book_runner(7100960, 1.42, 1.44)],
        }

    def test_tags_mlb_sport_and_competition(self):
        event = BetfairClient._to_normalized(self._market(), self._book(), sport="mlb")
        self.assertEqual(event.sport, "mlb")
        self.assertEqual(event.competition, "Major League Baseball")
        self.assertEqual(event.side_a, "San Diego Padres")
        self.assertEqual(event.side_b, "Atlanta Braves")

    def test_default_sport_is_still_tennis(self):
        event = BetfairClient._to_normalized(self._market(), self._book())
        self.assertEqual(event.sport, "tennis")


class TestMatchUrlSportSlug(unittest.TestCase):
    def _event(self, sport: str) -> NormalizedEvent:
        return NormalizedEvent(
            bookie="betfair",
            event_id="1.260320524",
            sport=sport,
            competition="Major League Baseball",
            start_time=datetime(2026, 7, 23, 16, 15, tzinfo=timezone.utc),
            side_a="San Diego Padres",
            side_b="Atlanta Braves",
            odds_a=3.3,
            odds_b=1.43,
        )

    def test_mlb_uses_the_baseball_slug(self):
        client = BetfairClient.__new__(BetfairClient)
        url = client.match_url(self._event("mlb"))
        self.assertEqual(url, "https://www.betfair.com/exchange/plus/baseball/market/1.260320524")

    def test_tennis_slug_is_unchanged(self):
        client = BetfairClient.__new__(BetfairClient)
        url = client.match_url(self._event("tennis"))
        self.assertEqual(url, "https://www.betfair.com/exchange/plus/tennis/market/1.260320524")


if __name__ == "__main__":
    unittest.main()

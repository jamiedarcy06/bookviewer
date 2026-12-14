"""fetch_board() contract tests for the bulk bookies whose moneyline and props
come from the same board response.

The web DataStore drives bulk bookies through one fetch_board() per tick
instead of a separate moneyline poll (fetch_tennis_events) plus a market scan
(fetch_all_props). For that to be a safe substitution, fetch_board must return
*exactly* what the two separate calls would have -- and it must fetch the shared
board only once (the whole point: no redundant second download).

Each test stubs the client's network seam with canned data (no network) and
asserts both properties. The five clients below override fetch_board; TAB and
Betfair deliberately keep the base composing default and aren't covered here.
"""
import json
import unittest
from unittest.mock import patch

from bookviewer.bookies.crownbet import CrownbetClient
from bookviewer.bookies.kalshi import KalshiClient
from bookviewer.bookies.palmerbet import PalmerbetClient
from bookviewer.bookies.pinnacle import PinnacleClient
from bookviewer.bookies.polymarket import PolymarketClient


class _BoardContractMixin:
    """Assert fetch_board == (fetch_tennis_events, fetch_all_props) on identical
    underlying data, and that the shared board fetch happens once."""

    def _make_client(self):
        raise NotImplementedError

    # Name of the method to stub, and the canned value it returns.
    seam_name: str
    seam_return = None

    def test_board_matches_the_two_separate_calls(self):
        client = self._make_client()
        with patch.object(client, self.seam_name, return_value=self.seam_return):
            events = client.fetch_tennis_events()
            props = client.fetch_all_props([e.event_id for e in events])
            board_events, board_props = client.fetch_board()
        self.assertTrue(events, "canned data should yield at least one event")
        self.assertEqual(board_events, events)
        self.assertEqual(board_props, props)

    def test_board_fetches_the_shared_seam_once(self):
        client = self._make_client()
        with patch.object(client, self.seam_name, return_value=self.seam_return) as seam:
            client.fetch_board()
        self.assertEqual(seam.call_count, 1)


class TestPinnacleBoard(_BoardContractMixin, unittest.TestCase):
    seam_name = "_fetch_board_raw"
    seam_return = (
        [
            {
                "id": 1,
                "hasMarkets": True,
                "participants": [
                    {"alignment": "home", "name": "Andrey Rublev"},
                    {"alignment": "away", "name": "Luciano Darderi"},
                ],
                "league": {"name": "ATP"},
                "startTime": "2026-07-22T06:30:00Z",
                "isLive": False,
            }
        ],
        [
            {
                "matchupId": 1,
                "type": "moneyline",
                "period": 0,
                "status": "open",
                "prices": [
                    {"designation": "home", "points": None, "price": -147},
                    {"designation": "away", "points": None, "price": 119},
                ],
            }
        ],
    )

    def _make_client(self):
        return PinnacleClient()


class TestPolymarketBoard(_BoardContractMixin, unittest.TestCase):
    seam_name = "_fetch_events"
    seam_return = [
        {
            "id": "p1",
            "slug": "a-vs-b",
            "volume": 1000.0,
            "startDate": "2026-07-18 20:00:00+00",
            "teams": [
                {"ordering": "home", "name": "Player A"},
                {"ordering": "away", "name": "Player B"},
            ],
            "markets": [
                {
                    "sportsMarketType": "moneyline",
                    "active": True,
                    "closed": False,
                    "archived": False,
                    "bestBid": 0.48,
                    "bestAsk": 0.52,
                    "spread": 0.04,
                    "question": "Who wins",
                    "gameStartTime": "2026-07-18 20:00:00+00",
                    "line": None,
                    "outcomes": json.dumps(["Player A", "Player B"]),
                    "clobTokenIds": json.dumps(["t0", "t1"]),
                    "conditionId": "cond1",
                }
            ],
        }
    ]

    def _make_client(self):
        return PolymarketClient()


class TestKalshiBoard(_BoardContractMixin, unittest.TestCase):
    seam_name = "_fetch_series_events"

    # Kalshi lists multiple series (two tour, two exact-score), so the seam is
    # called per series rather than once -- fetch_board still fetches each
    # exactly once, which is the saving vs the two separate calls re-listing
    # them. So this client asserts consistency but not a single seam call.
    _MONEYLINE_EVENT = {
        "event_ticker": "KXATPMATCH-26JUL19RUBDAR",
        "mutually_exclusive": True,
        "product_metadata": {"competition": "ATP"},
        "markets": [
            {
                "market_type": "binary",
                "yes_sub_title": "Rublev",
                "yes_bid_dollars": "0.55",
                "yes_ask_dollars": "0.58",
                "occurrence_datetime": "2026-07-19T06:30:00Z",
                "volume": 100,
            },
            {
                "market_type": "binary",
                "yes_sub_title": "Darderi",
                "yes_bid_dollars": "0.42",
                "yes_ask_dollars": "0.45",
                "occurrence_datetime": "2026-07-19T06:30:00Z",
                "volume": 100,
            },
        ],
    }

    def _fake_series(self, series):
        return [self._MONEYLINE_EVENT] if series == "KXATPMATCH" else []

    def _make_client(self):
        return KalshiClient()

    def test_board_matches_the_two_separate_calls(self):
        client = self._make_client()
        with patch.object(client, self.seam_name, side_effect=self._fake_series):
            events = client.fetch_tennis_events()
            props = client.fetch_all_props([e.event_id for e in events])
            board_events, board_props = client.fetch_board()
        self.assertTrue(events)
        self.assertEqual(board_events, events)
        self.assertEqual(board_props, props)

    def test_board_lists_each_series_once(self):
        client = self._make_client()
        with patch.object(client, self.seam_name, side_effect=self._fake_series) as seam:
            client.fetch_board()
        listed = [call.args[0] for call in seam.call_args_list]
        self.assertEqual(sorted(listed), sorted(set(listed)), "no series listed twice")

    def test_board_fetches_the_shared_seam_once(self):
        # Not applicable: Kalshi lists several series, one call each -- covered
        # by test_board_lists_each_series_once instead.
        self.skipTest("multi-series client; see test_board_lists_each_series_once")


class TestCrownbetBoard(_BoardContractMixin, unittest.TestCase):
    seam_name = "_events_for_competitions"
    seam_return = [
        {
            "id": "cb1",
            "name": "Player A vs Player B",
            "status": "prematch",
            "start_date": "2026-07-22T06:30:00Z",
            "markets": [
                {
                    "id": "m1",
                    "event_id": "cb1",
                    "name": "Head To Head",
                    "status": "open",
                    "display_flag": True,
                    "selections": [
                        {"id": "s1", "name": "Player A", "odds": "1.80", "status": "trading"},
                        {"id": "s2", "name": "Player B", "odds": "2.00", "status": "trading"},
                    ],
                }
            ],
        }
    ]

    def _make_client(self):
        client = CrownbetClient()
        # fetch_tennis_events/fetch_board read competition names from this cache
        # (normally populated by the real _events_for_competitions we're stubbing).
        client._event_competition["cb1"] = "comp1"
        return client

    def test_board_matches_the_two_separate_calls(self):
        client = self._make_client()
        with patch.object(client, "_competitions", return_value=[("comp1", "ATP Cup")]):
            with patch.object(client, self.seam_name, return_value=self.seam_return):
                events = client.fetch_tennis_events()
                props = client.fetch_all_props([e.event_id for e in events])
                board_events, board_props = client.fetch_board()
        self.assertTrue(events)
        self.assertEqual(board_events, events)
        self.assertEqual(board_props, props)

    def test_board_fetches_the_shared_seam_once(self):
        client = self._make_client()
        with patch.object(client, "_competitions", return_value=[("comp1", "ATP Cup")]):
            with patch.object(client, self.seam_name, return_value=self.seam_return) as seam:
                client.fetch_board()
        self.assertEqual(seam.call_count, 1)


def _pb_team(title, price):
    return {"competitorId": "c", "title": title, "win": {"price": price, "title": "Match Result"}}


class TestPalmerbetBoard(_BoardContractMixin, unittest.TestCase):
    seam_name = "_all_matches"
    seam_return = [
        {
            "eventId": "e1",
            "startTime": "2026-07-22T06:30:00Z",
            "status": "NotStarted",
            "homeTeam": _pb_team("Yi Zhou", 1.65),
            "awayTeam": _pb_team("Luka Pavlovic", 2.16),
            "paths": [
                {"title": "ATP Kitzbuhel", "isEventGroup": True, "sportType": "Tennis"},
            ],
            "additionalMarkets": [
                {
                    "title": "Total Games",
                    "type": "TotalGames",
                    "handicap": 16.5,
                    "outcomes": [
                        {"title": "Over 16.5", "price": 1.78},
                        {"title": "Under 16.5", "price": 2.04},
                    ],
                }
            ],
        }
    ]

    def _make_client(self):
        return PalmerbetClient()


if __name__ == "__main__":
    unittest.main()

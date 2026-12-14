"""The last-good detail standin: a bookie whose events board is built from
per-match detail calls (pointsbet/tab MLB/AFL/NRL -- their match listing carries
no prices) must not blank a match's moneyline off the overview just because that
one match's detail fetch failed transiently while the book still lists it.

See BookieClient._detail_or_last_good. Two layers of coverage:

  * the shared helper itself, client-agnostic (both clients ride the exact same
    method, so this is where the fresh/standin/expiry/prune logic is proven); and
  * the wiring, once per client whose parse differs (pointsbet numeric-key event
    detail, tab name-keyed Head-To-Head detail), proving a real per-match failure
    keeps the stale-priced event on the board and a genuine delist drops it.
"""
import unittest
from unittest.mock import patch

from bookviewer.bookies.base import BookieClient
from bookviewer.bookies.pointsbet import (
    COMPETITION_EVENTS_URL,
    EVENT_URL,
    MLB_COMPETITIONS_URL,
    PointsbetClient,
)
from bookviewer.bookies.tab import TabClient


def _boom():
    raise RuntimeError("503 Service Unavailable")


class _StubClient(BookieClient):
    name = "stub"
    poll_interval_seconds = 15.0

    def fetch_tennis_events(self):
        return []

    def fetch_match_props(self, event_id):
        return []


class TestDetailOrLastGood(unittest.TestCase):
    """The shared helper both pointsbet and tab ride."""

    def test_fresh_fetch_returned_and_cached(self):
        client = _StubClient()
        self.assertEqual(client._detail_or_last_good("k", lambda: {"v": 1}), {"v": 1})

    def test_failure_standins_the_last_good(self):
        client = _StubClient()
        client._detail_or_last_good("k", lambda: {"v": 1})  # prime the cache
        self.assertEqual(client._detail_or_last_good("k", _boom), {"v": 1})

    def test_failure_with_no_standin_returns_none(self):
        # Same as the old bare try/except `continue`: nothing to stand in with.
        client = _StubClient()
        self.assertIsNone(client._detail_or_last_good("k", _boom))

    def test_standin_expires_past_max_age(self):
        client = _StubClient()
        client._detail_or_last_good("k", lambda: {"v": 1})
        # A negative window forces the freshest possible standin to read as
        # too old, so a book with a permanently-broken match can't ride frozen
        # odds forever.
        self.assertIsNone(client._detail_or_last_good("k", _boom, max_age_seconds=-1))

    def test_prune_drops_unlisted_keeps_listed(self):
        client = _StubClient()
        client._detail_or_last_good("a", lambda: {"v": 1})
        client._detail_or_last_good("b", lambda: {"v": 2})
        client._prune_last_good_detail({"a"})  # only "a" is still listed
        self.assertEqual(client._detail_or_last_good("a", _boom), {"v": 1})  # kept
        self.assertIsNone(client._detail_or_last_good("b", _boom))  # pruned

    def test_prune_is_a_noop_before_any_use(self):
        _StubClient()._prune_last_good_detail({"a"})  # must not raise


# -- pointsbet wiring --------------------------------------------------------


def _pb_mlb_detail(key: str, price_home: float) -> dict:
    return {
        "key": key,
        "homeTeam": f"Home {key}",
        "awayTeam": f"Away {key}",
        "competitionName": "MLB",
        "startsAt": "2026-07-27T00:00:00Z",
        "isLive": False,
        "fixedOddsMarkets": [
            {
                "eventClass": "Moneyline OF",
                "eventName": "Moneyline",
                "isOpenForBetting": True,
                "outcomes": [
                    {"key": "1", "name": f"Home {key}", "points": 0.0, "price": price_home, "isOpenForBetting": True},
                    {"key": "2", "name": f"Away {key}", "points": 0.0, "price": 2.0, "isOpenForBetting": True},
                ],
            }
        ],
    }


class _PbFeed:
    def __init__(self):
        self.event_keys = ["e1", "e2"]
        self.fail: set[str] = set()
        self.price = {"e1": 1.5, "e2": 1.7}

    def get(self, url, params=None):
        if url == MLB_COMPETITIONS_URL:
            return {"locales": [{"competitions": [{"name": "MLB", "key": "comp1"}]}]}
        if url == COMPETITION_EVENTS_URL.format(key="comp1"):
            return {"events": [{"key": k} for k in self.event_keys], "nextPage": None}
        for key in ("e1", "e2"):
            if url == EVENT_URL.format(key=key):
                if key in self.fail:
                    raise RuntimeError("503 boom")
                return _pb_mlb_detail(key, self.price[key])
        raise AssertionError(f"unexpected url {url}")


class TestPointsbetBoardStandin(unittest.TestCase):
    def test_transient_failure_keeps_stale_priced_event(self):
        client = PointsbetClient()
        feed = _PbFeed()
        with patch.object(client, "_get", side_effect=feed.get):
            events1, _props1 = client.fetch_mlb_board()
            self.assertEqual({e.event_id for e in events1}, {"e1", "e2"})

            feed.fail.add("e1")  # e1's detail now 503s
            feed.price["e2"] = 1.9  # e2 moves
            events2, _props2 = client.fetch_mlb_board()

        by_id = {e.event_id: e for e in events2}
        self.assertEqual(set(by_id), {"e1", "e2"}, "e1 must not blank off the board")
        self.assertEqual(by_id["e1"].odds_a, 1.5, "e1 stood in on its last-good price")
        self.assertEqual(by_id["e2"].odds_a, 1.9, "e2 refreshed live")

    def test_genuine_delist_drops_and_prunes(self):
        client = PointsbetClient()
        feed = _PbFeed()
        with patch.object(client, "_get", side_effect=feed.get):
            client.fetch_mlb_board()
            feed.event_keys = ["e2"]  # e1 gone from the listing entirely
            events, _ = client.fetch_mlb_board()
        self.assertEqual({e.event_id for e in events}, {"e2"})
        self.assertNotIn("e1", client.__dict__.get("_last_good_detail", {}), "standin pruned")


# -- tab wiring --------------------------------------------------------------


def _tab_mlb_detail(name: str, price_home: float) -> dict:
    home, away = name.split(" v ")
    return {
        "name": name,
        "startTime": "2026-07-27T00:00:00Z",
        "markets": [
            {
                "betOption": "Head To Head",
                "name": "Head To Head",
                "propositions": [
                    {"position": "HOME", "name": home, "returnWin": price_home, "isOpen": True},
                    {"position": "AWAY", "name": away, "returnWin": 2.0, "isOpen": True},
                ],
            }
        ],
    }


class _TabFeed:
    def __init__(self):
        self.names = ["Atlanta v San Diego", "New York v Los Angeles"]
        self.fail: set[str] = set()
        self.price = {"Atlanta v San Diego": 1.5, "New York v Los Angeles": 1.7}

    def listing(self, url, params=None):
        return {"matches": [{"name": n} for n in self.names]}

    def detail(self, name):
        if name in self.fail:
            raise RuntimeError("503 boom")
        return _tab_mlb_detail(name, self.price[name])


class TestTabBoardStandin(unittest.TestCase):
    def test_transient_failure_keeps_stale_priced_event(self):
        client = TabClient()
        feed = _TabFeed()
        with patch.object(client, "_get", side_effect=feed.listing), patch.object(
            client, "_get_mlb_match", side_effect=feed.detail
        ):
            events1, _ = client.fetch_mlb_board()
            self.assertEqual(
                {e.event_id for e in events1},
                {"Atlanta v San Diego", "New York v Los Angeles"},
            )

            feed.fail.add("Atlanta v San Diego")
            feed.price["New York v Los Angeles"] = 1.9
            events2, _ = client.fetch_mlb_board()

        by_id = {e.event_id: e for e in events2}
        self.assertEqual(set(by_id), {"Atlanta v San Diego", "New York v Los Angeles"})
        self.assertEqual(by_id["Atlanta v San Diego"].odds_a, 1.5)
        self.assertEqual(by_id["New York v Los Angeles"].odds_a, 1.9)


if __name__ == "__main__":
    unittest.main()

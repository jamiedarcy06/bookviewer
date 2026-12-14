"""Betfair Starting Price for the racing history: market ids remembered from
the board poll, and actual BSPs read only off reconciled markets."""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

from bookviewer.bookies import betfair
from bookviewer.bookies.betfair import BetfairClient, _actual_sps
from bookviewer.models import RaceEvent, RaceRunner
from bookviewer.racing import race_key

START = datetime.now(timezone.utc) - timedelta(minutes=5)


def _event():
    return RaceEvent(
        bookie="betfair", event_id="1.100", race_type="thoroughbred", venue="Randwick",
        race_number=3, start_time=START, runners=(RaceRunner(number=1, name="A", win_odds=3.0),),
    )


def _market(market_id, bsp_market=True):
    return {
        "marketId": market_id,
        "description": {"bspMarket": bsp_market},
        "runners": [
            {"selectionId": 11, "runnerName": "1. A", "metadata": {"CLOTH_NUMBER": "1"}},
            {"selectionId": 22, "runnerName": "2. B", "metadata": {"CLOTH_NUMBER": "2"}},
            {"selectionId": 33, "runnerName": "3. C", "metadata": {"CLOTH_NUMBER": "3"}},
        ],
    }


def _book(market_id, reconciled, sps, status="CLOSED", removed=()):
    return {
        "marketId": market_id,
        "status": status,
        "bspReconciled": reconciled,
        "runners": [
            {
                "selectionId": sel,
                "status": "REMOVED" if sel in removed else "LOSER",
                "sp": ({"actualSP": sp} if sp is not None else {}),
            }
            for sel, sp in sps.items()
        ],
    }


def _client(books):
    c = BetfairClient.__new__(BetfairClient)
    c._bsp_markets = {}
    c._bsp_lock = betfair.threading.Lock()
    calls = []

    def rpc(method, params):
        calls.append(params["marketIds"])
        return [books[m] for m in params["marketIds"] if m in books]

    c._rpc = rpc
    return c, calls


def test_actual_sps_only_once_settled_and_skips_sentinels():
    numbers = {11: 1, 22: 2, 33: 3}
    assert _actual_sps(_book("1.1", False, {11: 3.2}), numbers) == {}
    # Reconciled at the off but not settled: a late scratching can still
    # re-derive the BSPs (caught live), so nothing is read yet.
    assert _actual_sps(_book("1.1", True, {11: 3.2}, status="SUSPENDED"), numbers) == {}
    got = _actual_sps(_book("1.1", True, {11: 3.2, 22: math.nan, 33: None}), numbers)
    assert got == {1: 3.2}
    assert _actual_sps(None, numbers) == {}


def test_actual_sps_drops_a_runner_scratched_after_reconciliation():
    # Live 2026-10-16: removed at the barriers, it still carried an actualSP.
    got = _actual_sps(_book("1.1", True, {11: 369.5, 22: 4.7}, removed={11}), {11: 1, 22: 2})
    assert got == {2: 4.7}


def test_fetch_bsp_returns_win_and_place_once_both_reconciled():
    books = {
        "1.100": _book("1.100", True, {11: 3.35, 22: 2.1, 33: None}),
        "1.101": _book("1.101", False, {}),
    }
    c, calls = _client(books)
    c._remember_bsp_markets(_event(), _market("1.100"), _market("1.101"))
    key = race_key(_event())
    assert c.fetch_racing_bsp({key, "unknown|race"}) == {}  # place not reconciled yet
    assert calls == [["1.100", "1.101"]]
    books["1.101"] = _book("1.101", True, {11: 1.4, 22: 1.2, 33: None})
    assert c.fetch_racing_bsp({key}) == {key: {"win": {1: 3.35, 2: 2.1}, "place": {1: 1.4, 2: 1.2}}}


def test_fetch_bsp_does_not_wait_on_a_place_market_without_bsp():
    books = {"1.100": _book("1.100", True, {11: 3.35})}
    c, calls = _client(books)
    c._remember_bsp_markets(_event(), _market("1.100"), _market("1.101", bsp_market=False))
    key = race_key(_event())
    assert c.fetch_racing_bsp({key}) == {key: {"win": {1: 3.35}, "place": {}}}
    assert calls == [["1.100"]]


def test_fetch_bsp_makes_no_request_for_races_it_never_priced():
    c, calls = _client({})
    assert c.fetch_racing_bsp({"thoroughbred|randwick|3|2026-10-16"}) == {}
    assert calls == []


def test_remembered_markets_expire():
    c, _ = _client({})
    old = RaceEvent(
        bookie="betfair", event_id="1.9", race_type="thoroughbred", venue="Flemington", race_number=1,
        start_time=datetime.now(timezone.utc) - betfair.BSP_MARKET_MEMORY - timedelta(minutes=1),
        runners=(RaceRunner(number=1, name="A", win_odds=3.0),),
    )
    c._remember_bsp_markets(old, _market("1.9"), None)
    c._remember_bsp_markets(_event(), _market("1.100"), None)
    assert set(c._bsp_markets) == {race_key(_event())}

"""The Betfair live-feed switch and its payload conversion.

The conversion is the load-bearing part: bookies/betfair.py reads prices out
of a listMarketBook dict in a dozen places, and the live feed swaps a
differently-shaped ero payload in underneath all of them. The fixtures here
are trimmed from real responses captured on 2026-08-06 (same markets, same
moment, both sources) -- the field names and nesting are exactly as the two
APIs return them.
"""
import pytest

from bookviewer.bookies import betfair
from bookviewer.bookies.betfair import (
    _best_back,
    _best_lay,
    _best_lay_size,
    _book_from_market_node,
    _live_market_nodes,
    live_feed_enabled,
    live_feed_state,
    set_live_feed_enabled,
)


def _ero_payload(market_nodes):
    """The eventTypes/eventNodes nesting ero wraps every marketNode in."""
    return {"eventTypes": [{"eventTypeId": 7, "eventNodes": [{"eventId": 1, "marketNodes": market_nodes}]}]}


RACING_NODE = {
    "marketId": "1.260791364",
    "isMarketDataDelayed": False,
    "state": {"status": "OPEN", "inplay": False, "betDelay": 0, "numberOfWinners": 3, "totalMatched": 4075.5},
    "runners": [
        {
            "selectionId": 92836830,
            "handicap": 0.0,
            "state": {"status": "ACTIVE", "lastPriceTraded": 11.5, "totalMatched": 12.0, "sortPriority": 1},
            "exchange": {
                "availableToBack": [{"price": 11.0, "size": 34.22}, {"price": 10.5, "size": 8.0}],
                "availableToLay": [{"price": 11.5, "size": 20.0}],
            },
        },
        {
            "selectionId": 11588034,
            "handicap": 0.0,
            # A scratching: ero carries it with status REMOVED and no ladder,
            # exactly as listMarketBook does (verified live on three markets).
            "state": {"status": "REMOVED", "removalDate": "2026-08-06T05:00:00.000Z", "sortPriority": 2},
            "exchange": {},
        },
    ],
}


class TestPayloadConversion:
    def test_market_fields_land_where_list_market_book_puts_them(self):
        book = _book_from_market_node(RACING_NODE)
        assert book["marketId"] == "1.260791364"
        assert book["status"] == "OPEN"
        assert book["inplay"] is False
        assert book["betDelay"] == 0
        assert book["totalMatched"] == 4075.5

    def test_number_of_winners_survives(self):
        """How many places a PLACE market pays. It is NULL in the catalogue, so
        _place_index reads it off the book -- if the live feed dropped it, every
        racing place arb would lose its gate."""
        assert _book_from_market_node(RACING_NODE)["numberOfWinners"] == 3

    def test_ladders_readable_by_the_existing_accessors(self):
        """_best_back/_best_lay and friends are what every price in this module
        goes through; they must work on a converted book unchanged."""
        runner = _book_from_market_node(RACING_NODE)["runners"][0]
        assert _best_back(runner) == 11.0
        assert _best_lay(runner) == 11.5
        assert _best_lay_size(runner) == 20.0

    def test_scratched_runner_kept_with_removed_status(self):
        """_to_race_event marks a runner scratched on `status == "REMOVED"`;
        dropping it instead would still read as scratched (br is None) but
        would lose the distinction, so keep the shape faithful."""
        runners = {r["selectionId"]: r for r in _book_from_market_node(RACING_NODE)["runners"]}
        assert runners[11588034]["status"] == "REMOVED"
        assert _best_back(runners[11588034]) is None
        assert _best_lay(runners[11588034]) is None

    def test_handicap_preserved(self):
        """AFL/NRL player Over/Under lines are grouped by the runner handicap;
        a missing one would collapse every line of a market into one bucket."""
        assert all("handicap" in r for r in _book_from_market_node(RACING_NODE)["runners"])

    def test_empty_exchange_yields_empty_ladders_not_none(self):
        node = {"marketId": "1.1", "state": {}, "runners": [{"selectionId": 1, "exchange": {}, "state": {}}]}
        runner = _book_from_market_node(node)["runners"][0]
        assert runner["ex"] == {"availableToBack": [], "availableToLay": []}

    def test_market_node_flattening(self):
        nodes = _live_market_nodes(_ero_payload([RACING_NODE, {"marketId": "1.2"}]))
        assert [n["marketId"] for n in nodes] == ["1.260791364", "1.2"]

    def test_flattening_tolerates_an_empty_board(self):
        assert _live_market_nodes({}) == []
        assert _live_market_nodes({"eventTypes": []}) == []


class TestSwitch:
    @pytest.fixture(autouse=True)
    def _restore(self):
        yield
        set_live_feed_enabled(True)

    def test_defaults_to_the_live_feed(self):
        assert live_feed_enabled() is True

    def test_switching_off_reports_the_official_delayed_key(self):
        set_live_feed_enabled(False)
        state = live_feed_state()
        assert state["enabled"] is False and state["status"] == "off"

    def test_enabling_reports_pending_until_a_fetch_proves_otherwise(self):
        """"Switched on" and "actually receiving undelayed prices" are
        different claims -- only a real response can make the second."""
        set_live_feed_enabled(True)
        assert live_feed_state()["status"] == "pending"

    def test_a_successful_fetch_reports_live(self):
        set_live_feed_enabled(True)
        betfair._note_live_feed(True)
        assert live_feed_state()["status"] == "live"

    def test_a_failed_fetch_reports_degraded_with_the_reason(self):
        set_live_feed_enabled(True)
        betfair._note_live_feed(False, "HTTP 403")
        state = live_feed_state()
        assert state["status"] == "degraded"
        assert state["detail"] == "HTTP 403"

    def test_toggling_clears_stale_health(self):
        """Health from the previous stint describes a feed that isn't running
        any more; carrying it over would show "live" for a switch just turned
        back on and not yet exercised."""
        set_live_feed_enabled(True)
        betfair._note_live_feed(False, "boom")
        set_live_feed_enabled(False)
        set_live_feed_enabled(True)
        assert live_feed_state()["status"] == "pending"


class TestFetchPathFallback:
    """_list_market_books must degrade to the delayed API rather than blank the
    Betfair column, and must say so."""

    @pytest.fixture(autouse=True)
    def _restore(self):
        yield
        set_live_feed_enabled(False)

    def _client(self, monkeypatch, live_impl):
        client = betfair.BetfairClient.__new__(betfair.BetfairClient)
        monkeypatch.setattr(client, "_live_market_books", live_impl, raising=False)
        monkeypatch.setattr(
            client, "_rpc", lambda *a, **k: [{"marketId": "1.1", "source": "official"}], raising=False
        )
        return client

    def test_live_feed_used_when_switched_on(self, monkeypatch):
        set_live_feed_enabled(True)
        client = self._client(monkeypatch, lambda ids: {"1.1": {"source": "live"}})
        assert client._list_market_books(["1.1"])["1.1"]["source"] == "live"
        assert live_feed_state()["status"] == "live"

    def test_failure_falls_back_to_the_official_path_and_flags_it(self, monkeypatch):
        set_live_feed_enabled(True)

        def boom(ids):
            raise RuntimeError("session not accepted")

        client = self._client(monkeypatch, boom)
        assert client._list_market_books(["1.1"])["1.1"]["source"] == "official"
        state = live_feed_state()
        assert state["status"] == "degraded"
        assert "session not accepted" in state["detail"]

    def test_switch_off_never_touches_the_live_feed(self, monkeypatch):
        def boom(ids):
            raise AssertionError("live feed called with the switch off")

        client = self._client(monkeypatch, boom)
        assert client._list_market_books(["1.1"])["1.1"]["source"] == "official"

    def test_no_markets_is_not_a_live_fetch(self, monkeypatch):
        """An empty sweep shouldn't fire a request, nor claim the feed healthy."""
        set_live_feed_enabled(True)

        def boom(ids):
            raise AssertionError("live feed called with no market ids")

        client = self._client(monkeypatch, boom)
        assert client._list_market_books([]) == {}
        assert live_feed_state()["status"] == "pending"


class TestRacingAfterTheOff:
    """A just-jumped race stays on the board for RACING_JUMP_GRACE, and past the
    real off Betfair either trades it in running or suspends it. Neither may
    reach the board as a price (caught live 2026-10-16, Taree R3: a 1.07
    in-running lay against a corporate's pre-jump 2.25 back was logged as a
    +108% arb). Watched live the same day: thoroughbreds/harness go
    SUSPENDED for ~1s then OPEN+inplay; AU greyhounds go SUSPENDED and stay
    there -- with the ladder still populated on the first suspended poll."""

    WIN_MARKET = {
        "marketId": "1.1",
        "marketName": "R3 1400m Hcap",
        "marketStartTime": "2026-10-16T03:20:00.000Z",
        "event": {"venue": "Taree", "countryCode": "AU"},
        "runners": [
            {"selectionId": 7, "runnerName": "Rupertano", "metadata": {"CLOTH_NUMBER": "7"}},
            {"selectionId": 2, "runnerName": "Hellfighter", "metadata": {"CLOTH_NUMBER": "2"}},
        ],
    }
    PLACE_MARKET = {"marketId": "1.2", "runners": WIN_MARKET["runners"]}

    @staticmethod
    def _book(market_id, status, inplay, back, lay):
        return {
            "marketId": market_id,
            "status": status,
            "inplay": inplay,
            "numberOfWinners": 3 if market_id == "1.2" else 1,
            "runners": [
                {
                    "selectionId": sel,
                    "status": "ACTIVE",
                    "ex": {
                        "availableToBack": [{"price": back, "size": 50.0}],
                        "availableToLay": [{"price": lay, "size": 50.0}],
                    },
                }
                for sel in (7, 2)
            ],
        }

    def _event(self, status, inplay):
        return betfair.BetfairClient._to_race_event(
            self.WIN_MARKET,
            self._book("1.1", status, inplay, 2.3, 2.34),
            "thoroughbred",
            self.PLACE_MARKET,
            self._book("1.2", status, inplay, 1.3, 1.35),
        )

    def test_open_pre_play_prices_kept(self):
        event = self._event("OPEN", False)
        runner = event.runners[0]
        assert event.off is False
        assert (runner.win_odds, runner.lay_odds) == (2.3, 2.34)
        assert (runner.place_odds, runner.place_lay_odds) == (1.3, 1.35)

    @pytest.mark.parametrize("status,inplay", [("OPEN", True), ("SUSPENDED", False), ("SUSPENDED", True), ("CLOSED", False)])
    def test_off_market_carries_no_prices(self, status, inplay):
        event = self._event(status, inplay)
        assert event is not None and event.off is True  # still listed, just unpriced
        for runner in event.runners:
            assert runner.win_odds is None and runner.lay_odds is None
            assert runner.place_odds is None and runner.place_lay_odds is None
            assert not runner.scratched  # off is not a scratching

    def test_suspended_place_market_alone_drops_only_place(self):
        event = betfair.BetfairClient._to_race_event(
            self.WIN_MARKET,
            self._book("1.1", "OPEN", False, 2.3, 2.34),
            "thoroughbred",
            self.PLACE_MARKET,
            self._book("1.2", "SUSPENDED", False, 1.3, 1.35),
        )
        runner = event.runners[0]
        assert (runner.win_odds, runner.lay_odds) == (2.3, 2.34)
        assert runner.place_odds is None and runner.place_lay_odds is None

    def test_in_running_prices_kept_apart(self):
        """In play, the prices survive only as ip_back/ip_lay -- never as the
        win/lay every pre-off reader uses."""
        runner = self._event("OPEN", True).runners[0]
        assert (runner.ip_back, runner.ip_lay) == (2.3, 2.34)
        assert runner.win_odds is None and runner.lay_odds is None
        suspended = self._event("SUSPENDED", True).runners[0]
        assert suspended.ip_back is None and suspended.ip_lay is None
        pre = self._event("OPEN", False).runners[0]
        assert pre.ip_back is None and pre.ip_lay is None


class TestRacingBoardFastPath:
    """Near a jump Betfair is polled every ~1.5s: the catalogue is reused for
    RACING_CATALOGUE_TTL and only the hot races (around their jump) are
    repriced, the whole board every RACING_FULL_PRICE_SECONDS."""

    @staticmethod
    def _market(mid, minutes):
        from datetime import datetime, timedelta, timezone

        start = (datetime.now(timezone.utc) + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        return {
            "marketId": mid, "marketName": "R1 1000m", "marketStartTime": start,
            "event": {"id": "e" + mid, "venue": "Taree", "countryCode": "AU"},
            "description": {"raceType": "Flat"},
            "runners": [{"selectionId": 1, "runnerName": "A", "metadata": {"CLOTH_NUMBER": "1"}}],
        }

    def test_hot_markets_repriced_between_full_passes(self, monkeypatch):
        client = betfair.BetfairClient.__new__(betfair.BetfairClient)
        client._racing_cat, client._racing_books, client._racing_full_at = None, {}, 0.0
        client._bsp_markets, client._bsp_lock = {}, __import__("threading").Lock()
        hot, far = self._market("1.1", 1), self._market("1.2", 60)
        catalogue_calls, priced = [], []
        monkeypatch.setattr(
            client, "_racing_catalogue",
            lambda et, now, mt=betfair.RACING_WIN: catalogue_calls.append(et) or ([hot, far] if et == betfair.HORSE_RACING_EVENT_TYPE_ID and mt == betfair.RACING_WIN else []),
        )

        def books(ids, batch_size=None):
            priced.append(sorted(ids))
            return {i: {"marketId": i, "status": "OPEN", "inplay": False, "runners": [
                {"selectionId": 1, "status": "ACTIVE", "ex": {"availableToBack": [{"price": 2.0, "size": 9}],
                                                               "availableToLay": [{"price": 2.1, "size": 9}]}}]}
                    for i in ids}

        monkeypatch.setattr(client, "_list_market_books", books)
        clock = [1000.0]
        monkeypatch.setattr(betfair.time, "monotonic", lambda: clock[0])
        assert len(client.fetch_racing_board()) == 2  # first call: catalogue + full pricing
        clock[0] += 1.5
        assert len(client.fetch_racing_board()) == 2  # far race served from the last full pass
        clock[0] += betfair.RACING_FULL_PRICE_SECONDS
        client.fetch_racing_board()
        assert priced == [["1.1", "1.2"], ["1.1"], ["1.1", "1.2"]]
        assert len(catalogue_calls) == 4  # 2 event types x win/place, fetched once

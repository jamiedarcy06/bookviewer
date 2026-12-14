"""Betfair Exchange Stream API client (bookviewer/betfair_stream.py): the
rollup that reproduces ero's prices, the market cache built from ESA
messages (books, quote/trade events), stream health, the line reader, and
BetfairClient reading streamed books before falling back to ero."""
import socket
import threading

import pytest

from bookviewer import betfair_stream as bs
from bookviewer.bookies import betfair

RATE = 1.9157  # GBP->AUD, as listCurrencyRates reported it on the verification day


class TestRollup:
    def test_reproduces_live_ero_back(self):
        # Seen live (runner 84107829): stream back 2.4 for GBP4.97, 2.34 for
        # GBP46.7; ero (rollupLimit 25, AUD) showed 2.34 for AUD99.08.
        price, size = bs.rollup({0: (2.4, 4.97), 1: (2.34, 46.7), 2: (2.3, 12.03)}, RATE)[0]
        assert price == 2.34 and size == pytest.approx(99.0, abs=0.5)

    def test_reproduces_live_ero_lay(self):
        # Stream lay 2.9 for GBP6.78 then 3.4 for GBP6.52 -> ero 3.4 for AUD25.5.
        price, size = bs.rollup({0: (2.9, 6.78), 1: (3.4, 6.52), 2: (3.6, 6.01)}, RATE)[0]
        assert price == 3.4 and size == pytest.approx(25.5, abs=0.1)

    def test_deep_top_level_is_its_own_price(self):
        assert bs.rollup({0: (5.0, 100.0)}, RATE) == [(5.0, pytest.approx(191.57))]

    def test_short_side_is_its_remainder(self):
        # Seen live: GBP1.12 at 90 then GBP0.54 at 250 -> ero (250, 3.2).
        assert bs.rollup({0: (90, 1.12), 1: (250, 0.54)}, RATE) == [(250, pytest.approx(3.18, abs=0.02))]
        # ... and a lone GBP0.71 at 350 -> ero (350, 1.36).
        assert bs.rollup({0: (350, 0.71)}, RATE) == [(350, pytest.approx(1.36, abs=0.01))]

    def test_remainder_under_a_dollar_dropped(self):
        # Seen live: a lone GBP0.12 at 890 -> ero shows no lay at all.
        assert bs.rollup({0: (890, 0.12)}, RATE) == []

    def test_remainder_after_a_full_level_at_last_price(self):
        # ero: lay (34, 31.5), (600, 41.81), then a trailing (970, 4.11).
        rolled = bs.rollup({0: (34, 20.0), 1: (600, 25.0), 2: (970, 2.0)}, RATE)
        assert [p for p, _ in rolled] == [34, 600, 970] and rolled[-1][1] == pytest.approx(2 * RATE)

    def test_levels_walked_in_ladder_order(self):
        rolled = bs.rollup({1: (4.5, 22.35), 0: (4.6, 2.36), 2: (4.1, 21.87)}, RATE)
        assert [p for p, _ in rolled] == [4.5, 4.1]

    def test_empty(self):
        assert bs.rollup({}, RATE) == []


def image(mid="1.1", status="OPEN", inplay=False, runners=None, ct="SUB_IMAGE"):
    runners = runners if runners is not None else [
        {"id": 11, "bdatb": [[0, 3.0, 50.0]], "bdatl": [[0, 3.1, 40.0]], "trd": [[3.0, 100.0]], "ltp": 3.0, "tv": 100.0},
        {"id": 12, "bdatb": [[0, 5.0, 20.0]], "bdatl": [[0, 5.5, 20.0]]},
    ]
    return {
        "op": "mcm", "ct": ct, "pt": 1,
        "mc": [{
            "id": mid, "img": True, "tv": 120.0,
            "marketDefinition": {
                "status": status, "inPlay": inplay, "betDelay": 0, "numberOfWinners": 1, "bspReconciled": False,
                "runners": [{"id": 11, "status": "ACTIVE"}, {"id": 12, "status": "ACTIVE"}, {"id": 13, "status": "REMOVED"}],
            },
            "rc": runners,
        }],
    }


def delta(mid="1.1", **rc):
    return {"op": "mcm", "pt": 2, "mc": [{"id": mid, "rc": [{"id": 11, **rc}]}]}


class TestMarketCache:
    def test_book_shape_matches_listmarketbook(self):
        cache = bs.MarketCache(RATE)
        assert cache.apply(image(), now=100.0) == {"1.1"}
        book = cache.book("1.1")
        assert book["status"] == "OPEN" and book["inplay"] is False and book["numberOfWinners"] == 1
        assert book["source"] == "stream" and book["isMarketDataDelayed"] is False
        by_sel = {r["selectionId"]: r for r in book["runners"]}
        assert set(by_sel) == {11, 12, 13}
        assert by_sel[13]["status"] == "REMOVED" and by_sel[13]["ex"]["availableToBack"] == []
        back = by_sel[11]["ex"]["availableToBack"][0]
        assert back["price"] == 3.0 and back["size"] == pytest.approx(50 * RATE)
        assert by_sel[11]["lastPriceTraded"] == 3.0 and by_sel[11]["totalMatched"] == pytest.approx(100 * RATE)
        # The client's own readers work on it unchanged.
        assert betfair._best_lay(by_sel[11]) == 3.1 and betfair._best_lay_size(by_sel[11]) == pytest.approx(40 * RATE)

    def test_no_book_before_image_or_rate(self):
        cache = bs.MarketCache(None)
        cache.apply(image(), now=1.0)
        assert cache.book("1.1") is None  # every size depends on the rate
        cache.rate = RATE
        assert cache.book("1.1") is not None
        assert cache.book("1.9") is None

    def test_quote_events_on_price_change_only(self):
        cache = bs.MarketCache(RATE)
        cache.apply(image(), now=100.0)
        first = cache.drain_events()
        assert {(e[3], e[4], e[5], e[7]) for e in first if e[0] == "quote"} == {
            (11, "b", 3.0, True), (11, "l", 3.1, True), (12, "b", 5.0, True), (12, "l", 5.5, True),
        }
        cache.apply(delta(bdatl=[[0, 3.1, 60.0]]), now=101.0)  # size only
        assert cache.drain_events() == []
        cache.apply(delta(bdatl=[[0, 3.15, 60.0]]), now=102.0)
        (ev,) = cache.drain_events()
        assert ev[:6] == ("quote", 102.0, "1.1", 11, "l", 3.15) and ev[7] is False

    def test_level_removed_by_zero_size(self):
        cache = bs.MarketCache(RATE)
        cache.apply(image(), now=100.0)
        cache.drain_events()
        cache.apply(delta(bdatl=[[0, 3.1, 0]]), now=101.0)
        (ev,) = cache.drain_events()
        assert ev[4:6] == ("l", None)
        runner = next(r for r in cache.book("1.1")["runners"] if r["selectionId"] == 11)
        assert runner["ex"]["availableToLay"] == []

    def test_trades_from_traded_ladder_deltas(self):
        cache = bs.MarketCache(RATE)
        cache.apply(image(), now=100.0)
        assert not [e for e in cache.drain_events() if e[0] == "trade"]  # an image restates, nothing traded
        cache.apply(delta(trd=[[3.0, 130.0], [3.05, 10.0]], ltp=3.05, tv=140.0), now=101.0)
        trades = sorted(e for e in cache.drain_events() if e[0] == "trade")
        assert [(e[4], round(e[5], 2)) for e in trades] == [(3.0, round(30 * RATE, 2)), (3.05, round(10 * RATE, 2))]
        assert cache.trades == 2

    def test_reimage_logs_only_real_moves(self):
        cache = bs.MarketCache(RATE)
        cache.apply(image(), now=100.0)
        cache.drain_events()
        cache.apply(image(ct="SUB_IMAGE"), now=200.0)  # resubscription: same prices
        assert cache.drain_events() == []

    def test_status_pushed_by_definition(self):
        cache = bs.MarketCache(RATE)
        cache.apply(image(), now=100.0)
        cache.apply({"op": "mcm", "mc": [{"id": "1.1", "marketDefinition": {
            "status": "SUSPENDED", "inPlay": False, "runners": [{"id": 11, "status": "ACTIVE"}]}}]}, now=101.0)
        assert cache.book("1.1")["status"] == "SUSPENDED"

    def test_retain_forgets_unsubscribed(self):
        cache = bs.MarketCache(RATE)
        cache.apply(image("1.1"), now=1.0)
        cache.apply(image("1.2"), now=1.0)
        cache.retain(["1.2"])
        assert cache.market_ids() == {"1.2"}


def stream():
    s = bs.BetfairStream("key", token=lambda: "tok", refresh=lambda stale: None)
    s.set_rate(RATE)
    s.set_markets(["1.1"])
    with s._lock:
        s._subscribed = ("1.1",)
    return s


class TestStreamHealth:
    def test_live_after_image_with_no_conflation(self):
        s = stream()
        assert s.books(["1.1"]) == {}
        s._handle({**image(), "conflateMs": 0, "initialClk": "a", "clk": "b"})
        assert s.healthy() and set(s.books(["1.1", "1.2"])) == {"1.1"}

    def test_conflated_subscription_covers_nothing(self):
        # Our own (delayed) app key comes back conflateMs 180000.
        s = stream()
        s._handle({**image(), "conflateMs": 180000})
        assert not s.healthy() and s.books(["1.1"]) == {}

    def test_betfair_503_covers_nothing_until_cleared(self):
        s = stream()
        s._handle({**image(), "conflateMs": 0})
        s._handle({"op": "mcm", "ct": "HEARTBEAT", "status": 503})
        assert not s.healthy()
        s._handle({"op": "mcm", "ct": "HEARTBEAT"})
        assert s.healthy()

    def test_stalled_stream_covers_nothing(self, monkeypatch):
        s = stream()
        s._handle({**image(), "conflateMs": 0})
        later = s._last_msg + bs.STALL_SECONDS + 1
        monkeypatch.setattr(bs.time, "monotonic", lambda: later)
        assert not s.healthy()

    def test_auth_failure_raises_for_relogin(self):
        s = stream()
        with pytest.raises(bs._AuthError):
            s._handle({"op": "status", "statusCode": "FAILURE", "errorCode": "INVALID_SESSION_INFORMATION"})

    def test_change_callback(self):
        seen = []
        s = bs.BetfairStream("key", token=lambda: "tok", refresh=lambda stale: None, on_change=seen.append)
        s._handle({**image(), "conflateMs": 0})
        assert seen == [{"1.1"}]

    def test_market_cap(self):
        s = bs.BetfairStream("key", token=lambda: "tok", refresh=lambda stale: None)
        s.set_markets([f"1.{i}" for i in range(bs.MAX_MARKETS + 10)])
        assert len(s._wanted) == bs.MAX_MARKETS and s._wanted[0] == "1.0"

    def test_summary_line(self):
        s = stream()
        assert s.summary().startswith("DOWN")
        s._handle({**image(), "conflateMs": 0})
        assert s.summary().startswith("live markets=1")


class FakeSock:
    def __init__(self, chunks):
        self.chunks = list(chunks)

    def recv(self, n):
        item = self.chunks.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class TestLineReader:
    def test_lines_across_chunks_and_timeouts(self):
        seen = []
        r = bs._LineReader(FakeSock([b'{"a":1}\r\n{"b"', socket.timeout(), b':2}\r\n', b""]), seen.append)
        assert r.readline() == b'{"a":1}\r\n'
        assert r.readline() is None  # timed out mid-line: nothing complete yet
        assert r.readline() == b'{"b":2}\r\n'
        with pytest.raises(ConnectionError):
            r.readline()
        assert sum(seen) == len(b'{"a":1}\r\n{"b":2}\r\n')


class FakeStream:
    """Covers the given market ids with a fixed book."""

    def __init__(self, covered):
        self.covered = covered
        self.markets = None
        self.cache = bs.MarketCache(RATE)

    def set_markets(self, ids):
        self.markets = list(ids)

    def books(self, ids):
        return {i: self.covered[i] for i in ids if i in self.covered}

    def healthy(self):
        return True


def _market(mid, minutes, mtype="WIN", event="e1"):
    from datetime import datetime, timedelta, timezone

    start = (datetime.now(timezone.utc) + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return {
        "marketId": mid, "marketName": "R1 1000m", "marketStartTime": start,
        "event": {"id": event, "venue": "Taree", "countryCode": "AU"},
        "description": {"raceType": "Flat"},
        "runners": [{"selectionId": 1, "runnerName": "1. A", "metadata": {"CLOTH_NUMBER": "1"}}],
    }


def _book(mid, lay):
    return {"marketId": mid, "status": "OPEN", "inplay": False, "numberOfWinners": 3, "runners": [
        {"selectionId": 1, "status": "ACTIVE", "ex": {"availableToBack": [{"price": 2.0, "size": 9}],
                                                       "availableToLay": [{"price": lay, "size": 30}]}}]}


class TestClientUsesStream:
    def _client(self, monkeypatch, stream_obj):
        client = betfair.BetfairClient.__new__(betfair.BetfairClient)
        client._racing_cat, client._racing_books, client._racing_full_at = None, {}, 0.0
        client._bsp_markets, client._bsp_lock = {}, threading.Lock()
        client._stream_meta = {}
        monkeypatch.setattr(client, "_racing_stream", lambda: stream_obj, raising=False)
        win, place = _market("1.1", 1), _market("1.2", 1, "PLACE")
        monkeypatch.setattr(
            client, "_racing_catalogue",
            lambda et, now, mt=betfair.RACING_WIN: ([win] if mt == betfair.RACING_WIN else [place])
            if et == betfair.HORSE_RACING_EVENT_TYPE_ID else [],
        )
        priced = []

        def books(ids, batch_size=None):
            priced.append(sorted(ids))
            return {i: _book(i, 9.9) for i in ids}

        monkeypatch.setattr(client, "_list_market_books", books)
        return client, priced

    def test_streamed_markets_skip_ero(self, monkeypatch):
        fake = FakeStream({"1.1": _book("1.1", 2.1)})
        client, priced = self._client(monkeypatch, fake)
        (race,) = client.fetch_racing_board()
        assert fake.markets == ["1.1", "1.2"]  # win then its place, subscribed
        assert priced == [["1.2"]]  # only the uncovered place market polled
        assert race.runners[0].lay_odds == 2.1  # the streamed win book
        assert race.runners[0].place_lay_odds == 9.9  # ero's place book
        assert race.runners[0].lay_size == 30

    def test_everything_streamed_costs_no_ero_call(self, monkeypatch):
        fake = FakeStream({"1.1": _book("1.1", 2.1), "1.2": _book("1.2", 1.5)})
        client, priced = self._client(monkeypatch, fake)
        client.fetch_racing_board()
        assert priced == []

    def test_stream_down_falls_back_to_ero(self, monkeypatch):
        client, priced = self._client(monkeypatch, FakeStream({}))
        (race,) = client.fetch_racing_board()
        assert priced == [["1.1", "1.2"]] and race.runners[0].lay_odds == 9.9

    def test_events_filed_under_race_and_number(self, monkeypatch):
        fake = FakeStream({"1.1": _book("1.1", 2.1)})
        client, _ = self._client(monkeypatch, fake)
        monkeypatch.setattr(client, "_stream", fake, raising=False)
        (race,) = client.fetch_racing_board()
        fake.cache._events = [
            ("quote", 10.0, "1.1", 1, "l", 2.2, 40.0, False),
            ("trade", 11.0, "1.2", 1, 1.5, 19.0),
            ("trade", 12.0, "1.9", 1, 1.5, 19.0),  # not on the board
            ("quote", 13.0, "1.1", 99, "b", 2.0, 5.0, False),  # unknown runner
        ]
        from bookviewer.racing import race_key

        assert client.drain_racing_stream() == [
            {"kind": "quote", "race": race_key(race), "number": 1, "market": "win", "ts": 10.0,
             "side": "l", "price": 2.2, "size": 40.0, "initial": False},
            {"kind": "trade", "race": race_key(race), "number": 1, "market": "place", "ts": 11.0,
             "price": 1.5, "size": 19.0},
        ]

    def test_hand_built_client_never_streams(self):
        client = betfair.BetfairClient.__new__(betfair.BetfairClient)
        assert client._racing_stream() is None
        assert client.drain_racing_stream() == [] and not client.racing_push_live()

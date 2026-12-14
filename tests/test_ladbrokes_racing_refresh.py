"""Ladbrokes racing reprices only the races that are due each call
(RACING_REFRESH_* tiers), serving the rest from its last fetch with the
index's current status laid over them."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from bookviewer.bookies import ladbrokes
from bookviewer.bookies.ladbrokes import _RACE_STATUS_OPEN, LadbrokesClient
from bookviewer.models import RaceEvent, RaceRunner

_THOROUGHBRED_CAT = "4a2788f8-e825-4d36-9894-efd4baf1cfae"
_CLOSED = "46b6910d-0000-0000-0000-000000000000"


class _Resp:
    def __init__(self, body):
        self._body = body

    def raise_for_status(self):
        pass

    def json(self):
        return self._body


def _index(races: dict[str, tuple[timedelta, str]]) -> dict:
    now = datetime.now(timezone.utc)
    return {
        "meetings": {"m1": {"name": "Randwick", "category_id": _THOROUGHBRED_CAT, "country": "AUS", "race_ids": list(races)}},
        "races": {
            rid: {
                "id": rid,
                "number": i + 1,
                "market_ids": [f"mkt-{rid}"],
                "advertised_start": (now + to_go).isoformat().replace("+00:00", "Z"),
                "main_market_status_id": status,
            }
            for i, (rid, (to_go, status)) in enumerate(races.items())
        },
    }


@pytest.fixture
def client(monkeypatch):
    c = LadbrokesClient()
    c.built: list[str] = []
    c.index = {}

    def build(meeting, race, start, race_type):
        c.built.append(race["id"])
        return RaceEvent(
            bookie="ladbrokes", event_id=race["id"], race_type=race_type, venue="Randwick",
            race_number=race["number"], start_time=start,
            runners=(RaceRunner(number=1, name="A", win_odds=2.0, place_odds=1.2),),
        )

    monkeypatch.setattr(c, "_build_race_event", build)
    monkeypatch.setattr(c._session, "get", lambda *a, **k: _Resp(c.index))
    return c


def _age(client, seconds):
    """Pretend every cached race (and the index) was fetched `seconds` ago."""
    client._racing_race_cache = {k: (t - seconds, ev) for k, (t, ev) in client._racing_race_cache.items()}
    mono, at, idx = client._racing_index_cache
    client._racing_index_cache = (mono - seconds, at, idx)


def test_only_due_races_are_refetched(client):
    client.index = _index({
        "hot": (timedelta(minutes=1), _RACE_STATUS_OPEN),
        "warm": (timedelta(minutes=6), _RACE_STATUS_OPEN),
        "far": (timedelta(hours=2), _RACE_STATUS_OPEN),
    })
    assert len(client.fetch_racing_board()) == 3
    assert sorted(client.built) == ["far", "hot", "warm"]

    client.built.clear()
    assert len(client.fetch_racing_board()) == 3  # the cached ones still listed
    assert client.built == ["hot"]

    client.built.clear()
    _age(client, ladbrokes.RACING_REFRESH_WARM_SECONDS)
    client.fetch_racing_board()
    assert sorted(client.built) == ["hot", "warm"]

    client.built.clear()
    _age(client, ladbrokes.RACING_REFRESH_SLOW_SECONDS)
    client.fetch_racing_board()
    assert sorted(client.built) == ["far", "hot", "warm"]


def test_race_backing_a_live_arb_is_repriced_every_call(client):
    client.index = _index({
        "far": (timedelta(minutes=20), _RACE_STATUS_OPEN),
        "other": (timedelta(minutes=20), _RACE_STATUS_OPEN),
    })
    client.fetch_racing_board()
    client.racing_priority = frozenset({"far"})
    client.built.clear()
    client.fetch_racing_board()
    assert client.built == ["far"]


def test_store_points_each_book_at_the_races_it_backs_arbs_on():
    from bookviewer.racing import RaceGroup
    from bookviewer.web.racing_store import RacingStore

    class _Client:
        def __init__(self, name):
            self.name = name
            self.racing_priority = frozenset({"stale"})

    lad, sb = _Client("ladbrokes"), _Client("sportsbet")
    store = RacingStore(clients=[])
    store._clients = [lad, sb]
    ev = lambda book, eid: RaceEvent(  # noqa: E731
        bookie=book, event_id=eid, race_type="thoroughbred", venue="Rockhampton", race_number=1,
        start_time=datetime.now(timezone.utc), runners=(),
    )
    group = RaceGroup(key="k1", races={"ladbrokes": ev("ladbrokes", "lad-r1"), "sportsbet": ev("sportsbet", "sb-r1")})
    live = [
        {"race": "k1", "market": "win", "back_book": "ladbrokes"},
        {"race": "k1", "market": "win_post_off", "back_book": "sportsbet"},  # logged only, not an arb
    ]
    store._set_racing_priority(live, [group])
    assert lad.racing_priority == frozenset({"lad-r1"})
    assert sb.racing_priority == frozenset()


def test_closed_race_is_slow_and_status_comes_from_the_index(client):
    client.index = _index({"r": (timedelta(minutes=1), _RACE_STATUS_OPEN)})
    (race,) = client.fetch_racing_board()
    assert race.book_open is True

    # The race closes: the next index says so, and the cached card shows it
    # closed without being repriced (closed = slow tier).
    client.index = _index({"r": (timedelta(minutes=1), _CLOSED)})
    _age(client, ladbrokes.RACING_INDEX_TTL_SECONDS)
    client.built.clear()
    (race,) = client.fetch_racing_board()
    assert client.built == []
    assert race.book_open is False and race.book_status.startswith("main_market_status")


def test_failed_race_is_dropped_not_served_stale(client, monkeypatch):
    client.index = _index({
        "a": (timedelta(minutes=1), _RACE_STATUS_OPEN),
        "b": (timedelta(minutes=2), _RACE_STATUS_OPEN),
    })
    assert len(client.fetch_racing_board()) == 2
    build = client._build_race_event

    def flaky(meeting, race, start, race_type):
        if race["id"] == "a":
            raise RuntimeError("boom")
        return build(meeting, race, start, race_type)

    monkeypatch.setattr(client, "_build_race_event", flaky)
    assert [r.event_id for r in client.fetch_racing_board()] == ["b"]


def test_every_due_race_failing_raises(client, monkeypatch):
    client.index = _index({"a": (timedelta(minutes=1), _RACE_STATUS_OPEN)})

    def broken(*_a):
        raise RuntimeError("down")

    monkeypatch.setattr(client, "_build_race_event", broken)
    with pytest.raises(RuntimeError, match="every racing race card fetch failed"):
        client.fetch_racing_board()

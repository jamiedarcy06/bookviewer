"""Each book's race-page URL (BookieClient.race_url) -- the page the arb
overlay's Shift+Tab opens to place the bet. Every pattern here was confirmed
live 2026-10-16 by opening the built URL for a thoroughbred, harness and
greyhound race and finding that race's runners on the page; these tests pin
the patterns so a refactor can't quietly break a link."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from bookviewer.bookies import ALL_CLIENTS
from bookviewer.bookies.crownbet import _to_race_event as crownbet_race
from bookviewer.models import RaceEvent, RaceRunner
from bookviewer.racing import match_races, url_slug

START = datetime(2026, 10, 16, 10, 10, tzinfo=timezone.utc)
CLIENTS = {c.name: c for c in ALL_CLIENTS}


def _race(book, event_id, venue, number, race_type="thoroughbred", **kw):
    return RaceEvent(
        bookie=book, event_id=event_id, race_type=race_type, venue=venue, race_number=number,
        start_time=START, runners=(RaceRunner(number=1, name="Horse 1", win_odds=3.0),), **kw,
    )


@pytest.mark.parametrize(
    "book, event_id, venue, number, race_type, url",
    [
        ("sportsbet", "11046692", "Launceston", 7, "thoroughbred",
         "https://www.sportsbet.com.au/horse-racing/australia-nz/launceston/race-7-11046692"),
        ("sportsbet", "11048221", "Gloucester Park", 2, "harness",
         "https://www.sportsbet.com.au/harness-racing/australia-nz/gloucester-park/race-2-11048221"),
        ("sportsbet", "11050683", "Grafton", 7, "greyhound",
         "https://www.sportsbet.com.au/greyhound-racing/australia-nz/grafton/race-7-11050683"),
        ("ladbrokes", "15c2e77b-9e98-435f-b577-10989f5f88e1", "Launceston", 7, "thoroughbred",
         "https://www.ladbrokes.com.au/racing/launceston/15c2e77b-9e98-435f-b577-10989f5f88e1"),
        ("pointsbet", "117082897", "Gloucester Park", 2, "harness",
         "https://pointsbet.com.au/racing/Harness/AUS/Gloucester%20Park/race/117082897"),
        ("pointsbet", "117131984", "Grafton", 7, "greyhound",
         "https://pointsbet.com.au/racing/Greyhound/AUS/Grafton/race/117131984"),
        ("betr", "92905506", "Gloucester Park", 2, "harness",
         "https://www.betr.com.au/racing/Australian-Trots/Gloucester-Park/Race-2/92905506/win"),
        ("betr", "92896444", "Launceston", 7, "thoroughbred",
         "https://www.betr.com.au/racing/Australian-Racing/Launceston/Race-7/92896444/win"),
        ("betright", "64009348", "Gloucester Park", 2, "harness",
         "https://www.betright.com.au/racing/gloucester-park/2/64009348/win"),
        ("playup", "279973", "Gloucester Park", 2, "harness",
         "https://www.nextbet.com.au/betting/racing/harness/gloucester-park/race-2/279973"),
        ("playup", "279359", "Launceston", 7, "thoroughbred",
         "https://www.nextbet.com.au/betting/racing/gallop/launceston/race-7/279359"),
        ("tab", "H-GLP-2-2026-10-16", "GLOUCESTER PARK", 2, "harness",
         "https://www.tab.com.au/racing/2026-10-16/GLOUCESTER-PARK/GLP/H/2"),
        ("tabtouch", "SDP-7-2026-10-16", "GRAFTON", 7, "greyhound",
         "https://www.tabtouch.mobi/tote/meetings/sdp/7?date=2026-10-16"),
        ("tradiebet", "2026-10-16-t-gloucester park-au-2", "GLOUCESTER PARK", 2, "harness",
         "https://www.tradie.bet/markets/racing/harness/aus-nz/2026-10-16-t-gloucester%20park-au/2"),
        ("tradiebet", "2026-10-16-g-grafton-au-7", "GRAFTON", 7, "greyhound",
         "https://www.tradie.bet/markets/racing/greyhounds/aus-nz/2026-10-16-g-grafton-au/7"),
        ("unibet", "202610161000.T.AUS.launceston.7", "Launceston", 7, "thoroughbred",
         "https://www.unibet.com.au/racing#/event/202610161000.T.AUS.launceston.7"),
        ("betfair", "1.263885254", "Gloucester Park", 2, "harness",
         "https://www.betfair.com.au/exchange/plus/horse-racing/market/1.263885254"),
        ("betfair", "1.263888553", "Grafton", 7, "greyhound",
         "https://www.betfair.com.au/exchange/plus/greyhound-racing/market/1.263888553"),
    ],
)
def test_race_url(book, event_id, venue, number, race_type, url):
    assert CLIENTS[book]().race_url(_race(book, event_id, venue, number, race_type)) == url


def test_url_slug():
    assert url_slug("Gloucester Park") == "gloucester-park"
    assert url_slug(" Murray Bridge GH ") == "murray-bridge-gh"


def test_crownbet_page_url_comes_from_the_apis_slugs():
    race = {
        "id": "a6925989-1b78-53ca-99fb-33c3d6420b69", "slug": "07-2153486", "number": 7,
        "start_at": "2026-10-16T10:10:00Z", "status": "OPEN",
        "runners": [{"tab_no": 1, "name": "Horse 1", "prices": []}],
    }
    track = {"name": "Launceston", "country": "AUS"}
    event = crownbet_race(race, track, "thoroughbred", "launceston-641417551351382571")
    assert CLIENTS["crownbet"]().race_url(event) == (
        "https://crownbet.com.au/racing/launceston-641417551351382571/07-2153486/win"
    )
    # No slugs (an older response): no link rather than a guessed one.
    assert crownbet_race({**race, "slug": None}, track, "thoroughbred", None).page_url is None


def test_arb_link_is_the_back_books_race_page(monkeypatch):
    import bookviewer.web.racing_store as rs

    monkeypatch.setattr(rs, "supports_racing", lambda c: True)
    store = rs.RacingStore(clients=[CLIENTS["betfair"](), CLIENTS["sportsbet"]()])
    groups = match_races({
        "betfair": [_race("betfair", "1.263870231", "Launceston", 7)],
        "sportsbet": [_race("sportsbet", "11046692", "Launceston", 7)],
    })
    live = [{"race": groups[0].key, "back_book": "sportsbet"}, {"race": "gone", "back_book": "sportsbet"}]
    store._attach_links(live, {g.key: g for g in groups})
    assert live[0]["links"] == [
        "https://www.sportsbet.com.au/horse-racing/australia-nz/launceston/race-7-11046692",
    ]
    assert live[1]["links"] == []  # race no longer matched: nothing to open

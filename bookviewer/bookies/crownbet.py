"""CrownBet (crownbet.com.au) tennis client.

Reference: docs/crownbet.txt. CrownBet's odds are served by a single Apollo
GraphQL backend at https://sports.crownbet.bmapollo.com/query, behind
Cloudflare -- so, like betr/tab, a plain `requests` session is blocked and we
use curl_cffi's TLS/HTTP2 impersonation to pass the bot check. The site's web
app talks to this endpoint over a WebSocket (graphql-transport-ws) for live
deltas, but every query also answers over an ordinary HTTPS POST, which is all
this client needs -- the marketUpdate subscription is only a per-market delta
feed seeded by the same data the POST returns in bulk.

Auth is a static `x-api-key` query param baked into the site's JS config (the
same value the browser sends). Introspection is disabled on the endpoint; the
schema below was reverse-engineered from live responses and GraphQL's own
validation errors -- see docs/crownbet.txt.

The board is a four-level tree, every level its own query:

    sports -> baseCompetitions(sport_id) -> competitions(base_competition_id)
    -> events(competition_id) { markets { selections } }

`events(competition_id)` returns each event's full market breakdown INLINE, so
one walk of the tree yields both the moneyline overview and every match's props
-- there is no per-event markets query (eventView carries only header
metadata). The server caps operation complexity at 100, so the per-competition
`events` calls are batched via GraphQL aliases in chunks small enough to stay
under it (see EVENTS_PER_QUERY), giving the whole tennis board in a handful of
requests rather than one-per-competition.
"""
from __future__ import annotations

import re
import time
from datetime import datetime, timezone

from curl_cffi import requests as curl_requests

from ..models import NormalizedEvent, RaceEvent, RaceRunner
from ..racing import (
    GREYHOUND,
    HARNESS,
    RACING_BOARD_HORIZON,
    RACING_JUMP_GRACE,
    RACING_MAX_RACES,
    THOROUGHBRED,
    board_dates,
)
from ..props import (
    as_sport_key,
    CROWNBET_FOOTY_PLAYER_PROP_KEYS,
    MLB_PLAYER_PROP_ALIGN_KEYS,
    PropCategory,
    PropLine,
    PropOutcome,
    crownbet_afl_align_key,
    crownbet_align_key,
    crownbet_footy_player_split,
    crownbet_nba_align_key,
    crownbet_nfl_align_key,
    crownbet_nrl_align_key,
    label_for,
    mlb_player_over_label,
    n_plus_over_label,
)
from ..request_log import instrument_session
from .base import AttemptTally, BookieClient

ENDPOINT = "https://sports.crownbet.bmapollo.com/query"
# Static guest key from the site's JS config -- the same value the browser
# sends on every request (see docs/crownbet.txt). Hardcoded like Pinnacle's /
# Kalshi's; if CrownBet rotates it the client fails loudly on the next poll.
API_KEY = "1b8vvipjgq694cqt6koarsuqrj"
# The sport id for Tennis is stable (a v5 UUID derived from the sport name);
# resolved once from the `sports` list and pinned here so the common path skips
# a request. _resolve_tennis_sport_id re-derives it if CrownBet ever changes it.
TENNIS_SPORT_ID = "6dcc7442-f264-523f-834f-49b6c636e61c"
# Baseball's sport id, same stability contract as tennis's (see
# _resolve_baseball_sport_id for the re-derive-on-miss fallback). Verified
# live: its baseCompetitions tree carries 5 leagues (MLB, MLB Futures, Korean
# Baseball Organization, Nippon Professional Baseball, Taiwan Baseball
# League) -- MLB_COMPETITION_NAME filters the sweep down to just the one, the
# same way palmerbet.py/playup.py exclude their own sport's other leagues.
BASEBALL_SPORT_ID = "7f24c88b-33be-5637-9a9e-f2556b703c38"
MLB_COMPETITION_NAME = "Major League Baseball"
# AFL/NRL sport ids, same stability contract as tennis/baseball (re-derived
# from the sports list on miss). Verified live 2026-07-24. Each sport carries
# several leagues -- filtered to the one Australian premiership by exact
# competition name, the same exclude-other-leagues pattern MLB uses:
#   AFL sibling "AFL Futures" (outrights) drops out naturally.
#   NRL siblings "Betfred Super League"/"NRL Futures"/"Australia National Rugby
#   League Women" are genuinely different leagues, excluded up front.
AFL_SPORT_ID = "a3c9fbdd-10a1-50da-927d-2efd72fb6bd5"
AFL_COMPETITION_NAME = "Toyota AFL Premiership"
NRL_SPORT_ID = "2aa4b7f7-d328-5e37-a22c-8978d1cf0076"
NRL_COMPETITION_NAME = "Telstra Premiership"
# NFL sport id, same stability contract (re-derived from the sports list on
# miss). Verified structurally 2026-07-26: CrownBet's American Football sport
# carries several leagues (CFL, NCAA, ...) but the NFL match board is EMPTY
# right now (offseason) -- only a sibling "NFL 2027 Futures" (outrights) exists.
# NFL_COMPETITION_NAME is an EXACT match, not a substring, so it can't wrongly
# swallow "NFL 2027 Futures"; the outrights competition drops out either way for
# lacking a head-to-head market. The re-derive keyword is "american football"
# (NOT bare "football" -- a separate soccer sport is named "Football").
NFL_SPORT_ID = "3c0af513-0b5a-5af5-9a85-a94d51cebc65"
NFL_COMPETITION_NAME = "NFL"
# NBA: "Basketball" sport, competition exactly "NBA" (siblings: "NBA 2026/27
# Futures", "Emirates NBA Cup"). Read off the live sports/competition list
# 2026-11-03.
NBA_SPORT_ID = "72c656b6-3a47-54bb-9454-c8f708d875b1"
NBA_COMPETITION_NAME = "NBA"
# College (live competition list 2026-11-03): basketball "NCAA Division I";
# American football "NCAA Division 1", "NCAA Division 1 Mid-American
# Conference" and "NCAA Division I Extra Games" -- all three carry real games,
# so college takes every competition whose name starts "NCAA Division" (minus
# any women's/futures). Same moneyline names and market vocabulary as the
# NBA/NFL, so those align functions run and the result is re-keyed.


def _is_college_competition(name: str) -> bool:
    low = name.lower()
    return name.startswith("NCAA Division") and "women" not in low and "futures" not in low

HEADERS = {
    "Accept": "*/*",
    "Accept-Language": "en-US,en;q=0.9",
    "Origin": "https://crownbet.com.au",
    "Referer": "https://crownbet.com.au/",
}

# Horse racing is served by a SEPARATE BetMakers Apollo endpoint from the sports
# `query` host above -- the sports GraphQL carries only "Racing Futures"/"Racing
# Specials" (outrights), never the live win/place markets. This racing endpoint
# was found live and its schema reverse-engineered from the site's own JS (see
# docs/crownbet_racing.txt); it takes the same static x-api-key and Cloudflare
# session. `meetingsBetween` is the date-indexed meeting index (carries no
# runner odds); `meetingRaces(race_ids)` is the per-race field+prices call and
# accepts a LIST of ids, so a board sweep fetches the field for many races in
# one batched call rather than one-per-race.
RACING_ENDPOINT = "https://racing.crownbet.bmapollo.com/query"
# MeetingType enum values -> our canonical race_type. All three AU codes are
# carried (they never cross-match -- match_races buckets on race_type first);
# a meeting of any other type (unlikely) is skipped rather than guessed.
_RACING_TYPE_BY_MEETING = {
    "THOROUGHBRED": THOROUGHBRED,
    "HARNESS": HARNESS,
    "GREYHOUND": GREYHOUND,
}
# track.country for the domestic (Australian) card -- a 3-letter code. Restrict
# to it so the board is the AU meetings the other AU books also price, not the
# full international feed (GBR/USA/JPN/etc.), which carry no local prices to arb.
RACING_AU_COUNTRY = "AUS"
# How many race ids to request per meetingRaces call. Each runner pulls a small
# prices sub-selection, so a modest batch stays well under the server's
# operation-complexity limit while cutting the whole board to a few calls.
RACING_CARD_BATCH = 10

_RACING_MEETINGS_QUERY = """
query meetingsBetween($startDate: Date!, $endDate: Date!) {
  meetingsBetween(startDate: $startDate, endDate: $endDate) {
    id
    type
    track { name state country }
    races { id number status start_at fixed_odds_enabled }
  }
}
"""

_RACING_CARD_QUERY = """
query raceCard($ids: [ID!]!) {
  meetingRaces(race_ids: $ids) {
    slug
    track { name state country }
    races {
      id
      slug
      number
      status
      start_at
      runners {
        tab_no
        name
        barrier
        status
        scratched_time
        prices { bet_type display_price price }
      }
    }
  }
}
"""

# Each aliased `events` selection (markets -> selections nested) costs ~16
# against the server's operation-complexity limit of 100, so batch five
# competitions per request (80) with headroom to spare. See docs/crownbet.txt.
EVENTS_PER_QUERY = 5

_BASE_COMPETITIONS_QUERY = """
query BaseCompetitions($sport_id: ID!) {
  baseCompetitions(sport_id: $sport_id) {
    id
    name
    competitions { id name }
  }
}
"""

_SPORTS_QUERY = "query { sports { id name } }"

# The per-event selection reused inside every aliased events() call.
_EVENT_FIELDS = """id name status start_date
    markets {
      id event_id name status display_flag
      selections { id name odds status }
    }"""


def _parse_odds(raw: object) -> float | None:
    """CrownBet quotes decimal odds as a STRING ("4.80"). Return it as a float,
    or None for anything that isn't a real backable price (a suspended leg can
    arrive as "0"/""/null)."""
    try:
        value = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return value if value > 1.0 else None


def _parse_racing_time(value: str | None) -> datetime | None:
    """Parse CrownBet's ISO racing timestamp ("2026-07-27T02:00:00Z") to an
    aware UTC datetime, or None when absent/unparseable."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _racing_price(runner: dict, bet_type: str) -> float | None:
    """The runner's fixed win/place price (bet_type "win" or "place"), decimal,
    or None. Prefers the clean `display_price` string ("2.15") over the raw
    `price` float, which carries float32 quantisation noise
    (2.1500000953674316). The "racingFutureWin"/"racingFuturePlace" entries
    (outrights) are ignored by keying on the exact bet_type. A 0.0/<=1.0 price
    (a scratched or unpriced runner) yields None via _parse_odds."""
    for price in runner.get("prices") or []:
        if price.get("bet_type") == bet_type:
            return _parse_odds(price.get("display_price")) or _parse_odds(price.get("price"))
    return None


def _to_race_event(
    race: dict, track: dict, race_type: str | None, meeting_slug: str | None = None
) -> RaceEvent | None:
    """Build a RaceEvent of `race_type` from one meetingRaces race + its meeting
    track. None when the race carries no usable field or the race_type is unknown
    (the meeting wasn't one of the three carried codes).

    Each runner carries the saddlecloth number in `tab_no`, the horse in `name`,
    the barrier draw in `barrier`, and a `status` of "SCRATCHED" (corroborated
    by a non-null `scratched_time`) for a scratched runner -> RaceRunner. Win
    and place fixed prices come from the runner's `prices` list keyed by
    bet_type; they're already DECIMAL, so no odds conversion is done."""
    if race_type is None:
        return None  # meeting type wasn't one of the carried codes
    start = _parse_racing_time(race.get("start_at"))
    if start is None:
        return None
    number = race.get("number")
    if number is None:
        return None

    runners: list[RaceRunner] = []
    for runner in race.get("runners") or []:
        tab_no = runner.get("tab_no")
        if tab_no is None:
            continue
        scratched = bool(runner.get("scratched_time")) or (runner.get("status") or "").upper() == "SCRATCHED"
        barrier = runner.get("barrier")
        runners.append(
            RaceRunner(
                number=int(tab_no),
                name=runner.get("name") or "",
                win_odds=_racing_price(runner, "win"),
                place_odds=_racing_price(runner, "place"),
                scratched=scratched,
                barrier=int(barrier) if barrier is not None else None,
            )
        )
    if not runners:
        return None

    venue = track.get("name") or ""
    status = (race.get("status") or "").upper()
    return RaceEvent(
        bookie="crownbet",
        event_id=str(race.get("id")),
        race_type=race_type,
        venue=venue,
        race_number=int(number),
        start_time=start,
        runners=tuple(runners),
        country=track.get("country"),
        meeting_name=venue,
        # The raceCard's own race status, refetched every poll: "OPEN" while
        # taking bets, then "CLOSED" / "INTERIM" / "FINAL" (or "ABANDONED") --
        # every value seen live 2026-10-16.
        book_open=(status == "OPEN") if status else None,
        book_status=status or None,
        book_status_at=time.time() if status else None,  # parsed as its batch lands
        # The race page, from the meeting's and race's own slugs (the site's
        # URL ids aren't the API's race UUID): https://crownbet.com.au/racing/
        # {meeting slug "launceston-641417551351382571"}/{race slug "07-2153486"}/win
        # -- verified live 2026-10-16 for all three codes.
        page_url=(
            f"https://crownbet.com.au/racing/{meeting_slug}/{race['slug']}/win"
            if meeting_slug and race.get("slug")
            else None
        ),
    )


def _doubles_to_slash(side: str) -> str:
    """CrownBet joins a doubles pair with ' & ' in the event name ("A & B"),
    but the rest of the app (text_normalize, props) splits doubles on '/'.
    Convert so a CrownBet doubles side lines up with every other bookie's."""
    return side.replace(" & ", " / ")


class CrownbetClient(BookieClient):
    name = "crownbet"
    poll_interval_seconds = 15.0

    def __init__(self, impersonate: str = "firefox135") -> None:
        self._session = curl_requests.Session(impersonate=impersonate)
        # CrownBet's edge answers a burst with a bare 403 (not 429) -- seen
        # intermittently all through 2026-11-03 while NBA+NFL boards polled.
        # Treat 403 as the back-off signal it is: park the book for 2 min
        # (blank cells, last-good data stands) instead of re-asking every tick,
        # and pace requests so the burst that trips it doesn't happen.
        instrument_session(
            self._session, self.name, min_interval=1.0,
            cooldown_statuses=frozenset({403, 429}), cooldown_default=120.0, cooldown_cap=600.0,
        )
        # event_id -> competition_id, populated by every board walk so a single
        # detail-tab open (fetch_match_props) can fetch just that one
        # competition's events instead of re-walking the whole tree.
        self._event_competition: dict[str, str] = {}

    # -- GraphQL plumbing ---------------------------------------------------

    def _gql(self, query: str, variables: dict | None = None) -> dict:
        response = self._session.post(
            ENDPOINT,
            params={"x-api-key": API_KEY},
            json={"query": query, "variables": variables or {}},
            headers=HEADERS,
            timeout=25,
        )
        # See pinnacle.py's _get_json helper for why this comes first: an
        # error response's body isn't guaranteed to be the expected GraphQL
        # shape, so .json()/payload.get("errors") below could misbehave in a
        # confusing way far from the actual HTTP failure.
        response.raise_for_status()
        payload = response.json()
        # Apollo returns errors with HTTP 200, so the body's own `errors` key is
        # the real failure signal (same shape as ladbrokes.py's _graphql).
        if payload.get("errors"):
            raise RuntimeError(f"Crownbet GraphQL failed: {payload['errors']}")
        return payload.get("data") or {}

    def _resolve_tennis_sport_id(self) -> str:
        for sport in self._gql(_SPORTS_QUERY).get("sports", []):
            if (sport.get("name") or "").strip().lower() == "tennis":
                return sport["id"]
        raise RuntimeError("Crownbet: no Tennis sport in sports list")

    def _resolve_baseball_sport_id(self) -> str:
        for sport in self._gql(_SPORTS_QUERY).get("sports", []):
            if (sport.get("name") or "").strip().lower() == "baseball":
                return sport["id"]
        raise RuntimeError("Crownbet: no Baseball sport in sports list")

    def _resolve_sport_id_by_keywords(self, keywords: tuple[str, ...], label: str) -> str:
        """The sport id whose name contains any of `keywords` (lowercased) --
        the re-derive-on-miss fallback for the pinned AFL/NRL ids, tolerant of
        CrownBet's exact sport-name wording ("Australian Rules"/"AFL",
        "Rugby League"/"NRL") since only the pinned id is hand-verified."""
        for sport in self._gql(_SPORTS_QUERY).get("sports", []):
            name = (sport.get("name") or "").strip().lower()
            if any(keyword in name for keyword in keywords):
                return sport["id"]
        raise RuntimeError(f"Crownbet: no {label} sport in sports list")

    def _competitions(
        self, sport_id: str, resolve_fallback, name_filter: str | None = None
    ) -> list[tuple[str, str]]:
        """Every competition under one sport as (competition_id, competition_name),
        from the base-competition tree in one nested request. `name_filter`
        restricts to the one competition matching exactly -- baseball's siblings
        under its sport (Korean/Japanese/Taiwanese leagues, MLB Futures) are
        genuinely different leagues, not outrights, so MLB is swept alone rather
        than picking up every one of them (tennis passes no filter, since a
        tournament of pure outrights just drops out in _to_normalized for
        lacking a head-to-head market)."""
        try:
            data = self._gql(_BASE_COMPETITIONS_QUERY, {"sport_id": sport_id})
            base_competitions = data["baseCompetitions"]
        except (RuntimeError, KeyError):
            # Pinned id stale -> re-resolve from the sports list and retry once.
            data = self._gql(_BASE_COMPETITIONS_QUERY, {"sport_id": resolve_fallback()})
            base_competitions = data["baseCompetitions"]
        competitions = [
            (competition["id"], competition["name"])
            for base in base_competitions
            for competition in (base.get("competitions") or [])
        ]
        if name_filter is None:
            return competitions
        return [(cid, name) for cid, name in competitions if name == name_filter]

    def _events_for_competitions(self, competition_ids: list[str]) -> list[dict]:
        """Every event (markets inline) across `competition_ids`, batched under
        the server's complexity limit via aliased events() calls. Also refreshes
        the event->competition cache from what comes back."""
        events: list[dict] = []
        for start in range(0, len(competition_ids), EVENTS_PER_QUERY):
            chunk = competition_ids[start : start + EVENTS_PER_QUERY]
            var_names = [f"c{i}" for i in range(len(chunk))]
            signature = ", ".join(f"${name}: ID!" for name in var_names)
            selections = " ".join(
                f"{name}: events(competition_id: ${name}) {{ {_EVENT_FIELDS} }}"
                for name in var_names
            )
            query = f"query Board({signature}) {{ {selections} }}"
            data = self._gql(query, dict(zip(var_names, chunk)))
            for name, competition_id in zip(var_names, chunk):
                for event in data.get(name) or []:
                    self._event_competition[event["id"]] = competition_id
                    events.append(event)
        return events

    # -- overview -----------------------------------------------------------

    def fetch_tennis_events(self) -> list[NormalizedEvent]:
        competitions = self._competitions(TENNIS_SPORT_ID, self._resolve_tennis_sport_id)
        names_by_id = dict(competitions)
        events: list[NormalizedEvent] = []
        for event in self._events_for_competitions([cid for cid, _ in competitions]):
            competition_id = self._event_competition.get(event["id"], "")
            normalized = _to_normalized(event, names_by_id.get(competition_id, ""))
            if normalized is not None:
                events.append(normalized)
        return events

    def fetch_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        """Both the moneyline overview and every match's props from a single
        walk of the competition tree (see base.BookieClient.fetch_board).
        `events(competition_id)` already returns each event's markets inline
        (see the module docstring), so one walk yields both -- the overview poll
        and the market sweep used to walk the whole tree independently."""
        competitions = self._competitions(TENNIS_SPORT_ID, self._resolve_tennis_sport_id)
        names_by_id = dict(competitions)
        events: list[NormalizedEvent] = []
        props: dict[str, list[PropCategory]] = {}
        for event in self._events_for_competitions([cid for cid, _ in competitions]):
            competition_id = self._event_competition.get(event["id"], "")
            normalized = _to_normalized(event, names_by_id.get(competition_id, ""))
            if normalized is None:
                continue
            events.append(normalized)
            props[event["id"]] = _build_categories(event.get("markets") or [])
        return events, props

    # -- match detail -------------------------------------------------------

    def fetch_match_props(self, event_id: str) -> list[PropCategory]:
        competition_id = self._event_competition.get(event_id)
        if competition_id is not None:
            events = self._events_for_competitions([competition_id])
        else:
            # Cold cache (detail tab opened before any overview poll): walk the
            # whole tree to locate the event.
            events = self._events_for_competitions(
                [cid for cid, _ in self._competitions(TENNIS_SPORT_ID, self._resolve_tennis_sport_id)]
            )
        event = next((e for e in events if e["id"] == event_id), None)
        if event is None:
            return []
        return _build_categories(event.get("markets") or [])

    def fetch_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        """One board walk covers every match, so the scanner's whole-board sweep
        is the same handful of requests the overview already makes -- far under
        the base class's one-request-per-match default. A failure of the walk
        propagates (so the scanner reports the bookie as failed); an event that
        simply isn't on the board is omitted, per the base contract."""
        wanted = set(event_ids)
        events = self._events_for_competitions(
            [cid for cid, _ in self._competitions(TENNIS_SPORT_ID, self._resolve_tennis_sport_id)]
        )
        return {
            event["id"]: _build_categories(event.get("markets") or [])
            for event in events
            if event["id"] in wanted
        }

    # -- MLB -----------------------------------------------------------

    def _mlb_competitions(self) -> list[tuple[str, str]]:
        return self._competitions(BASEBALL_SPORT_ID, self._resolve_baseball_sport_id, MLB_COMPETITION_NAME)

    def fetch_mlb_events(self) -> list[NormalizedEvent]:
        competitions = self._mlb_competitions()
        names_by_id = dict(competitions)
        events: list[NormalizedEvent] = []
        for event in self._events_for_competitions([cid for cid, _ in competitions]):
            competition_id = self._event_competition.get(event["id"], "")
            normalized = _to_normalized(event, names_by_id.get(competition_id, ""), sport="mlb")
            if normalized is not None:
                events.append(normalized)
        return events

    def fetch_mlb_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        competitions = self._mlb_competitions()
        names_by_id = dict(competitions)
        events: list[NormalizedEvent] = []
        props: dict[str, list[PropCategory]] = {}
        for event in self._events_for_competitions([cid for cid, _ in competitions]):
            competition_id = self._event_competition.get(event["id"], "")
            normalized = _to_normalized(event, names_by_id.get(competition_id, ""), sport="mlb")
            if normalized is None:
                continue
            events.append(normalized)
            props[event["id"]] = _build_categories(event.get("markets") or [])
        return events, props

    def fetch_mlb_match_props(self, event_id: str) -> list[PropCategory]:
        competition_id = self._event_competition.get(event_id)
        if competition_id is not None:
            events = self._events_for_competitions([competition_id])
        else:
            events = self._events_for_competitions([cid for cid, _ in self._mlb_competitions()])
        event = next((e for e in events if e["id"] == event_id), None)
        if event is None:
            return []
        return _build_categories(event.get("markets") or [])

    def fetch_mlb_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        wanted = set(event_ids)
        events = self._events_for_competitions([cid for cid, _ in self._mlb_competitions()])
        return {
            event["id"]: _build_categories(event.get("markets") or [])
            for event in events
            if event["id"] in wanted
        }

    # -- Horse racing --------------------------------------------------

    def _racing_gql(self, query: str, variables: dict | None = None) -> dict:
        """One racing GraphQL POST -- same static key, headers and Cloudflare
        session as _gql, but to the separate racing endpoint (see
        RACING_ENDPOINT). Apollo returns errors with HTTP 200, so the body's own
        `errors` key is the real failure signal, exactly as _gql handles it."""
        response = self._session.post(
            RACING_ENDPOINT,
            params={"x-api-key": API_KEY},
            json={"query": query, "variables": variables or {}},
            headers=HEADERS,
            timeout=25,
        )
        response.raise_for_status()
        payload = response.json()
        if payload.get("errors"):
            raise RuntimeError(f"Crownbet racing GraphQL failed: {payload['errors']}")
        return payload.get("data") or {}

    def fetch_racing_board(self) -> list[RaceEvent]:
        """The soonest AU races across all three codes (thoroughbred, harness, greyhound) (up to RACING_MAX_RACES, within
        RACING_BOARD_HORIZON) with their full fields and decimal win/place odds.
        One meetingsBetween call per date lists the card (today and tomorrow, so
        late at night tomorrow's early races fill the board instead of it going
        empty -- each call spans a single 24h date to stay under the endpoint's
        32h range cap); the surviving races' fields+prices then come from
        meetingRaces batched RACING_CARD_BATCH ids at a time (the listing carries
        no odds). A date or a batch whose fetch fails is skipped -- one failure
        must not sink the sweep, the same safe "no price from this book" state as
        a race CrownBet simply isn't pricing. Verified live 2026-07-26; see
        docs/crownbet_racing.txt."""
        now = datetime.now(timezone.utc)
        candidates: list[tuple[datetime, str]] = []  # (start, race_id)
        race_type_by_id: dict[str, str] = {}  # race_id -> canonical race_type
        tally = AttemptTally()
        for date in board_dates(now.astimezone().date()):
            tally.attempt()
            try:
                data = self._racing_gql(
                    _RACING_MEETINGS_QUERY,
                    {"startDate": f"{date}T00:00:00Z", "endDate": f"{date}T23:59:59Z"},
                )
            except Exception as exc:  # noqa: BLE001 -- a bad date must not lose the other
                tally.fail(exc)
                continue
            for meeting in data.get("meetingsBetween") or []:
                race_type = _RACING_TYPE_BY_MEETING.get(meeting.get("type"))
                if race_type is None:
                    continue  # not one of the three AU codes we carry
                if (meeting.get("track") or {}).get("country") != RACING_AU_COUNTRY:
                    continue
                for race in meeting.get("races") or []:
                    start = _parse_racing_time(race.get("start_at"))
                    if start is None:
                        continue
                    if not (now - RACING_JUMP_GRACE <= start <= now + RACING_BOARD_HORIZON):
                        continue
                    if not race.get("fixed_odds_enabled"):
                        continue
                    if race.get("id"):
                        candidates.append((start, race["id"]))
                        race_type_by_id[race["id"]] = race_type
        tally.raise_if_all_failed("racing date")

        candidates.sort(key=lambda c: c[0])
        selected = candidates[:RACING_MAX_RACES]
        events: list[RaceEvent] = []
        for start_idx in range(0, len(selected), RACING_CARD_BATCH):
            ids = [rid for _start, rid in selected[start_idx : start_idx + RACING_CARD_BATCH]]
            try:
                data = self._racing_gql(_RACING_CARD_QUERY, {"ids": ids})
            except Exception:  # noqa: BLE001 -- one bad batch must not sink the sweep
                continue
            for meeting in data.get("meetingRaces") or []:
                track = meeting.get("track") or {}
                for race in meeting.get("races") or []:
                    event = _to_race_event(
                        race, track, race_type_by_id.get(str(race.get("id"))), meeting.get("slug")
                    )
                    if event is not None:
                        events.append(event)
        return events

    def match_url(self, event: NormalizedEvent) -> str | None:
        """https://crownbet.com.au/sports/event/{eventId}
        The event id (event_id here, CrownBet's event uuid) is the whole link
        -- no slug, no sport segment. Confirmed against the Melbourne v Geelong
        AFL page URL the user supplied. Restricted to AFL for now: only that
        sport's page URL has been verified (a wrong link is worse than none --
        base.py), even though the URL shape itself carries no sport."""
        if event.sport != "afl":
            return None
        return f"https://crownbet.com.au/sports/event/{event.event_id}"

    # -- AFL / NRL -----------------------------------------------------
    # Same four-method bulk shape as MLB above (one competition-tree walk
    # yields both the moneyline overview and every match's props inline), just
    # parameterised by sport: which competition(s) to sweep, which market name
    # is the moneyline, and which per-sport align function to key markets on
    # (footy can't reuse crownbet_align_key -- its MLB branch reads a bare
    # "handicap ..." market as a run line, but for footy that's the points
    # line; see props.crownbet_afl_align_key).

    def _afl_competitions(self) -> list[tuple[str, str]]:
        return self._competitions(
            AFL_SPORT_ID,
            lambda: self._resolve_sport_id_by_keywords(("australian rules", "aussie rules", "afl"), "AFL"),
            AFL_COMPETITION_NAME,
        )

    def _nrl_competitions(self) -> list[tuple[str, str]]:
        return self._competitions(
            NRL_SPORT_ID,
            lambda: self._resolve_sport_id_by_keywords(("rugby league", "nrl"), "NRL"),
            NRL_COMPETITION_NAME,
        )

    def _nfl_competitions(self) -> list[tuple[str, str]]:
        # Keyword "american football" (not bare "football") -- CrownBet lists a
        # separate soccer sport named "Football" that bare "football" would grab.
        return self._competitions(
            NFL_SPORT_ID,
            lambda: self._resolve_sport_id_by_keywords(("american football", "nfl"), "NFL"),
            NFL_COMPETITION_NAME,
        )

    def _footy_events(
        self, competitions: list[tuple[str, str]], sport: str, moneyline_names: tuple[str, ...]
    ) -> list[NormalizedEvent]:
        names_by_id = dict(competitions)
        events: list[NormalizedEvent] = []
        for event in self._events_for_competitions([cid for cid, _ in competitions]):
            competition_id = self._event_competition.get(event["id"], "")
            normalized = _to_normalized(
                event, names_by_id.get(competition_id, ""), sport=sport, moneyline_names=moneyline_names
            )
            if normalized is not None:
                events.append(normalized)
        return events

    def _footy_board(
        self, competitions: list[tuple[str, str]], sport: str, moneyline_names: tuple[str, ...], align_fn
    ) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        names_by_id = dict(competitions)
        events: list[NormalizedEvent] = []
        props: dict[str, list[PropCategory]] = {}
        for event in self._events_for_competitions([cid for cid, _ in competitions]):
            competition_id = self._event_competition.get(event["id"], "")
            normalized = _to_normalized(
                event, names_by_id.get(competition_id, ""), sport=sport, moneyline_names=moneyline_names
            )
            if normalized is None:
                continue
            events.append(normalized)
            props[event["id"]] = _build_categories(event.get("markets") or [], align_fn)
        return events, props

    def _footy_match_props(self, event_id: str, competitions_fn, align_fn) -> list[PropCategory]:
        competition_id = self._event_competition.get(event_id)
        if competition_id is not None:
            events = self._events_for_competitions([competition_id])
        else:
            events = self._events_for_competitions([cid for cid, _ in competitions_fn()])
        event = next((e for e in events if e["id"] == event_id), None)
        if event is None:
            return []
        return _build_categories(event.get("markets") or [], align_fn)

    def _footy_all_props(
        self, event_ids: list[str], competitions: list[tuple[str, str]], align_fn
    ) -> dict[str, list[PropCategory]]:
        wanted = set(event_ids)
        events = self._events_for_competitions([cid for cid, _ in competitions])
        return {
            event["id"]: _build_categories(event.get("markets") or [], align_fn)
            for event in events
            if event["id"] in wanted
        }

    def fetch_afl_events(self) -> list[NormalizedEvent]:
        return self._footy_events(self._afl_competitions(), "afl", ("head to head",))

    def fetch_afl_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        return self._footy_board(self._afl_competitions(), "afl", ("head to head",), crownbet_afl_align_key)

    def fetch_afl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._footy_match_props(event_id, self._afl_competitions, crownbet_afl_align_key)

    def fetch_afl_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        return self._footy_all_props(event_ids, self._afl_competitions(), crownbet_afl_align_key)

    def fetch_nrl_events(self) -> list[NormalizedEvent]:
        return self._footy_events(self._nrl_competitions(), "nrl", ("match winner",))

    def fetch_nrl_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        return self._footy_board(self._nrl_competitions(), "nrl", ("match winner",), crownbet_nrl_align_key)

    def fetch_nrl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._footy_match_props(event_id, self._nrl_competitions, crownbet_nrl_align_key)

    def fetch_nrl_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        return self._footy_all_props(event_ids, self._nrl_competitions(), crownbet_nrl_align_key)

    # NFL: same bulk footy shape. The rollout guessed "match winner"/"head to
    # head" (crownbet's footy/tennis spellings) while the NFL board was
    # offseason-empty; the real name, read off a live NFL fixture on 2026-08-07,
    # is "win match inc overtime" -- the same "including overtime" convention
    # unibet/tabtouch/tradiebet use for NFL. The guesses are kept alongside it
    # because moneyline_names is an exact-match list, so a name that never
    # occurs simply never fires and can't mis-key anything.
    #
    # CAVEAT: CrownBet serves NO prematch American-Football markets through this
    # API at all right now -- events(competition_id) inlines markets for
    # `inprogress` events only, and comes back with `markets: []` for every
    # prematch NFL/CFL/NCAAF fixture while inlining them normally for
    # tennis/MLB/AFL/NRL prematch (checked live 2026-08-07, incl. a CFL game
    # kicking off in hours). So this column stays blank until a game is actually
    # in progress, no matter what names are listed here -- that's CrownBet's
    # feed, not this mapping. The moneyline name above was confirmed off the one
    # in-progress fixture the board did carry.
    NFL_MONEYLINE_NAMES = ("win match inc overtime", "match winner", "head to head")

    def fetch_nfl_events(self) -> list[NormalizedEvent]:
        return self._footy_events(self._nfl_competitions(), "nfl", self.NFL_MONEYLINE_NAMES)

    def fetch_nfl_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        return self._footy_board(
            self._nfl_competitions(), "nfl", self.NFL_MONEYLINE_NAMES, crownbet_nfl_align_key
        )

    def fetch_nfl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._footy_match_props(event_id, self._nfl_competitions, crownbet_nfl_align_key)

    def fetch_nfl_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        return self._footy_all_props(event_ids, self._nfl_competitions(), crownbet_nfl_align_key)

    # NBA: same bulk shape; moneyline-only mapping (see crownbet_nba_align_key).
    def _nba_competitions(self) -> list[tuple[str, str]]:
        return self._competitions(
            NBA_SPORT_ID,
            lambda: self._resolve_sport_id_by_keywords(("basketball",), "NBA"),
            NBA_COMPETITION_NAME,
        )

    def fetch_nba_events(self) -> list[NormalizedEvent]:
        return self._footy_events(self._nba_competitions(), "nba", self.NFL_MONEYLINE_NAMES)

    def fetch_nba_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        return self._footy_board(self._nba_competitions(), "nba", self.NFL_MONEYLINE_NAMES, crownbet_nba_align_key)

    def fetch_nba_match_props(self, event_id: str) -> list[PropCategory]:
        return self._footy_match_props(event_id, self._nba_competitions, crownbet_nba_align_key)

    def fetch_nba_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        return self._footy_all_props(event_ids, self._nba_competitions(), crownbet_nba_align_key)

    # College: see _is_college_competition.
    def _college_competitions(self, sport: str) -> list[tuple[str, str]]:
        if sport == "ncaab":
            sport_id, fallback = NBA_SPORT_ID, lambda: self._resolve_sport_id_by_keywords(("basketball",), "NBA")
        else:
            sport_id, fallback = NFL_SPORT_ID, lambda: self._resolve_sport_id_by_keywords(("american football",), "NFL")
        return [(cid, name) for cid, name in self._competitions(sport_id, fallback) if _is_college_competition(name)]

    @staticmethod
    def _college_align(sport: str):
        pro = crownbet_nba_align_key if sport == "ncaab" else crownbet_nfl_align_key
        return lambda *args, **kw: as_sport_key(pro(*args, **kw), sport)

    def fetch_ncaab_events(self) -> list[NormalizedEvent]:
        return self._footy_events(self._college_competitions("ncaab"), "ncaab", self.NFL_MONEYLINE_NAMES)

    def fetch_ncaab_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        return self._footy_board(self._college_competitions("ncaab"), "ncaab", self.NFL_MONEYLINE_NAMES, self._college_align("ncaab"))

    def fetch_ncaab_match_props(self, event_id: str) -> list[PropCategory]:
        return self._footy_match_props(event_id, lambda: self._college_competitions("ncaab"), self._college_align("ncaab"))

    def fetch_ncaab_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        return self._footy_all_props(event_ids, self._college_competitions("ncaab"), self._college_align("ncaab"))

    def fetch_ncaaf_events(self) -> list[NormalizedEvent]:
        return self._footy_events(self._college_competitions("ncaaf"), "ncaaf", self.NFL_MONEYLINE_NAMES)

    def fetch_ncaaf_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        return self._footy_board(self._college_competitions("ncaaf"), "ncaaf", self.NFL_MONEYLINE_NAMES, self._college_align("ncaaf"))

    def fetch_ncaaf_match_props(self, event_id: str) -> list[PropCategory]:
        return self._footy_match_props(event_id, lambda: self._college_competitions("ncaaf"), self._college_align("ncaaf"))

    def fetch_ncaaf_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        return self._footy_all_props(event_ids, self._college_competitions("ncaaf"), self._college_align("ncaaf"))


# "Player runs batted in - Michael Harris 1+ (Match)" -- the player and
# win-only threshold, off the selection's own name. Each of these becomes its
# own single-outcome PropLine (see _build_categories) since different
# thresholds for the same player aren't mutually exclusive, and different
# players are never related bets at all.
_MLB_PLAYER_PROP_SELECTION_RE = re.compile(r"^.+ - (.+?) (\d+)\+ \(Match\)$")


def _trading_price(selection: dict) -> float | None:
    if selection.get("status") != "trading":
        return None
    return _parse_odds(selection.get("odds"))


def _to_normalized(
    event: dict,
    competition: str,
    sport: str = "tennis",
    moneyline_names: tuple[str, ...] = ("head to head",),
) -> NormalizedEvent | None:
    """MLB and footy event names are also joined with " vs " (verified live:
    "Atlanta Braves vs San Diego Padres", "Melbourne vs Geelong Cats"), and
    their moneyline market is genuinely two-way with no Draw, same as tennis's
    -- so this needed only a `sport` param, not a different name-splitting or
    market-matching path. The moneyline market NAME differs by code, though
    (tennis/MLB "head to head", NRL "match winner"), so the caller passes the
    name(s) to accept; the selections are still read positionally in event-name
    order, verified live for footy too."""
    name = event.get("name") or ""
    if " vs " not in name:
        return None
    side_a, side_b = (part.strip() for part in name.split(" vs ", 1))

    head_to_head = next(
        (m for m in event.get("markets") or [] if (m.get("name") or "").lower() in moneyline_names),
        None,
    )
    odds_a = odds_b = None
    if head_to_head:
        selections = head_to_head.get("selections") or []
        # Selection order matches the event-name order (verified live across the
        # singles board: selection[0] is always the first-named player), so map
        # positionally like betr does -- no need to re-match names, and it still
        # populates when a name is spelled unusually.
        if len(selections) == 2:
            odds_a = _trading_price(selections[0])
            odds_b = _trading_price(selections[1])

    return NormalizedEvent(
        bookie="crownbet",
        event_id=event["id"],
        sport=sport,
        competition=competition,
        start_time=datetime.fromisoformat(event["start_date"].replace("Z", "+00:00")),
        side_a=_doubles_to_slash(side_a),
        side_b=_doubles_to_slash(side_b),
        odds_a=odds_a,
        odds_b=odds_b,
        is_live=(event.get("status") or "").lower() not in ("", "prematch"),
    )


def _build_categories(markets: list[dict], align_fn=crownbet_align_key) -> list[PropCategory]:
    lines_by_key: dict[str, list[PropLine]] = {}
    fallback_labels: dict[str, str] = {}
    for market in markets:
        # display_flag is a real bool; a hidden market is not shown.
        if not market.get("display_flag", True):
            continue
        market_name = market.get("name") or ""
        align_key = align_fn(market_name)
        fallback_labels.setdefault(align_key, market_name)

        if align_key in MLB_PLAYER_PROP_ALIGN_KEYS:
            # Every selection on this one market is a different player's
            # different win-only threshold -- one PropLine each, never a
            # shared PropLine (see _MLB_PLAYER_PROP_SELECTION_RE).
            for selection in market.get("selections") or []:
                price = _trading_price(selection)
                if price is None:
                    continue
                match = _MLB_PLAYER_PROP_SELECTION_RE.match(selection.get("name") or "")
                if match is None:
                    continue  # can't identify the player/threshold -- drop rather than guess
                player, threshold = match.group(1), int(match.group(2))
                label = mlb_player_over_label(player, threshold)
                lines_by_key.setdefault(align_key, []).append(PropLine(outcomes=[PropOutcome(label=label, price=price)]))
            continue

        if align_key in CROWNBET_FOOTY_PLAYER_PROP_KEYS:
            # AFL goals / NRL tries: one market bundles many players' overlapping
            # win-only thresholds (Anytime/2+/3+ aren't mutually exclusive), so
            # each selection becomes its own single-outcome PropLine keyed to
            # (player, threshold) -- never a shared PropLine that would let
            # build_outcome_rows read unrelated bets as complementary legs.
            for selection in market.get("selections") or []:
                price = _trading_price(selection)
                if price is None:
                    continue
                parsed = crownbet_footy_player_split(selection.get("name") or "")
                if parsed is None:
                    continue  # can't identify the player/threshold -- drop rather than guess
                player, threshold = parsed
                label = n_plus_over_label(player, threshold)
                lines_by_key.setdefault(align_key, []).append(PropLine(outcomes=[PropOutcome(label=label, price=price)]))
            continue

        outcomes = [
            PropOutcome(label=selection["name"], price=price)
            for selection in market.get("selections") or []
            if (price := _trading_price(selection)) is not None
        ]
        if not outcomes:
            continue
        lines_by_key.setdefault(align_key, []).append(PropLine(outcomes=outcomes))

    return [
        PropCategory(
            align_key=align_key,
            label=label_for(align_key, fallback=fallback_labels[align_key]),
            lines=lines,
        )
        for align_key, lines in lines_by_key.items()
    ]

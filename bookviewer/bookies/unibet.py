"""Unibet AU (ap.offering-api.kambicdn.com) tennis client.

Reference: docs/unibet.txt. Unibet AU doesn't run its own odds API at all --
the whole sportsbook is Kambi's white-label "offering" API, reached under the
brand key `ubau`. Nothing is gated: a plain `requests.Session` with no
cookies, no TLS impersonation and no headers beyond the defaults gets a
normal 200 with full odds data (confirmed live), unlike TAB/Betr/Sportsbet/
PointsBet.

Two calls, and unusually cheap ones:
  listView/tennis.json      -- the *entire* tennis schedule, live and
                               pre-match, in a single response (118 events
                               when this was written). No per-competition
                               fan-out like pointsbet.py needs, and verified
                               against Kambi's separate live feed that it
                               isn't silently truncating: every in-play
                               tennis event in event/live/open.json was
                               already in this one listing.
  betoffer/event/{id}.json  -- every market for one match, in one response.

Kambi quotes both odds and line values as integers scaled by 1000 (odds
1030 == 1.03, line 23500 == 23.5, handicap -1500 == -1.5) -- see
_decimal_odds/_line. Every line value across a full 118-event sweep was a
multiple of 500, so the one-decimal formatting used for labels here is
lossless.
"""
from __future__ import annotations

import re
import time
from collections import defaultdict
from dataclasses import replace
from datetime import datetime, timezone

import requests
from curl_cffi import requests as curl_requests

from ..models import NormalizedEvent, RaceEvent, RaceRunner
from ..racing import (
    GREYHOUND,
    HARNESS,
    RACING_BOARD_HORIZON,
    RACING_JUMP_GRACE,
    RACING_MAX_RACES,
    THOROUGHBRED,
    TOTE_PLACE,
    TOTE_WIN,
    headline_totes,
    put_extra,
)
from ..props import (
    KAMBI_US_TEAM_TOTAL_PREFIXES,
    rekey_categories,
    KAMBI_AFL_PLAYER_KEYS,
    KAMBI_AFL_TEAM_TOTAL_PREFIXES,
    KAMBI_NRL_TEAM_TOTAL_PREFIXES,
    MLB_PLAYER_PROP_ALIGN_KEYS,
    PropCategory,
    PropLine,
    PropOutcome,
    label_for,
    unibet_afl_align_key,
    unibet_align_key,
    unibet_mlb_align_key,
    unibet_nba_align_key,
    unibet_nfl_align_key,
    unibet_nrl_align_key,
)
from ..request_log import instrument_session
from .base import AttemptTally, BookieClient

LIST_URL = "https://ap.offering-api.kambicdn.com/offering/v2018/ubau/listView/tennis.json"
BETOFFER_URL = "https://ap.offering-api.kambicdn.com/offering/v2018/ubau/betoffer/event/{event_id}.json"
MATCH_URL = "https://www.unibet.com.au/betting/sports/event/{event_id}"
# Verified live: same listView shape, just a "baseball" sport in place of
# "tennis" -- covers every baseball league Unibet carries (MLB, NPB, KBO,
# ...) in one response, the SAME underlying Kambi event ids TabTouch's
# rwwawa brand serves (both are the identical Kambi platform, different
# brand key -- see this module's docstring). Filtered to MLB_PATH.
MLB_LIST_URL = "https://ap.offering-api.kambicdn.com/offering/v2018/ubau/listView/baseball.json"
MLB_PATH = ["Baseball", "MLB"]
# AFL and NRL are the same Kambi listView shape under different sport slugs,
# filtered to the one competition path (both slugs carry sibling leagues).
# Verified live 2026-07-24. Moneyline criterion differs per sport (see
# _to_normalized calls): AFL "Regular Time", NRL "Including Overtime" -- both
# the clean 2-way head-to-head, no draw.
AFL_LIST_URL = "https://ap.offering-api.kambicdn.com/offering/v2018/ubau/listView/australian_rules.json"
AFL_PATH = ["Australian Rules", "AFL"]
NRL_LIST_URL = "https://ap.offering-api.kambicdn.com/offering/v2018/ubau/listView/rugby_league.json"
NRL_PATH = ["Rugby League", "NRL"]
# NFL: same Kambi listView shape under the american_football sport slug.
# Unlike AFL/NRL (one competition path each), this listing also carries NCAAF
# and CFL, so the NFL filter accepts TWO paths sharing path[0] "American
# Football": ["American Football","NFL"] (regular season) and ["American
# Football","NFL Preseason"] (note: no "Matches" suffix). Moneyline criterion
# is "Moneyline - Including Overtime" (the "- Including Overtime" suffix that
# NRL uses, not MLB's bare "Moneyline"). Verified live 2026-07-26.
NFL_LIST_URL = "https://ap.offering-api.kambicdn.com/offering/v2018/ubau/listView/american_football.json"
NFL_PATH_ROOT = "American Football"
NFL_PATHS = frozenset({"NFL", "NFL Preseason"})
# NBA: the basketball listView, filtered to path ["Basketball","NBA"]
# (the listing also carries NCAAB, Euroleague, NBL...). Verified live 2026-11-03.
NBA_LIST_URL = "https://ap.offering-api.kambicdn.com/offering/v2018/ubau/listView/basketball.json"
NBA_PATH = ["Basketball", "NBA"]

# Horse racing does NOT run on Kambi at all -- the ubau offering's group tree
# carries no racing sport (only an empty legacy "trotting" slug). Unibet AU's
# racing is a SEPARATE product: Kindred's own "Frankel" racing platform (vendor
# "ugracing"), a GraphQL API at rsa.unibet.com.au ("Racing Services API"; the
# client bootstraps from rsc.unibet.com.au). Discovered live 2026-07-26 by
# tracing the /racing page -> ugracing gameLauncher -> rsc bootstrap.js ->
# kindred-rc.min.js, where the real GraphQL operations live (see
# docs/unibet_racing.txt). Unlike the Kambi endpoints this host is TLS-gated
# (a plain requests.Session gets an nginx 503; curl_cffi impersonation gets
# 200), so racing uses its own curl_cffi session -- introspection is disabled,
# so the two queries below are the site's own operations, extracted verbatim
# and verified against live 200 responses.
RACING_GRAPHQL_URL = "https://rsa.unibet.com.au/api/v1/graphql"
# raceType codes from the client's own enum -> our canonical race_type: HORSE
# (thoroughbred) "T", GREYHOUND "G", TROTTING (harness) "H". All three AU codes
# are carried (they never cross-match; racing.py) -- passed as the raceTypes
# filter and read back off each meeting.raceType. CountryCode.Australia == "AUS".
_RACING_TYPE_BY_CODE = {"T": THOROUGHBRED, "H": HARNESS, "G": GREYHOUND}
RACING_AU_COUNTRY_CODE = "AUS"
RACING_CLIENT_COUNTRY = "AU"

# MeetingsByDateRange: the board index -- meetings (with their events) for a
# raceType/country over a date-time window. Carries NO odds; each race's field
# and prices come from EventQuery below. This is the client's own operation.
RACING_MEETINGS_QUERY = """query MeetingsByDateRange($startDateTime: DateTime!, $endDateTime: DateTime!, $countryCodes: [String]!, $clientCountryCode: String, $raceTypes: [String]!) {
  viewer {
    meetingsByDateRange: meetings(raceTypes: $raceTypes, countryCodes: $countryCodes, clientCountryCode: $clientCountryCode, startDateTime: $startDateTime, endDateTime: $endDateTime) {
      meetingKey
      name
      raceType
      events {
        eventKey
        name
        resultStatus
        eventDateTimeUtc
        advertisedDateTimeUtc
        status
        sequence
      }
    }
  }
}"""

# EventQuery: one race's full field and fixed win/place prices. A subset of the
# client's own EventQuery fragment tree, selecting only the fields read here --
# every field confirmed against a live 200. Each competitor's `sequence` is the
# SADDLECLOTH number (verified cross-bookie against PointsBet: every runner's
# name+barrier aligns by number==sequence), `startPos` is the barrier draw, and
# `prices` carries FixedWin/FixedPlace decimal odds alongside the tote Win/Place.
RACING_EVENT_QUERY = """query EventQuery($eventKey: String!, $clientCountryCode: String) {
  viewer {
    event(eventKey: $eventKey, clientCountryCode: $clientCountryCode) {
      eventKey
      raceType
      meeting { meetingKey name countryCode raceType }
      competitors {
        name
        sequence
        startPos
        status
        scratchDate
        prices { betType price }
      }
    }
  }
}"""
RACING_FIXED_WIN_BET_TYPE = "FixedWin"
RACING_FIXED_PLACE_BET_TYPE = "FixedPlace"
RACING_SCRATCHED_STATUS = "Scratched"

# `market`/`lang` pick the AU offering and English labels; `channel_id=1` is
# the web channel (the value the real site sends). All three are required --
# omitting `market` gets a 400.
PARAMS = {"lang": "en_AU", "market": "AU", "channel_id": 1}

HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Origin": "https://www.unibet.com.au",
    "Referer": "https://www.unibet.com.au/",
}

# What the real site sends on the listing call: it swaps the default
# per-event market columns (Set Handicap/Total Sets) for the combined
# Match/Game Line/Total Games layout. Only the Match Odds offer is read here,
# which is present either way, but the app's own parameter is kept so this
# call stays identical to real traffic.
_LIST_PARAMS = {**PARAMS, "useCombined": "true"}

# Kambi tags an ordinary head-to-head fixture "MATCH"; outrights and other
# non-fixture "events" living in the same tennis listing don't carry it.
_MATCH_TAG = "MATCH"

# Kambi's own outcome-type codes -- language-independent, unlike the labels,
# so the Over/Under side and the home/away side are read off these rather
# than off the displayed text.
_HOME, _AWAY, _DRAW = "OT_ONE", "OT_TWO", "OT_CROSS"
_OVER, _UNDER = "OT_OVER", "OT_UNDER"
_OU_WORD = {_OVER: "Over", _UNDER: "Under"}
# The MLB player-prop "N+" ladders (home runs/doubles/runs/hits+runs+rbis --
# see props.py's _KAMBI_MLB_LADDER_ONLY_RE) are priced as a win-only Yes/No
# rather than Over/Under, but `line` is still the integer threshold N
# (scaled x1000, e.g. 3000 for "3 or more") and OT_YES/OT_NO occupy the same
# complementary roles OT_OVER/OT_UNDER do -- "N or more" is "Over N-0.5"
# (props.mlb_player_over_label does the same conversion for every other
# bookie's own "N+" text), so this reuses that arithmetic rather than
# leaving these on a different point scale from every other bookie's
# version of the same prop.
_YES, _NO = "OT_YES", "OT_NO"
_YES_NO_WORD = {_YES: "Over", _NO: "Under"}

# A 3-way market whose outcomes Kambi labels only by position ("Most Aces":
# "1"/"X"/"2"). Nothing downstream can read those, so the names they stand
# for are substituted back in. Only ever hit on unibet_only: markets -- every
# aligned market labels its outcomes properly.
_POSITIONAL_LABELS = {"1", "X", "2"}

# "Total games won by Paula Badosa" -- the player is named only on the
# market, its outcomes being a bare Over/Under, so the name is re-attached
# the same way pointsbet.py/ladbrokes.py/sportsbet.py do for their
# equivalents. props.build_outcome_rows keys off the outcome label alone, so
# without this the two players' ladders would collapse into each other.
_PLAYER_GAMES_NAME_RE = re.compile(r"^Total games won by (.+)$")

_SET_CORRECT_SCORE_KEY_RE = re.compile(r"^set\d+_correct_score$")

# "Total Runs by Atlanta Braves" -- team_total_runs' bare Over/Under
# outcomes need this reattached, same shape as _PLAYER_GAMES_NAME_RE.
_TEAM_TOTAL_RUNS_NAME_RE = re.compile(r"^Total Runs by (.+)$")


def _rsa_datetime(value: datetime) -> str:
    """Format an aware datetime as the RSA GraphQL `DateTime!` string the
    Frankel API expects ("2026-07-27T02:00:00.000Z", millis + Z)."""
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _parse_racing_time(value: str | None) -> datetime | None:
    """Parse Frankel's racing ISO timestamp ("2026-07-27T02:00:00Z", or with
    fractional seconds) to an aware UTC datetime, or None when absent/bad."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _is_closed(betoffer: dict) -> bool:
    """Whether this betOffer is ACTUALLY closed for betting right now.

    Same bug, same fix, same platform as tabtouch.py's _is_closed (see its
    docstring for the full story -- both brands are the identical Kambi
    "offering" API, confirmed live here too: `closed` is a scheduled CLOSE
    timestamp string, not a boolean, on every one of a real MLB match's 420
    betOffers). Verified live before this shipped: without this fix, a
    match fetched a couple of hours ahead of its start would show every
    single MLB category empty, the same failure caught on TabTouch."""
    if betoffer.get("suspended"):
        return True
    closed = betoffer.get("closed")
    if not closed:
        return False
    if closed is True:
        return True
    try:
        closed_at = datetime.fromisoformat(str(closed).replace("Z", "+00:00"))
    except ValueError:
        return True  # unparseable -- treat conservatively as closed rather than guess
    return closed_at <= datetime.now(timezone.utc)


def _decimal_odds(outcome: dict) -> float | None:
    """Kambi's `odds` is decimal x1000 (1030 -> 1.03). Absent exactly when
    the outcome is SUSPENDED (checked across a full sweep: 29 of 4254
    outcomes, all of them suspended), so None here means "not priced"."""
    odds = outcome.get("odds")
    return odds / 1000 if odds is not None else None


def _line(outcome: dict) -> float:
    return outcome["line"] / 1000


def _competition(event: dict) -> str:
    """Kambi splits the tournament across two `path` levels -- the tour
    ("WTA", "Challenger", "ITF Women Qual.") and the venue ("Hamburg",
    "Segovia") -- so they're joined back into the one "WTA Hamburg" form
    every other bookie in this app quotes. Every tennis event observed live
    had exactly the three levels (sport / tour / venue), but the join is
    written defensively rather than indexing blind."""
    return " ".join(level["name"] for level in event.get("path", [])[1:])


def _scoreline_label(outcome: dict, home: str, away: str) -> str | None:
    """Name the winner of a scoreline outcome. Kambi prices set betting and
    per-set correct score as bare home-away scorelines ("2-1", "6-4", "4-6")
    with no player named anywhere -- every other bookie labels these with the
    winner ("Vit Kopriva 2-0", "Barbora Krejcikova 6-4"), which is what makes
    them cluster into one row in the detail sheet. `homeScore`/`awayScore`
    are structured fields on the outcome, so this is read rather than parsed
    out of the label text. Returns None if either field is missing, leaving
    the caller to fall back to Kambi's own label."""
    home_score, away_score = outcome.get("homeScore"), outcome.get("awayScore")
    if home_score is None or away_score is None:
        return None
    winner = home if home_score > away_score else away
    return f"{winner} {max(home_score, away_score)}-{min(home_score, away_score)}"


def _to_normalized(
    entry: dict, sport: str = "tennis", money_line_criterion: str = "Match Odds"
) -> NormalizedEvent | None:
    event = entry["event"]
    if _MATCH_TAG not in event.get("tags", []):
        return None
    home, away = event.get("homeName"), event.get("awayName")
    if not home or not away:
        return None

    # OT_ONE is homeName and OT_TWO is awayName -- checked against all 118
    # live events, every one of which carried this market, zero exceptions.
    # (Outcome *order* within the offer is not reliable: some events list
    # OT_TWO first, so the type code is what's keyed on.) MLB's moneyline
    # criterion is "Moneyline" (verified live, same as TabTouch's), not
    # tennis's "Match Odds".
    money_line = next(
        (bo for bo in entry.get("betOffers", []) if bo["criterion"]["englishLabel"] == money_line_criterion), None
    )
    odds_by_type: dict[str, float] = {}
    if money_line is not None and not _is_closed(money_line):
        for outcome in money_line.get("outcomes", []):
            price = _decimal_odds(outcome)
            if outcome.get("status") == "OPEN" and price is not None:
                odds_by_type[outcome["type"]] = price

    return NormalizedEvent(
        bookie="unibet",
        event_id=str(event["id"]),
        sport=sport,
        competition=_competition(event),
        start_time=datetime.fromisoformat(event["start"].replace("Z", "+00:00")),
        side_a=home,
        side_b=away,
        odds_a=odds_by_type.get(_HOME),
        odds_b=odds_by_type.get(_AWAY),
        is_live=event.get("state") == "STARTED",
    )


class UnibetClient(BookieClient):
    name = "unibet"
    poll_interval_seconds = 15.0

    def __init__(self, impersonate: str = "firefox135") -> None:
        self._session = requests.Session()
        instrument_session(self._session, self.name)
        # Racing is a separate, TLS-gated host (rsa.unibet.com.au) where a plain
        # requests.Session gets an nginx 503 -- so it needs curl_cffi's browser
        # impersonation, like tab/pointsbet/betr. Built lazily-cheap here; only
        # fetch_racing_board touches it, so the sports paths pay nothing.
        self._racing_session = curl_requests.Session(impersonate=impersonate)
        instrument_session(self._racing_session, self.name)

    def fetch_tennis_events(self) -> list[NormalizedEvent]:
        payload = self._get(LIST_URL, _LIST_PARAMS)
        events = []
        for entry in payload.get("events", []):
            normalized = _to_normalized(entry)
            if normalized is not None:
                events.append(normalized)
        return events

    # -- MLB ---------------------------------------------------------------

    def fetch_mlb_events(self) -> list[NormalizedEvent]:
        payload = self._get(MLB_LIST_URL, _LIST_PARAMS)
        events = []
        for entry in payload.get("events", []):
            path = [level["name"] for level in entry.get("event", {}).get("path", [])]
            if path != MLB_PATH:
                continue
            normalized = _to_normalized(entry, sport="mlb", money_line_criterion="Moneyline")
            if normalized is not None:
                events.append(normalized)
        return events

    def fetch_mlb_match_props(self, event_id: str) -> list[PropCategory]:
        payload = self._get(BETOFFER_URL.format(event_id=event_id), PARAMS)
        return self._build_categories(
            payload, event_id, unibet_mlb_align_key, {"team_total_runs": _TEAM_TOTAL_RUNS_NAME_RE}, MLB_PLAYER_PROP_ALIGN_KEYS
        )

    # -- AFL / NRL ---------------------------------------------------------

    def _footy_events(self, list_url: str, path: list[str], sport: str, money_line_criterion: str) -> list[NormalizedEvent]:
        payload = self._get(list_url, _LIST_PARAMS)
        events = []
        for entry in payload.get("events", []):
            if [level["name"] for level in entry.get("event", {}).get("path", [])] != path:
                continue
            normalized = _to_normalized(entry, sport=sport, money_line_criterion=money_line_criterion)
            if normalized is not None:
                events.append(normalized)
        return events

    def fetch_afl_events(self) -> list[NormalizedEvent]:
        return self._footy_events(AFL_LIST_URL, AFL_PATH, "afl", "Regular Time")

    def fetch_nrl_events(self) -> list[NormalizedEvent]:
        return self._footy_events(NRL_LIST_URL, NRL_PATH, "nrl", "Including Overtime")

    def fetch_afl_match_props(self, event_id: str) -> list[PropCategory]:
        payload = self._get(BETOFFER_URL.format(event_id=event_id), PARAMS)
        return self._build_categories(
            payload, event_id, unibet_afl_align_key, KAMBI_AFL_TEAM_TOTAL_PREFIXES, KAMBI_AFL_PLAYER_KEYS
        )

    def fetch_nrl_match_props(self, event_id: str) -> list[PropCategory]:
        payload = self._get(BETOFFER_URL.format(event_id=event_id), PARAMS)
        return self._build_categories(payload, event_id, unibet_nrl_align_key, KAMBI_NRL_TEAM_TOTAL_PREFIXES, frozenset())

    # -- NFL ---------------------------------------------------------------

    def fetch_nba_events(self) -> list[NormalizedEvent]:
        payload = self._get(NBA_LIST_URL, _LIST_PARAMS)
        events = []
        for entry in payload.get("events", []):
            path = [level["name"] for level in entry.get("event", {}).get("path", [])]
            if path[:2] != NBA_PATH:
                continue
            normalized = _to_normalized(entry, sport="nba", money_line_criterion="Moneyline - Including Overtime")
            if normalized is not None:
                events.append(normalized)
        return events

    def fetch_nba_match_props(self, event_id: str) -> list[PropCategory]:
        payload = self._get(BETOFFER_URL.format(event_id=event_id), PARAMS)
        # occurrence_players: NBA player props carry the player only in each
        # outcome's `participant` (same as NFL -- see fetch_nfl_match_props).
        return self._build_categories(
            payload, event_id, unibet_nba_align_key, KAMBI_US_TEAM_TOTAL_PREFIXES, frozenset(), occurrence_players=True
        )

    # -- College -----------------------------------------------------------
    # Same listViews, paths ["Basketball","NCAAB"] / ["American Football",
    # "NCAAF"] (exact -- a women's sibling would be its own path), the same
    # "- Including Overtime" criteria as the NBA/NFL (verified live
    # 2026-11-03), so the NBA/NFL builders run and are re-keyed.

    def _college_events(self, sport: str) -> list[NormalizedEvent]:
        url, want = (NBA_LIST_URL, ["Basketball", "NCAAB"]) if sport == "ncaab" else (NFL_LIST_URL, ["American Football", "NCAAF"])
        payload = self._get(url, _LIST_PARAMS)
        events = []
        for entry in payload.get("events", []):
            path = [level["name"] for level in entry.get("event", {}).get("path", [])]
            if path[:2] != want:
                continue
            normalized = _to_normalized(entry, sport=sport, money_line_criterion="Moneyline - Including Overtime")
            if normalized is not None:
                events.append(normalized)
        return events

    def fetch_ncaab_events(self) -> list[NormalizedEvent]:
        return self._college_events("ncaab")

    def fetch_ncaab_match_props(self, event_id: str) -> list[PropCategory]:
        return rekey_categories(self.fetch_nba_match_props(event_id), "ncaab")

    def fetch_ncaaf_events(self) -> list[NormalizedEvent]:
        return self._college_events("ncaaf")

    def fetch_ncaaf_match_props(self, event_id: str) -> list[PropCategory]:
        return rekey_categories(self.fetch_nfl_match_props(event_id), "ncaaf")

    def fetch_nfl_events(self) -> list[NormalizedEvent]:
        """Mirrors _footy_events but accepts either of two competition paths
        (["American Football","NFL"] / ["American Football","NFL Preseason"]),
        since the american_football listing bundles NCAAF and CFL siblings
        that must be excluded -- unlike AFL/NRL where one exact path suffices.
        Moneyline criterion carries NRL's "- Including Overtime" suffix."""
        payload = self._get(NFL_LIST_URL, _LIST_PARAMS)
        events = []
        for entry in payload.get("events", []):
            path = [level["name"] for level in entry.get("event", {}).get("path", [])]
            if len(path) < 2 or path[0] != NFL_PATH_ROOT or path[1] not in NFL_PATHS:
                continue
            normalized = _to_normalized(entry, sport="nfl", money_line_criterion="Moneyline - Including Overtime")
            if normalized is not None:
                events.append(normalized)
        return events

    def fetch_nfl_match_props(self, event_id: str) -> list[PropCategory]:
        payload = self._get(BETOFFER_URL.format(event_id=event_id), PARAMS)
        # occurrence_players: NFL player props are "Player Occurrence Line"
        # offers whose player is only in each outcome's `participant` --
        # without it every player's "Yes +1.0" collapsed into one row
        # (caught live 2026-11-04). us_player_props re-keys them.
        return self._build_categories(
            payload, event_id, unibet_nfl_align_key, KAMBI_US_TEAM_TOTAL_PREFIXES, frozenset(), occurrence_players=True
        )

    def match_url(self, event: NormalizedEvent) -> str | None:
        """https://www.unibet.com.au/betting/sports/event/{eventId}

        The bare Kambi event id and nothing else -- no player slug, no
        competition segment, no separate live/pre-match route, unlike every
        other bookie's deep link in this app. Confirmed against a real URL the
        user opened for event 1028447839, which is exactly the Dhakshineswar
        Suresh v Bruno Kuzuhara event in this app's own capture.

        The site's own HTML can't be used to check a link (it's fully
        client-rendered -- a nonexistent id serves the same 200 and the same
        self-referential canonical as a real one), so this pattern rests on
        that one confirmed real URL rather than on any live probe.

        NFL gets None: the id-only route hasn't been verified for an American
        football event, and "a wrong link is worse than none" (base.py).
        """
        if event.sport == "nfl":
            return None
        return MATCH_URL.format(event_id=event.event_id)

    # -- Horse racing ------------------------------------------------------

    def race_url(self, race: RaceEvent) -> str | None:
        """https://www.unibet.com.au/racing#/event/{eventKey} -- the event id as
        is. Verified live 2026-10-16 for all three codes."""
        return f"https://www.unibet.com.au/racing#/event/{race.event_id}"

    def fetch_racing_board(self) -> list[RaceEvent]:
        """The soonest AU races across all three codes (thoroughbred, harness, greyhound) (up to RACING_MAX_RACES, within
        RACING_BOARD_HORIZON) with their full fields and decimal fixed win/place
        odds.

        One MeetingsByDateRange GraphQL call lists the AU thoroughbred meetings
        and their races over the horizon window (the query is date-range keyed,
        so the window is passed directly rather than via board_dates); that feed
        carries no odds, so each surviving race then costs one EventQuery call
        for its field and prices. A meeting/race whose fetch fails is skipped --
        one bad race must not sink the sweep, the same safe "no price from this
        book" state as a race Unibet simply isn't pricing. Only real AU racing
        books override this. Verified live 2026-07-26; see
        docs/unibet_racing.txt."""
        now = datetime.now(timezone.utc)
        variables = {
            "startDateTime": _rsa_datetime(now - RACING_JUMP_GRACE),
            "endDateTime": _rsa_datetime(now + RACING_BOARD_HORIZON),
            "countryCodes": [RACING_AU_COUNTRY_CODE],
            "clientCountryCode": RACING_CLIENT_COUNTRY,
            "raceTypes": list(_RACING_TYPE_BY_CODE),
        }
        try:
            data = self._racing_graphql(RACING_MEETINGS_QUERY, variables, "MeetingsByDateRange")
        except Exception:  # noqa: BLE001 -- reported by the engine's poll wrapper as a failed tick
            return []
        meetings = (((data.get("data") or {}).get("viewer")) or {}).get("meetingsByDateRange") or []
        listed_at = time.time()  # each race's status below is as of this listing

        candidates: list[tuple[datetime, dict, dict, str]] = []  # (start, meeting, stub, race_type)
        for meeting in meetings:
            race_type = _RACING_TYPE_BY_CODE.get(meeting.get("raceType"))
            if race_type is None:
                continue  # not one of the three AU codes we carry
            for stub in meeting.get("events", []):
                start = _parse_racing_time(stub.get("advertisedDateTimeUtc") or stub.get("eventDateTimeUtc"))
                if start is None:
                    continue
                if not (now - RACING_JUMP_GRACE <= start <= now + RACING_BOARD_HORIZON):
                    continue
                candidates.append((start, meeting, stub, race_type))

        candidates.sort(key=lambda c: c[0])
        events: list[RaceEvent] = []
        tally = AttemptTally()
        for start, meeting, stub, race_type in candidates[:RACING_MAX_RACES]:
            tally.attempt()
            try:
                detail = self._racing_graphql(
                    RACING_EVENT_QUERY,
                    {"eventKey": stub["eventKey"], "clientCountryCode": RACING_CLIENT_COUNTRY},
                    "EventQuery",
                )
            except Exception as exc:  # noqa: BLE001 -- one race must not sink the sweep
                tally.fail(exc)
                continue
            event = self._to_race_event(detail, meeting, stub, start, race_type)
            if event is not None:
                events.append(replace(event, book_status_at=listed_at))
        tally.raise_if_all_failed("racing race card")
        return events

    @staticmethod
    def _to_race_event(
        detail: dict, meeting: dict, stub: dict, start: datetime, race_type: str
    ) -> RaceEvent | None:
        """Build a RaceEvent from one EventQuery detail. None when the race
        carries no usable field (no runners with a saddlecloth number).

        `sequence` is the saddlecloth number (the cross-bookie key -- verified),
        `startPos` the barrier. Win/place come from the competitor's own `prices`
        by betType FixedWin/FixedPlace (the tote Win/Place entries are ignored);
        they're already DECIMAL, so no conversion. A scratched runner carries a
        0 price -> None, and its `status`/`scratchDate` set `scratched` for the
        dutch to exclude (report the price when present, carry scratched
        separately -- same rule as tab.py)."""
        event = (((detail.get("data") or {}).get("viewer")) or {}).get("event")
        if not event:
            return None
        runners: list[RaceRunner] = []
        for c in event.get("competitors", []):
            number = c.get("sequence")
            if number is None:  # no saddlecloth number => no cross-bookie key; never invent one
                continue
            prices = c.get("prices") or []
            win = next((p.get("price") for p in prices if p.get("betType") == RACING_FIXED_WIN_BET_TYPE), None)
            place = next((p.get("price") for p in prices if p.get("betType") == RACING_FIXED_PLACE_BET_TYPE), None)
            scratched = c.get("status") == RACING_SCRATCHED_STATUS or bool(c.get("scratchDate"))
            # betType "Win"/"Place" (no "Fixed" prefix) are Unibet's TOTE prices
            # -- carried as the tote extras, never as the fixed price.
            extras: dict[str, float] = {}
            if not scratched:
                for p in prices:
                    if p.get("betType") == "Win":
                        put_extra(extras, TOTE_WIN, p.get("price"))
                    elif p.get("betType") == "Place":
                        put_extra(extras, TOTE_PLACE, p.get("price"))
            runners.append(
                RaceRunner(
                    number=int(number),
                    name=c.get("name") or "",
                    win_odds=float(win) if win else None,
                    place_odds=float(place) if place else None,
                    scratched=scratched,
                    barrier=c.get("startPos"),
                    extras=extras,
                    totes=headline_totes(extras, "Tote"),
                )
            )
        if not runners:
            return None

        detail_meeting = event.get("meeting") or {}
        venue = detail_meeting.get("name") or meeting.get("name") or ""
        return RaceEvent(
            bookie="unibet",
            event_id=str(event.get("eventKey") or stub.get("eventKey")),
            race_type=race_type,
            venue=venue,
            race_number=int(stub["sequence"]),
            start_time=start,
            runners=tuple(runners),
            country=detail_meeting.get("countryCode") or RACING_AU_COUNTRY_CODE,
            meeting_name=venue,
            tote_product="Tote" if any(r.extras for r in runners) else None,
            # The MeetingsByDateRange stub's own race status, refetched every
            # poll: "Open" while taking bets, then "Closed" (live 2026-10-16;
            # resultStatus carries Interim/Final separately).
            book_open=(stub.get("status") == "Open") if stub.get("status") else None,
            book_status=stub.get("status") or None,
        )

    def _racing_graphql(self, query: str, variables: dict, operation_name: str) -> dict:
        """One POST to the Frankel GraphQL API on the TLS-gated racing session.
        Raises on a non-200 or a GraphQL `errors` payload so a bad response
        can't be misread as an empty board."""
        response = self._racing_session.post(
            RACING_GRAPHQL_URL,
            json={"query": query, "variables": variables, "operationName": operation_name},
            headers={**HEADERS, "Content-Type": "application/json"},
            timeout=20,
        )
        response.raise_for_status()
        payload = response.json()
        if payload.get("errors"):
            raise ValueError(f"racing graphql errors: {payload['errors']}")
        return payload

    def _get(self, url: str, params: dict) -> dict:
        response = self._session.get(url, params=params, headers=HEADERS, timeout=20)
        response.raise_for_status()
        return response.json()

    def fetch_match_props(self, event_id: str) -> list[PropCategory]:
        """Every market for one match in a single response (32 offers on a
        typical pre-match singles event, up to ~90 deep in-play once Kambi
        starts pricing individual games and points)."""
        payload = self._get(BETOFFER_URL.format(event_id=event_id), PARAMS)
        return self._build_categories(
            payload, event_id, unibet_align_key, {"player_games_won": _PLAYER_GAMES_NAME_RE}, MLB_PLAYER_PROP_ALIGN_KEYS
        )

    def _build_categories(
        self,
        payload: dict,
        event_id: str,
        align_key_fn,
        static_prefixes: dict[str, re.Pattern],
        yesno_player_keys,
        occurrence_players: bool = False,
    ) -> list[PropCategory]:
        """`align_key_fn` picks the tennis/MLB/AFL/NRL vocabulary.
        `static_prefixes` maps an align_key to the regex that recovers a name
        from the criterion text, for markets whose outcomes are a bare
        Over/Under needing it re-attached -- player_games_won ("Total games
        won by {X}") for tennis, team_total_runs ("Total Runs by {X}") for
        MLB, the two NRL per-team totals ("Total Points/Tries by {Team}...").
        `yesno_player_keys` are the align_keys whose per-player Yes/No "N+"
        ladder outcomes carry the player as a structured `participant` field
        and a numeric `line` threshold (MLB player props; AFL disposals/marks/
        tackles/goals) -- converted to "{Player} Over N-0.5" per outcome."""
        event = next((e for e in payload.get("events", []) if str(e["id"]) == str(event_id)), {})
        home, away = event.get("homeName", ""), event.get("awayName", "")

        lines_by_key: dict[str, list[PropLine]] = defaultdict(list)
        fallback_labels: dict[str, str] = {}
        for offer in payload.get("betOffers", []):
            if _is_closed(offer):
                continue
            criterion = offer["criterion"]["englishLabel"]
            align_key = align_key_fn(criterion)

            static_prefix = None
            if (prefix_re := static_prefixes.get(align_key)) is not None:
                if name_match := prefix_re.match(criterion):
                    static_prefix = name_match.group(1)
            participant_prefixed = align_key in yesno_player_keys or (
                occurrence_players
                and (offer.get("betOfferType") or {}).get("englishName") == "Player Occurrence Line"
            )
            name_scoreline = align_key == "match_set_betting" or bool(
                _SET_CORRECT_SCORE_KEY_RE.match(align_key)
            )

            outcomes = []
            for outcome in offer.get("outcomes", []):
                price = _decimal_odds(outcome)
                if outcome.get("status") != "OPEN" or price is None:
                    continue
                player_prefix = outcome.get("participant") if participant_prefixed else static_prefix
                label = self._label(outcome, home, away, player_prefix, name_scoreline, participant_prefixed)
                outcomes.append(PropOutcome(label=label, price=price))
            if not outcomes:
                continue
            fallback_labels.setdefault(align_key, offer["criterion"]["label"])
            # Each betting line is already its own betOffer here (a totals
            # ladder arrives as one offer per threshold), so unlike PointsBet
            # there's nothing to split -- one offer is one PropLine, which is
            # exactly the mutually-exclusive leg set build_outcome_rows needs.
            lines_by_key[align_key].append(PropLine(outcomes=outcomes))

        return [
            PropCategory(
                align_key=align_key,
                label=label_for(align_key, fallback=fallback_labels[align_key]),
                lines=lines,
            )
            for align_key, lines in lines_by_key.items()
        ]

    @staticmethod
    def _label(
        outcome: dict,
        home: str,
        away: str,
        player_prefix: str | None,
        name_scoreline: bool,
        yes_no_ladder: bool = False,
    ) -> str:
        """Turn one Kambi outcome into the self-describing label the shared
        clustering needs (see props.PropOutcome.label). Kambi splits an
        outcome's identity across `type`, `label` and `line`; everything
        downstream reads the label text alone.

        `yes_no_ladder` is explicitly the caller's own align_key check
        (MLB_PLAYER_PROP_ALIGN_KEYS), not inferred from the outcome's shape --
        OT_YES/OT_NO with a numeric `line` has only ever been observed on
        these player-prop "N+" ladders, but branching on align_key rather
        than "type happens to be OT_YES and line happens to be present" means
        a future non-prop Yes/No market that coincidentally carries a `line`
        can't silently get mislabelled as a player threshold."""
        outcome_type = outcome["type"]
        if name_scoreline and (named := _scoreline_label(outcome, home, away)):
            return named
        if outcome_type in _OU_WORD:
            side = _OU_WORD[outcome_type]
            base = f"{side} {_line(outcome):.1f}"
            return f"{player_prefix} {base}" if player_prefix else base
        if yes_no_ladder and outcome_type in _YES_NO_WORD:
            side = _YES_NO_WORD[outcome_type]
            base = f"{side} {_line(outcome) - 0.5:.1f}"
            return f"{player_prefix} {base}" if player_prefix else base
        label = outcome["label"]
        if label in _POSITIONAL_LABELS:
            label = {"1": home, "X": "Draw", "2": away}[label]
        elif len(label) == 3 and label[1] == "/" and {label[0], label[2]} <= _POSITIONAL_LABELS:
            # Half Time/Full Time "1/X" -> "{home}/Draw"
            pos = {"1": home, "X": "Draw", "2": away}
            label = f"{pos[label[0]]}/{pos[label[2]]}"
        if outcome.get("line") is not None:
            # Handicaps: the line is already signed from this outcome's own
            # side (the favourite carries -1.5 while the underdog carries
            # +1.5 on the same offer), so it just needs appending.
            return f"{label} {_line(outcome):+.1f}"
        return label

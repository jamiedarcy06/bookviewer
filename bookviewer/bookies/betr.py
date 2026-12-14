"""Betr (web20-api.bluebet.com.au) tennis client.

Reference: docs/betr.txt. This endpoint sits behind Cloudflare bot
management (__cf_bm), so a plain `requests` session gets blocked -- we use
curl_cffi's TLS/HTTP2 impersonation instead, which passes the check without
a real browser. Also: ServiceStack (their backend) picks JSON vs HTML
response format from the request's Content-Type header, not Accept -- drop
that header and you silently get an HTML debug page back.
"""
from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from urllib.parse import quote

from curl_cffi import requests as curl_requests

from ..models import NormalizedEvent, RaceEvent, RaceRunner
from ..racing import (
    GREYHOUND,
    HARNESS,
    RACING_BOARD_HORIZON,
    RACING_JUMP_GRACE,
    RACING_MAX_RACES,
    THOROUGHBRED,
    TOP2,
    TOP3,
    TOP4,
    TOTE_PLACE,
    TOTE_WIN,
    extra_price,
    put_extra,
    put_tote,
)
from ..props import (
    rekey_categories,
    MLB_PLAYER_PROP_ALIGN_KEYS,
    PropCategory,
    PropLine,
    PropOutcome,
    betr_afl_align_key,
    betr_align_key,
    betr_nba_align_key,
    betr_nfl_align_key,
    betr_nrl_align_key,
    betr_nrl_tries_threshold,
    extract_point,
    label_for,
    mlb_player_over_label,
    n_plus_over_label,
)
from ..props import _BETR_AFL_MONEYLINE_EC, _BETR_NRL_MONEYLINE_EC
from ..http_cache import ConditionalGetCache
from ..request_log import instrument_session
from .base import AttemptTally, BookieClient

TENNIS_EVENT_TYPE_ID = 104
# Verified live: GET /EventTypes lists every sport Betr carries by id;
# Baseball is 103. WithLevelledMarkets=true returns every baseball league
# in one response (MLB, MLB Futures, MLB Awards, Japan NPB, KBO, Taiwan
# Baseball League) -- filtered to just MLB_CATEGORY_NAME below.
BASEBALL_EVENT_TYPE_ID = 103
MLB_CATEGORY_NAME = "MLB"
# AFL = "Australian Rules" (EventTypeId 101, category "AFL Premiership" --
# not "AFL"); NRL = "Rugby League" (102, category "NRL"). Both use tennis's
# " v " separator and positional WIN OutcomeId 1/2 moneyline (verified 2-way,
# no draw). See docs/betr_afl.txt / _nrl.txt.
AFL_EVENT_TYPE_ID = 101
AFL_CATEGORY_NAME = "AFL Premiership"
NRL_EVENT_TYPE_ID = 102
NRL_CATEGORY_NAME = "NRL"
# NFL = "American Football" (EventTypeId 108). WithLevelledMarkets=true returns
# every gridiron competition under 108 (NFL, CFL, NCAAF, futures) in one
# response -- filtered to CategoryName == "NFL". Like MLB, MasterEventName uses
# "Away @ Home" (not the footy " v ") and the moneyline is name-keyed, not
# positional, so NFL reuses the MLB _to_normalized_mlb read (sport="nfl"). See
# docs/betr_nfl.txt.
AMERICAN_FOOTBALL_EVENT_TYPE_ID = 108
NFL_CATEGORY_NAME = "NFL"
# CRITICAL: NFL's base (no-param) /MasterEvent returns the "Popular Markets"
# bundle under GroupTypeCode G56 -- NOT MLB/tennis's G30. The props loop below
# skips the popular code (already ingested from the base call) so its markets
# aren't re-fetched under their own tab and double-counted; NFL therefore skips
# G56, and additionally dedupes by EventId as a belt-and-suspenders guard.
# Verified live 2026-07-26.
NFL_POPULAR_GROUP_CODE = "G56"
# NBA = "Basketball" (EventTypeId 107; also NCAAB/NBL/Euroleague -- filtered
# to CategoryName "NBA"). Same "Away @ Home" MasterEventName and name-keyed
# moneyline as NFL. Verified live 2026-11-03.
BASKETBALL_EVENT_TYPE_ID = 107
NBA_CATEGORY_NAME = "NBA"
NBA_POPULAR_GROUP_CODE = ""  # base call bundle; groups deduped by EventId, so none skipped
# College (verified live 2026-11-03): category "NCAAB" under Basketball (107)
# and "NCAAF" under American Football (108) -- PLUS per-conference categories
# that hold games of their own ("NCAA Division I Pac-12 Conference": Boise
# State @ Colorado State etc., not in "NCAAF"). Same "Away @ Home" names,
# event classes and popular-bundle group (G56 for football) as the NBA/NFL,
# so the NBA/NFL prop paths run and are re-keyed.
_COLLEGE_CATEGORY = {"ncaab": "NCAAB", "ncaaf": "NCAAF"}


def _is_college_category(sport: str, name: str) -> bool:
    if name == _COLLEGE_CATEGORY[sport]:
        return True
    low = name.lower()
    return name.startswith("NCAA Division I") and "women" not in low and "futures" not in low and "outright" not in low

# The per-sport (URL path-slug, eventTypeId) pair for match_url. Tennis was
# reconstructed from a user-supplied example; AFL against the Melbourne v
# Geelong page URL the user supplied (region "AFL" / category "AFL Premiership"
# reproduce that URL's /AFL/AFL-Premiership/ segments exactly). MLB/NRL stay
# absent until a real page URL confirms their segments -- a wrong-sport URL is
# worse than none. Module-level so match_url stays free of instance state.
_URL_SPORT = {
    "tennis": ("Tennis", TENNIS_EVENT_TYPE_ID),
    "afl": ("Australian-Rules", AFL_EVENT_TYPE_ID),
}

# A win-only player rung whose OutcomeName carries the player then a "N+"
# threshold ("Bailey Laurie 2+ Marks", "Sam Walker 4+"), or just the bare
# "N+" (disposals/goals, player in the event's GroupByHeader instead).
_BETR_NPLUS_WITH_PLAYER_RE = re.compile(r"^(.+?)\s+(\d+)\+")
_BETR_NPLUS_ONLY_RE = re.compile(r"^(\d+)\+$")
# The "(Home v Away)" team suffix every footy EventName carries.
_FOOTY_TEAMS_RE = re.compile(r"\(([^()]+) v ([^()]+)\)\s*$")

# MLB's MasterEventName uses "Away @ Home" ("San Diego Padres @ Atlanta
# Braves"), not tennis's " v " -- and, confirmed live, the moneyline
# market's OutcomeId 1/2 do NOT reliably correspond to side_a/side_b in
# name order the way tennis's positional read assumes (OutcomeId 1 was
# "Atlanta Braves" -- the HOME/second team -- on the one match checked).
# _to_normalized_mlb matches by OutcomeName text instead of position, so
# it can't inherit this ordering assumption even if it's just tennis-only
# coincidence rather than a real Betr convention.
_MLB_SIDE_SEP = " @ "

# Every MLB EventName carries the fixture as a "(Away @ Home)" suffix, even
# on markets whose own outcomes don't name a team at all (e.g. "Home Team
# Total Runs Over/Under +4.5 (San Diego Padres @ Atlanta Braves)") -- used
# to recover the team name team_total_runs' bare Over/Under outcomes need
# reattached, without a second network call. Verified live across every
# EventClass on a real match's full GroupLinks sweep.
_MLB_TEAM_NAMES_RE = re.compile(r"\((.+) @ (.+)\)\s*$")

# MLB player/pitcher prop outcomes, e.g. "Player hits - Austin Riley 1+
# (Match)", "Player batters struck out - C. Sale 5+ (Match)" -- verified
# live across every MLB_PLAYER_PROP_ALIGN_KEYS EventClass Betr carries. The
# event this outcome belongs to is already scoped to one player (its own
# EventName is "Player hits Austin Riley (San Diego Padres @ Atlanta
# Braves)"), but its `Outcomes` bundles that ONE player's entire "N+" ladder
# (1+, 2+, 3+, ...) together, and those rungs are NOT mutually exclusive
# with each other (3+ hits also satisfies the 1+ and 2+ legs) -- so each
# rung still needs its own single-outcome PropLine, same reasoning as
# Sportsbet's identical-shaped markets. Searched rather than anchored at the
# string start since the text before " - " is the EventClass's own display
# wording (varies per stat) and isn't needed once the player name and
# threshold are pulled from what follows it.
_MLB_PLAYER_PROP_OUTCOME_RE = re.compile(r" - (.+) (\d+)\+ \(Match\)\s*$")


# -- Horse racing (BlueBet racing API) --------------------------------------
# Racing sits on its OWN endpoint family, wholly apart from the sports
# MasterCategory tree above -- verified live 2026-07-26 (see docs/betr_racing.txt):
#   GroupedRaceCard  -- the whole board. Races grouped by code ("Thoroughbred"
#     / "Greyhounds" / "Trots"); the "Thoroughbred" value is a list of meetings,
#     each itself a list of race stubs (EventId, Venue, CountryCode, RaceNumber,
#     AdvertisedStartTime, HasFixedMarkets, IsOpenForBetting). It carries NO
#     runner odds. It is a single ROLLING window: the RaceDate query param is
#     IGNORED (verified live -- the response is byte-identical and the EventId
#     set identical across dates), so it's filtered by the shared horizon like
#     Ladbrokes' rolling index rather than fetched per date via board_dates.
#   Race?EventId=N   -- one race's full field. Outcomes[] each carries the
#     saddlecloth number in OutcomeId (verified live to equal TAB's authoritative
#     runnerNumber across a whole 14-runner field, scratched runner included),
#     OutcomeName, a FixedPrices[] list holding the WIN and PLC prices (already
#     DECIMAL -- no conversion), Barrier_Box (display-only), and Scratched.
RACING_GROUPED_URL = "https://web20-api.bluebet.com.au/GroupedRaceCard"
RACING_RACE_URL = "https://web20-api.bluebet.com.au/Race"
# GroupedRaceCard's top-level group key -> our canonical race_type. All three AU
# codes are carried (they never cross-match; racing.py). Verified live
# 2026-07-27: the board splits into "Thoroughbred", "Trots" and "Greyhounds".
_RACING_TYPE_BY_GROUP = {
    "Thoroughbred": THOROUGHBRED,
    "Trots": HARNESS,
    "Greyhounds": GREYHOUND,
}
# A race's own CountryCode -- restrict to the domestic (AU) card the other AU
# books here also price, not the full international feed (GBR/DEU/NZL/...).
RACING_AU_COUNTRY = "AUS"


def _open_flag(value) -> dict:
    """RaceEvent.book_open/book_status from a BlueBet IsOpenForBetting value
    (shared with betright's camelCase isOpenForBetting); nothing when absent."""
    if not isinstance(value, bool):
        return {}
    # Built straight after the detail call that carried it.
    return {"book_open": value, "book_status": f"IsOpenForBetting={value}", "book_status_at": time.time()}


def _parse_racing_time(value: str | None) -> datetime | None:
    """Parse BlueBet's ISO racing timestamp ("2026-07-26T02:00:00.0000000Z")
    to an aware UTC datetime, or None when absent/unparseable."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _fixed_win_place(outcome: dict) -> tuple[float | None, float | None]:
    """Pull the (win, place) DECIMAL FIXED-odds prices out of an outcome's
    FixedPrices[] by MarketTypeCode ("WIN"/"PLC"). A missing/<=1 price (the
    feed's suspended/absent sentinel -- a real runner is never priced under 1.01,
    and a scratched runner carries no WIN price at all) is left None.

    A FixedPrices entry only counts as a real FIXED market when it carries a
    truthy FixedMarketId. Betr offers BOTH a fixed-odds place AND a tote (MidTote
    / "Midi Div") place on the same race (verified live 2026-07-28 -- the
    AllowedPlaceBetTypes MidTote entry is the tote option, described as "Middle
    place dividend of the 3 Australian TAB prices"); only the fixed one is a
    lockable price you can arb against, and it's the one carrying a FixedMarketId
    (a tote-linked entry has id 0). Requiring the id guarantees place_odds is the
    fixed place, never a tote estimate -- a tote place price can't be hedged, so
    treating one as fixed would fabricate an arb."""
    win = place = None
    for fp in outcome.get("FixedPrices", []) or []:
        code = fp.get("MarketTypeCode")
        price = fp.get("Price")
        if not (isinstance(price, (int, float)) and price > 1.0):
            continue
        if not fp.get("FixedMarketId"):  # tote-linked/placeholder, not a fixed market
            continue
        if code == "WIN":
            win = float(price)
        elif code == "PLC":
            place = float(price)
    return win, place


# BlueBet-platform tote DividendTypeCodes -> the product name shown beside the
# tote price. Only codes verified live are mapped (2026-10-15: betr "B>T" =
# "best of the totes", betright "MIDDIV" = "Middle place dividend of the 3
# Australian TAB prices" per the feed's own dividendTypeInfo); an unknown code
# is not carried. "BlueBoost" is a boosted promo price on the FIXED market (it
# carries a FixedMarketId), not a tote, so it's never read as one.
BLUEBET_TOTE_CODES = {"B>T": "Best Tote", "MIDDIV": "Mid Tote"}


def bluebet_extras(outcome: dict, *, camel: bool) -> tuple[dict[str, float], str | None, dict]:
    """(extras, headline tote product, every tote product) for one BlueBet-platform
    racing outcome -- shared by
    betr (PascalCase keys) and betright (camelCase keys), whose racing payloads
    are the same platform. Tote win/place come from Tote{Win,Place}Prices keyed by
    DividendTypeCode; Top2/3/4Price are the fixed Top-N prices the platform's
    same-race-multi is built from."""
    k = (lambda name: name[0].lower() + name[1:]) if camel else (lambda name: name)
    extras: dict[str, float] = {}
    totes: dict = {}
    product = None
    for field, key in (("ToteWinPrices", TOTE_WIN), ("TotePlacePrices", TOTE_PLACE)):
        headline_done = False
        for code, entry in (outcome.get(k(field)) or {}).items():
            label = BLUEBET_TOTE_CODES.get(code)
            if label is None or not isinstance(entry, dict):
                continue
            price = entry.get(k("Price"))
            if key == TOTE_WIN:
                put_tote(totes, label, win=price)
            else:
                put_tote(totes, label, place=price)
            # The headline is the first known code (the feed's own order).
            if not headline_done:
                headline_done = True
                if extra_price(price) is not None:
                    put_extra(extras, key, price)
                    product = product or label
    for field, key in (("Top2Price", TOP2), ("Top3Price", TOP3), ("Top4Price", TOP4)):
        put_extra(extras, key, outcome.get(k(field)))
    return extras, product, totes


_US_NPLUS_ONLY_RE = re.compile(r"^\d+\+")


def _us_outcome_label(outcome: dict) -> str:
    """A US market's outcome label. Player-prop rungs name only the threshold
    ("1+ Touchdowns", "25+ Receiving Yards") -- the player lives in the
    outcome's GroupByHeader ("Receiving Yards - Brenton Strange"), verified
    live on the NFL board 2026-11-04 -- so it's re-attached ("Brenton Strange
    25+ Receiving Yards") for us_player_props to read. Every other outcome
    is used verbatim."""
    name = outcome["OutcomeName"]
    header = outcome.get("GroupByHeader") or ""
    if _US_NPLUS_ONLY_RE.match(name) and " - " in header:
        return f"{header.rsplit(' - ', 1)[-1].strip()} {name}"
    return name


def _path_segment(text: str) -> str:
    """Betr's URL path preserves case and just hyphenates whitespace
    (unlike Pinnacle's fully-lowercased slugs) -- verified against the
    example URL this was built from."""
    return quote(re.sub(r"\s+", "-", text.strip()), safe="-")


HEADERS = {
    "Accept": "*/*",
    "Accept-Language": "en-US,en;q=0.9",
    "Content-Type": "application/json",
    "Origin": "https://www.betr.com.au",
    "Referer": "https://www.betr.com.au/",
}


class BetrClient(BookieClient):
    name = "betr"
    poll_interval_seconds = 15.0

    def __init__(self, impersonate: str = "firefox135") -> None:
        self._session = curl_requests.Session(impersonate=impersonate)
        instrument_session(self._session, self.name)
        # Per-URL conditional-GET cache (see http_cache.py). Betr's ServiceStack
        # backend sends short, tiered `Cache-Control: max-age` (10-20s on odds
        # endpoints) plus Last-Modified/ETag and answers repeat polls with a
        # 0-byte 304 -- verified in docs/betr.txt, and those windows track the
        # board, which is what makes caching safe here. Within a response's
        # max-age the parsed body is served with no request at all; once stale it
        # revalidates conditionally. Shared by this client's poll/scan threads;
        # ConditionalGetCache is internally lock-guarded.
        self._cache = ConditionalGetCache()

    def _get_json(self, url: str, **kwargs):
        """GET through the shared conditional-GET cache (see __init__).

        raise_for_status() runs before .json() -- see pinnacle.py's identical
        helper for why: an unchecked .json() on an error response can hand a
        malformed/unexpected body straight to code that assumes the normal
        shape, surfacing as a confusing crash far from the actual HTTP failure
        instead of a clear error at the point it happened. The cache preserves
        that ordering (it raises before parsing, and only after handling a 304).

        Every call passes `params` + `headers=HEADERS`; the cache key is the URL
        plus its params, and the conditional validators are merged into the
        headers for the revalidation request."""
        params = kwargs.get("params")
        cache_key = (url, tuple(sorted(params.items())) if params else ())

        def do_request(conditional: dict):
            merged = dict(kwargs)
            merged["headers"] = {**kwargs.get("headers", {}), **conditional}
            return self._session.get(url, **merged)

        return self._cache.get(cache_key, do_request)

    def fetch_tennis_events(self) -> list[NormalizedEvent]:
        payload = self._get_json(
            "https://web20-api.bluebet.com.au/MasterCategory",
            params={"EventTypeId": TENNIS_EVENT_TYPE_ID, "WithLevelledMarkets": "true"},
            headers=HEADERS,
            timeout=20,
        )

        events: list[NormalizedEvent] = []
        for region in payload.get("MasterCategories", []):
            for category in region.get("Categories", []):
                for master_event in category.get("MasterEvents", []):
                    event = self._to_normalized(master_event, category["CategoryName"])
                    if event is not None:
                        events.append(event)
        return events

    @staticmethod
    def _to_normalized(master_event: dict, category_name: str, sport: str = "tennis") -> NormalizedEvent | None:
        name = master_event["MasterEventName"]
        if " v " not in name:
            return None
        side_a, side_b = name.split(" v ", 1)

        # "Match Result" is the primary market embedded inline by
        # MasterCategory -- exactly two outcomes (Win/Win) for tennis, and the
        # same 2-way WIN market for AFL/NRL (OutcomeId 1/2 = the two teams, no
        # draw outcome -- verified live).
        odds_by_outcome: dict[int, float] = {}
        for outcome in master_event.get("Markets", []):
            if outcome.get("MarketTypeCode") == "WIN":
                odds_by_outcome[outcome["OutcomeId"]] = outcome["Price"]
        odds_a = odds_by_outcome.get(1)
        odds_b = odds_by_outcome.get(2)

        return NormalizedEvent(
            bookie="betr",
            event_id=str(master_event["MasterEventId"]),
            sport=sport,
            competition=category_name,
            start_time=datetime.fromisoformat(
                master_event["MinAdvertisedStartTime"].replace("Z", "+00:00")
            ),
            side_a=side_a,
            side_b=side_b,
            odds_a=odds_a,
            odds_b=odds_b,
            is_live=False,
            region=master_event.get("MasterCategoryName"),
        )

    # -- Horse racing ------------------------------------------------------

    def race_url(self, race: RaceEvent) -> str | None:
        """https://www.betr.com.au/racing/Australian-{Racing|Trots|Greyhound}/{Venue-Name}/Race-{n}/{eventId}/win. Verified live 2026-10-16 for all three codes."""
        code = {THOROUGHBRED: "Racing", HARNESS: "Trots", GREYHOUND: "Greyhound"}.get(race.race_type)
        if code is None:
            return None
        venue = "-".join(race.venue.split())
        return (
            f"https://www.betr.com.au/racing/Australian-{code}/{quote(venue)}"
            f"/Race-{race.race_number}/{race.event_id}/win"
        )

    def fetch_racing_board(self) -> list[RaceEvent]:
        """The soonest AU races across all three codes (thoroughbred, harness, greyhound) (up to RACING_MAX_RACES, within
        RACING_BOARD_HORIZON) with their full fields and decimal win/place odds.

        One GroupedRaceCard call lists the whole board (it's a single rolling
        window -- the RaceDate param is ignored, so no per-date sweep; see the
        endpoint block at the top of this module); it's filtered to AU (by a
        race's CountryCode), thoroughbred (the "Thoroughbred" group), fixed-odds
        (HasFixedMarkets), and not-yet-jumped within the horizon. Each surviving
        race then costs one Race?EventId= detail call for its field+prices (the
        board carries no odds). A single race whose detail fetch fails is skipped
        rather than allowed to abort the sweep -- one bad race drops to the same
        safe "no price from this book" state as a race Betr simply isn't pricing.
        Only real AU racing books override this."""
        now = datetime.now(timezone.utc)
        board = self._get_json(RACING_GROUPED_URL, headers=HEADERS, timeout=20)

        candidates: list[tuple[datetime, dict, str]] = []  # (start, race, race_type)
        for group, race_type in _RACING_TYPE_BY_GROUP.items():
            for meeting in board.get(group, []) or []:
                for race in meeting:
                    if race.get("CountryCode") != RACING_AU_COUNTRY:
                        continue
                    if not race.get("HasFixedMarkets"):
                        continue
                    start = _parse_racing_time(race.get("AdvertisedStartTime"))
                    if start is None:
                        continue
                    if not (now - RACING_JUMP_GRACE <= start <= now + RACING_BOARD_HORIZON):
                        continue
                    candidates.append((start, race, race_type))

        candidates.sort(key=lambda sr: sr[0])
        events: list[RaceEvent] = []
        tally = AttemptTally()
        for start, race, race_type in candidates[:RACING_MAX_RACES]:
            tally.attempt()
            try:
                detail = self._get_json(
                    RACING_RACE_URL, params={"EventId": race["EventId"]}, headers=HEADERS, timeout=20
                )
            except Exception as exc:  # noqa: BLE001 -- one race must not sink the sweep
                tally.fail(exc)
                continue
            event = self._to_race_event(race, start, detail, race_type)
            if event is not None:
                events.append(event)
        tally.raise_if_all_failed("racing race card")
        return events

    @staticmethod
    def _to_race_event(race: dict, start: datetime, detail: dict, race_type: str) -> RaceEvent | None:
        """Build a RaceEvent from a race board stub (venue/number/start/country,
        the reliable source -- kept off the board rather than the detail) plus
        its Race detail payload (the runner field). None when the race has no
        usable field. OutcomeId is the saddlecloth number (verified live)."""
        runners: list[RaceRunner] = []
        tote_product = None
        for o in detail.get("Outcomes", []) or []:
            number = o.get("OutcomeId")
            if number is None:
                continue  # no saddlecloth number => no cross-bookie key; drop it
            win, place = _fixed_win_place(o)
            extras, product, totes = bluebet_extras(o, camel=False)
            tote_product = tote_product or product
            barrier = o.get("Barrier_Box")
            try:
                barrier = int(barrier) if barrier not in (None, "") else None
            except (TypeError, ValueError):
                barrier = None
            runners.append(
                RaceRunner(
                    number=int(number),
                    name=o.get("OutcomeName") or "",
                    win_odds=win,
                    place_odds=place,
                    scratched=bool(o.get("Scratched")),
                    barrier=barrier,
                    extras=extras,
                    totes=totes,
                )
            )
        if not runners:
            return None
        venue = race.get("Venue") or ""
        return RaceEvent(
            bookie="betr",
            event_id=str(race["EventId"]),
            race_type=race_type,
            venue=venue,
            race_number=int(race["RaceNumber"]),
            start_time=start,
            runners=tuple(runners),
            country=race.get("CountryCode"),
            meeting_name=venue,
            tote_product=tote_product,
            top_n_product="SRM leg" if any(TOP2 in r.extras for r in runners) else None,
            # The Race detail's own betting flag (fetched fresh every poll):
            # flips False once Betr closes the race (verified live 2026-10-16
            # -- False on the races already past their jump, True on the rest).
            **_open_flag(detail.get("IsOpenForBetting")),
        )

    # -- MLB ---------------------------------------------------------------

    def fetch_mlb_events(self) -> list[NormalizedEvent]:
        payload = self._get_json(
            "https://web20-api.bluebet.com.au/MasterCategory",
            params={"EventTypeId": BASEBALL_EVENT_TYPE_ID, "WithLevelledMarkets": "true"},
            headers=HEADERS,
            timeout=20,
        )

        events: list[NormalizedEvent] = []
        for region in payload.get("MasterCategories", []):
            for category in region.get("Categories", []):
                if category["CategoryName"] != MLB_CATEGORY_NAME:
                    continue
                for master_event in category.get("MasterEvents", []):
                    event = self._to_normalized_mlb(master_event, category["CategoryName"])
                    if event is not None:
                        events.append(event)
        return events

    @staticmethod
    def _to_normalized_mlb(master_event: dict, category_name: str, sport: str = "mlb") -> NormalizedEvent | None:
        """Shared "Away @ Home", name-keyed moneyline read for every Betr sport
        whose MasterEventName uses the "@" separator rather than the footy " v "
        (MLB and NFL, verified live). The `sport` tag is the only thing that
        differs -- the separator, the name-keyed (not positional) odds read, and
        the region/start-time handling are identical across both."""
        name = master_event["MasterEventName"]
        if _MLB_SIDE_SEP not in name:
            return None
        side_a, side_b = name.split(_MLB_SIDE_SEP, 1)

        # Matched by OutcomeName text, not OutcomeId position -- see
        # _MLB_SIDE_SEP's comment on why the tennis client's positional
        # 1->side_a/2->side_b read can't be trusted here.
        odds_by_name: dict[str, float] = {}
        for outcome in master_event.get("Markets", []):
            if outcome.get("MarketTypeCode") == "WIN":
                odds_by_name[outcome["OutcomeName"]] = outcome["Price"]

        return NormalizedEvent(
            bookie="betr",
            event_id=str(master_event["MasterEventId"]),
            sport=sport,
            competition=category_name,
            start_time=datetime.fromisoformat(
                master_event["MinAdvertisedStartTime"].replace("Z", "+00:00")
            ),
            side_a=side_a,
            side_b=side_b,
            odds_a=odds_by_name.get(side_a),
            odds_b=odds_by_name.get(side_b),
            is_live=False,
            region=master_event.get("MasterCategoryName"),
        )

    def fetch_mlb_match_props(self, event_id: str) -> list[PropCategory]:
        """MLB twin of fetch_match_props -- same GroupLinks-discovery shape,
        but team_total_runs' bare "Over 4.5"/"Under 4.5" outcomes need a
        team name reattached (see _MLB_TEAM_NAMES_RE), which tennis's
        outcomes never need since every tennis outcome is already
        self-labelled."""
        base = self._get_master_event(event_id)
        group_links = base.get("GroupLinks", [])

        lines_by_key: dict[str, list[PropLine]] = {}
        fallback_labels: dict[str, str] = {}

        def ingest(events: list[dict]) -> None:
            for event in events:
                align_key = betr_align_key(event["EventClass"])
                fallback_labels.setdefault(align_key, event["EventClass"])
                open_outcomes = [o for o in event.get("Outcomes", []) if o.get("IsOpenForBetting", True)]
                if not open_outcomes:
                    continue
                if align_key in MLB_PLAYER_PROP_ALIGN_KEYS:
                    # One player's whole "N+" ladder bundled in this event's
                    # Outcomes -- NOT mutually exclusive rungs (see
                    # _MLB_PLAYER_PROP_OUTCOME_RE), so each becomes its own
                    # single-outcome PropLine rather than sharing one line.
                    for outcome in open_outcomes:
                        match = _MLB_PLAYER_PROP_OUTCOME_RE.search(outcome["OutcomeName"])
                        if not match:
                            continue
                        player, threshold = match.group(1), int(match.group(2))
                        label = mlb_player_over_label(player, threshold)
                        lines_by_key.setdefault(align_key, []).append(
                            PropLine(outcomes=[PropOutcome(label=label, price=outcome["Price"])])
                        )
                    continue
                team_prefix = None
                if align_key == "team_total_runs":
                    if match := _MLB_TEAM_NAMES_RE.search(event.get("EventName", "")):
                        away, home = match.group(1), match.group(2)
                        team_prefix = home if event["EventClass"].startswith("Home") else away
                outcomes = [
                    PropOutcome(
                        label=f"{team_prefix} {outcome['OutcomeName']}" if team_prefix else outcome["OutcomeName"],
                        price=outcome["Price"],
                    )
                    for outcome in open_outcomes
                ]
                lines_by_key.setdefault(align_key, []).append(PropLine(outcomes=outcomes))

        ingest(base.get("Events", []))
        for group in group_links:
            code = group["GroupTypeCode"]
            if code == "G30":
                continue
            grouped = self._get_master_event(event_id, group_type_code=code)
            ingest(grouped.get("Events", []))

        return [
            PropCategory(align_key=align_key, label=label_for(align_key, fallback=fallback_labels[align_key]), lines=lines)
            for align_key, lines in lines_by_key.items()
        ]

    # -- NFL ---------------------------------------------------------------

    def fetch_nfl_events(self) -> list[NormalizedEvent]:
        return self._us_events(AMERICAN_FOOTBALL_EVENT_TYPE_ID, NFL_CATEGORY_NAME, "nfl")

    def fetch_nba_events(self) -> list[NormalizedEvent]:
        return self._us_events(BASKETBALL_EVENT_TYPE_ID, NBA_CATEGORY_NAME, "nba")

    def fetch_ncaab_events(self) -> list[NormalizedEvent]:
        return self._us_events(BASKETBALL_EVENT_TYPE_ID, lambda n: _is_college_category("ncaab", n), "ncaab")

    def fetch_ncaab_match_props(self, event_id: str) -> list[PropCategory]:
        return rekey_categories(self._us_match_props(event_id, betr_nba_align_key, NBA_POPULAR_GROUP_CODE), "ncaab")

    def fetch_ncaaf_events(self) -> list[NormalizedEvent]:
        return self._us_events(AMERICAN_FOOTBALL_EVENT_TYPE_ID, lambda n: _is_college_category("ncaaf", n), "ncaaf")

    def fetch_ncaaf_match_props(self, event_id: str) -> list[PropCategory]:
        return rekey_categories(self._us_match_props(event_id, betr_nfl_align_key, NFL_POPULAR_GROUP_CODE), "ncaaf")

    def fetch_nba_match_props(self, event_id: str) -> list[PropCategory]:
        return self._us_match_props(event_id, betr_nba_align_key, NBA_POPULAR_GROUP_CODE)

    def _us_events(self, event_type_id: int, category_name: str, sport: str) -> list[NormalizedEvent]:
        """NFL moneyline overview. Mirrors fetch_mlb_events (same "@" separator,
        name-keyed odds via _to_normalized_mlb) but filtered to the NFL category
        under the American-Football EventTypeId and tagged sport=sport."""
        payload = self._get_json(
            "https://web20-api.bluebet.com.au/MasterCategory",
            params={"EventTypeId": event_type_id, "WithLevelledMarkets": "true"},
            headers=HEADERS,
            timeout=20,
        )

        events: list[NormalizedEvent] = []
        for region in payload.get("MasterCategories", []):
            for category in region.get("Categories", []):
                if callable(category_name):
                    if not category_name(category["CategoryName"]):
                        continue
                elif category["CategoryName"] != category_name:
                    continue
                for master_event in category.get("MasterEvents", []):
                    event = self._to_normalized_mlb(master_event, category["CategoryName"], sport=sport)
                    if event is not None:
                        events.append(event)
        return events

    def fetch_nfl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._us_match_props(event_id, betr_nfl_align_key, NFL_POPULAR_GROUP_CODE)

    def _us_match_props(self, event_id: str, align_fn, popular_code: str) -> list[PropCategory]:
        """All markets for one NFL MasterEvent. Same GroupLinks-discovery shape
        as fetch_match_props, but with two NFL-specific differences (both
        verified live 2026-07-26):

          * the popular-bundle group returned by the base (no-param) call is
            G56, not tennis/MLB's G30 -- so the loop skips G56 to avoid
            re-fetching those markets under their own tab;
          * as a belt-and-suspenders guard against that double-count (and any
            other overlap between groups), events are deduped by EventId, so a
            market ingested once from the base call is never counted twice.

        Every NFL market here is already self-labelled -- match_winner outcomes
        carry the team name, nfl_line carries "Team -3.5" in the OutcomeName
        (the Points field is unreliable/0.0), nfl_total_points carries
        "Over 44.5" -- so no team-name reattachment (unlike MLB team_total_runs)
        is needed and OutcomeName is used verbatim."""
        base = self._get_master_event(event_id)
        group_links = base.get("GroupLinks", [])

        lines_by_key: dict[str, list[PropLine]] = {}
        fallback_labels: dict[str, str] = {}
        seen_event_ids: set = set()

        def ingest(events: list[dict]) -> None:
            for event in events:
                event_pk = event.get("EventId")
                if event_pk is not None:
                    if event_pk in seen_event_ids:
                        continue
                    seen_event_ids.add(event_pk)
                align_key = align_fn(event["EventClass"])
                label = event["EventClass"]
                # "Home Team Total Points Over/Under" names no team; its
                # EventName ends "(Jacksonville Jaguars @ Baltimore Ravens)" --
                # Betr's own away @ home -- so the label carries the real team
                # ("Baltimore Ravens Team Total Points Over/Under").
                side = re.match(r"^(Home|Away) Team ", label)
                if side and (names := _MLB_TEAM_NAMES_RE.search(event.get("EventName", ""))):
                    away, home = names.group(1).strip(), names.group(2).strip()
                    label = f"{home if side.group(1) == 'Home' else away} Team {label[side.end():]}"
                fallback_labels.setdefault(align_key, label)
                outcomes = [
                    PropOutcome(label=_us_outcome_label(outcome), price=outcome["Price"])
                    for outcome in event.get("Outcomes", [])
                    if outcome.get("IsOpenForBetting", True)
                ]
                if not outcomes:
                    continue
                lines_by_key.setdefault(align_key, []).append(PropLine(outcomes=outcomes))

        ingest(base.get("Events", []))  # the base call == the popular bundle (G56)
        for group in group_links:
            code = group["GroupTypeCode"]
            if code == popular_code:
                continue
            grouped = self._get_master_event(event_id, group_type_code=code)
            ingest(grouped.get("Events", []))

        return [
            PropCategory(align_key=align_key, label=label_for(align_key, fallback=fallback_labels[align_key]), lines=lines)
            for align_key, lines in lines_by_key.items()
        ]

    # -- AFL / NRL ---------------------------------------------------------

    def _footy_events(self, event_type_id: int, category_name: str, sport: str) -> list[NormalizedEvent]:
        payload = self._get_json(
            "https://web20-api.bluebet.com.au/MasterCategory",
            params={"EventTypeId": event_type_id, "WithLevelledMarkets": "true"},
            headers=HEADERS,
            timeout=20,
        )
        events: list[NormalizedEvent] = []
        for region in payload.get("MasterCategories", []):
            for category in region.get("Categories", []):
                if category["CategoryName"] != category_name:
                    continue
                for master_event in category.get("MasterEvents", []):
                    event = self._to_normalized(master_event, category["CategoryName"], sport=sport)
                    if event is not None:
                        events.append(event)
        return events

    def fetch_afl_events(self) -> list[NormalizedEvent]:
        return self._footy_events(AFL_EVENT_TYPE_ID, AFL_CATEGORY_NAME, "afl")

    def fetch_nrl_events(self) -> list[NormalizedEvent]:
        return self._footy_events(NRL_EVENT_TYPE_ID, NRL_CATEGORY_NAME, "nrl")

    def fetch_afl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._footy_match_props(event_id, "afl", _BETR_AFL_MONEYLINE_EC, betr_afl_align_key, lambda _ec: None)

    def fetch_nrl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._footy_match_props(event_id, "nrl", _BETR_NRL_MONEYLINE_EC, betr_nrl_align_key, betr_nrl_tries_threshold)

    def _footy_match_props(self, event_id, sport, moneyline_ec, align_fn, tries_threshold_fn) -> list[PropCategory]:
        """AFL/NRL markets. The moneyline (WIN) and the point-spread line
        (HCWEST) are BOTH outcomes of the one "Draw No Bet" event, so it's
        split by MarketTypeCode; every other event class maps to a single
        align_key. Totals ship an Over/Under ladder in the outcome name
        (paired by magnitude); team totals re-attach home/away; win-only
        player ladders become per-player Over N-0.5 lines."""
        base = self._get_master_event(event_id)
        # Every event's EventName ends "(Home v Away)" -- the reliable source
        # of the two team names team-total reattachment needs (the MasterEvent
        # response has no top-level name field).
        home, away = "", ""
        for event in base.get("Events", []):
            if match := _FOOTY_TEAMS_RE.search(event.get("EventName", "")):
                home, away = match.group(1).strip(), match.group(2).strip()
                break

        lines_by_key: dict[str, list[PropLine]] = {}
        fallback_labels: dict[str, str] = {}

        def add(align_key, label, line):
            fallback_labels.setdefault(align_key, label)
            lines_by_key.setdefault(align_key, []).append(line)

        def ingest(events):
            for event in events:
                ec = event["EventClass"]
                outs = [o for o in event.get("Outcomes", []) if o.get("IsOpenForBetting", True)]
                if not outs:
                    continue
                if ec == moneyline_ec:
                    win = [o for o in outs if o.get("MarketTypeCode") == "WIN"]
                    hcap = [o for o in outs if o.get("MarketTypeCode") == "HCWEST"]
                    if win:
                        add("match_winner", "Match Result",
                            PropLine(outcomes=[PropOutcome(o["OutcomeName"], o["Price"]) for o in win]))
                    if hcap:
                        add(f"{sport}_line", "Line",
                            PropLine(outcomes=[PropOutcome(f"{o['OutcomeName']} {o.get('Points', 0.0):+g}", o["Price"]) for o in hcap]))
                    continue
                align_key = align_fn(ec)
                if align_key.startswith("betr_only:"):
                    add(align_key, ec, PropLine(outcomes=[PropOutcome(o["OutcomeName"], o["Price"]) for o in outs]))
                    continue
                if "_team_" in align_key and (align_key.endswith("_total_points") or align_key.endswith("_total_tries")):
                    # Whole-match team totals ("Home Team Total ...") and per-
                    # (team, half) totals ("First half home team points ...")
                    # both carry the side in the class text and bare Over/Under.
                    team = home if "home" in ec.lower() else away
                    add(align_key, ec, PropLine(outcomes=[PropOutcome(f"{team} {o['OutcomeName']}", o["Price"]) for o in outs]))
                elif align_key.endswith("_total_points") or align_key.endswith("_total_tries"):
                    for line in self._betr_total_ladder(outs):
                        add(align_key, ec, line)
                elif "_player_" in align_key:
                    threshold_from_ec = tries_threshold_fn(ec)
                    for o in outs:
                        line = self._betr_player_line(o, threshold_from_ec)
                        if line is not None:
                            add(align_key, ec, line)
                else:
                    add(align_key, ec, PropLine(outcomes=[PropOutcome(o["OutcomeName"], o["Price"]) for o in outs]))

        ingest(base.get("Events", []))
        for group in base.get("GroupLinks", []):
            code = group["GroupTypeCode"]
            if code == "G30":
                continue
            grouped = self._get_master_event(event_id, group_type_code=code)
            ingest(grouped.get("Events", []))

        return [
            PropCategory(align_key=k, label=label_for(k, fallback=fallback_labels[k]), lines=lines)
            for k, lines in lines_by_key.items()
        ]

    @staticmethod
    def _betr_total_ladder(outcomes: list[dict]) -> list[PropLine]:
        """Pair an Over/Under total ladder (all in one event, line in the
        outcome name "Over 148.5") into one PropLine per line magnitude."""
        from collections import defaultdict

        by_magnitude: dict[float, list[PropOutcome]] = defaultdict(list)
        for o in outcomes:
            point = extract_point(o["OutcomeName"])
            if point is None:
                continue
            by_magnitude[abs(point)].append(PropOutcome(o["OutcomeName"], o["Price"]))
        return [PropLine(outcomes=outs) for outs in by_magnitude.values()]

    @staticmethod
    def _betr_player_line(outcome: dict, threshold_from_ec: int | None) -> PropLine | None:
        """One win-only player rung -> its own single-outcome Over N-0.5 line.
        The (player, threshold) source varies: "{Player} N+ Marks"/"{Player}
        N+" carry both in the outcome name; a bare "N+" takes the player from
        the outcome's own GroupByHeader ("Total Disposals - {Player}"); a bare
        player name takes the threshold from the event class (Anytime
        Tryscorer -> 1)."""
        name = outcome["OutcomeName"]
        if match := _BETR_NPLUS_WITH_PLAYER_RE.match(name):
            player, threshold = match.group(1), int(match.group(2))
        elif match := _BETR_NPLUS_ONLY_RE.match(name):
            threshold = int(match.group(1))
            header = outcome.get("GroupByHeader", "") or ""
            player = header.rsplit(" - ", 1)[-1] if " - " in header else header
            if not player:
                return None
        elif threshold_from_ec is not None:
            player, threshold = name, threshold_from_ec
        else:
            return None
        return PropLine(outcomes=[PropOutcome(label=n_plus_over_label(player, threshold), price=outcome["Price"])])

    def match_url(self, event: NormalizedEvent) -> str | None:
        """https://www.betr.com.au/sports/{Sport}/{eventTypeId}/{region}/{category}/{sideA v sideB}/{masterEventId}/All-Markets
        Reconstructed from example URLs the user provided (not discovered
        independently -- Betr's API exposes no URL/slug field anywhere,
        checked live), then verified to reproduce them exactly. No region
        means we can't build this (shouldn't happen in practice --
        MasterCategoryName is always present on the events we fetch). Only
        sports whose segment/eventTypeId have been confirmed are in
        _URL_SPORT."""
        sport_url = _URL_SPORT.get(event.sport)
        if sport_url is None or event.region is None:
            return None
        sport_slug, event_type_id = sport_url
        segments = "/".join(
            _path_segment(part) for part in (event.region, event.competition, f"{event.side_a} v {event.side_b}")
        )
        return f"https://www.betr.com.au/sports/{sport_slug}/{event_type_id}/{segments}/{event.event_id}/All-Markets"

    def fetch_match_props(self, event_id: str) -> list[PropCategory]:
        """All markets for one MasterEvent. The default (no GroupTypeCode)
        call returns the "Popular Markets" bundle (GroupTypeCode G30) plus a
        `GroupLinks` field listing every other market-group tab available
        for *this specific match* -- fully API-discoverable, no guessing at
        group codes. See docs/betr.txt and the conversation history for the
        live dump this was verified against."""
        base = self._get_master_event(event_id)
        group_links = base.get("GroupLinks", [])

        lines_by_key: dict[str, list[PropLine]] = {}
        fallback_labels: dict[str, str] = {}

        def ingest(events: list[dict]) -> None:
            for event in events:
                align_key = betr_align_key(event["EventClass"])
                fallback_labels.setdefault(align_key, event["EventClass"])
                outcomes = [
                    PropOutcome(label=outcome["OutcomeName"], price=outcome["Price"])
                    for outcome in event.get("Outcomes", [])
                    if outcome.get("IsOpenForBetting", True)
                ]
                if not outcomes:
                    continue
                lines_by_key.setdefault(align_key, []).append(PropLine(outcomes=outcomes))

        ingest(base.get("Events", []))  # the default call == GroupTypeCode G30
        for group in group_links:
            code = group["GroupTypeCode"]
            if code == "G30":
                continue
            grouped = self._get_master_event(event_id, group_type_code=code)
            ingest(grouped.get("Events", []))

        return [
            PropCategory(align_key=align_key, label=label_for(align_key, fallback=fallback_labels[align_key]), lines=lines)
            for align_key, lines in lines_by_key.items()
        ]

    def _get_master_event(self, event_id: str, group_type_code: str | None = None) -> dict:
        params = {"MasterEventId": event_id}
        if group_type_code:
            params["GroupTypeCode"] = group_type_code
        return self._get_json(
            "https://web20-api.bluebet.com.au/MasterEvent", params=params, headers=HEADERS, timeout=20
        )

"""Ladbrokes (api.ladbrokes.com.au) tennis client.

Reference: docs/ladbrokes.txt. Unlike TAB/Betr/Sportsbet, there's no bot-
mitigation gate to work around here at all -- confirmed live, a plain
`requests.Session` with no cookies, no special headers, and no TLS
impersonation gets a normal 200 with full odds data (Cloudflare fronts the
host per its response `server` header, but nothing about these read-only
calls trips it).

The overview feed is a persisted-query GraphQL API (Apollo-style Automatic
Persisted Queries: the actual query document is never sent, only its
sha256 hash, which the server must already have cached from real traffic).
Confirmed live that the hashes below still resolve; if Ladbrokes ever
evicts one (a server restart/redeploy, or the APQ cache reaching capacity),
every call using it starts failing with a "PersistedQueryNotFound" error
body -- still HTTP 200, so `_graphql` checks the body's own `errors` key
rather than trusting the status code. That did happen (2026-10, every sport
dark), so `_graphql` now recovers by re-reading the web app's own
operation -> hash manifest out of its JS bundle and retrying once -- see
_refresh_persisted_hashes.

The match-detail feed is a separate, ordinary (non-GraphQL) REST endpoint,
`/v2/sport/EventCard`, which needs no persisted-query dance at all -- just
an explicit `content-type: application/json` header on the GET request
(confirmed live: omitting it gets a 500 "unsupported content-type").
"""
from __future__ import annotations

import json
import contextvars
import logging
import re
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import requests

from ..models import NormalizedEvent, RaceEvent, RaceRunner
from ..racing import (
    url_slug,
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
    put_extra,
    put_tote,
)
from ..props import (
    ladbrokes_us_align_key,
    as_sport_key,
    LADBROKES_ALT_STRIKEOUTS_RE,
    LADBROKES_MLB_PLAYER_OU_NAME_RE,
    MLB_PLAYER_PROP_ALIGN_KEYS,
    PropCategory,
    PropLine,
    PropOutcome,
    label_for,
    ladbrokes_afl_align_key,
    ladbrokes_align_key,
    ladbrokes_mlb_lumped_ladder,
    ladbrokes_nba_align_key,
    ladbrokes_nfl_align_key,
    ladbrokes_nrl_align_key,
    mlb_player_over_label,
    n_plus_over_label,
    sets_count_threshold_labels,
)
from ..props import _LADBROKES_PLAYER_OU_RE
from ..props import _re_to_score_tries as _ladbrokes_to_score_tries
from ..request_log import instrument_session
from .base import AttemptTally, BookieClient

_log = logging.getLogger(__name__)

GRAPHQL_URL = "https://api.ladbrokes.com.au/gql/router"
EVENT_CARD_URL = "https://api.ladbrokes.com.au/v2/sport/EventCard"

# -- Horse racing endpoints (Entain/neds "go.micro" REST + Cosmo GraphQL) ----
# Ladbrokes' racing feed is a DIFFERENT stack from its sports feed above, and no
# single REST call returns a race's field the way tab.py's per-race detail does.
# The three arms below were each confirmed live (see docs/ladbrokes_racing.txt);
# the split is forced by the API, not chosen:
#   * RACING_MEETINGS_URL -- one call returns the WHOLE day's index of meetings
#     and races (category, country, advertised_start, market_ids). No prices, no
#     runners. This is the board: filter to AU thoroughbred races about to jump.
#   * PRICING_PRICES_URL -- given a race's win market_id, returns every entrant's
#     fixed WIN and fixed PLACE decimal price, keyed "{entrant_uuid}:{product}:".
#     Win vs place is told apart by the response's own product_types NAMES (never
#     a hard-coded product uuid), so a product-id reshuffle can't silently swap
#     win for place. This is also where the entrant-id list for a race comes from.
#   * GRAPHQL_URL (POST, full query) -- the saddlecloth NUMBER, horse name,
#     barrier and scratched flags live ONLY on the RacingEntrant GraphQL entity
#     and on no REST endpoint that could be found (the runner field of the real
#     race card is delivered over a Socket.IO channel this HTTP client can't ride;
#     every /v2/racing/* REST method that would carry a number 404s as an
#     unregistered gateway method -- see docs/ladbrokes_racing.txt). The Cosmo
#     router accepts full (non-persisted) queries, so a batched
#     `node(id:"RacingEntrant:{uuid}")` query pulls every runner's number/name/
#     barrier/scratched for a whole race in ONE POST. (`number` is NOT queryable
#     via the entrantsConnection path -- router/subgraph schema drift 400s it --
#     but resolves cleanly on the entrant node itself; verified live.)
RACING_MEETINGS_URL = "https://api.ladbrokes.com.au/v2/racing/meeting"
PRICING_PRICES_URL = "https://api.ladbrokes.com.au/v2/pricing/prices"
# Entain's racing-code category id -> our canonical race_type. Fixed platform
# constants, re-verified live 2026-07-27 by grouping a day's AU meetings:
# 4a27... only galloping tracks (Albury/Ballarat/Bathurst), 161d9be2 only harness
# (Gloucester Park/Globe Derby/Menangle), 9daef0d7 only greyhound (Angle
# Park/Sandown Park). All three AU codes are carried (they never cross-match;
# racing.py). The additional_data "gait" field is NOT a reliable discriminator --
# it reads "Gallop" even on greyhound cards -- so classification is by category
# id, never by gait.
_RACING_TYPE_BY_CATEGORY = {
    "4a2788f8-e825-4d36-9894-efd4baf1cfae": THOROUGHBRED,
    "161d9be2-e909-4326-8c2c-35ed71fb460b": HARNESS,
    "9daef0d7-bf3c-4f50-921d-8e818c60fe61": GREYHOUND,
}
# Domestic thoroughbred only -- the meeting's own `country` (the day index also
# carries USA/JPN/etc. night meetings no AU book prices). Kept to AUS so the
# board is the same domestic card the other AU books here carry.
RACING_AU_COUNTRIES = frozenset({"AUS"})
# A race's `main_market_status_id` on the meeting index (refetched every poll)
# is an opaque uuid. This one is OPEN: mapped live 2026-10-16 across ~1,700
# races -- it is on every race still before its advertised start (and only
# those), while every jumped race carries another (resulted 46b6910d..., and a
# few short-lived post-jump ones before that). Anything else reads as closed.
_RACE_STATUS_OPEN = "4bc8fe96-296b-4b4c-aea4-85c94f63b9c6"
# Refresh cadence, PER RACE. Each race's prices response is ~820KB (Ladbrokes
# sends ~90 products per runner and has no filter for them; asking for several
# market_ids in one call just concatenates them), so re-downloading all 40
# races every poll took ~6s serially and ~33MB -- the poll gap was that sweep
# plus the store's tier wait, 10-25s between refreshes of a race about to jump
# (measured live 2026-10-17), long enough for arbs to show that had already
# gone. Instead the store calls this book on a short flat cadence
# (racing_poll_seconds) and each call reprices only the races that are due:
#   open and <= RACING_REFRESH_HOT_WINDOW to the start (or late) -> every call
#   open and <= RACING_REFRESH_WARM_WINDOW                       -> RACING_REFRESH_WARM_SECONDS
#   otherwise (far out, or closed)                                -> RACING_REFRESH_SLOW_SECONDS
# The rest are served from the last fetch, with the index's current start time
# and open/closed status laid over them. Due races are fetched
# RACING_FETCH_WORKERS at a time (8 in parallel ran clean live: 40 races in
# ~1.1s, all 200s).
# 5 min (was 3) since 2026-10-17, matching the store's NEAR_JUMP_WINDOW: the
# whole run-in is recorded at full rate (see racing_history.HOT_JUMP).
RACING_REFRESH_HOT_WINDOW = timedelta(minutes=5)
RACING_REFRESH_WARM_WINDOW = timedelta(minutes=10)
RACING_REFRESH_WARM_SECONDS = 5.0
RACING_REFRESH_SLOW_SECONDS = 20.0
RACING_FETCH_WORKERS = 8
# The meeting index is ~1.3MB and Cloudflare-cached for 5s (max_age=5), so
# refetching it more often than that only re-downloads the same bytes.
RACING_INDEX_TTL_SECONDS = 5.0
# Product-type display names (from PRICING_PRICES_URL's product_types map) that
# identify the two prices this app models. Matched by name, not id -- see above.
RACING_WIN_PRODUCT_NAME = "Fixed Win"
RACING_PLACE_PRODUCT_NAME = "Fixed Place"
# Extras product NAMES (product_types[].name, same name-not-id rule as win/place)
# -> extras key. Ladbrokes sells ~90 products per runner, including several tote
# variants (per-state NSW/VIC/QLD totes, Mid Tote, Best Tote, "Tote Win" with one
# price per tote); the one carried is "Best Tote" -- the best of the totes,
# verified live 2026-10-15 to equal the max of its NSW/VIC/QLD tote prices.
# "Top 2/3/4" (type_code TOPN) are standalone fixed Top-N bets.
# Every TOTE product Ladbrokes sells per runner (product_types[].name) ->
# (tote column name, "win"|"place"). Verified live 2026-10-15 on the same
# response as the fixed prices. Deliberately NOT carried: "Tote Win"/"Tote
# Place" (one entry per tote_id -- the same NSW/VIC/QLD prices again), and the
# "+N%" promo variants (a boost on a tote below, not a tote of their own).
RACING_TOTE_PRODUCT_NAMES = {
    "NSW Tote": ("NSW Tote", "win"),
    "NSW Tote Place": ("NSW Tote", "place"),
    "VIC Tote": ("VIC Tote", "win"),
    "VIC Tote Place": ("VIC Tote", "place"),
    "QLD Tote": ("QLD Tote", "win"),
    "QLD Tote Place": ("QLD Tote", "place"),
    "Best Tote": ("Best Tote", "win"),
    "Best Tote Place": ("Best Tote", "place"),
    "Mid Tote Win": ("Mid Tote", "win"),
    "Mid Tote Place": ("Mid Tote", "place"),
    "Best of 2 Tote": ("Best of 2 Totes", "win"),
    "Best of 2 Tote Place": ("Best of 2 Totes", "place"),
    "Pool Win": ("Ladbrokes Pool", "win"),
    "Pool Place": ("Ladbrokes Pool", "place"),
    "HK Tote": ("HK Tote", "win"),
    "Singapore Tote": ("Singapore Tote", "win"),
}
RACING_EXTRA_PRODUCT_NAMES = {
    "Best Tote": TOTE_WIN,
    "Best Tote Place": TOTE_PLACE,
    "Top 2": TOP2,
    "Top 3": TOP3,
    "Top 4": TOP4,
}
# The board sweep's soonest-N / horizon bounds are shared in racing.py
# (RACING_BOARD_HORIZON / RACING_JUMP_GRACE / RACING_MAX_RACES) so all the
# racing books stay in step. Each race costs two detail calls (prices + entrant
# batch); the MAX cap, not the horizon, bounds that -- the meetings index this
# reads already spans today and tomorrow, so widening the horizon simply lets
# tomorrow's early races fill the board late at night instead of it going
# empty, without any extra index call (unlike TAB/Sportsbet's per-date feeds).
# A GraphQL global id is `{TypeName}:{uuid}` (the app's own toGlobalId); the
# entrant uuids come from our own price feed, but guard the interpolation anyway.
_UUID_RE = re.compile(r"^[0-9a-fA-F-]{36}$")

# Automatic-Persisted-Query hashes captured live off the real web app (see
# docs/ladbrokes.txt section 3). These are only the STARTING values: the server
# evicts a hash whenever Ladbrokes redeploys its query documents (caught live
# 2026-10: both originals started answering PersistedQueryNotFound and the whole
# book went dark on every sport). _graphql self-heals from that by re-reading
# the web app's current operation -> hash manifest (_refresh_persisted_hashes)
# and retrying once, so a redeploy costs one failed call rather than a dead book.
_CATEGORY_SCREEN_HASH = "28d02e1ba735ca66fcac1ac013e18d718073ced9d8361be56de1659080f41703"
_IN_PLAY_EVENTS_HASH = "5255dfe3331c09c353004b2826fbf8e6256bda9c8b6c404ab3f77f8f1ffd7ea6"

# Where the web app's persisted-query manifest lives: the sports page loads a
# content-hashed `vendor-graphql-ops-web-<hash>.js` bundle (renamed every
# deploy, hence found via the page, never hard-coded) that embeds a JSON-ish
# `"OperationName":"<sha256>"` map for every operation the app sends. Verified
# live 2026-10-15 (the gaming twin `vendor-graphql-ops-web-gaming-*` is a
# different app's ops and is skipped).
_WEB_APP_URL = "https://www.ladbrokes.com.au/sports/tennis"
_WEB_APP_ORIGIN = "https://www.ladbrokes.com.au"
_OPS_BUNDLE_RE = re.compile(r'"(/assets/vendor-graphql-ops-web-(?!gaming)[\w-]+\.js)"')
_OPS_HASH_RE = re.compile(r'"([A-Za-z]\w*)":"([0-9a-f]{64})"')
# A failed refresh (site down, bundle renamed in a way the regex misses) must
# not turn every 15s poll into two extra page downloads -- retry at most this
# often. Module-level, like the hashes themselves: every sport's client shares
# one Ladbrokes, so one refresh serves them all.
_HASH_REFRESH_MIN_GAP_SECONDS = 300.0
# The sports page itself serves a bare requests UA fine today, but present as
# the browser it is so a future bot rule on www. doesn't silently kill healing.
_WEB_APP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
    ),
}
_live_hashes: dict[str, str] = {}
_hash_refresh_lock = threading.Lock()
_last_hash_refresh = 0.0


def _is_persisted_query_not_found(payload: dict) -> bool:
    return any(
        (err.get("extensions") or {}).get("code") == "PERSISTED_QUERY_NOT_FOUND"
        or err.get("message") == "PersistedQueryNotFound"
        for err in payload.get("errors") or []
        if isinstance(err, dict)
    )

# Joins the bare event uuid (what EventCard's `id` param needs) to the
# event's own relative match-page path (what match_url needs) -- Ladbrokes
# hands that path back directly on every event node, so there's no
# slug/competition reconstruction to get wrong here, unlike tab.py or
# sportsbet.py. "|" never appears in a uuid or a URL path.
_ID_SEP = "|"

# Comfortably above any tennis league's real match count -- the largest
# observed live across ~30 concurrently-open leagues was 11 (see
# docs/ladbrokes.txt). Bumped well past the web app's own
# upcomingEventsCount=18 the same way sportsbet.py bumps numEventsPerClass.
_UPCOMING_EVENTS_COUNT = 250

# category=BASEBALL covers every baseball league Ladbrokes carries (NPB, KBO
# League, MLB, ...) in one response -- verified live -- filtered to this one
# league by name, same as the other bookies' MLB-vs-everything-else filters.
MLB_LEAGUE_NAME = "MLB"
# AFL: category AUSTRALIAN_RULES, one league "AFL". NRL: category
# RUGBY_LEAGUE (also carries NRLW/Super League -- filtered to "NRL"). Both
# use the tennis-default "Match Betting" moneyline, verified 2-way HOME/AWAY.
AFL_CATEGORY = "AUSTRALIAN_RULES"
AFL_LEAGUE_NAME = "AFL"
NRL_CATEGORY = "RUGBY_LEAGUE"
NRL_LEAGUE_NAME = "NRL"
# NFL: category AMERICAN_FOOTBALL (also carries College Football/CFL/etc. --
# filtered to the "NFL" league by name). Unlike AFL/NRL, its moneyline market
# is "Head To Head" (the MLB spelling), NOT "Match Betting" -- so it's modelled
# on fetch_mlb_events, not _fetch_footy_events. Verified live 2026-07-26.
AMERICAN_FOOTBALL_CATEGORY = "AMERICAN_FOOTBALL"
NFL_LEAGUE_NAME = "NFL"
BASKETBALL_CATEGORY = "BASKETBALL"
NBA_LEAGUE_NAME = "NBA"
# College (verified live 2026-11-03): league "NCAA Men's" under BASKETBALL and
# "NCAAF" under AMERICAN_FOOTBALL (exact names -- "NCAAF - To Make The
# Playoffs" etc. are futures leagues). Same "Head To Head" moneyline and
# EventCard market names as the NBA/NFL, so those align functions run,
# re-keyed onto the college vocabulary (the props builder branches on the
# key's _line/_total_points suffix, which the college keys keep).
NCAAB_LEAGUE_NAME = "NCAA Men's"
_US_SPORTS = frozenset({"nba", "nfl", "ncaab", "ncaaf"})
NCAAF_LEAGUE_NAME = "NCAAF"

# A player-prop entrant carries a "(Team)" suffix on Ladbrokes' footy board
# ("Tom Sparrow (Melbourne)") -- stripped so the subject clusters against
# another bookie's bare "Tom Sparrow".
_FOOTY_TEAM_SUFFIX_RE = re.compile(r"\s*\([^)]*\)\s*$")
_FOOTY_TO_HAVE_THRESHOLD_RE = re.compile(r"^To Have (\d+)\+")
# AFL goal ladder "N+" threshold (paired with props.ladbrokes_afl_align_key's
# _LADBROKES_AFL_TO_KICK_GOALS_RE, which decides the same markets are goals).
_FOOTY_TO_KICK_GOALS_THRESHOLD_RE = re.compile(r"^Player Goals - To Kick (\d+)\+ Goals$")

# Only "Games Handicap"/"Set Handicap" (whole match), "Set {n} Handicap", and
# MLB's "Line" (game_run_line -- verified live to carry the identical
# market-wide signed `handicap` scalar, same AWAY-perspective sign
# convention) carry a market-wide signed `handicap` scalar that has to be
# attributed to HOME/AWAY rather than shown as-is -- see _signed_handicap_label.
_SIGNED_HANDICAP_KEYS = {"match_games_handicap", "match_set_handicap", "game_run_line"}
_SET_GAMES_HANDICAP_KEY_RE = re.compile(r"^set\d+_games_handicap$")

# Ladbrokes' own "Maria Sakkari Total Games 11.5" market name embeds the
# player identity, but its selections are just "Over 11.5"/"Under 11.5" --
# same re-attachment problem sportsbet.py's own
# _PLAYER_TOTAL_GAMES_NAME_RE solves, and ladbrokes_align_key (props.py)
# already excludes the per-set variant of this pattern before it reaches
# player_games_won, so this regex only ever fires on the whole-match form.
_PLAYER_TOTAL_GAMES_NAME_RE = re.compile(r"^(.+) Total Games \d")

# "Chris Sale 6+ Strikeouts" -- one entrant of "Pitcher Strikeouts - Chris
# Sale" (see LADBROKES_ALT_STRIKEOUTS_RE); both the pitcher and the
# threshold live in the entrant's own name here, unlike the lumped ladders
# below whose threshold is on the market only.
_MLB_ALT_STRIKEOUTS_ENTRANT_RE = re.compile(r"^(.+?)\s+(\d+)\+\s+Strikeouts$")

# Ladbrokes' "Total Sets" market names its two outcomes "2 Sets"/"3 sets"
# rather than "Over/Under 2.5" -- see _sets_count_labels.
_SETS_COUNT_RE = re.compile(r"^(\d+)\s+[Ss]ets?$")


def _decimal_odds(odds: dict) -> float:
    """Ladbrokes quotes odds as a fraction (numerator/denominator, e.g.
    23/20) rather than decimal or American -- decimal = 1 + numerator/denominator,
    confirmed against this app's own docs/ladbrokes.txt capture (23/20 ->
    2.15, matching the real site's displayed decimal price)."""
    return 1 + odds["numerator"] / odds["denominator"]


def _to_normalized(
    event: dict, is_live: bool, sport: str = "tennis", money_line_market_name: str = "Match Betting"
) -> NormalizedEvent | None:
    teams = event.get("teams") or []
    home = next((t for t in teams if t["locale"] == "HOME"), None)
    away = next((t for t in teams if t["locale"] == "AWAY"), None)
    if home is None or away is None:
        return None

    money_line = next(
        (m for m in (event.get("markets", {}).get("nodes") or []) if m["name"] == money_line_market_name), None
    )
    odds_by_role: dict[str, float | None] = {"HOME": None, "AWAY": None}
    if money_line is not None and not money_line["isSuspended"]:
        for entrant in money_line.get("entrants", {}).get("nodes") or []:
            if entrant["isSuspended"] or entrant.get("price") is None:
                continue
            odds_by_role[entrant["role"]] = _decimal_odds(entrant["price"]["odds"])

    event_uuid = event["id"].removeprefix("SportingEvent:")
    return NormalizedEvent(
        bookie="ladbrokes",
        event_id=f"{event_uuid}{_ID_SEP}{event['url']}",
        sport=sport,
        competition=event["competition"]["name"],
        start_time=datetime.fromisoformat(event["advertisedStart"].replace("Z", "+00:00")),
        side_a=home["name"],
        side_b=away["name"],
        odds_a=odds_by_role["HOME"],
        odds_b=odds_by_role["AWAY"],
        is_live=is_live,
    )


def _signed_handicap_label(name: str, home_away: str | None, handicap: float) -> str:
    """Ladbrokes' handicap markets store one scalar `handicap` on the
    market, signed from AWAY's perspective (HOME's own line is its
    negation) -- confirmed live against both a pre-match favourite (HOME
    short-priced at handicap=-1.5, i.e. HOME's own line +1.5) and an
    in-play heavy underdog (HOME long-priced at handicap=-3.5, i.e. HOME's
    own line +3.5, odds shrinking monotonically as the boost grew across
    -1.5/-2.5/-3.5 alternate lines) -- see docs/ladbrokes.txt section 5."""
    signed = -handicap if home_away == "HOME" else handicap
    return f"{name} {signed:+.1f}"


def _sets_count_labels(entrant_ids: list[str], all_entrants: dict) -> dict[str, str] | None:
    """Translate Ladbrokes' own "2 Sets"/"3 sets" exhaustive-count outcomes
    into the Over/Under-threshold shape every other bookie's
    match_total_sets uses, so this still clusters with them in the detail
    sheet. Only the "N Sets" parse is Ladbrokes' own; the trust rule and
    threshold arithmetic are props.sets_count_threshold_labels, shared with
    betfair.py and sportsbet.py's equivalents (a best-of-5 match could
    plausibly offer a third "4 Sets" outcome instead -- never observed live
    in this app's Bo3-only capture, see docs/ladbrokes.txt). Returns None
    rather than guess when that shape doesn't hold; the caller then leaves
    the market unaligned."""
    parsed = []
    for eid in entrant_ids:
        entrant = all_entrants.get(eid)
        if entrant is None:
            return None
        match = _SETS_COUNT_RE.match(entrant["name"].strip())
        if not match:
            return None
        parsed.append((eid, int(match.group(1))))
    labels = sets_count_threshold_labels([count for _, count in parsed])
    if labels is None:
        return None
    return {eid: label for (eid, _count), label in zip(parsed, labels)}


def _parse_racing_time(value: str | None) -> datetime | None:
    """Parse Ladbrokes' ISO racing timestamp ("2026-07-27T02:00:00Z" or with a
    ".000Z" millisecond tail) to an aware UTC datetime, or None when
    absent/unparseable."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _race_status(race: dict) -> dict:
    """A meeting-index race's open/closed state as RaceEvent's book_open /
    book_status fields (_RACE_STATUS_OPEN is the only open status)."""
    status = race.get("main_market_status_id")
    if not status:
        return {"book_open": None, "book_status": None}
    is_open = status == _RACE_STATUS_OPEN
    return {"book_open": is_open, "book_status": "Open" if is_open else f"main_market_status {status[:8]}"}


def _race_refresh_seconds(race: dict, start: datetime, now: datetime) -> float:
    """How old a race's last-fetched card may get before it is repriced (the
    RACING_REFRESH_* tiers): every call while open and about to jump (or
    late), WARM a few minutes out, SLOW when far out or no longer open."""
    if _race_status(race)["book_open"] is False:
        return RACING_REFRESH_SLOW_SECONDS
    to_go = start - now
    if to_go <= RACING_REFRESH_HOT_WINDOW:
        return 0.0
    if to_go <= RACING_REFRESH_WARM_WINDOW:
        return RACING_REFRESH_WARM_SECONDS
    return RACING_REFRESH_SLOW_SECONDS


class LadbrokesClient(BookieClient):
    name = "ladbrokes"
    poll_interval_seconds = 15.0
    # Racing: called this often while watched; each call reprices only the
    # races that are due (see RACING_REFRESH_*), so a race about to jump is
    # ~2s old at most instead of 10-25s.
    racing_poll_seconds = 1.5

    def __init__(self) -> None:
        self._session = requests.Session()
        instrument_session(self._session, self.name)
        # Racing: (monotonic fetched-at, epoch fetched-at, index) for the
        # meeting index, and race id -> (monotonic fetched-at, RaceEvent | None)
        # for each race's last priced card. Only the racing poller thread
        # touches either.
        self._racing_index_cache: tuple[float, float, dict] | None = None
        self._racing_race_cache: dict[str, tuple[float, RaceEvent | None]] = {}

    def fetch_tennis_events(self) -> list[NormalizedEvent]:
        upcoming = self._graphql(
            "SportingCategoryScreen",
            _CATEGORY_SCREEN_HASH,
            {
                "category": "TENNIS",
                "statuses": ["OPEN", "LIVE"],
                "excludeCategoryIds": [],
                "includeUpcomingEvents": True,
                "upcomingEventsCount": _UPCOMING_EVENTS_COUNT,
                "upcomingEventsGroupBy": "LEAGUE",
                "upcomingEventsStatuses": ["OPEN"],
                "futuresGroupBy": "LEAGUE",
            },
        )
        in_play = self._graphql(
            "SportingInPlayEvents",
            _IN_PLAY_EVENTS_HASH,
            {
                "category": "TENNIS",
                "excludeCategoryIds": [],
                "includeGroupedInPlayEvents": False,
                "includeInPlayEvents": True,
                "includeInPlayFilters": False,
            },
        )

        events: list[NormalizedEvent] = []
        for league in (((upcoming.get("upcomingEvents") or {}).get("leagues") or {}).get("nodes")) or []:
            for event in ((league.get("events") or {}).get("nodes")) or []:
                normalized = _to_normalized(event, is_live=False)
                if normalized is not None:
                    events.append(normalized)
        # `events` (and its `nodes`) come back null, not an empty list, when
        # no tennis is in-play at all -- guard every hop rather than assume
        # the shape is always populated (a quiet-schedule crash, caught live).
        for event in (((in_play.get("inPlayEvents") or {}).get("events") or {}).get("nodes")) or []:
            normalized = _to_normalized(event, is_live=True)
            if normalized is not None:
                events.append(normalized)
        return events

    def fetch_mlb_events(self) -> list[NormalizedEvent]:
        """MLB twin of fetch_tennis_events. category=BASEBALL covers every
        baseball league Ladbrokes carries (NPB, KBO, MLB, ...) in one
        response -- verified live -- so events are filtered to the "MLB"
        league by name, same shape as tabtouch.py's path filter."""
        upcoming = self._graphql(
            "SportingCategoryScreen",
            _CATEGORY_SCREEN_HASH,
            {
                "category": "BASEBALL",
                "statuses": ["OPEN", "LIVE"],
                "excludeCategoryIds": [],
                "includeUpcomingEvents": True,
                "upcomingEventsCount": _UPCOMING_EVENTS_COUNT,
                "upcomingEventsGroupBy": "LEAGUE",
                "upcomingEventsStatuses": ["OPEN"],
                "futuresGroupBy": "LEAGUE",
            },
        )
        in_play = self._graphql(
            "SportingInPlayEvents",
            _IN_PLAY_EVENTS_HASH,
            {
                "category": "BASEBALL",
                "excludeCategoryIds": [],
                "includeGroupedInPlayEvents": False,
                "includeInPlayEvents": True,
                "includeInPlayFilters": False,
            },
        )

        events: list[NormalizedEvent] = []
        for league in (((upcoming.get("upcomingEvents") or {}).get("leagues") or {}).get("nodes")) or []:
            if league.get("name") != MLB_LEAGUE_NAME:
                continue
            for event in ((league.get("events") or {}).get("nodes")) or []:
                normalized = _to_normalized(event, is_live=False, sport="mlb", money_line_market_name="Head To Head")
                if normalized is not None:
                    events.append(normalized)
        for event in (((in_play.get("inPlayEvents") or {}).get("events") or {}).get("nodes")) or []:
            if (event.get("competition") or {}).get("name") != MLB_LEAGUE_NAME:
                continue
            normalized = _to_normalized(event, is_live=True, sport="mlb", money_line_market_name="Head To Head")
            if normalized is not None:
                events.append(normalized)
        return events

    def fetch_mlb_match_props(self, event_id: str) -> list[PropCategory]:
        """fetch_match_props is already fully sport-agnostic -- every branch
        in it is keyed off the align_key ladbrokes_align_key returns (which
        now recognises MLB's market names too), never off sport directly --
        so this is a pure delegation, not a separate implementation."""
        return self.fetch_match_props(event_id)

    # -- AFL / NRL ---------------------------------------------------------

    def _fetch_footy_events(self, category: str, league_name: str, sport: str) -> list[NormalizedEvent]:
        """Moneyline overview for a footy code -- same two GraphQL calls as
        fetch_mlb_events, filtered to the one league, moneyline via the
        tennis-default "Match Betting" (2-way HOME/AWAY, verified)."""
        upcoming = self._graphql(
            "SportingCategoryScreen",
            _CATEGORY_SCREEN_HASH,
            {
                "category": category,
                "statuses": ["OPEN", "LIVE"],
                "excludeCategoryIds": [],
                "includeUpcomingEvents": True,
                "upcomingEventsCount": _UPCOMING_EVENTS_COUNT,
                "upcomingEventsGroupBy": "LEAGUE",
                "upcomingEventsStatuses": ["OPEN"],
                "futuresGroupBy": "LEAGUE",
            },
        )
        in_play = self._graphql(
            "SportingInPlayEvents",
            _IN_PLAY_EVENTS_HASH,
            {
                "category": category,
                "excludeCategoryIds": [],
                "includeGroupedInPlayEvents": False,
                "includeInPlayEvents": True,
                "includeInPlayFilters": False,
            },
        )
        events: list[NormalizedEvent] = []
        for league in (((upcoming.get("upcomingEvents") or {}).get("leagues") or {}).get("nodes")) or []:
            if league.get("name") != league_name:
                continue
            for event in ((league.get("events") or {}).get("nodes")) or []:
                normalized = _to_normalized(event, is_live=False, sport=sport)
                if normalized is not None:
                    events.append(normalized)
        for event in (((in_play.get("inPlayEvents") or {}).get("events") or {}).get("nodes")) or []:
            if (event.get("competition") or {}).get("name") != league_name:
                continue
            normalized = _to_normalized(event, is_live=True, sport=sport)
            if normalized is not None:
                events.append(normalized)
        return events

    def fetch_afl_events(self) -> list[NormalizedEvent]:
        return self._fetch_footy_events(AFL_CATEGORY, AFL_LEAGUE_NAME, "afl")

    def fetch_nrl_events(self) -> list[NormalizedEvent]:
        return self._fetch_footy_events(NRL_CATEGORY, NRL_LEAGUE_NAME, "nrl")

    def fetch_afl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._fetch_footy_props(event_id, ladbrokes_afl_align_key)

    def fetch_nrl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._fetch_footy_props(event_id, ladbrokes_nrl_align_key)

    # -- NFL ---------------------------------------------------------------

    def fetch_nfl_events(self) -> list[NormalizedEvent]:
        return self._head_to_head_events(AMERICAN_FOOTBALL_CATEGORY, NFL_LEAGUE_NAME, "nfl")

    def fetch_nba_events(self) -> list[NormalizedEvent]:
        """NBA: category BASKETBALL, league "NBA", "Head To Head" moneyline --
        the NFL shape exactly. Verified live 2026-11-03."""
        return self._head_to_head_events(BASKETBALL_CATEGORY, NBA_LEAGUE_NAME, "nba")

    def fetch_nba_match_props(self, event_id: str) -> list[PropCategory]:
        return self._fetch_footy_props(event_id, lambda name: ladbrokes_us_align_key(name, "nba"))

    def fetch_ncaab_events(self) -> list[NormalizedEvent]:
        return self._head_to_head_events(BASKETBALL_CATEGORY, NCAAB_LEAGUE_NAME, "ncaab")

    def fetch_ncaab_match_props(self, event_id: str) -> list[PropCategory]:
        return self._fetch_footy_props(event_id, lambda name: ladbrokes_us_align_key(name, "ncaab"))

    def fetch_ncaaf_events(self) -> list[NormalizedEvent]:
        return self._head_to_head_events(AMERICAN_FOOTBALL_CATEGORY, NCAAF_LEAGUE_NAME, "ncaaf")

    def fetch_ncaaf_match_props(self, event_id: str) -> list[PropCategory]:
        return self._fetch_footy_props(event_id, lambda name: ladbrokes_us_align_key(name, "ncaaf"))

    def _head_to_head_events(self, category: str, league_name: str, sport: str) -> list[NormalizedEvent]:
        """NFL moneyline overview. Modelled on fetch_mlb_events (NOT
        _fetch_footy_events): NFL's moneyline market is "Head To Head", the
        MLB spelling, not the "Match Betting" AFL/NRL use. category
        AMERICAN_FOOTBALL covers every gridiron league Ladbrokes carries
        (College Football, CFL, ...) in one response -- filtered to the "NFL"
        league by name, same shape as the MLB "MLB"-league filter."""
        upcoming = self._graphql(
            "SportingCategoryScreen",
            _CATEGORY_SCREEN_HASH,
            {
                "category": category,
                "statuses": ["OPEN", "LIVE"],
                "excludeCategoryIds": [],
                "includeUpcomingEvents": True,
                "upcomingEventsCount": _UPCOMING_EVENTS_COUNT,
                "upcomingEventsGroupBy": "LEAGUE",
                "upcomingEventsStatuses": ["OPEN"],
                "futuresGroupBy": "LEAGUE",
            },
        )
        in_play = self._graphql(
            "SportingInPlayEvents",
            _IN_PLAY_EVENTS_HASH,
            {
                "category": category,
                "excludeCategoryIds": [],
                "includeGroupedInPlayEvents": False,
                "includeInPlayEvents": True,
                "includeInPlayFilters": False,
            },
        )

        events: list[NormalizedEvent] = []
        for league in (((upcoming.get("upcomingEvents") or {}).get("leagues") or {}).get("nodes")) or []:
            if league.get("name") != league_name:
                continue
            for event in ((league.get("events") or {}).get("nodes")) or []:
                normalized = _to_normalized(event, is_live=False, sport=sport, money_line_market_name="Head To Head")
                if normalized is not None:
                    events.append(normalized)
        for event in (((in_play.get("inPlayEvents") or {}).get("events") or {}).get("nodes")) or []:
            if (event.get("competition") or {}).get("name") != league_name:
                continue
            normalized = _to_normalized(event, is_live=True, sport=sport, money_line_market_name="Head To Head")
            if normalized is not None:
                events.append(normalized)
        return events

    def fetch_nfl_match_props(self, event_id: str) -> list[PropCategory]:
        """NFL markets via the same EventCard dump as AFL/NRL: nfl_line rides
        the `endswith("_line")` signed-handicap branch, nfl_total_points the
        `endswith("_total_points")` Over/Under branch, "Head To Head"/other the
        generic entrant-name passthrough."""
        return self._fetch_footy_props(event_id, lambda name: ladbrokes_us_align_key(name, "nfl"))

    # -- Horse racing ------------------------------------------------------

    def race_url(self, race: RaceEvent) -> str | None:
        """https://www.ladbrokes.com.au/racing/{venue-slug}/{raceId} -- the
        race id alone picks the race, whatever the code. Verified live 2026-10-16 for all three codes."""
        return f"https://www.ladbrokes.com.au/racing/{url_slug(race.venue)}/{race.event_id}"

    def fetch_racing_board(self) -> list[RaceEvent]:
        """The soonest AU races across all three codes (thoroughbred, harness, greyhound) (up to RACING_MAX_RACES, within
        RACING_BOARD_HORIZON) with their full fields and decimal win/place odds.

        One call to RACING_MEETINGS_URL lists the meetings/races index (it
        already spans today and tomorrow, so late at night tomorrow's early
        races fill the board instead of it going empty); that's filtered to
        thoroughbred (by category id), AU (by country), and not-yet-jumped
        within the horizon. Each surviving race then costs two
        detail calls -- its fixed win/place prices (PRICING_PRICES_URL) and one
        batched GraphQL query for its runners' saddlecloth numbers/names/barriers/
        scratchings -- which are joined on the entrant uuid. See the endpoint
        block at the top of this module for why no single call does the whole job.

        Only the races that are due are re-fetched (RACING_REFRESH_*, in
        parallel); the rest come from the last fetch with the index's current
        start time and open/closed status laid over them.

        A meeting or a single race whose detail fetch fails is skipped rather than
        allowed to abort the sweep -- one bad race drops to the same safe "no price
        from this book" state as a race Ladbrokes simply isn't pricing, and can't
        sink the whole board. Only real AU racing books override this."""
        now = datetime.now(timezone.utc)
        index_mono, listed_at, index = self._racing_index_cache or (0.0, 0.0, {})
        if time.monotonic() - index_mono >= RACING_INDEX_TTL_SECONDS:
            try:
                response = self._session.get(
                    RACING_MEETINGS_URL,
                    params={"id": ""},  # ignored by the endpoint; it always returns the full day index
                    headers={"content-type": "application/json"},
                    timeout=20,
                )
                response.raise_for_status()
                index = response.json()
            except Exception:
                return []  # reported by the engine's poll wrapper as a failed tick
            listed_at = time.time()  # the race statuses below are as of this index
            self._racing_index_cache = (time.monotonic(), listed_at, index)

        meetings = index.get("meetings", {}) or {}
        races = index.get("races", {}) or {}
        candidates: list[dict] = []
        for meeting in meetings.values():
            race_type = _RACING_TYPE_BY_CATEGORY.get(meeting.get("category_id"))
            if race_type is None:
                continue  # not one of the three AU codes we carry
            if meeting.get("country") not in RACING_AU_COUNTRIES:
                continue
            for race_id in meeting.get("race_ids", []):
                race = races.get(race_id)
                if not race or not race.get("market_ids"):
                    continue
                start = _parse_racing_time(race.get("advertised_start"))
                if start is None:
                    continue
                if not (now - RACING_JUMP_GRACE <= start <= now + RACING_BOARD_HORIZON):
                    continue
                candidates.append({"meeting": meeting, "race": race, "start": start, "race_type": race_type})

        candidates.sort(key=lambda c: c["start"])
        candidates = candidates[:RACING_MAX_RACES]
        mono = time.monotonic()
        cache = self._racing_race_cache
        priority = self.racing_priority  # backing a live arb: every call
        due = [
            c for c in candidates
            if c["race"]["id"] not in cache
            or c["race"]["id"] in priority
            or mono - cache[c["race"]["id"]][0] >= _race_refresh_seconds(c["race"], c["start"], now)
        ]

        def build(c: dict) -> RaceEvent | None:
            return self._build_race_event(c["meeting"], c["race"], c["start"], c["race_type"])

        # Each task runs in a copy of this thread's context, so the request
        # log's reason() tag ("racing board") still applies inside the pool.
        ctx = contextvars.copy_context()
        failed: dict[str, Exception] = {}
        if due:
            with ThreadPoolExecutor(max_workers=min(RACING_FETCH_WORKERS, len(due))) as pool:
                futures = {c["race"]["id"]: pool.submit(ctx.copy().run, build, c) for c in due}
            for race_id, future in futures.items():
                try:
                    cache[race_id] = (mono, future.result())
                except Exception as exc:  # noqa: BLE001 -- one race must not sink the sweep
                    # Dropped, not served stale: a race that can't be repriced
                    # shows no Ladbrokes price until it can.
                    cache.pop(race_id, None)
                    failed[race_id] = exc
        listed = {c["race"]["id"] for c in candidates}
        for race_id in [k for k in cache if k not in listed]:
            del cache[race_id]

        # Every due race failing (the book down or blocking us) raises, so the
        # store keeps the last good board up rather than taking a part-cached one.
        tally = AttemptTally()
        for _ in due:
            tally.attempt()
        for exc in failed.values():
            tally.fail(exc)
        tally.raise_if_all_failed("racing race card")

        events: list[RaceEvent] = []
        for c in candidates:
            race_id = c["race"]["id"]
            if race_id in failed:
                continue
            event = cache[race_id][1]
            if event is not None:
                events.append(replace(event, start_time=c["start"], book_status_at=listed_at, **_race_status(c["race"])))
        return events

    def _build_race_event(
        self, meeting: dict, race: dict, start: datetime, race_type: str
    ) -> RaceEvent | None:
        """Assemble one race's RaceEvent from its win market prices (REST) and its
        runners' identities (GraphQL). None when the race has no priced field.
        Its open/closed status and start time are laid over it from the index
        on every call (fetch_racing_board), since it may be served from cache."""
        market_id = race["market_ids"][0]  # the day index carries only the win market per race
        odds_by_entrant = self._racing_prices(market_id)
        if not odds_by_entrant:
            return None
        meta_by_entrant = self._racing_entrant_meta(list(odds_by_entrant))

        runners: list[RaceRunner] = []
        for entrant_id, odds in odds_by_entrant.items():
            meta = meta_by_entrant.get(entrant_id)
            if meta is None or meta.get("number") is None:
                # No saddlecloth number => no usable cross-bookie key; drop the
                # runner rather than invent one (numbers are never guessed here).
                continue
            runners.append(
                RaceRunner(
                    number=int(meta["number"]),
                    name=meta.get("name") or "",
                    win_odds=odds.get("win"),
                    place_odds=odds.get("place"),
                    scratched=bool(meta.get("scratched")),
                    barrier=meta.get("barrier"),
                    extras=odds.get("extras") or {},
                    totes={} if meta.get("scratched") else (odds.get("totes") or {}),
                )
            )
        if not runners:
            return None
        has_tote = any(TOTE_WIN in r.extras or TOTE_PLACE in r.extras for r in runners)
        has_top = any(TOP2 in r.extras for r in runners)

        venue = meeting.get("name") or ""
        return RaceEvent(
            bookie="ladbrokes",
            event_id=race["id"],
            race_type=race_type,
            venue=venue,
            race_number=int(race["number"]),
            start_time=start,
            runners=tuple(runners),
            country=meeting.get("country"),
            meeting_name=venue,
            tote_product="Best Tote" if has_tote else None,
            top_n_product="Fixed" if has_top else None,
            **_race_status(race),
        )

    def _racing_prices(self, market_id: str) -> dict[str, dict[str, float | None]]:
        """`{entrant_uuid: {"win": decimal|None, "place": decimal|None}}` for one
        race's win market. Win vs place is resolved from the response's own
        product_types NAMES (RACING_WIN/PLACE_PRODUCT_NAME), so it never depends on
        a hard-coded product id. A price of decimal <= 1 means "no price" (the
        feed's suspended/absent sentinel -- a real horse is never < 1.01), left as
        None. The entrant set this returns is also the race's runner list."""
        response = self._session.get(
            PRICING_PRICES_URL,
            params={"market_ids": json.dumps([market_id])},
            headers={"content-type": "application/json"},
            timeout=20,
        )
        response.raise_for_status()
        data = response.json()
        product_types = data.get("product_types", {}) or {}
        win_ids = {pid for pid, pt in product_types.items() if pt.get("name") == RACING_WIN_PRODUCT_NAME}
        place_ids = {pid for pid, pt in product_types.items() if pt.get("name") == RACING_PLACE_PRODUCT_NAME}
        extra_ids = {
            pid: RACING_EXTRA_PRODUCT_NAMES[pt.get("name")]
            for pid, pt in product_types.items()
            if pt.get("name") in RACING_EXTRA_PRODUCT_NAMES
        }
        tote_ids = {
            pid: RACING_TOTE_PRODUCT_NAMES[pt.get("name")]
            for pid, pt in product_types.items()
            if pt.get("name") in RACING_TOTE_PRODUCT_NAMES
        }

        out: dict = {}
        for entry in (data.get("prices") or {}).values():
            entrant_id = entry.get("entrant_id")
            product_id = entry.get("product_type_id")
            if entrant_id and product_id in tote_ids:
                slot = out.setdefault(entrant_id, {"win": None, "place": None})
                column, side = tote_ids[product_id]
                decimal = (entry.get("odds") or {}).get("decimal")
                put_tote(slot.setdefault("totes", {}), column, **{side: decimal})
                # (no `continue`: "Best Tote" is also the headline tote extra)
            if entrant_id and product_id in extra_ids:
                slot = out.setdefault(entrant_id, {"win": None, "place": None})
                put_extra(slot.setdefault("extras", {}), extra_ids[product_id], (entry.get("odds") or {}).get("decimal"))
                continue
            if entrant_id and product_id in tote_ids:
                continue
            if not entrant_id or (product_id not in win_ids and product_id not in place_ids):
                continue
            decimal = (entry.get("odds") or {}).get("decimal")
            price = float(decimal) if decimal and decimal > 1 else None
            slot = out.setdefault(entrant_id, {"win": None, "place": None})
            if product_id in win_ids:
                slot["win"] = price
            else:
                slot["place"] = price
        return out

    def _racing_entrant_meta(self, entrant_ids: list[str]) -> dict[str, dict]:
        """`{entrant_uuid: {number, name, barrier, scratched}}` for a race's field,
        from ONE batched GraphQL POST -- one aliased `node(id:"RacingEntrant:...")`
        per runner (see the endpoint block: `number` resolves on the entrant node
        but not via the market's entrantsConnection). `scratched` folds both the
        normal and late-scratched flags. Missing/failed entrants are simply absent
        from the result (their runner is dropped upstream)."""
        aliases: dict[str, str] = {}
        selections: list[str] = []
        for i, entrant_id in enumerate(entrant_ids):
            if not _UUID_RE.match(entrant_id):
                continue
            alias = f"e{i}"
            aliases[alias] = entrant_id
            selections.append(
                f'{alias}:node(id:"RacingEntrant:{entrant_id}")'
                f"{{...on RacingEntrant{{number name barrier isScratched isLateScratched}}}}"
            )
        if not selections:
            return {}
        # The router now REJECTS an anonymous operation (a bare `query{...}` or
        # `{...}` 400s with an empty body) -- it requires a NAMED operation.
        # Caught live 2026-07-27: this had silently broken ALL ladbrokes racing
        # (every field-metadata fetch 400'd, so every race dropped and the board
        # went empty). `query RacingEntrants{...}` is accepted; the node/
        # RacingEntrant selection itself is unchanged and still resolves.
        query = "query RacingEntrants{" + " ".join(selections) + "}"
        response = self._session.post(
            GRAPHQL_URL, json={"query": query}, headers={"content-type": "application/json"}, timeout=20
        )
        response.raise_for_status()
        payload = response.json()
        data = payload.get("data") or {}

        out: dict[str, dict] = {}
        for alias, node in data.items():
            if not node:
                continue
            entrant_id = aliases.get(alias)
            if entrant_id is None:
                continue
            out[entrant_id] = {
                "number": node.get("number"),
                "name": node.get("name"),
                "barrier": node.get("barrier"),
                "scratched": bool(node.get("isScratched") or node.get("isLateScratched")),
            }
        return out

    @staticmethod
    def _footy_player_threshold(market_name: str) -> int | None:
        """The "N+" threshold behind a win-only footy player market, mapped to
        the Over N-0.5 the rungs are converted to. AFL "To Have N+ {stat}"
        carries N, as does the AFL goal ladder ("Player Goals - Anytime Goal
        Kicker" = 1, "Player Goals - To Kick N+ Goals" = N); NRL try ladders
        spell theirs out ("Anytime Try Scorer" = 1, "To Score 2 or More Tries"
        = 2, "To Score a Hat-Trick" = 3)."""
        if match := _FOOTY_TO_HAVE_THRESHOLD_RE.match(market_name):
            return int(match.group(1))
        if market_name == "Player Goals - Anytime Goal Kicker":
            return 1
        if match := _FOOTY_TO_KICK_GOALS_THRESHOLD_RE.match(market_name):
            return int(match.group(1))
        if market_name == "Anytime Try Scorer":
            return 1
        if market_name == "To Score a Hat-Trick":
            return 3
        return _ladbrokes_to_score_tries(market_name)

    def _fetch_footy_props(self, event_id: str, align_fn) -> list[PropCategory]:
        """AFL/NRL markets via the same EventCard dump fetch_match_props reads,
        but classified for footy: the point-spread "Line" uses the market's
        signed `handicap`; whole-game/team totals use its magnitude (team
        totals re-attach the team from the market name); "Alternate Total ..."
        bakes the line into each entrant name and is split one-outcome-per-line
        so no false multi-leg market forms; player props are win-only "N+"
        ladders converted to per-player Over N-0.5 lines."""
        event_uuid = event_id.split(_ID_SEP, 1)[0]
        response = self._session.get(
            EVENT_CARD_URL,
            params={"id": event_uuid},
            headers={"content-type": "application/json"},
            timeout=20,
        )
        response.raise_for_status()
        data = response.json()

        all_entrants = data.get("entrants", {})
        price_by_entrant = {
            key.split(":", 1)[0]: _decimal_odds(value["odds"]) for key, value in data.get("prices", {}).items()
        }

        lines_by_key: dict[str, list[PropLine]] = defaultdict(list)
        fallback_labels: dict[str, str] = {}
        for market in data.get("markets", {}).values():
            if not market.get("visible", True):
                continue
            name = market["name"]
            align_key = align_fn(name)
            handicap = market.get("handicap")

            priced = []
            for entrant_id in market["entrant_ids"]:
                entrant = all_entrants.get(entrant_id)
                if entrant is None or not entrant.get("visible", True):
                    continue
                price = price_by_entrant.get(entrant_id)
                if price is None:
                    continue
                priced.append((entrant, price))
            if not priced:
                continue
            fallback_labels.setdefault(align_key, name)

            if align_key.endswith("_line"):
                outcomes = [
                    PropOutcome(_signed_handicap_label(e["name"], e.get("home_away"), handicap), p)
                    for e, p in priced
                ]
                lines_by_key[align_key].append(PropLine(outcomes=outcomes))
            elif name_match := _LADBROKES_PLAYER_OU_RE.match(name):
                # A second, independent disposals product: one clean 2-way
                # Over/Under market per player, bare "Over"/"Under" entrants,
                # line on the market's own handicap -- reattach the player
                # from the market name itself (see _LADBROKES_PLAYER_OU_RE).
                player = name_match.group(1)
                if handicap is None:
                    continue
                outcomes = [PropOutcome(f"{player} {e['name']} {handicap:.1f}", p) for e, p in priced]
                lines_by_key[align_key].append(PropLine(outcomes=outcomes))
            elif "_player_" in align_key:
                threshold = self._footy_player_threshold(name)
                if threshold is None:
                    continue  # unrecognised ladder shape -- don't guess a line
                for entrant, price in priced:
                    player = _FOOTY_TEAM_SUFFIX_RE.sub("", entrant["name"])
                    lines_by_key[align_key].append(
                        PropLine(outcomes=[PropOutcome(n_plus_over_label(player, threshold), price)])
                    )
            elif align_key == "nrl_team_total_points":
                team = name[len("Total Points "):]
                outcomes = [
                    PropOutcome(
                        f"{team} {e['name']} {handicap:.1f}" if handicap is not None else f"{team} {e['name']}",
                        p,
                    )
                    for e, p in priced
                ]
                lines_by_key[align_key].append(PropLine(outcomes=outcomes))
            elif align_key in ("nrl_team_first_half_total_points", "nrl_team_second_half_total_points"):
                # "1st Half {Team} Total Points" -- team in the middle, line on
                # the market handicap; reattach both.
                team = name[len("1st Half "): -len(" Total Points")]
                outcomes = [
                    PropOutcome(
                        f"{team} {e['name']} {handicap:.1f}" if handicap is not None else f"{team} {e['name']}",
                        p,
                    )
                    for e, p in priced
                ]
                lines_by_key[align_key].append(PropLine(outcomes=outcomes))
            elif align_key == "nrl_team_total_tries":
                # Team-FIRST naming ("Canberra Raiders Total Tries"), line on the
                # market's handicap -- reattach both so it reads "{team} Over 5.5"
                # and clusters with the other books' team try totals (the bare
                # "Over"/"Under" with no line was the namespaced-fallthrough bug).
                team = name[: -len(" Total Tries")]
                outcomes = [
                    PropOutcome(
                        f"{team} {e['name']} {handicap:.1f}" if handicap is not None else f"{team} {e['name']}",
                        p,
                    )
                    for e, p in priced
                ]
                lines_by_key[align_key].append(PropLine(outcomes=outcomes))
            elif align_key == "afl_team_total_goals":
                # "Total Goals {Team}" -- bare Over/Under, reattach the team.
                team = name[len("Total Goals "):]
                outcomes = [
                    PropOutcome(
                        f"{team} {e['name']} {handicap:.1f}" if handicap is not None else f"{team} {e['name']}",
                        p,
                    )
                    for e, p in priced
                ]
                lines_by_key[align_key].append(PropLine(outcomes=outcomes))
            elif align_key.endswith("_team_total_points") and align_key.split("_", 1)[0] in _US_SPORTS:
                # US "{Team} Total": bare Over/Under entrants, line on the
                # market handicap -- reattach both ("Akron Zips Over 17.5").
                if handicap is None:
                    continue
                team = name[: -len(" Total")]
                outcomes = [PropOutcome(f"{team} {e['name']} {handicap:.1f}", p) for e, p in priced]
                lines_by_key[align_key].append(PropLine(outcomes=outcomes))
            elif (align_key.endswith("_total_points") or align_key.endswith("_total_tries")
                  or align_key.endswith("_total_goals")):
                if name.startswith("Alternate"):
                    # Line is in each entrant's own name ("Over 220.5"), one
                    # side per market -- each its own single-outcome line.
                    for entrant, price in priced:
                        lines_by_key[align_key].append(
                            PropLine(outcomes=[PropOutcome(entrant["name"], price)])
                        )
                else:
                    outcomes = [
                        PropOutcome(f"{e['name']} {handicap:.1f}" if handicap is not None else e["name"], p)
                        for e, p in priced
                    ]
                    lines_by_key[align_key].append(PropLine(outcomes=outcomes))
            elif align_key.startswith("ladbrokes_only:") and handicap is not None:
                # A namespaced market that carries a line ("2nd Quarter Line",
                # "1st Half Akron Zips Total"): show it -- a bare "Akron Zips"
                # or "Over" row says nothing about which line it is. Display
                # only (namespaced, never arbed).
                outcomes = []
                for e, p in priced:
                    if e["name"].strip().lower() in ("over", "under"):
                        label = f"{e['name']} {handicap:.1f}"
                    elif e.get("home_away") in ("HOME", "AWAY"):
                        label = _signed_handicap_label(e["name"], e.get("home_away"), handicap)
                    else:
                        label = e["name"]
                    outcomes.append(PropOutcome(label, p))
                lines_by_key[align_key].append(PropLine(outcomes=outcomes))
            else:
                outcomes = [PropOutcome(e["name"], p) for e, p in priced]
                lines_by_key[align_key].append(PropLine(outcomes=outcomes))

        return [
            PropCategory(align_key=k, label=label_for(k, fallback=fallback_labels[k]), lines=lines)
            for k, lines in lines_by_key.items()
        ]

    def _graphql(self, operation_name: str, sha256_hash: str, variables: dict) -> dict:
        current = _live_hashes.get(operation_name, sha256_hash)
        payload = self._graphql_once(operation_name, current, variables)
        if _is_persisted_query_not_found(payload):
            # The server evicted this hash (a Ladbrokes redeploy) -- re-read the
            # web app's current manifest and retry once if it names a new one.
            refreshed = self._refresh_persisted_hashes().get(operation_name)
            if refreshed and refreshed != current:
                payload = self._graphql_once(operation_name, refreshed, variables)
        if "errors" in payload:
            # Still HTTP 200 -- see module docstring.
            raise RuntimeError(f"Ladbrokes GraphQL {operation_name} failed: {payload['errors']}")
        return payload["data"]

    def _graphql_once(self, operation_name: str, sha256_hash: str, variables: dict) -> dict:
        response = self._session.get(
            GRAPHQL_URL,
            params={
                "operationName": operation_name,
                "variables": json.dumps(variables, separators=(",", ":")),
                "extensions": json.dumps(
                    {"persistedQuery": {"version": 1, "sha256Hash": sha256_hash}}, separators=(",", ":")
                ),
            },
            timeout=20,
        )
        response.raise_for_status()
        return response.json()

    def _refresh_persisted_hashes(self) -> dict[str, str]:
        """Re-read the web app's operation -> APQ-hash manifest (see
        _OPS_BUNDLE_RE) into _live_hashes, at most once per
        _HASH_REFRESH_MIN_GAP_SECONDS across every sport's client. Returns the
        current map either way; a failed refresh just leaves it unchanged, so
        the caller's retry is skipped and the original error surfaces."""
        global _last_hash_refresh
        with _hash_refresh_lock:
            now = time.monotonic()
            if _last_hash_refresh and now - _last_hash_refresh < _HASH_REFRESH_MIN_GAP_SECONDS:
                return dict(_live_hashes)
            _last_hash_refresh = now
            try:
                page = self._session.get(_WEB_APP_URL, headers=_WEB_APP_HEADERS, timeout=20)
                page.raise_for_status()
                bundle_path = _OPS_BUNDLE_RE.search(page.text)
                if bundle_path is None:
                    raise RuntimeError("graphql ops bundle not referenced by the sports page")
                bundle = self._session.get(
                    _WEB_APP_ORIGIN + bundle_path.group(1), headers=_WEB_APP_HEADERS, timeout=30
                )
                bundle.raise_for_status()
                found = dict(_OPS_HASH_RE.findall(bundle.text))
            except Exception as exc:  # noqa: BLE001 -- best-effort; caller surfaces the original error
                _log.warning("ladbrokes: persisted-query hash refresh failed: %s", exc)
                return dict(_live_hashes)
            _live_hashes.update(found)
            _log.info("ladbrokes: refreshed %d persisted-query hashes from %s", len(found), bundle_path.group(1))
            return dict(_live_hashes)

    def match_url(self, event: NormalizedEvent) -> str | None:
        """https://www.ladbrokes.com.au{the event's own relative `url`}
        Not reconstructed from slugs -- the event's own `url` field (e.g.
        "/sports/tennis/wta-athens/barbora-krejcikova-vs-maria-sakkari/
        29846de0-83db-41ce-b05e-8770321cbeb1") is stashed onto event_id at
        fetch time and just needs the host prefixed back on. See
        docs/ladbrokes.txt section 6."""
        _uuid, _sep, relative_url = event.event_id.partition(_ID_SEP)
        if not relative_url:
            return None
        return f"https://www.ladbrokes.com.au{relative_url}"

    def fetch_match_props(self, event_id: str) -> list[PropCategory]:
        """All markets for one match, via /v2/sport/EventCard -- a flat,
        denormalized dump (markets/entrants/prices as sibling id-keyed
        dicts, joined by entrant_ids/market_id) rather than the nested
        shape the overview GraphQL call uses. See docs/ladbrokes.txt
        section 3."""
        event_uuid = event_id.split(_ID_SEP, 1)[0]
        response = self._session.get(
            EVENT_CARD_URL,
            params={"id": event_uuid},
            headers={"content-type": "application/json"},
            timeout=20,
        )
        response.raise_for_status()
        data = response.json()

        all_entrants = data.get("entrants", {})
        # Keys are "{entrant_id}:{constant per-call product id}:" -- only
        # the entrant_id prefix is ever needed, so no reason to reconstruct
        # or hardcode that constant (see docs/ladbrokes.txt section 3).
        price_by_entrant = {
            key.split(":", 1)[0]: _decimal_odds(value["odds"]) for key, value in data.get("prices", {}).items()
        }

        lines_by_key: dict[str, list[PropLine]] = defaultdict(list)
        fallback_labels: dict[str, str] = {}
        for market in data.get("markets", {}).values():
            if not market.get("visible", True):
                continue
            market_name = market["name"]
            align_key = ladbrokes_align_key(market_name)
            handicap = market.get("handicap")

            priced_entrants = []
            for entrant_id in market["entrant_ids"]:
                entrant = all_entrants.get(entrant_id)
                if entrant is None or not entrant.get("visible", True):
                    continue
                price = price_by_entrant.get(entrant_id)
                if price is None:
                    continue
                priced_entrants.append((entrant_id, entrant, price))
            if not priced_entrants:
                continue

            if ladder := ladbrokes_mlb_lumped_ladder(market_name):
                # Every player on both teams is a separate entrant of this
                # ONE market, all sharing the market's own single threshold
                # ("To Have 3+ Runs Batted In") -- each player's own bet is
                # NOT mutually exclusive with another player's, so each gets
                # its own single-outcome PropLine rather than sharing one.
                _, threshold = ladder
                fallback_labels.setdefault(align_key, market_name)
                for _entrant_id, entrant, price in priced_entrants:
                    label = mlb_player_over_label(entrant["name"], threshold)
                    lines_by_key[align_key].append(PropLine(outcomes=[PropOutcome(label=label, price=price)]))
                continue

            if LADBROKES_ALT_STRIKEOUTS_RE.match(market_name):
                # One pitcher's whole "N+ Strikeouts" ladder bundled as
                # separate entrants -- rungs aren't mutually exclusive with
                # each other, same reasoning as the lumped ladder above.
                fallback_labels.setdefault(align_key, market_name)
                for _entrant_id, entrant, price in priced_entrants:
                    match = _MLB_ALT_STRIKEOUTS_ENTRANT_RE.match(entrant["name"])
                    if not match:
                        continue
                    pitcher, threshold = match.group(1), int(match.group(2))
                    label = mlb_player_over_label(pitcher, threshold)
                    lines_by_key[align_key].append(PropLine(outcomes=[PropOutcome(label=label, price=price)]))
                continue

            sets_labels = None
            if align_key == "match_total_sets":
                sets_labels = _sets_count_labels(market["entrant_ids"], all_entrants)
                if sets_labels is None:
                    align_key = f"ladbrokes_only:{market_name}"

            player_prefix = None
            if align_key == "player_games_won":
                name_match = _PLAYER_TOTAL_GAMES_NAME_RE.match(market_name)
                player_prefix = name_match.group(1) if name_match else None
            elif align_key in MLB_PLAYER_PROP_ALIGN_KEYS:
                # "Player Hits O/U - Matt Olson" etc.: one market per player
                # already, entrants a bare "Over"/"Under" needing the name
                # reattached from the market's own name -- see
                # LADBROKES_MLB_PLAYER_OU_NAME_RE.
                name_match = LADBROKES_MLB_PLAYER_OU_NAME_RE.match(market_name)
                player_prefix = name_match.group(2) if name_match else None

            is_signed_handicap = align_key in _SIGNED_HANDICAP_KEYS or bool(
                _SET_GAMES_HANDICAP_KEY_RE.match(align_key)
            )

            outcomes = []
            for entrant_id, entrant, price in priced_entrants:
                name = entrant["name"]
                if sets_labels is not None:
                    label = sets_labels[entrant_id]
                elif is_signed_handicap:
                    label = _signed_handicap_label(name, entrant.get("home_away"), handicap)
                elif player_prefix:
                    label = f"{player_prefix} {name} {handicap:.1f}" if handicap is not None else f"{player_prefix} {name}"
                elif handicap is not None:
                    label = f"{name} {handicap:.1f}"
                else:
                    label = name
                outcomes.append(PropOutcome(label=label, price=price))
            if not outcomes:
                continue
            fallback_labels.setdefault(align_key, market_name)
            lines_by_key[align_key].append(PropLine(outcomes=outcomes))

        return [
            PropCategory(align_key=align_key, label=label_for(align_key, fallback=fallback_labels[align_key]), lines=lines)
            for align_key, lines in lines_by_key.items()
        ]

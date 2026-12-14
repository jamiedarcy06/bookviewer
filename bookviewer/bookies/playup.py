"""PlayUp (www.playup.com.au) tennis client.

Reference: docs/playup.txt. PlayUp's wagering front-end is served by the
wg-api.nextbet.com.au JSON:API backend, and its read-only endpoints need no
bot-mitigation dance -- a plain `requests.Session` sending nothing but an
Origin/Referer of https://www.playup.com.au gets a normal 200 with full odds
data (same as BetRight/Palmerbet; no Cloudflare gate here).

Everything is JSON:API, so every response splits into a `data` node (or list)
plus a flat `included` array of the related objects it references; the two are
stitched back together by (type, id) -- see `_index`.

Three endpoints, all under wg-api.nextbet.com.au/v1:

  /sports/?include=competitions  -- the sport tree. Tennis is sport id 16; its
      `competitions` relationship lists the tournament ids currently on the
      board. Used only to discover which competition ids to sweep for moneylines.
  /sport_events/?filter[competition_id]=N&filter[status_id]=1,7&page[size]=100
      &include=primary_market_group.markets.selections,participants  -- every
      match in one tournament, each with its Head To Head (moneyline) market
      inlined via the primary market group. One call per tournament builds the
      overview (fetch_tennis_events).
  /sport_events/{id}?include=event_market_groups  -- one match's list of market
      GROUPS (Primary/Top/Set/Match/... markets), names + per-group
      `number_of_active_markets` + `is_primary`, but no prices; and
  /event_market_groups/{groupId}                  -- one group's markets and
      their selections, fully priced. The detail tab (fetch_match_props) lists
      the groups then fetches each one worth fetching: the same market recurs
      across several groups (Head To Head sits in both Primary and Top, etc.),
      so markets are deduped by id, and empty/redundant groups are skipped up
      front from the counts the list call already carries (see
      _groups_worth_fetching -- this is what keeps the per-match fan-out, and
      thus PlayUp's request rate, down). There is no verified whole-board bulk
      props endpoint (markets are reachable ONLY per-group -- event_market_groups
      objects expose no markets relationship to deep-include, and there is no
      markets-by-event route), so the background scanner falls back to base.py's
      one-match-at-a-time sweep.

The match's stable id everywhere in this app is its numeric `sport_events` id;
that's what NormalizedEvent.event_id carries and what fetch_match_props reads
straight back. Prices come from each selection's `d_price` (already decimal);
the sibling `price` field is the integer-scaled form (280 == 2.8) and is unused.
"""
from __future__ import annotations

import logging
import re
import threading
import time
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
)
from ..props import (
    playup_us_align_key,
    rekey_categories,
    MLB_PLAYER_PROP_ALIGN_KEYS,
    PropCategory,
    PropLine,
    PropOutcome,
    label_for,
    mlb_player_over_label,
    n_plus_over_label,
    playup_afl_align_key,
    playup_align_key,
    playup_footy_name_threshold,
    playup_footy_selection_split,
    playup_footy_team_total_subject,
    playup_nba_align_key,
    playup_nfl_align_key,
    playup_nrl_align_key,
)
from ..request_log import RateLimited, instrument_session
from .base import AttemptTally, BookieClient

_log = logging.getLogger(__name__)

BASE = "https://wg-api.nextbet.com.au/v1"
SITE = "https://www.playup.com.au"
TENNIS_SPORT_ID = "16"
# Verified live: sport id 6 is "Baseball", covering 5 competitions (MLB,
# Chinese Taipei Baseball, Korea Baseball, Japan NPB, MLB Futures) --
# filtered down to the "MLB" competition by name, same as tennis's
# per-tournament sweep but restricted to one competition rather than every
# one under the sport (baseball's siblings are genuinely different leagues,
# not just outrights, so unlike tennis they're excluded up front).
BASEBALL_SPORT_ID = "6"
MLB_COMPETITION_NAME = "MLB"
# Head To Head's market `type.id` is NOT shared across sports on this
# backend -- tennis's is 919, baseball's own Head To Head is a completely
# different id (646), verified live against the Atlanta Braves v San Diego
# Padres primary market group. Every other market `type.id` used below
# (647/653/663/670/671) was checked against _PLAYUP_MATCH_TYPE_MAP/
# _PLAYUP_SET_TYPE_MAP's tennis ranges (919-961) too -- no overlap, so
# playup_align_key can key both sports off the same numeric map with zero
# risk of the "same label, different shape" collision string-keyed bookies
# hit (Betright/Tradiebet's "Match Result").
_MLB_HEAD_TO_HEAD_TYPE_ID = 646
_TENNIS_HEAD_TO_HEAD_TYPE_ID = 919
# AFL/NRL, verified live 2026-07-24. Each sport's Head To Head has its own
# type.id (like tennis 919 / baseball 646). Footy is aligned by market NAME,
# not type.id (PlayUp assigns a different type.id per ladder rung -- see
# props.playup_afl_align_key), so only the H2H id is needed here (the moneyline
# path in _to_normalized still keys off it).
AFL_SPORT_ID = "5"
AFL_COMPETITION_NAME = "AFL"
_AFL_HEAD_TO_HEAD_TYPE_ID = 447
NRL_SPORT_ID = "9"
NRL_COMPETITION_NAME = "NRL"
_NRL_HEAD_TO_HEAD_TYPE_ID = 688
# NFL, verified live 2026-07-26 (16 games, full team names). Same footy pattern:
# sport id 4 "American Football", the "NFL" competition (id 1098) under it, and
# a per-sport Head To Head type.id. NFL's H2H id is 364 -- NOT baseball's 646:
# passing 646 returns every side priced None (verified live), because the NFL
# primary market group's Head To Head market carries type.id 364. Markets are
# aligned by NAME (playup_nfl_align_key), like AFL/NRL, since PlayUp assigns a
# distinct type.id per alt rung.
AMERICAN_FOOTBALL_SPORT_ID = "4"
NFL_COMPETITION_NAME = "NFL"
_NFL_HEAD_TO_HEAD_TYPE_ID = 364
# NBA, verified live 2026-11-03: sport id 3 "Basketball", competition "NBA"
# (id 124), Head To Head type.id 272 (Line 310, Total Points Over/Under 311).
BASKETBALL_SPORT_ID = "3"
NBA_COMPETITION_NAME = "NBA"
_NBA_HEAD_TO_HEAD_TYPE_ID = 272
# College (verified live 2026-11-03): competition "NCAA" (6450) under
# Basketball and "NCAAF" (119886) under American Football. Market type ids
# are per SPORT, not per competition: NCAA basketball's Line/Total are the
# NBA's 310/311 (its primary group carries no Head To Head at all right now,
# so its moneyline reads None -- the type-id match can't mistake the Line for
# it), and NCAAF's H2H/Line/Total are the NFL's 364/367/368. Same market
# names, so the NBA/NFL align functions run, re-keyed.
NCAAB_COMPETITION_NAME = "NCAA"
NCAAF_COMPETITION_NAME = "NCAAF"
# NBA/NFL: only the groups that hold the moneyline / line / total ladders
# (verified group names, 2026-11-03). NFL lists ~12 groups per game, most of
# them player props nothing aligns -- fetching them all per game was ~40
# requests a scan pass and drew 429s.
_US_GROUPS = frozenset({"Primary Markets", "Handicap Markets", "Total Markets"})
# The footy align keys whose market is a per-player win-only ladder -- split
# into one single-outcome PropLine per player/threshold in fetch_footy props.
_FOOTY_PLAYER_KEYS = frozenset(
    {
        "afl_player_disposals",
        "afl_player_goals",
        "afl_player_marks",
        "afl_player_tackles",
        "afl_player_kicks",
        "afl_player_handballs",
        "afl_player_fantasy",
        "nrl_player_tries",
        "nrl_player_points",
    }
)
_FOOTY_LINE_KEYS = frozenset({"afl_line", "nrl_line"})
_FOOTY_TEAM_TOTAL_KEYS = frozenset({
    "nrl_team_total_points", "nrl_team_total_tries",
    "nrl_team_first_half_total_points", "nrl_team_second_half_total_points",
    "nrl_team_first_half_total_tries", "nrl_team_second_half_total_tries",
    # US full-game team totals (see props.playup_us_align_key).
    "nba_team_total_points", "nfl_team_total_points", "ncaab_team_total_points", "ncaaf_team_total_points",
})
_FOOTY_ALIGN_FNS = {
    "afl": playup_afl_align_key,
    "nrl": playup_nrl_align_key,
    "nfl": playup_nfl_align_key,
    "nba": playup_nba_align_key,
}
# status 1 = Open (pre-match), 7 = In Play -- both are live, bettable boards.
_OPEN_STATUS = "1,7"

# "San Diego Padres Runs U/O 2.5" -- MLB's per-team total market -- unlike
# every other market handled here, its own selections DON'T self-label the
# team ("Under 2.5 Runs"/"Over 2.5 Runs" only, verified live), so the team
# name has to be pulled off the market's own `name` and reattached. No
# tennis market ever hits _MLB_TEAM_TOTAL_TYPE_ID (653 is unused in the
# tennis map), so this is inert there.
_MLB_TEAM_TOTAL_TYPE_ID = 653
_MLB_TEAM_TOTAL_NAME_RE = re.compile(r"^(.+) Runs U/O [\d.]+$")

# MLB player-prop selection: "Jackson Merrill 1+", "Chris Sale 7+" -- each of
# PlayUp's player-prop markets (_PLAYUP_MLB_PLAYER_PROP_TYPE_MAP in props.py)
# is scoped to ONE player already, but bundles every threshold rung ("1+",
# "2+", "3+") as separate selections on that one market -- these are NOT
# mutually exclusive (a 2-home-run game satisfies both the "1+" and "2+"
# bets), so each becomes its own single-outcome PropLine below rather than
# one shared PropLine, matching mlb_player_over_label's point-per-threshold
# convention every other bookie's equivalent uses.
_MLB_PLAYER_PROP_SELECTION_RE = re.compile(r"^(.+?)\s+(\d+)\+$")

HEADERS = {
    "Accept": "application/json",
    "Accept-Language": "en-US,en;q=0.9",
    "Origin": "https://www.playup.com.au",
    "Referer": "https://www.playup.com.au/",
}

# -- Horse racing (same wg-api.nextbet.com.au JSON:API backend) --------------
# Racing rides the SAME mono backend as the sports feed, but a wholly separate
# resource family (/v1/races, /v1/races/{id}, with runners+prices reached via
# JSON:API includes). Verified live 2026-07-26/27; see docs/playup_racing.txt.
#   * /v1/races -- a ROLLING, time-filtered index of races (no runners, no odds,
#     and -- crucially -- the meeting object carries only {id,name} UNLESS
#     include=meeting is asked, which folds country{code} into each race's
#     attributes.meeting so the AU filter can run on the index without a detail
#     call per overseas race.
#   * /v1/races/{id}?include=selections.prices -- one race's field. The runners
#     are the `selections` (NOT "runners" -- that route 404s; the resource is
#     named `selections`, discovered live), each with its saddlecloth `number`,
#     `barrier`, and a `status` (id 2 == Scratched). Every runner's fixed
#     win/place price is a related `prices` object: product.name "Fixed Price",
#     bet_type.name "Win"/"Place", d_price already decimal. Win vs place is told
#     apart by bet_type NAME (never a product/id constant), the same guard
#     ladbrokes.py uses, so a backend id reshuffle can't swap win for place.
RACING_BASE = "https://wg-api.nextbet.com.au/v1"
# race_type.id -> our canonical race_type. All three AU codes are carried (they
# never cross-match; racing.py). Verified live 2026-07-27: the index's per-race
# `race_type` is {id, name} with 1=Gallop, 2=Greyhound, 3=Harness. All three ids
# are passed as race_type_id filters so the index returns every code.
_RACING_TYPE_BY_ID = {1: THOROUGHBRED, 2: GREYHOUND, 3: HARNESS}
# Domestic only -- the meeting's own country.code (the index also carries the
# overseas night feed: DE/GB/FR/US/... that no AU book prices). "AU" keeps the
# board to the same domestic card the other AU racing books here carry.
RACING_AU_COUNTRIES = frozenset({"AU"})
# The two price identifiers this app models, matched by NAME (see above).
RACING_FIXED_PRODUCT_NAME = "Fixed Price"
RACING_WIN_BET_TYPE = "Win"
RACING_PLACE_BET_TYPE = "Place"
# status.id on a selection: 2 == Scratched (1 == Active). scratched_time is also
# set on a scratched runner -- either is treated as scratched.
_RACING_SCRATCHED_STATUS_ID = 2
# The index is paged; 100/page covers an 18h horizon (~70 gallop races) in one
# or two calls, and this cap bounds the sweep's index calls no matter how wide
# the feed grows.
_RACING_PAGE_SIZE = 100
# A race's own status.id on the /v1/races index (live 2026-10-16): 1 Open,
# 2 Closed (betting shut at the jump), 3 Interim, 5 Paid. The index is fetched
# unfiltered by status -- the API 422s any multi-value status_id filter -- and
# Open + Closed are kept, so a race stays on the board (marked closed) once
# PlayUp shuts it instead of vanishing: that flip is what history's close-lag
# record reads (RaceEvent.book_open).
_RACE_OPEN, _RACE_CLOSED = 1, 2
_RACING_MAX_PAGES = 15
# Prices come from the INDEX route in bulk, not one /v1/races/{id} per race
# (live 2026-10-17). PlayUp rate-limits per route: x-ratelimit-limit is 30/min
# on /v1/races/{id} but 60/min on /v1/races, and the index takes filter[id]=a,b,c
# plus include=selections.prices, returning every listed race's field with the
# same selections/prices objects the detail call does (checked side by side: 21
# runners across two races identical in number/name/win/place/scratched/barrier;
# 25 races in one call, 295 selections and 458 prices, none missing, 2.2MB in
# 1.3s). So a sweep is the index page(s) plus one bulk call per this many due
# races, instead of a detail call each -- the per-race calls were what kept
# 429ing near the jump. A race the bulk reply leaves out still gets its own
# detail call.
_RACING_BULK_BATCH = 25


def _parse_racing_time(value: str | None) -> datetime | None:
    """Parse PlayUp's ISO racing timestamp ("2026-07-27T02:40:00+00:00") to an
    aware UTC datetime, or None when absent/unparseable."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None

# Adaptive request pacing, shared by every PlayupClient of this bookie via a
# name-keyed _Pacer (see `_pacer_for`) -- deliberately NOT per-instance. It caps
# the *rate*; fewer group fetches per match (see _groups_worth_fetching) cut the
# volume. Why shared by name: web/datastore.py builds a SEPARATE client per sport
# (one for tennis, one for MLB -- get_store keeps a DataStore per sport), yet both
# hit the one nextbet per-IP budget they actually share. Pacing each instance
# independently let the two jointly send ~2x the base rate and trip the very limit
# the pacing exists to hold below -- observed live as a wall of post-429 cooldown
# suppressions with the pacer never having slowed either client. Keying the pacer
# by bookie name makes the two coordinate, exactly as request_log's post-429
# cooldown is already keyed by name for the same shared-budget reason.
#
# We don't know nextbet's actual limit, and it isn't a simple fixed rate:
# measured live it 429'd at ~105 req/60s early on, then -- after a spell of heavy
# use -- at under 50 req/60s, i.e. the ceiling TIGHTENS when it's been hit a lot
# (a temporary per-IP penalty) and relaxes again once traffic backs off. Two
# consequences shape this design:
#
#   * Never retry a 429. A retry is just another request against an already-blown
#     budget, and (observed live) it deepens the penalty rather than succeeding
#     -- three straight 429s on the same group, each counting against the IP. So
#     a 429 is skipped by the caller (fetch_match_props log-and-skips the group,
#     which surfaces stale until a later sweep) and instead we slow every FUTURE
#     request.
#   * Adapt the rate rather than guess a constant. The interval starts at 1.0s
#     (60/min), multiplicatively backs OFF on each 429 -- also imposing a global
#     cooldown so the whole client pauses, not just one call -- and decays slowly
#     back toward the base on sustained success, so a penalty spell slows us down
#     and clears itself once it lifts, with no hand-tuned magic number.
#
# The lock is held only across the (short) slot computation and its sleep, never
# across the network call, so request I/O still overlaps as before -- only the
# start times are spaced. PlayUp is still the only book costing more than ~1
# request/match, so this is PlayUp-local, not a scanner-wide knob.
_BASE_REQUEST_INTERVAL_SECONDS = 1.0
_MAX_REQUEST_INTERVAL_SECONDS = 8.0
_BACKOFF_FACTOR = 1.6       # interval *= this on each 429
_DECAY_PER_SUCCESS = 0.995  # interval eases back toward base on each success
_DEFAULT_COOLDOWN_SECONDS = 5.0  # global pause after a 429 with no Retry-After

# Retry-After (or the default cooldown) is capped so one bad response can't
# stall the thread for minutes.
_MAX_RETRY_AFTER_SECONDS = 60.0


def _parse_retry_after(value: str | None) -> float:
    """Retry-After as a float delay. The header is delta-seconds here (nextbet
    doesn't send the HTTP-date form); anything unparseable falls back to the
    default cooldown, and the whole thing is capped by _MAX_RETRY_AFTER_SECONDS."""
    try:
        seconds = float(value) if value is not None else _DEFAULT_COOLDOWN_SECONDS
    except ValueError:
        seconds = _DEFAULT_COOLDOWN_SECONDS
    return max(0.0, min(seconds, _MAX_RETRY_AFTER_SECONDS))


class _Pacer:
    """Adaptive request pacer SHARED by every PlayupClient of one bookie name
    (see the module comment above `_BASE_REQUEST_INTERVAL_SECONDS` and
    `_pacer_for`). Holds the current min spacing between request START times
    (`_interval`, ratcheted by 429s) and the earliest the next request may leave
    (`_next_request_at`, which a 429 also pushes forward to pause the whole
    client). One instance per bookie, so the tennis and MLB clients that share a
    server budget space their requests against a *single* schedule rather than
    two independent ones. The lock is held across the slot computation and its
    sleep -- never across the network call, so request I/O still overlaps; only
    the start times are serialized."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._next_request_at = 0.0
        self._interval = _BASE_REQUEST_INTERVAL_SECONDS

    def pace(self) -> None:
        with self._lock:
            now = time.monotonic()
            wait = self._next_request_at - now
            if wait > 0:
                time.sleep(wait)
                now = time.monotonic()
            self._next_request_at = now + self._interval

    def record_429(self, retry_after: str | None) -> None:
        """Back off after a 429: raise the sustained interval and pause the whole
        client for the cooldown, so it's not just this one request that waits --
        and, because the pacer is shared, the sibling-sport client backs off too."""
        cooldown = _parse_retry_after(retry_after)
        with self._lock:
            self._interval = min(self._interval * _BACKOFF_FACTOR, _MAX_REQUEST_INTERVAL_SECONDS)
            self._next_request_at = max(self._next_request_at, time.monotonic() + cooldown)

    def record_ok(self) -> None:
        """Ease the interval back toward the base on a good response, so a
        transient spike doesn't pin the client slow for the rest of the session."""
        with self._lock:
            self._interval = max(_BASE_REQUEST_INTERVAL_SECONDS, self._interval * _DECAY_PER_SUCCESS)


# One _Pacer per bookie name, created on first use and shared by every
# PlayupClient with that name -- the process-wide coordination point the two
# per-sport clients need (mirrors request_log's name-keyed cooldown dict).
_PACERS: dict[str, _Pacer] = {}
_PACERS_LOCK = threading.Lock()


def _pacer_for(name: str) -> _Pacer:
    with _PACERS_LOCK:
        pacer = _PACERS.get(name)
        if pacer is None:
            pacer = _Pacer()
            _PACERS[name] = pacer
        return pacer


def _index(payload: dict) -> dict[tuple[str, str], dict]:
    """A JSON:API payload's `included` array keyed by (type, id), so a
    relationship reference resolves to its full object in one lookup."""
    return {(obj["type"], obj["id"]): obj for obj in payload.get("included") or []}


def _groups_worth_fetching(group_refs: list[dict], groups_by_id: dict[str, dict]) -> list[str]:
    """Which of an event's market-group ids actually need a fetch, in order.

    The group-list call (`/sport_events/{id}?include=event_market_groups`)
    already hands back each group object carrying `number_of_active_markets`
    and `is_primary` -- for free, in the one request we make anyway -- so we can
    drop two whole classes of wasted `/event_market_groups/{id}` fetch WITHOUT
    losing a single market (verified live across 38 events):

      * empty groups (`number_of_active_markets == 0`): a group with no live
        markets returns nothing priceable. ~1 in 4 events on the board has zero
        active markets in EVERY group (not-yet-open / fully suspended), and the
        Total Game group is empty for about half of them -- previously five, or
        one, wasted fetches per such event.
      * the primary group when any other non-empty group survives: its sole
        market is Head To Head (type 919 == match_winner), which is also carried
        in Top Markets AND is the moneyline fetch_tennis_events already returns
        for the overview. Its `is_primary` flag marks it, so this doesn't depend
        on the "Primary Markets" label. Kept only when it's the last group
        standing, so an event that somehow offers nothing else still yields its
        moneyline row rather than an empty sheet.

    A group we have no object for (shouldn't happen, but a malformed `included`
    would cause it) is fetched rather than silently dropped -- an unknown count
    is not evidence of emptiness. Full-fidelity coverage of every mapped market
    still needs Top+Set+Match+TotalGame; no further group is safe to drop."""
    kept: list[tuple[str, bool]] = []  # (group id, is_primary)
    for ref in group_refs:
        gid = ref["id"]
        attrs = (groups_by_id.get(gid) or {}).get("attributes")
        if attrs is None:  # no object for this ref -- fetch it, don't assume empty
            kept.append((gid, False))
            continue
        if attrs.get("number_of_active_markets") == 0:
            continue
        kept.append((gid, bool(attrs.get("is_primary"))))

    non_primary = [gid for gid, is_primary in kept if not is_primary]
    if non_primary:
        return non_primary
    return [gid for gid, _ in kept]


def _bulk_race_details(payload: dict) -> dict[str, dict]:
    """Split a /v1/races?filter[id]=...&include=meeting,selections.prices reply
    into per-race payloads shaped like /v1/races/{id}?include=selections.prices
    ({"data": race, "included": its selections + their prices}), so
    _to_race_event reads either. A race whose selections or prices don't all
    resolve in `included` is left out -- the caller gives it its own detail
    call -- so a truncated field can never pass as a whole one."""
    objs = {(o.get("type"), o.get("id")): o for o in payload.get("included") or []}
    out: dict[str, dict] = {}
    for race in payload.get("data") or []:
        refs = ((race.get("relationships") or {}).get("selections") or {}).get("data")
        if refs is None:
            continue
        included: list[dict] = []
        complete = True
        for ref in refs:
            sel = objs.get(("selections", ref.get("id")))
            if sel is None:
                complete = False
                break
            included.append(sel)
            for pref in ((sel.get("relationships") or {}).get("prices") or {}).get("data") or []:
                price = objs.get(("prices", pref.get("id")))
                if price is None:
                    complete = False
                    break
                included.append(price)
            if not complete:
                break
        if complete:
            out[str(race.get("id"))] = {"data": race, "included": included}
    return out


def _racing_detail_ttl(to_jump: timedelta) -> float:
    """How long a race's detail is reused before re-fetching: every sweep within
    10 minutes of the jump, every minute within the hour, every 5 minutes
    beyond (see fetch_racing_board)."""
    if to_jump <= timedelta(minutes=10):
        return 0.0
    if to_jump <= timedelta(hours=1):
        return 60.0
    return 300.0


class PlayupClient(BookieClient):
    name = "playup"
    poll_interval_seconds = 15.0

    def __init__(self) -> None:
        self._session = requests.Session()
        # Paced to ~27 req/min (it 429s at ~39/min): a cold start (NBA + NFL stores sweeping every
        # game's groups at once) hit 43 req/60s and drew a 429 park (live,
        # 2026-11-03). Spacing keeps the burst under the limit instead.
        instrument_session(self._session, self.name, min_interval=2.2)
        self._session.headers.update(HEADERS)
        # The adaptive pacer is shared by bookie name (see `_pacer_for` and the
        # module comment above `_BASE_REQUEST_INTERVAL_SECONDS`), so this client
        # and the sibling-sport client space their requests against one schedule.
        self._pacer = _pacer_for(self.name)

    def _get(self, path: str, params: dict | None = None) -> dict:
        # Deliberately no retry on 429 (see the pacing note above): a retry is
        # another request against an already-exceeded budget and only deepens the
        # throttle. Record the outcome to steer the rate -- back off on a 429,
        # ease off on success -- then let raise_for_status surface any error. On a
        # 429 that means fetch_match_props log-and-skips the group, which comes
        # back on a later sweep now running at the lower rate.
        self._pacer.pace()
        response = self._session.get(f"{BASE}{path}", params=params, timeout=20)
        if response.status_code == 429:
            self._pacer.record_429(response.headers.get("Retry-After"))
        else:
            self._pacer.record_ok()
        response.raise_for_status()
        return response.json()

    def _competition_ids(self, sport_id: str, name_filter: str | None = None) -> list[str]:
        """Competition ids currently listed under one sport. With no filter, every
        competition under the sport is returned (tennis: a tournament of pure
        outrights like US Open Futures is still listed here; its events just carry
        no Head To Head and drop out in _to_normalized, so it costs one empty sweep
        rather than needing to be filtered here). With a filter, only the
        competition(s) whose name matches exactly are returned -- baseball's
        siblings under sport 6 (Chinese Taipei Baseball, Korea Baseball, Japan NPB,
        MLB Futures) are genuinely different leagues, not outrights, so they're
        excluded up front rather than swept and dropped."""
        tree = self._get("/sports/", {"include": "competitions"})
        index = _index(tree)
        for sport in tree.get("data") or []:
            if sport.get("id") != sport_id:
                continue
            refs = sport.get("relationships", {}).get("competitions", {}).get("data") or []
            if name_filter is None:
                return [ref["id"] for ref in refs]
            return [
                ref["id"]
                for ref in refs
                if (comp := index.get((ref["type"], ref["id"]))) is not None
                and comp.get("attributes", {}).get("name") == name_filter
            ]
        return []

    def _fetch_events(
        self, competition_ids: list[str], sport: str, head_to_head_type_id: int
    ) -> list[NormalizedEvent]:
        events: list[NormalizedEvent] = []
        seen: set[str] = set()
        for competition_id in competition_ids:
            payload = self._get(
                "/sport_events/",
                {
                    "include": "primary_market_group.markets.selections,participants",
                    "filter[competition_id]": competition_id,
                    "filter[status_id]": _OPEN_STATUS,
                    "page[size]": 100,
                },
            )
            index = _index(payload)
            for event in payload.get("data") or []:
                normalized = _to_normalized(event, index, sport=sport, head_to_head_type_id=head_to_head_type_id)
                if normalized is not None and normalized.event_id not in seen:
                    seen.add(normalized.event_id)
                    events.append(normalized)
        return events

    def fetch_tennis_events(self) -> list[NormalizedEvent]:
        return self._fetch_events(
            self._competition_ids(TENNIS_SPORT_ID), sport="tennis", head_to_head_type_id=_TENNIS_HEAD_TO_HEAD_TYPE_ID
        )

    # -- MLB -----------------------------------------------------------

    def fetch_mlb_events(self) -> list[NormalizedEvent]:
        return self._fetch_events(
            self._competition_ids(BASEBALL_SPORT_ID, MLB_COMPETITION_NAME),
            sport="mlb",
            head_to_head_type_id=_MLB_HEAD_TO_HEAD_TYPE_ID,
        )

    def fetch_mlb_match_props(self, event_id: str) -> list[PropCategory]:
        """PlayUp's per-match endpoints (/sport_events/{id}?include=
        event_market_groups, /event_market_groups/{id}) are addressed purely by
        numeric id, with no sport query param anywhere -- verified live against
        an MLB event id, which returned its baseball markets with no code changes
        at all. fetch_match_props is already sport-agnostic (playup_align_key's
        MLB entries key off market `type.id`, which is never shared with a
        tennis id -- see the module-level comment), so this is a pure delegation,
        same pattern ladbrokes.py uses."""
        return self.fetch_match_props(event_id)

    # -- AFL / NRL -----------------------------------------------------
    # Per-match tier like tennis (no bulk board endpoint). The board fetch reuses
    # the sport-generic _fetch_events (just this sport's competition + H2H
    # type.id); props go through _fetch_footy_match_props, which walks the same
    # market groups but keys markets by NAME (footy ladders have no stable
    # per-kind type.id) and handles the footy outcome shapes.

    def fetch_afl_events(self) -> list[NormalizedEvent]:
        return self._fetch_events(
            self._competition_ids(AFL_SPORT_ID, AFL_COMPETITION_NAME),
            sport="afl",
            head_to_head_type_id=_AFL_HEAD_TO_HEAD_TYPE_ID,
        )

    def fetch_afl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._fetch_footy_match_props(event_id, playup_afl_align_key)

    def fetch_nrl_events(self) -> list[NormalizedEvent]:
        return self._fetch_events(
            self._competition_ids(NRL_SPORT_ID, NRL_COMPETITION_NAME),
            sport="nrl",
            head_to_head_type_id=_NRL_HEAD_TO_HEAD_TYPE_ID,
        )

    def fetch_nrl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._fetch_footy_match_props(event_id, playup_nrl_align_key)

    # -- NFL (American football) -- same footy tier as AFL/NRL. Aligned by market
    # NAME through playup_nfl_align_key: "Head To Head" -> match_winner,
    # "Line"/"Alternate Line" -> nfl_line (per-side signed `line`, handled by the
    # endswith("_line") branch in _footy_market_lines), "Total Points Over/Under"/
    # "Alternate Total Points Over/Under" -> nfl_total_points (Over/Under rebuild).
    # The 3-way "Handicap 3-Way"/"Total Points 3-Way" (tie leg) stay namespaced.
    # No bulk board endpoint, so fetch_nfl_board/all_props inherit base.py's
    # per-match defaults (same as AFL/NRL here).

    def fetch_nba_events(self) -> list[NormalizedEvent]:
        return self._fetch_events(
            self._competition_ids(BASKETBALL_SPORT_ID, NBA_COMPETITION_NAME),
            sport="nba",
            head_to_head_type_id=_NBA_HEAD_TO_HEAD_TYPE_ID,
        )

    def fetch_nba_match_props(self, event_id: str) -> list[PropCategory]:
        return self._fetch_footy_match_props(event_id, lambda n: playup_us_align_key(n, "nba"), _US_GROUPS)

    def fetch_ncaab_events(self) -> list[NormalizedEvent]:
        return self._fetch_events(
            self._competition_ids(BASKETBALL_SPORT_ID, NCAAB_COMPETITION_NAME),
            sport="ncaab",
            head_to_head_type_id=_NBA_HEAD_TO_HEAD_TYPE_ID,
        )

    def fetch_ncaab_match_props(self, event_id: str) -> list[PropCategory]:
        return self._fetch_footy_match_props(event_id, lambda n: playup_us_align_key(n, "ncaab"), _US_GROUPS)

    def fetch_ncaaf_events(self) -> list[NormalizedEvent]:
        return self._fetch_events(
            self._competition_ids(AMERICAN_FOOTBALL_SPORT_ID, NCAAF_COMPETITION_NAME),
            sport="ncaaf",
            head_to_head_type_id=_NFL_HEAD_TO_HEAD_TYPE_ID,
        )

    def fetch_ncaaf_match_props(self, event_id: str) -> list[PropCategory]:
        return self._fetch_footy_match_props(event_id, lambda n: playup_us_align_key(n, "ncaaf"), _US_GROUPS)

    def fetch_nfl_events(self) -> list[NormalizedEvent]:
        return self._fetch_events(
            self._competition_ids(AMERICAN_FOOTBALL_SPORT_ID, NFL_COMPETITION_NAME),
            sport="nfl",
            head_to_head_type_id=_NFL_HEAD_TO_HEAD_TYPE_ID,
        )

    def fetch_nfl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._fetch_footy_match_props(event_id, lambda n: playup_us_align_key(n, "nfl"), _US_GROUPS)

    # -- Horse racing ------------------------------------------------------

    def race_url(self, race: RaceEvent) -> str | None:
        """https://www.nextbet.com.au/betting/racing/{gallop|harness|greyhound}/{venue-slug}/race-{n}/{raceId}
        -- on NextBet, PlayUp's sister site (same platform, the same race ids
        and paths as playup.com.au; the user bets there). Verified live
        2026-10-16 for all three codes on both sites."""
        code = {THOROUGHBRED: "gallop", HARNESS: "harness", GREYHOUND: "greyhound"}.get(race.race_type)
        if code is None:
            return None
        return (
            f"https://www.nextbet.com.au/betting/racing/{code}/{url_slug(race.venue)}"
            f"/race-{race.race_number}/{race.event_id}"
        )

    def fetch_racing_board(self) -> list[RaceEvent]:
        """The soonest AU races across all three codes (thoroughbred, harness, greyhound) (up to RACING_MAX_RACES, within
        RACING_BOARD_HORIZON) with their full fields and decimal fixed win/place
        odds.

        The /v1/races index is a ROLLING, time-filtered feed (not date-keyed),
        so it's horizon-filtered directly: one paged index call per
        _RACING_PAGE_SIZE races (include=meeting, so each race carries its
        meeting's country for the AU filter -- no price fetch wasted on the
        overseas night card), filtered to the three codes (race_type_id), AU (the
        meeting's country.code), and not-yet-jumped within the horizon. The
        surviving races due a refresh are then priced in bulk -- one
        /v1/races?filter[id]=...&include=meeting,selections.prices call per
        _RACING_BULK_BATCH -- for their runners' saddlecloth numbers/barriers/
        scratchings and fixed win/place prices (the per-race
        /v1/races/{id}?include=selections.prices call is only the fallback).

        A page or a single race whose fetch fails is skipped rather than aborting
        the sweep -- one bad race drops to the same safe "no price from this book"
        state as a race PlayUp simply isn't pricing. See docs/playup_racing.txt."""
        now = datetime.now(timezone.utc)
        frm = now - RACING_JUMP_GRACE
        to = now + RACING_BOARD_HORIZON

        candidates: list[tuple[datetime, str, str]] = []  # (start, race_id, race_type)
        closed: set[str] = set()  # candidates PlayUp has shut (status Closed)
        listed: dict[str, float] = {}  # race id -> when its index page landed
        seen: set[str] = set()
        for page in range(1, _RACING_MAX_PAGES + 1):
            try:
                payload = self._get(
                    "/races",
                    {
                        "filter[has_fixed_prices]": 1,
                        "filter[is_future]": 0,
                        "filter[race_type_id][0]": 1,  # Gallop / thoroughbred
                        "filter[race_type_id][1]": 2,  # Greyhound
                        "filter[race_type_id][2]": 3,  # Harness
                        "sort": "start_time",
                        "page[size]": _RACING_PAGE_SIZE,
                        "page[number]": page,
                        "filter[start_time][from]": frm.replace(microsecond=0).isoformat(),
                        "filter[start_time][to]": to.replace(microsecond=0).isoformat(),
                        "include": "meeting",
                    },
                )
            except Exception:  # noqa: BLE001 -- a bad index page must not sink the sweep
                break
            data = payload.get("data") or []
            if not data:
                break
            listed_at = time.time()  # this page's race statuses are as of now
            for race in data:
                attrs = race.get("attributes") or {}
                meeting = attrs.get("meeting") or {}
                if (meeting.get("country") or {}).get("code") not in RACING_AU_COUNTRIES:
                    continue
                race_type = _RACING_TYPE_BY_ID.get((attrs.get("race_type") or {}).get("id"))
                if race_type is None:
                    continue  # not one of the three AU codes we carry
                status = (attrs.get("status") or {}).get("id")
                if status not in (_RACE_OPEN, _RACE_CLOSED):
                    continue  # interim / paid / abandoned
                start = _parse_racing_time(attrs.get("start_time"))
                if start is None or not (frm <= start <= to):
                    continue
                rid = str(race.get("id"))
                if rid in seen:
                    continue
                seen.add(rid)
                candidates.append((start, rid, race_type))
                listed[rid] = listed_at
                if status == _RACE_CLOSED:
                    closed.add(rid)
            pagination = (payload.get("meta") or {}).get("pagination") or {}
            if page >= pagination.get("total_pages", page):
                break

        candidates.sort(key=lambda sr: sr[0])
        # The cap counts open races only -- a just-closed one mustn't crowd an
        # upcoming race off the board.
        candidates = [c for c in candidates if c[1] in closed] + [
            c for c in candidates if c[1] not in closed
        ][:RACING_MAX_RACES]
        by_rid: dict[str, RaceEvent] = {}
        tally = AttemptTally()
        cache = self.__dict__.setdefault("_racing_detail_cache", {})
        wanted = {rid for _s, rid, _t in candidates}
        for rid in list(cache):
            if rid not in wanted:
                del cache[rid]
        due: list[tuple[str, str]] = []  # (race_id, race_type) needing fresh prices
        for start, rid, race_type in candidates:
            if rid in closed:
                # Shut: no price fetch -- its last open card stands, marked
                # closed. Never seen open this run -> nothing to show.
                cached = cache.get(rid)
                if cached is not None and cached[1] is not None:
                    by_rid[rid] = replace(cached[1], book_open=False, book_status="Closed", book_status_at=listed[rid])
                continue
            # Far-out races -- whose prices barely move -- reuse their last card
            # for a while (_racing_detail_ttl), so the bulk calls stay small and
            # the request budget goes to the races near the jump.
            cached = cache.get(rid)
            if cached is not None and time.monotonic() - cached[0] < _racing_detail_ttl(start - now):
                if cached[1] is not None:
                    by_rid[rid] = replace(cached[1], book_status_at=listed[rid])
                continue
            due.append((rid, race_type))
        # One bulk index call per _RACING_BULK_BATCH due races (the 60/min
        # route, not the 30/min detail route -- see the constant). A race a
        # successful reply leaves out (or returns incomplete) gets its own
        # detail call; a race whose bulk call FAILED is just skipped this sweep,
        # like a failed detail call was -- falling back to one detail call each
        # would turn one 429 into a burst against the tighter budget.
        details: dict[str, dict] = {}
        failed: set[str] = set()
        for i in range(0, len(due), _RACING_BULK_BATCH):
            batch = [rid for rid, _t in due[i : i + _RACING_BULK_BATCH]]
            tally.attempt()
            try:
                payload = self._get(
                    "/races",
                    {
                        "filter[id]": ",".join(batch),
                        "include": "meeting,selections.prices",
                        "page[size]": _RACING_PAGE_SIZE,
                    },
                )
            except Exception as exc:  # noqa: BLE001 -- one batch must not sink the sweep
                tally.fail(exc)
                failed.update(batch)
                continue
            details.update(_bulk_race_details(payload))
        for rid, race_type in due:
            if rid in failed:
                continue
            detail = details.get(rid)
            if detail is None:
                tally.attempt()
                try:
                    detail = self._get(f"/races/{rid}", {"include": "selections.prices"})
                except Exception as exc:  # noqa: BLE001 -- one race must not sink the sweep
                    tally.fail(exc)
                    continue
            event = _to_race_event(detail, race_type)
            if event is not None:
                event = replace(event, book_open=True, book_status="Open", book_status_at=listed[rid])
            cache[rid] = (time.monotonic(), event)
            if event is not None:
                by_rid[rid] = event
        tally.raise_if_all_failed("racing race card")
        # Candidate order (closed first, then soonest), as before, so an
        # unchanged board compares equal sweep to sweep.
        return [by_rid[rid] for _s, rid, _t in candidates if rid in by_rid]

    def _fetch_footy_match_props(
        self, event_id: str, align_fn, wanted_groups: frozenset[str] | None = None
    ) -> list[PropCategory]:
        """All markets for one footy match, same group-walk (and the same
        RateLimited/skip-a-dead-group handling) as fetch_match_props, but keyed
        by market NAME through `align_fn` and routing the four footy outcome
        shapes: the Line selections are each signed by their own `line` field,
        the totals rebuild the Over/Under line (reattaching the team for
        per-team totals), and the two win-only player shapes split per player."""
        detail = self._get(f"/sport_events/{event_id}", {"include": "event_market_groups"})
        data = detail.get("data", {})

        group_refs = data.get("relationships", {}).get("event_market_groups", {}).get("data") or []
        groups_by_id = {
            obj["id"]: obj
            for obj in detail.get("included") or []
            if obj.get("type") == "event_market_groups"
        }

        lines_by_key: dict[str, list[PropLine]] = {}
        fallback_labels: dict[str, str] = {}
        seen_markets: set[str] = set()
        for group_id in _groups_worth_fetching(group_refs, groups_by_id):
            if wanted_groups is not None and (
                (groups_by_id.get(group_id) or {}).get("attributes", {}).get("name") not in wanted_groups
            ):
                continue
            try:
                group = self._get(f"/event_market_groups/{group_id}")
            except RateLimited:
                raise  # whole client parked -- omit the event, keep its cached data (see fetch_match_props)
            except Exception as exc:  # noqa: BLE001 -- one dead group must not lose the sheet
                _log.warning(
                    "playup: footy event %s group %s failed, skipping (%s: %s)",
                    event_id, group_id, type(exc).__name__, exc,
                )
                continue
            index = _index(group)
            market_refs = (
                group.get("data", {}).get("relationships", {}).get("markets", {}).get("data") or []
            )
            for market_ref in market_refs:
                if market_ref["id"] in seen_markets:
                    continue
                market = index.get(("markets", market_ref["id"]))
                if market is None:
                    continue
                seen_markets.add(market_ref["id"])
                attrs = market["attributes"]
                name = attrs.get("name") or ""
                align_key = align_fn(name)
                line = attrs.get("line")
                selections = [
                    sel
                    for sel_ref in market.get("relationships", {}).get("selections", {}).get("data") or []
                    if (sel := index.get(("selections", sel_ref["id"]))) is not None
                ]
                new_lines = _footy_market_lines(align_key, name, line, selections)
                if not new_lines:
                    continue
                fallback_labels.setdefault(align_key, name or align_key)
                lines_by_key.setdefault(align_key, []).extend(new_lines)

        return [
            PropCategory(
                align_key=align_key,
                label=label_for(align_key, fallback=fallback_labels[align_key]),
                lines=lines,
            )
            for align_key, lines in lines_by_key.items()
        ]

    def fetch_match_props(self, event_id: str) -> list[PropCategory]:
        """All markets for one match: list its market groups, then fetch each
        group's markets+selections. A market recurs across groups (Head To Head
        is in both Primary and Top, Total Sets in both Set and Match), so it's
        kept only the first time its id is seen. A failing single group is
        skipped rather than losing the whole sheet.

        That resilience has a blind spot: not every market is duplicated
        across groups. Verified live against the "Match Markets" group (typeId
        125) -- it's the ONLY group carrying Set Exacta (959), plus most of the
        per-player propositions (955/957/958/960/961); a transient failure
        fetching just that one group drops all of them from this call's result
        with nothing to say so, while Head To Head/Total Sets/Set Winner/Set
        Correct Score survive because they're also listed in Primary/Top/Set.
        The caller (web/datastore.py's merge_detail_props) can't tell
        "genuinely withdrawn" from "one group blipped this
        poll" from the return value alone, so it doesn't try -- it never prunes
        a previously-cached category just because this fetch omitted it, and
        shows it stale (greyed, aged) until either it comes back or enough
        polls pass that it's dropped for real. See the docstrings there.

        Group failures are logged (not just swallowed) so a real pattern --
        a consistently-dead group id, DNS/TLS blips -- shows up in the app's
        logs instead of vanishing silently. The ONE failure not logged per group
        is our own post-429 cooldown (request_log.RateLimited): once any group
        raises it the whole client is parked, so every remaining group would be
        short-circuited too. Plodding through them would burn a pacing sleep each
        and re-log a park request_log already announced once -- and, worse, return
        a partial/empty sheet that the scanner would store OVER this match's good
        cached markets. So RateLimited is re-raised, not skipped: the whole fetch
        fails, the caller OMITS this event (base.fetch_all_props `continue`s; the
        detail tab shows stale), and its previous data stands -- exactly the
        "keeps the previous counts" contract in base.py's fetch_all_props.

        Only the groups _groups_worth_fetching keeps are actually fetched: empty
        groups and the redundant primary group are dropped up front using the
        `number_of_active_markets`/`is_primary` the list call already returned,
        so a match costs far fewer `/event_market_groups` requests (the fan-out
        that was rate-limiting PlayUp) with no loss of markets. See that helper."""
        detail = self._get(f"/sport_events/{event_id}", {"include": "event_market_groups"})
        group_refs = (
            detail.get("data", {})
            .get("relationships", {})
            .get("event_market_groups", {})
            .get("data")
            or []
        )
        groups_by_id = {
            obj["id"]: obj
            for obj in detail.get("included") or []
            if obj.get("type") == "event_market_groups"
        }

        lines_by_key: dict[str, list[PropLine]] = {}
        fallback_labels: dict[str, str] = {}
        seen_markets: set[str] = set()
        for group_id in _groups_worth_fetching(group_refs, groups_by_id):
            try:
                group = self._get(f"/event_market_groups/{group_id}")
            except RateLimited:
                # Whole client parked (a 429 here or in the sibling-sport client,
                # which shares the cooldown). Abort the event rather than skip the
                # group -- see the docstring. Propagating omits it, preserving its
                # cached markets, instead of overwriting them with a partial sheet.
                raise
            except Exception as exc:  # noqa: BLE001 -- one dead group must not lose the sheet
                _log.warning(
                    "playup: event %s group %s failed, skipping (%s: %s)",
                    event_id, group_id, type(exc).__name__, exc,
                )
                continue
            index = _index(group)
            market_refs = (
                group.get("data", {}).get("relationships", {}).get("markets", {}).get("data") or []
            )
            for market_ref in market_refs:
                if market_ref["id"] in seen_markets:
                    continue
                market = index.get(("markets", market_ref["id"]))
                if market is None:
                    continue
                seen_markets.add(market_ref["id"])
                attrs = market["attributes"]
                type_id = attrs["type"]["id"]
                market_name = attrs.get("name") or ""
                align_key = playup_align_key(type_id, market_name)
                line = attrs.get("line")
                team_prefix = None
                if type_id == _MLB_TEAM_TOTAL_TYPE_ID:
                    if name_match := _MLB_TEAM_TOTAL_NAME_RE.match(market_name):
                        team_prefix = name_match.group(1)

                if align_key in MLB_PLAYER_PROP_ALIGN_KEYS:
                    for sel_ref in market.get("relationships", {}).get("selections", {}).get("data") or []:
                        sel = index.get(("selections", sel_ref["id"]))
                        if sel is None:
                            continue
                        outcome = _to_outcome(sel, line)
                        if outcome is None:
                            continue
                        match = _MLB_PLAYER_PROP_SELECTION_RE.match(outcome.label)
                        if match is None:
                            continue  # can't identify the player/threshold -- drop rather than guess
                        player, threshold = match.group(1), int(match.group(2))
                        label = mlb_player_over_label(player, threshold)
                        fallback_labels.setdefault(align_key, attrs.get("name") or align_key)
                        lines_by_key.setdefault(align_key, []).append(
                            PropLine(outcomes=[PropOutcome(label=label, price=outcome.price)])
                        )
                    continue

                outcomes = [
                    outcome
                    for sel_ref in market.get("relationships", {}).get("selections", {}).get("data") or []
                    if (sel := index.get(("selections", sel_ref["id"]))) is not None
                    and (outcome := _to_outcome(sel, line, team_prefix)) is not None
                ]
                if not outcomes:
                    continue
                fallback_labels.setdefault(align_key, attrs.get("name") or align_key)
                lines_by_key.setdefault(align_key, []).append(PropLine(outcomes=outcomes))

        return [
            PropCategory(
                align_key=align_key,
                label=label_for(align_key, fallback=fallback_labels[align_key]),
                lines=lines,
            )
            for align_key, lines in lines_by_key.items()
        ]


def _footy_line_value(raw) -> float | None:
    """A footy Line selection's own signed handicap (`line`), which PlayUp
    quotes as a string ("1.5"/"-1.5") -- each side already carries its own
    sign, so no home/away resolution is needed."""
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


_TRAILING_SIGNED_RE = re.compile(r"\s+[+-]?\d+(?:\.\d+)?$")


def _footy_market_lines(align_key: str, name: str, line, selections: list[dict]) -> list[PropLine]:
    """The PropLines for one footy market, per its align key's outcome shape:
      * Line: bare team-name selections, each signed by its OWN `line` field
        ("Melbourne Demons" + "1.5" -> "Melbourne Demons +1.5").
      * player win-only: one single-outcome PropLine per player -- threshold
        from the market NAME (bare-player selections) or from the SELECTION
        ("{Player} 15+ Kicks") when the name carries none.
      * per-team total: bare Over/Under with the team reattached.
      * everything else (whole-game / half totals): bare Over/Under rebuilt off
        the market line."""
    # Any point-spread handicap (whole-match "Match Line" and the per-half
    # "1st/2nd Half Line") signs each bare team selection by its OWN `line`
    # field -- verified live the half lines carry it too. Each market is one
    # line value; a book that lists several becomes several 2-leg PropLines.
    if align_key.endswith("_line"):
        outcomes: list[PropOutcome] = []
        for sel in selections:
            attrs = sel.get("attributes", {})
            price = attrs.get("d_price")
            if attrs.get("tradable") is False or not _is_priced(price):
                continue
            team = attrs.get("name") or ""
            signed = _footy_line_value(attrs.get("line"))
            # Alternate-line selections already spell their line ("Jacksonville
            # Jaguars -26.5"); strip it so the `line` field is the one source
            # and the label isn't "... -26.5 -26.5" (caught live, NFL 2026-11-03).
            team = _TRAILING_SIGNED_RE.sub("", team).strip() if signed is not None else team
            label = f"{team} {signed:+g}" if signed is not None else team
            outcomes.append(PropOutcome(label=label, price=price))
        return [PropLine(outcomes=outcomes)] if outcomes else []

    if align_key in _FOOTY_PLAYER_KEYS:
        name_threshold = playup_footy_name_threshold(name)
        lines: list[PropLine] = []
        for sel in selections:
            outcome = _to_outcome(sel, line)
            if outcome is None:
                continue
            if name_threshold is not None:  # bare-player selection, threshold in the market name
                player, threshold = outcome.label, name_threshold
            else:  # threshold in the selection ("Nathan Fyfe 15+ Kicks")
                parsed = playup_footy_selection_split(outcome.label)
                if parsed is None:
                    continue  # can't identify the player/threshold -- drop rather than guess
                player, threshold = parsed
            lines.append(PropLine(outcomes=[PropOutcome(label=n_plus_over_label(player, threshold), price=outcome.price)]))
        return lines

    team_prefix = playup_footy_team_total_subject(name) if align_key in _FOOTY_TEAM_TOTAL_KEYS else None
    outcomes = [
        outcome
        for sel in selections
        if (outcome := _to_outcome(sel, line, team_prefix)) is not None
    ]
    return [PropLine(outcomes=outcomes)] if outcomes else []


def _is_priced(price) -> bool:
    """A real back price is always > 1.0; a suspended/blank selection comes
    through as 0, None or 1.0 and must not be treated as odds."""
    return isinstance(price, (int, float)) and price > 1.0


def _selection_label(name: str, line) -> str:
    """PlayUp quotes its Over/Under totals with the line on the market and a
    selection name that spells the side out inconsistently -- "Over 2.5" for
    Total Sets but "Under 9.5 Games" for a set's Total Games, and MLB's per-
    team total "Under 2.5 Runs" for a whole-game total. Rebuild the bare
    canonical "Over 9.5"/"Under 9.5" form (line off the market) so it clusters
    with every other bookie's totals; every non-O/U selection (player names,
    scorelines like "Ruggeri 2-1") is already self-describing and passes
    straight through."""
    lowered = name.strip().lower()
    if isinstance(line, (int, float)):
        if lowered.startswith("over"):
            return f"Over {line:g}"
        if lowered.startswith("under"):
            return f"Under {line:g}"
    return name


def _to_outcome(selection: dict, line, team_prefix: str | None = None) -> PropOutcome | None:
    """`team_prefix` reattaches the team name MLB's per-team total market
    (_MLB_TEAM_TOTAL_TYPE_ID) leaves off its own selections -- see the
    module-level comment on _MLB_TEAM_TOTAL_NAME_RE. None for every other
    market, whose selections already self-describe."""
    attrs = selection.get("attributes", {})
    price = attrs.get("d_price")
    if attrs.get("tradable") is False or not _is_priced(price):
        return None
    name = attrs.get("name") or ""
    if team_prefix and name.lower().startswith(team_prefix.lower() + " "):
        # NFL/NCAAF team totals spell the team in the selection too ("Baltimore
        # Ravens Over 16.5" under "Baltimore Ravens Total Points O/U"); strip it
        # so the canonical "Over 16.5" is rebuilt and the team prefixed once.
        name = name[len(team_prefix) + 1:]
    label = _selection_label(name, line)
    if team_prefix:
        label = f"{team_prefix} {label}"
    return PropOutcome(label=label, price=price)


def _to_normalized(
    event: dict,
    index: dict[tuple[str, str], dict],
    sport: str = "tennis",
    head_to_head_type_id: int = _TENNIS_HEAD_TO_HEAD_TYPE_ID,
) -> NormalizedEvent | None:
    """One sport_events entry -> a moneyline NormalizedEvent, or None if it has
    no priceable Head To Head market (an outright/futures event carries no
    home/away pair). Home/away are read from the event's `participants`
    (is_home), and each side's price from the Head To Head selection carrying
    that participant's id -- so a name that itself contains " v " can't break a
    " v " split, and the sides always line up with the "{home} v {away}" name.

    `head_to_head_type_id` is the moneyline market's `type.id` for this sport --
    NOT shared across sports on this backend (tennis 919, baseball 646), so a
    caller building an MLB event must pass baseball's id or every side would
    come back with no price at all."""
    attrs = event["attributes"]
    participants = attrs.get("participants") or []
    home = next((p for p in participants if p.get("is_home")), None)
    away = next((p for p in participants if not p.get("is_home")), None)
    if home is None or away is None:
        return None

    primary = event.get("relationships", {}).get("primary_market_group", {}).get("data")
    if primary is None:
        return None
    group = index.get((primary["type"], primary["id"]))
    if group is None:
        return None

    price_by_participant: dict[int, float] = {}
    for market_ref in group.get("relationships", {}).get("markets", {}).get("data") or []:
        market = index.get(("markets", market_ref["id"]))
        if market is None or market["attributes"]["type"]["id"] != head_to_head_type_id:
            continue
        for sel_ref in market.get("relationships", {}).get("selections", {}).get("data") or []:
            sel = index.get(("selections", sel_ref["id"]))
            if sel is None:
                continue
            sel_attrs = sel["attributes"]
            if sel_attrs.get("tradable") is not False and _is_priced(sel_attrs.get("d_price")):
                price_by_participant[sel_attrs.get("participant_id")] = sel_attrs["d_price"]

    start_time = datetime.fromisoformat(attrs["start_time"].replace("Z", "+00:00"))
    default_competition = {"mlb": "MLB", "afl": "AFL", "nrl": "NRL", "nfl": "NFL"}.get(sport, "Tennis")
    return NormalizedEvent(
        bookie="playup",
        event_id=str(event["id"]),
        sport=sport,
        competition=(attrs.get("competition") or {}).get("name") or default_competition,
        start_time=start_time,
        side_a=home.get("name") or "",
        side_b=away.get("name") or "",
        odds_a=price_by_participant.get(home.get("id")),
        odds_b=price_by_participant.get(away.get("id")),
        is_live=start_time <= datetime.now(timezone.utc),
    )


def _race_fixed_prices(selection: dict, prices_by_id: dict[str, dict]) -> tuple[float | None, float | None]:
    """`(win, place)` decimal fixed prices for one selection, resolved through
    its `prices` relationship. Only the "Fixed Price" product is read, and win
    vs place is told apart by bet_type NAME -- never a product/id constant -- so
    a backend id reshuffle can't silently swap them. A price of decimal <= 1
    (suspended/absent) is treated as no price."""
    win = place = None
    for ref in (selection.get("relationships", {}).get("prices", {}).get("data") or []):
        price = prices_by_id.get(ref.get("id"))
        if price is None:
            continue
        if (price.get("product") or {}).get("name") != RACING_FIXED_PRODUCT_NAME:
            continue
        decimal = price.get("d_price")
        value = float(decimal) if isinstance(decimal, (int, float)) and decimal > 1 else None
        bet_type = (price.get("bet_type") or {}).get("name")
        if bet_type == RACING_WIN_BET_TYPE:
            win = value
        elif bet_type == RACING_PLACE_BET_TYPE:
            place = value
    return win, place


def _to_race_event(detail: dict, race_type: str) -> RaceEvent | None:
    """Build a RaceEvent of `race_type` from a
    /v1/races/{id}?include=selections.prices payload. None when the race carries
    no usable field. A selection with no saddlecloth `number` is dropped (never
    invented -- it's the cross-bookie key)."""
    data = detail.get("data") or {}
    attrs = data.get("attributes") or {}
    meeting = attrs.get("meeting") or {}
    start = _parse_racing_time(attrs.get("start_time"))
    race_number = attrs.get("race_number")
    if start is None or race_number is None:
        return None

    included = detail.get("included") or []
    prices_by_id = {o["id"]: o.get("attributes") or {} for o in included if o.get("type") == "prices"}

    runners: list[RaceRunner] = []
    for obj in included:
        if obj.get("type") != "selections":
            continue
        sel = obj.get("attributes") or {}
        number = sel.get("number")
        if number is None:
            continue
        win, place = _race_fixed_prices(obj, prices_by_id)
        scratched = (sel.get("status") or {}).get("id") == _RACING_SCRATCHED_STATUS_ID or bool(
            sel.get("scratched_time")
        )
        barrier = sel.get("barrier")
        runners.append(
            RaceRunner(
                number=int(number),
                name=sel.get("name") or "",
                win_odds=win,
                place_odds=place,
                scratched=scratched,
                barrier=int(barrier) if isinstance(barrier, int) and barrier > 0 else None,
            )
        )
    if not runners:
        return None

    venue = meeting.get("name") or ""
    return RaceEvent(
        bookie="playup",
        event_id=str(data.get("id")),
        race_type=race_type,
        venue=venue,
        race_number=int(race_number),
        start_time=start,
        runners=tuple(runners),
        country=(meeting.get("country") or {}).get("code"),
        meeting_name=venue,
    )

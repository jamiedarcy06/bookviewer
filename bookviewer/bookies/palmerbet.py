"""Palmerbet (fixture.palmerbet.online) tennis client.

Reference: docs/palmerbet.txt. The read-only fixture API returns full odds data
(the live prices ride a separate SignalR hub the app also opens, but the REST
fixture endpoints below already carry current prices, which is all this poller
needs). Every call takes `?sportType=tennis&channel=website`.

fixture.palmerbet.online sits behind Cloudflare, whose rate limit is enforced
PER `__cf_bm` bot-management cookie (the token its responses hand back), NOT per
source IP -- and once a token trips the limit that token is banned for HOURS:
every request carrying it gets an instant 429 with a multi-hour Retry-After,
however slowly they're spaced out. Verified live (this was the whole diagnosis):
with one session's token sitting 429'd, a brand-new session -- fresh token, same
IP, same moment -- got a clean 200 on its very first request; request SHAPE made
no difference (an "API"-looking XHR and a browser-navigation-looking request both
200'd on a fresh token and both 429'd on a burned one). A real browser never
notices this because a human makes a handful of requests per token and its
__cf_bm turns over on its own ~30-min TTL; the old client here pinned ONE session
forever, burned its token at the ~50 req/60s four sports sweeping every 15s add
up to, and then -- because the post-429 cooldown re-probed that SAME burned token
-- held itself banned for the token's full multi-hour penalty instead of ~one
poll interval. So two things shape this client:

  * We rotate the token, but reactively. A session is dropped the instant it
    sees a 429 (its token/connection is now poison -- the next call builds a
    fresh one, served immediately); that on-429 drop is what actually breaks a
    ban. A modest proactive cap (_MAX_REQUESTS_PER_TOKEN) also retires a token
    after a while so nothing is pinned forever, but it's deliberately NOT tiny:
    a browser reuses one connection for everything, so churning a new TLS
    connection every couple of requests is itself bot-like. The dominant lever
    is not rotation at all but keeping our REQUEST RATE low enough (the pacer
    below, plus not sweeping sports nobody's viewing) that we never heat a path
    up in the first place -- the limit is a rate limit, and we are ~100x a
    browser's volume if left unchecked.
  * curl_cffi browser TLS/HTTP2 impersonation + an explicit current Firefox
    User-Agent (the same technique tab.py/crownbet.py/betr.py use for their
    Akamai/Cloudflare fronts), so at the volume we do poll we're scored like the
    browser rather than an obvious `python-requests` bot -- necessary hygiene,
    but NOT what fixes the 429 on its own (a burned token 429s a firefox-
    impersonated request just the same).

Three tiers, all under fixture.palmerbet.online:

  /fixtures/sports/{TENNIS_SPORT_ID}/matches?pageSize=100  -- the whole tennis
      board, one page at a time (a `nextPage` cursor link walks the rest). Each
      match inlines its moneyline (homeTeam.win / awayTeam.win) plus a couple of
      `additionalMarkets` (Games Handicap, Total Games) *with* outcomes and
      prices. This one paged sweep builds both the overview (fetch_tennis_events,
      moneyline only) and the background scanner's whole-board props
      (fetch_all_props, moneyline + those two whole-match ladders) -- the
      arb-verified whole-match markets, in ~4 requests for the entire board.
  /fixtures/sports/matches/{eventId}/markets?pageSize=1000 -- one match's full
      market list, but metadata only: every market's outcomes (and their prices)
      live behind a separate per-market call. So the detail tab (fetch_match_props)
      is a list call followed by one price call per market -- the only source of
      the set-level and scoreline markets, fetched concurrently to stay snappy.
  /fixtures/sports/markets/{marketId}                      -- one market's
      outcomes, each price at prices[].priceSnapshot.current.

The match's stable id everywhere is its `eventId` (a UUID); that's what
NormalizedEvent.event_id carries and what fetch_match_props reads straight back.
"""
from __future__ import annotations

import re
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from curl_cffi import requests as curl_requests

from ..models import NormalizedEvent, RaceEvent, RaceRunner
from ..racing import (
    RACING_BOARD_HORIZON,
    RACING_JUMP_GRACE,
    RACING_MAX_RACES,
    board_dates,
)
from ..props import (
    PALMERBET_FOOTY_NPLUS_KEYS,
    PropCategory,
    PropLine,
    PropOutcome,
    label_for,
    mlb_player_over_label,
    n_plus_over_label,
    palmerbet_afl_align_key,
    palmerbet_align_key,
    palmerbet_footy_nplus_threshold,
    palmerbet_footy_team_total_subject,
    palmerbet_mlb_player_prop,
    palmerbet_nba_align_key,
    palmerbet_nfl_align_key,
    palmerbet_nrl_align_key,
    palmerbet_nrl_points_outcome,
)
from ..request_log import instrument_session
from .base import AttemptTally, BookieClient

BASE = "https://fixture.palmerbet.online"
SITE = "https://www.palmerbet.com"
# The tennis sport root; its /matches endpoint is the whole tennis board.
TENNIS_SPORT_ID = "9d6bbedd-0b09-4031-9884-e264499a2aa5"
_COMMON_PARAMS = {"sportType": "tennis", "channel": "website"}
# Horse racing lives on a WHOLLY SEPARATE path family from the sports fixture
# API above (/fixtures/racing/..., not /fixtures/sports/...) -- verified live
# and reverse-engineered from the site's own racing service (see
# docs/palmerbet_racing.txt). Racing calls carry only ?channel=website (NO
# sportType -- that param is a sports-only gate). The date-keyed meetings
# listing carries the card but NO runner odds; each race's win/place prices come
# from its own {race-href}/markets call, so a board sweep is one call per race
# and is bounded to the soonest RACING_MAX_RACES within RACING_BOARD_HORIZON
# (shared in racing.py), exactly like tab.py/sportsbet.py.
_RACING_BASE = "/fixtures/racing"
_RACING_PARAMS = {"channel": "website"}
# The RaceEventType enum value for thoroughbred (galloping) racing -- the site's
# own values are "HorseRacing"/"HarnessRacing"/"GreyhoundRacing". Only
# thoroughbred is carried (racing codes never cross-match; see racing.py).
_RACING_THOROUGHBRED = "HorseRacing"
# meeting.country for the domestic (Australian) card -- restrict to it so the
# board is the AU meetings the other AU books also price, not the full
# international feed (Munich/Istanbul/etc. carry no local book prices to arb).
_RACING_AU_COUNTRY = "AU"
# The price jurisdiction: Palmerbet quotes a separate current price per state
# (NSW/VIC/QLD) on each outcome; NSW is chosen to match the app's NSW vantage
# everywhere else (tab.py's jurisdiction=NSW, Betfair's NSW commission). A
# runner missing an NSW price yields None -- never silently substituting another
# state's price, which could differ and fabricate an arb.
_RACING_PRICE_STATE = "NSW"
# Verified live: GET /fixtures/sports (no id) lists every sport root by id;
# Baseball is this one. Covers every baseball league Palmerbet carries
# (MLB, NPB, KBO, Taiwan Baseball League) -- filtered to the "MLB" event
# group in each match's `paths` breadcrumb.
BASEBALL_SPORT_ID = "b9a61a6f-4cc3-400a-8495-ccee7c7d7779"
MLB_TOURNAMENT_NAME = "MLB"
_MLB_COMMON_PARAMS = {"sportType": "baseball", "channel": "website"}
# AFL/NRL sport roots, verified live 2026-07-24. Each sportType root carries
# several leagues, filtered to the Australian one by its `paths` breadcrumb
# event-group title (the same title-filter MLB uses). AFL's sportType is
# "AustralianRules", NRL's "RugbyLeague".
AFL_SPORT_ID = "fe2b1527-89d2-417b-818a-382ed1496ded"
NRL_SPORT_ID = "cf404de1-1953-4d55-b92e-4e022f186b22"
AFL_TOURNAMENT_NAME = "AFL"
NRL_TOURNAMENT_NAME = "NRL"
_AFL_COMMON_PARAMS = {"sportType": "AustralianRules", "channel": "website"}
_NRL_COMMON_PARAMS = {"sportType": "RugbyLeague", "channel": "website"}
# NFL sport root, verified structurally 2026-07-26 (its game board is empty in
# the offseason -- only 12 futures/outrights exist, opens ~Aug/Sept -- so this
# path is confirmed structurally, not against live fixtures). Same shape as
# AFL/NRL: the "American Football" sportType root carries several leagues,
# filtered to the "NFL" event group by its `paths` breadcrumb (excludes "NCAA
# Division 1"). sportType is "AmericanFootball" (PascalCase, like AFL's).
AMERICAN_FOOTBALL_SPORT_ID = "f5002b1a-3dab-5f4d-990e-25e1d1f977a9"
NFL_TOURNAMENT_NAME = "NFL"
_NFL_COMMON_PARAMS = {"sportType": "AmericanFootball", "channel": "website"}
# NBA: the "Basketball" sport root (GET /fixtures/sports lists it), filtered
# to the "NBA" event group. Verified live 2026-11-03.
BASKETBALL_SPORT_ID = "b26e5acc-02ff-4b22-ae69-0491fbd2500e"
NBA_TOURNAMENT_NAME = "NBA"
_NBA_COMMON_PARAMS = {"sportType": "Basketball", "channel": "website"}
# Per-sport (sport_id, request params, paths sportType, tournament filter).
_SPORT_CONFIG = {
    "tennis": (TENNIS_SPORT_ID, _COMMON_PARAMS, "Tennis", None),
    "mlb": (BASEBALL_SPORT_ID, _MLB_COMMON_PARAMS, "Baseball", MLB_TOURNAMENT_NAME),
    "afl": (AFL_SPORT_ID, _AFL_COMMON_PARAMS, "AustralianRules", AFL_TOURNAMENT_NAME),
    "nrl": (NRL_SPORT_ID, _NRL_COMMON_PARAMS, "RugbyLeague", NRL_TOURNAMENT_NAME),
    "nfl": (AMERICAN_FOOTBALL_SPORT_ID, _NFL_COMMON_PARAMS, "AmericanFootball", NFL_TOURNAMENT_NAME),
    "nba": (BASKETBALL_SPORT_ID, _NBA_COMMON_PARAMS, "Basketball", NBA_TOURNAMENT_NAME),
}
_FOOTY_ALIGN_FNS = {
    "afl": palmerbet_afl_align_key,
    "nrl": palmerbet_nrl_align_key,
    "nfl": palmerbet_nfl_align_key,
    "nba": palmerbet_nba_align_key,
}
# The per-sport path segment for match_url (the "/sports/{sport}/" part).
# Tennis and AFL each confirmed against a real user-supplied URL (AFL: the
# Melbourne v Geelong page, /sports/australian-rules/AFL/Melbourne-v-Geelong-
# Cats/). MLB/NRL stay absent until a real page URL confirms their segment.
# Module-level so match_url stays free of instance state (callable unbound,
# as its tests do).
_URL_SPORT_SEGMENT = {"tennis": "tennis", "afl": "australian-rules"}

# Outcome titles carry the line in a paren-plus notation ("Over (+21.5)",
# "Under (-3.5)"); normalise to the bare self-describing form ("Over 21.5",
# "Under -3.5") so they cluster with the other bookies. Harmless on the
# board-inline Line/Total markets, which are already plain.
_FOOTY_PAREN_LINE_RE = re.compile(r"\s*\(\+?(-?\d+(?:\.\d+)?)\)")


def _footy_norm(title: str) -> str:
    return _FOOTY_PAREN_LINE_RE.sub(r" \1", title).strip()


# The footy total / team-total align keys are is_verified_market (arb math runs
# on them), so a market that reaches one MUST be a clean Over/Under -- but
# Palmerbet reuses total-sounding titles for exact-points BAND markets ("Sydney
# Roosters - Exact 31 Points or More", "Geelong Cats 76-90 Points"), which are
# multi-way and would fabricate a false arb under a verified key. Any market
# mapped to one of these keys whose outcomes aren't all Over/Under is bounced to
# its own namespaced key instead (mislabelling is worse than leaving unpaired).
_FOOTY_TOTAL_KEYS = frozenset(
    {
        "afl_total_points",
        "afl_team_total_points",
        "afl_total_goals",
        "afl_team_total_goals",
        "nrl_total_points",
        "nrl_total_tries",
        "nrl_team_total_points",
        "nrl_team_total_tries",
        "nrl_first_half_total_points",
        "nrl_second_half_total_points",
        "nfl_total_points",
        "nba_total_points",
    }
)


def _looks_over_under(title: str) -> bool:
    return title.strip().lower().startswith(("over", "under"))


# Outcome labels that are propositions, not player names -- a win-only market
# carrying these is a Yes/No or Odd/Even bet (the player, if any, is in the
# title), so it must not be split as a per-player ladder.
_NON_PLAYER_OUTCOMES = frozenset({"yes", "no", "odd", "even"})

# The URL-path slug: each run of non-alphanumerics collapses to a single hyphen,
# with case PRESERVED -- "ITF M15 Bali" -> "ITF-M15-Bali", "Yuttana Charoenphon"
# -> "Yuttana-Charoenphon" (verified against a real match URL the user supplied,
# see match_url). Collapsing every non-alphanumeric (not just spaces) keeps a
# doubles subject's "/" and "," from splitting the slug into extra path segments.
_SLUG_RE = re.compile(r"[^A-Za-z0-9]+")


def _slug(text: str) -> str:
    return _SLUG_RE.sub("-", text).strip("-")

# "Alternate Run Lines"/"1st Half Alternate Run Lines" and "Alternate Total
# Runs"/"1st Half Alternate Total Runs" each flatten a whole ladder of lines
# (both teams x every offered magnitude, or both Over/Under directions x
# every magnitude) into ONE market's outcome list -- unlike the PRIMARY
# "Line"/"Total Score"/"1st Half Run Line"/"1st 5 Innings Total Runs"
# markets, which are always exactly one line's two outcomes. Verified live
# (Atlanta Braves v San Diego Padres): Alternate Run Lines' 26 outcomes are
# titled "{Team} {signed number}" with NO parens and an explicit sign on
# both sides (e.g. "Atlanta Braves +7.5", "San Diego Padres -1.5") -- a
# different format from the PRIMARY Line market's positive side, which
# omits the sign ("San Diego Padres 1.5"); Alternate Total Runs' outcomes
# are bare "Over N.N"/"Under N.N", also unsigned, also no parens. A naive
# one-PropLine-per-market treatment would bundle unrelated propositions
# together (at magnitude 1.5 alone, "Padres +1.5"/"Braves -1.5" is one
# genuine pair and "Braves +1.5"/"Padres -1.5" is a separate one) --
# is_verified_market trusts game_run_line/first5_run_line as clean two-way,
# so a malformed pairing here could fabricate a false arb, not just look
# odd. These two sets route to the pairing builders below instead of the
# generic one-PropLine-per-market path every other market uses. See
# docs/palmerbet_mlb.txt.
_MLB_ALT_SPREAD_MARKETS = {"Alternate Run Lines", "1st Half Alternate Run Lines"}
_MLB_ALT_TOTAL_MARKETS = {"Alternate Total Runs", "1st Half Alternate Total Runs"}
# "Atlanta Braves +7.5" -> ("Atlanta Braves", 7.5). Requires a leading sign --
# distinguishes an alt-ladder spread outcome from a bare team name.
_MLB_SIGNED_TRAILING_RE = re.compile(r"^(.*?)\s+([+-]\d+\.?\d*)$")
# "Over 6.5" -> 6.5.
_MLB_OU_TRAILING_RE = re.compile(r"^(?:Over|Under)\s+(\d+\.?\d*)$")


def _mlb_alt_spread_lines(raw_outcomes: list[dict]) -> list[PropLine]:
    """Pair each favourite-side outcome ("{Team} -N") with the OTHER team's
    underdog outcome ("{OtherTeam} +N") at the same magnitude -- the two are
    the same real-world bet's two sides, verified live (see
    _MLB_ALT_SPREAD_MARKETS). A side with no listed complement still renders,
    alone, rather than being dropped or mismatched."""
    parsed: list[tuple[str, float, PropOutcome]] = []
    for raw in raw_outcomes:
        price = _detail_price(raw)
        if price is None:
            continue
        title = raw.get("title") or ""
        match = _MLB_SIGNED_TRAILING_RE.match(title)
        if not match:
            continue
        team, point = match.group(1).strip(), float(match.group(2))
        parsed.append((team, point, PropOutcome(label=title, price=price)))

    negatives = [p for p in parsed if p[1] < 0]
    positives = [p for p in parsed if p[1] > 0]
    used_positive_indices: set[int] = set()
    lines: list[PropLine] = []
    for team, point, outcome in negatives:
        magnitude = -point
        match_idx = next(
            (
                j
                for j, (other_team, other_point, _) in enumerate(positives)
                if other_team != team and other_point == magnitude and j not in used_positive_indices
            ),
            None,
        )
        if match_idx is not None:
            used_positive_indices.add(match_idx)
            lines.append(PropLine(outcomes=[outcome, positives[match_idx][2]]))
        else:
            lines.append(PropLine(outcomes=[outcome]))
    lines.extend(
        PropLine(outcomes=[outcome])
        for j, (_, _, outcome) in enumerate(positives)
        if j not in used_positive_indices
    )
    return lines


def _mlb_player_prop_lines(raw_outcomes: list[dict], threshold: int) -> list[PropLine]:
    """One single-outcome PropLine per player for a player/pitcher-prop market
    whose threshold is spelled into the MARKET's own title ("To Record 2+
    Hits"), not the outcome -- confirmed live for "To Record A Hit", where
    every outcome is a bare player name (see PALMERBET_MLB_PLAYER_PROP_TITLES
    in props.py). One PropLine per player, never a shared PropLine, so
    build_outcome_rows can't mistake two different players' unrelated bets
    for complementary legs of one market."""
    lines = []
    for raw in raw_outcomes:
        price = _detail_price(raw)
        if price is None:
            continue
        player = (raw.get("title") or "").strip()
        if not player:
            continue
        lines.append(PropLine(outcomes=[PropOutcome(label=mlb_player_over_label(player, threshold), price=price)]))
    return lines


def _mlb_alt_total_lines(raw_outcomes: list[dict]) -> list[PropLine]:
    """Group Over/Under outcomes by their shared magnitude -- unlike the
    spread ladder, Over and Under at the same line are always a genuine
    complementary pair, so a plain magnitude grouping is safe here."""
    by_magnitude: dict[float, list[PropOutcome]] = defaultdict(list)
    for raw in raw_outcomes:
        price = _detail_price(raw)
        if price is None:
            continue
        title = raw.get("title") or ""
        match = _MLB_OU_TRAILING_RE.match(title)
        if not match:
            continue
        by_magnitude[float(match.group(1))].append(PropOutcome(label=title, price=price))
    return [PropLine(outcomes=outcomes) for outcomes in by_magnitude.values()]

HEADERS = {
    "Accept": "application/json",
    "Accept-Language": "en-US,en;q=0.9",
    "Origin": "https://www.palmerbet.com",
    "Referer": "https://www.palmerbet.com/",
    # Must stay a *current* browser version (same reasoning as tab.py): the
    # curl_cffi impersonate preset spoofs the TLS/HTTP2 fingerprint, but the
    # User-Agent header is sent verbatim, so a stale one lets Cloudflare see a
    # browser handshake carrying a browser it no longer ships. This is the exact
    # UA a live Firefox was seen sending to fixture.palmerbet.online.
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:153.0) Gecko/20100101 Firefox/153.0",
}

# How many requests a single __cf_bm token/connection serves before we
# proactively rotate it (see module docstring). Kept modest to bound the
# per-token request count, but NOT tiny: a real browser reuses ONE connection
# for all its requests, so rotating every couple of requests (opening a new TLS
# connection each time) is itself bot-like churn -- verified live that a single
# session happily served 14+ requests at ~2/s with no 429, so the earlier
# "burns on the 4th request" was the heavily-penalised IP state, not a normal
# per-token budget. The on-429 drop in _get is the real safety net; this just
# keeps any one connection from being pinned indefinitely.
_MAX_REQUESTS_PER_TOKEN = 10
# A secondary bound so a token that's served few requests but has sat around
# doesn't outlive Cloudflare's own ~30-min __cf_bm TTL and start coming back
# invalid. The count limit above is what normally triggers rotation.
_SESSION_TTL_SECONDS = 300.0
# A 429 here means "this token is burned for hours," not "back off globally":
# rotating to a fresh token (see _get) recovers immediately, so the post-429
# park just needs to skip the rest of this sweep and retry fresh next tick --
# NOT honour Palmerbet's multi-hour Retry-After. Keep it to ~one poll interval.
_COOLDOWN_SECONDS = 15.0
# Truncated-board guard (see PalmerbetClient._all_matches): a walk that comes
# back under half of a previous board of at least _SHRINK_MIN_BOARD matches is
# retried, and rejected until it has persisted this many walks in a row.
_SHRINK_MIN_BOARD = 20
_SHRINK_ACCEPT_AFTER = 3
# Truncation hit ~3 of 8 walks in a live run, often twice in a row, so give a
# short walk a couple of re-walks before failing the tick.
_SHRINK_WALK_ATTEMPTS = 3
# Palmerbet rate-limits on BURSTINESS: a detail sheet's ~40 per-market price
# calls fired concurrently storm past the limit, but the same calls spaced out
# succeed (see request_log's pacer). So pace every Palmerbet request -- across
# all four sports' sessions and the detail fan-out's pool threads, which share
# one paced stream by bookie name -- to this minimum gap. ~3 req/s: a full
# detail sheet drains in ~12s (inside the 15s refresh), and the per-market cache
# (merge_detail_props) carries anything a cycle didn't reach into the next.
_MIN_REQUEST_INTERVAL_SECONDS = 0.3


class PalmerbetClient(BookieClient):
    name = "palmerbet"
    poll_interval_seconds = 15.0
    # The detail sheet is ~40 per-market REST calls per match (metadata list +
    # one price call each -- see _fetch_match_props); re-firing that every 15s
    # is the single biggest chunk of our Palmerbet volume and what storms its
    # burst limit. Refresh it at most this often, serving the cached markets in
    # between (they're still seconds-fresh) -- roughly halves the detail load.
    detail_refresh_min_seconds = 30.0

    def __init__(self, impersonate: str = "firefox147") -> None:
        self._impersonate = impersonate
        # Sessions (and their rotating __cf_bm tokens) are built lazily per
        # thread -- see _session_for_thread for why per-thread and why they age
        # out.
        self._local = threading.local()
        # Truncated-board guard state, per sport -- see _all_matches.
        self._last_board_size: dict[str, int] = {}
        self._shrink_streak: dict[str, int] = {}

    def _session_for_thread(self):
        """This thread's curl_cffi session, rotated once its __cf_bm token has
        served _MAX_REQUESTS_PER_TOKEN requests (or aged past the TTL) so no
        token is reused enough to get burned (see module docstring). Per-thread
        because a curl_cffi sync Session wraps one curl handle and isn't safe to
        share across the pool web/app.py's on-demand detail fetch fans out
        over (_DETAIL_FETCH_POOL, shared/long-lived across every match and
        sport -- see web/app.py::_trigger_detail_fetch) -- and because a
        per-thread token spreads our volume over several tokens rather than
        piling it all onto one. Every session impersonates the same
        browser and, because instrument_session keys the rate counter and
        cooldown by bookie NAME (not by session), they still share one rate
        budget and one cooldown -- exactly as the tennis/mlb/afl/nrl DataStores'
        own separate sessions for this bookie already do."""
        local = self._local
        session = getattr(local, "session", None)
        uses = getattr(local, "session_uses", 0)
        born = getattr(local, "session_born", 0.0)
        if session is not None and (
            uses >= _MAX_REQUESTS_PER_TOKEN
            or time.monotonic() - born > _SESSION_TTL_SECONDS
        ):
            self._rotate_session()  # retire the token before it can get burned
            session = None
        if session is None:
            # curl_cffi browser impersonation (TLS/HTTP2 fingerprint) so
            # Cloudflare scores us as the browser, not the bot bucket, and the
            # session carries back its own fresh __cf_bm -- see module docstring.
            session = curl_requests.Session(impersonate=self._impersonate)
            instrument_session(
                session,
                self.name,
                cooldown_default=_COOLDOWN_SECONDS,
                cooldown_cap=_COOLDOWN_SECONDS,
                min_interval=_MIN_REQUEST_INTERVAL_SECONDS,
            )
            session.headers.update(HEADERS)
            local.session = session
            local.session_born = time.monotonic()
            local.session_uses = 0
        local.session_uses += 1
        return session

    def _rotate_session(self) -> None:
        """Discard this thread's session and its Cloudflare __cf_bm token. The
        per-token rate ban sticks to the token for hours, so the only way back
        is a fresh token (see module docstring) -- the next _session_for_thread
        builds one. Closing the old session frees its held connection; a failure
        to close must never propagate out of a rotation."""
        session = getattr(self._local, "session", None)
        self._local.session = None
        if session is not None:
            try:
                session.close()
            except Exception:  # noqa: BLE001 -- closing a dead session must not raise
                pass

    def _get(self, path: str, params: dict | None = None, sport: str = "tennis") -> dict:
        # Verified live: sportType genuinely gates the per-market/per-match
        # calls too, not just the board listing -- an MLB market id queried
        # with sportType=tennis 404s ("Owner is not found"). Every call along
        # a given sport's path must carry that sport's params throughout.
        common = _SPORT_CONFIG[sport][1]
        merged = {**common, **(params or {})}
        response = self._session_for_thread().get(f"{BASE}{path}", params=merged, timeout=25)
        # A 429 means Cloudflare has burned this session's __cf_bm token: every
        # request carrying it will 429 for hours, so drop it now (see module
        # docstring). The next call builds a fresh token, served immediately --
        # while request_log's brief cooldown skips the rest of this sweep.
        if response.status_code == 429:
            self._rotate_session()
        response.raise_for_status()
        return response.json()

    def _all_matches(self, sport: str = "tennis") -> list[dict]:
        """Every match on the board for one sport, following the `nextPage`
        cursor to the end. The cursor href carries only pageSize+page, so the
        sportType/channel params are re-supplied on each follow-up (verified
        live: the bare cursor 404s without them).

        The baseball sport root (BASEBALL_SPORT_ID) covers every league
        Palmerbet carries under it (MLB, NPB, KBO, Taiwan Baseball League),
        distinguished only by each match's `paths` breadcrumb -- filtered
        down to the "MLB" event group here (verified live: 14 baseball
        matches on the board, 5 of them MLB)."""
        # Palmerbet's origin intermittently answers the first page with a
        # TRUNCATED listing that has no nextPage cursor, so it reads as a
        # complete board -- caught live 2026-10-15: the same pageSize=100 call
        # returned 100+cursor (normal), all 257 in one page (harmless), or just
        # 10 and no cursor (~250 fixtures silently dropping out of their rows
        # for a tick). Nothing in the response marks it, so judge it against
        # the last good walk: a collapse to under half of a board of 20+ is
        # re-walked (up to _SHRINK_WALK_ATTEMPTS times), and if it's still
        # short, raised -- the DataStore then keeps the last good board --
        # until it persists for _SHRINK_ACCEPT_AFTER ticks in a row, which is
        # a real shrink, not a glitch.
        last = self._last_board_size.get(sport, 0)
        for _attempt in range(_SHRINK_WALK_ATTEMPTS):
            matches = self._walk_matches(sport)
            if last < _SHRINK_MIN_BOARD or len(matches) * 2 >= last:
                break
        else:
            streak = self._shrink_streak.get(sport, 0) + 1
            self._shrink_streak[sport] = streak
            if streak < _SHRINK_ACCEPT_AFTER:
                raise RuntimeError(
                    f"palmerbet {sport} board came back truncated ({len(matches)} matches, last good {last})"
                )
        self._shrink_streak[sport] = 0
        self._last_board_size[sport] = len(matches)
        return matches

    def _walk_matches(self, sport: str) -> list[dict]:
        matches: list[dict] = []
        sport_id, _params, _sport_type, tournament = _SPORT_CONFIG[sport]
        path = f"/fixtures/sports/{sport_id}/matches"
        params = {"pageSize": 100}
        # Cap the walk so a malformed/looping cursor can't spin forever; ~4
        # pages covers a full ~340-match board with headroom.
        for _ in range(20):
            payload = self._get(path, params, sport=sport)
            matches.extend(payload.get("matches") or [])
            nxt = _rel_link(payload, "nextPage")
            if not nxt:
                break
            # The cursor href is a path with its own query string; hand it to
            # _get as the path and let the common params re-attach sportType/channel.
            path, params = nxt, {}
        # Every non-tennis sport root carries other leagues under it; keep only
        # the matches whose paths breadcrumb names the target tournament (MLB,
        # AFL, NRL) -- the same exclude-siblings filter across all of them.
        if tournament is not None:
            matches = [
                m
                for m in matches
                if any(
                    p.get("isEventGroup") and p.get("title") == tournament
                    for p in m.get("paths") or []
                )
            ]
        return matches

    def fetch_tennis_events(self) -> list[NormalizedEvent]:
        events: list[NormalizedEvent] = []
        seen: set[str] = set()
        for match in self._all_matches():
            normalized = _to_normalized(match)
            if normalized is not None and normalized.event_id not in seen:
                seen.add(normalized.event_id)
                events.append(normalized)
        return events

    # -- Horse racing --------------------------------------------------

    def _racing_get(self, path: str) -> dict:
        """One racing REST call on this thread's rotating Cloudflare session.
        Mirrors _get's 429-drop token rotation (see the module docstring) but
        carries only ?channel=website -- racing endpoints don't take (and 400
        on) the sports-only sportType param. Shares the same per-bookie pacer
        and cooldown by name, so racing calls count against the same rate budget
        as the sports polls."""
        response = self._session_for_thread().get(f"{BASE}{path}", params=_RACING_PARAMS, timeout=25)
        if response.status_code == 429:
            self._rotate_session()
        response.raise_for_status()
        return response.json()

    # DISABLED: named with a leading underscore ON PURPOSE so it is NOT the
    # `fetch_racing_board` override BookieClient looks for -- supports_racing()
    # therefore returns False and Palmerbet is left OUT of the racing engine.
    #
    # Why: the field alignment (saddlecloth numbers/names/scratchings) parses
    # correctly, but the REST snapshot PRICES this reads
    # (prices[state].priceSnapshot.current) are unreliable -- a live cross-book
    # audit (2026-07-27, 100+ runners vs a 13-book consensus) found every state
    # feed 54-68% off the market, wildly and inconsistently (e.g. a 3.2 shot
    # quoted 20.1 on NSW, 3.0 on VIC, 17.6 on QLD at the same instant). Fed into
    # the dutch this fabricated an arb on half the card. Palmerbet's real live
    # prices ride a SignalR hub (see the module docstring) the REST snapshot
    # doesn't track; wiring that is the prerequisite to re-enabling this (just
    # rename it back to fetch_racing_board once the price source is fixed and
    # re-audited). Endpoint/field discovery is preserved in docs/palmerbet_racing.txt.
    def _fetch_racing_board_rest_unreliable(self) -> list[RaceEvent]:
        """The soonest AU thoroughbred races (up to RACING_MAX_RACES, within
        RACING_BOARD_HORIZON) with their full fields and decimal win/place odds.
        One meetings call per date lists the card (today and tomorrow, so late at
        night tomorrow's early races fill the board instead of it going empty);
        each surviving race then costs one {race-href}/markets call for its
        field+prices (the listing carries no odds). A meeting or a single race
        whose fetch fails is skipped -- one bad race must not sink the sweep, the
        same safe "no price from this book" state as a race Palmerbet simply
        isn't pricing. See the DISABLED note above -- the prices are unreliable."""
        now = datetime.now(timezone.utc)
        # Candidates as (start, race, detail-href) -- each meetings-race carries
        # its own self href (".../{VENUE}/{number}"), which the detail call just
        # suffixes with "/markets".
        candidates: list[tuple[datetime, dict, str]] = []
        tally = AttemptTally()
        for date in board_dates(now.astimezone().date()):
            tally.attempt()
            try:
                data = self._racing_get(f"{_RACING_BASE}/{date}/{_RACING_THOROUGHBRED}")
            except Exception as exc:  # noqa: BLE001 -- a bad date must not lose the other
                tally.fail(exc)
                continue
            for meeting in data.get("meetings") or []:
                if meeting.get("country") != _RACING_AU_COUNTRY:
                    continue
                for race in meeting.get("races") or []:
                    start = _parse_racing_time(race.get("startTime"))
                    if start is None:
                        continue
                    if not (now - RACING_JUMP_GRACE <= start <= now + RACING_BOARD_HORIZON):
                        continue
                    if not race.get("hasFixedOdds"):
                        continue
                    href = ((race.get("_links") or [{}])[0]).get("href")
                    if not href:
                        continue
                    candidates.append((start, race, href))
        tally.raise_if_all_failed("racing date")

        candidates.sort(key=lambda c: c[0])
        events: list[RaceEvent] = []
        tally = AttemptTally()
        for _start, _race, href in candidates[:RACING_MAX_RACES]:
            tally.attempt()
            try:
                detail = self._racing_get(f"{href}/markets")
            except Exception as exc:  # noqa: BLE001 -- one race must not sink the sweep
                tally.fail(exc)
                continue
            event = _to_race_event(detail)
            if event is not None:
                events.append(event)
        tally.raise_if_all_failed("racing race card")
        return events

    # -- MLB -----------------------------------------------------------

    def fetch_mlb_events(self) -> list[NormalizedEvent]:
        events: list[NormalizedEvent] = []
        seen: set[str] = set()
        for match in self._all_matches(sport="mlb"):
            normalized = _to_normalized(match, sport="mlb")
            if normalized is not None and normalized.event_id not in seen:
                seen.add(normalized.event_id)
                events.append(normalized)
        return events

    def fetch_mlb_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        """MLB twin of fetch_board -- the moneyline plus the board-inlined
        Line/Total Score ladders from one paged sweep. Verified live: MLB's
        `additionalMarkets` carries only those two whole-match markets (the
        alt-line ladders and first-5-innings markets live behind the
        per-match detail call only, same tier split as tennis)."""
        events: list[NormalizedEvent] = []
        props: dict[str, list[PropCategory]] = {}
        seen: set[str] = set()
        for match in self._all_matches(sport="mlb"):
            normalized = _to_normalized(match, sport="mlb")
            if normalized is None or normalized.event_id in seen:
                continue
            seen.add(normalized.event_id)
            events.append(normalized)
            props[normalized.event_id] = _bulk_props(match)
        return events, props

    def fetch_mlb_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        wanted = set(event_ids)
        results: dict[str, list[PropCategory]] = {}
        for match in self._all_matches(sport="mlb"):
            event_id = match.get("eventId")
            if event_id in wanted:
                results[event_id] = _bulk_props(match)
        return results

    def fetch_mlb_match_props(self, event_id: str) -> list[PropCategory]:
        return self._fetch_match_props(event_id, sport="mlb")

    # -- AFL / NRL -----------------------------------------------------
    # Same three-tier REST shape as MLB: a paged board sweep with the moneyline
    # + Line/Total Score inlined (fetch_*_board/all_props), and a per-match
    # detail call for the richer markets (fetch_*_match_props). Only the align
    # function and the footy outcome shapes (paren-plus line notation, win-only
    # per-player splits, per-team-total reattach) differ -- see _footy_norm,
    # _footy_bulk_props and _fetch_footy_match_props.

    def fetch_afl_events(self) -> list[NormalizedEvent]:
        return self._footy_events("afl")

    def fetch_afl_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        return self._footy_board("afl")

    def fetch_afl_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        return self._footy_all_props(event_ids, "afl")

    def fetch_afl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._fetch_footy_match_props(event_id, "afl")

    def fetch_nrl_events(self) -> list[NormalizedEvent]:
        return self._footy_events("nrl")

    def fetch_nrl_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        return self._footy_board("nrl")

    def fetch_nrl_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        return self._footy_all_props(event_ids, "nrl")

    def fetch_nrl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._fetch_footy_match_props(event_id, "nrl")

    # -- NFL -----------------------------------------------------------
    # Identical three-tier footy path to AFL/NRL. Verified structurally only
    # (2026-07-26): Palmerbet's NFL game board is empty in the offseason -- only
    # futures/outrights exist -- so fetch_nfl_events legitimately returns 0 games
    # now and opens ~Aug/Sept. The market titles palmerbet_nfl_align_key keys off
    # (Match Result / Line / Total Score) are unverified until games list.

    def fetch_nfl_events(self) -> list[NormalizedEvent]:
        return self._footy_events("nfl")

    def fetch_nfl_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        return self._footy_board("nfl")

    def fetch_nfl_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        return self._footy_all_props(event_ids, "nfl")

    def fetch_nfl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._fetch_footy_match_props(event_id, "nfl")

    # -- NBA -----------------------------------------------------------

    def fetch_nba_events(self) -> list[NormalizedEvent]:
        return self._footy_events("nba")

    def fetch_nba_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        return self._footy_board("nba")

    def fetch_nba_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        return self._footy_all_props(event_ids, "nba")

    def fetch_nba_match_props(self, event_id: str) -> list[PropCategory]:
        return self._fetch_footy_match_props(event_id, "nba")

    def _footy_events(self, sport: str) -> list[NormalizedEvent]:
        events: list[NormalizedEvent] = []
        seen: set[str] = set()
        for match in self._all_matches(sport=sport):
            normalized = _to_normalized(match, sport=sport)
            if normalized is not None and normalized.event_id not in seen:
                seen.add(normalized.event_id)
                events.append(normalized)
        return events

    def _footy_board(self, sport: str) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        align_fn = _FOOTY_ALIGN_FNS[sport]
        events: list[NormalizedEvent] = []
        props: dict[str, list[PropCategory]] = {}
        seen: set[str] = set()
        for match in self._all_matches(sport=sport):
            normalized = _to_normalized(match, sport=sport)
            if normalized is None or normalized.event_id in seen:
                continue
            seen.add(normalized.event_id)
            events.append(normalized)
            props[normalized.event_id] = _footy_bulk_props(match, align_fn)
        return events, props

    def _footy_all_props(self, event_ids: list[str], sport: str) -> dict[str, list[PropCategory]]:
        align_fn = _FOOTY_ALIGN_FNS[sport]
        wanted = set(event_ids)
        results: dict[str, list[PropCategory]] = {}
        for match in self._all_matches(sport=sport):
            event_id = match.get("eventId")
            if event_id in wanted:
                results[event_id] = _footy_bulk_props(match, align_fn)
        return results

    def _fetch_footy_match_props(self, event_id: str, sport: str) -> list[PropCategory]:
        """All markets for one footy match. Like _fetch_match_props (metadata
        list, then one price call per market, run concurrently), but routing
        each market through the footy align fn and its outcome shape: win-only
        ladders split per player, the NRL points ladder split per outcome,
        per-team totals reattach the team, everything else paren-normalises."""
        align_fn = _FOOTY_ALIGN_FNS[sport]
        listing = self._get(f"/fixtures/sports/matches/{event_id}/markets", {"pageSize": 1000}, sport=sport)
        markets = listing.get("markets") or []

        def priced_market(market: dict) -> dict | None:
            try:
                return self._get(f"/fixtures/sports/markets/{market['id']}", sport=sport)["market"]
            except Exception:  # noqa: BLE001 -- one dead market must not lose the sheet
                return None

        # 4, not more: the per-bookie pacer (see _MIN_REQUEST_INTERVAL_SECONDS)
        # already serialises these to ~3 req/s, so extra workers would only sit
        # blocked on the pacer while spawning more per-thread sessions/tokens.
        with ThreadPoolExecutor(max_workers=4) as pool:
            detailed = list(pool.map(priced_market, markets))

        lines_by_key: dict[str, list[PropLine]] = {}
        fallback_labels: dict[str, str] = {}
        for market in detailed:
            if market is None:
                continue
            title = market.get("title") or ""
            align_key = align_fn(title)
            raw_outcomes = market.get("outcomes") or []
            threshold = palmerbet_footy_nplus_threshold(title)

            # A win-only PLAYER ladder whose outcomes are combined pairs ("Tom
            # Sparrow/Bailey Smith") or a Yes/No proposition (the player named
            # in the title instead) isn't the single-player stat key -- bounce
            # it to a namespaced key rather than fabricate a "Yes"/"A/B" player.
            is_player_split = align_key in PALMERBET_FOOTY_NPLUS_KEYS and threshold is not None
            if is_player_split and any(
                "/" in (raw.get("title") or "") or (raw.get("title") or "").strip().lower() in _NON_PLAYER_OUTCOMES
                for raw in raw_outcomes
            ):
                align_key = f"palmerbet_only:{title}"
                is_player_split = False
            # A total-type market must be a clean Over/Under (see _FOOTY_TOTAL_KEYS).
            if align_key in _FOOTY_TOTAL_KEYS and not all(
                _looks_over_under(raw.get("title") or "")
                for raw in raw_outcomes
                if _detail_price(raw) is not None
            ):
                align_key = f"palmerbet_only:{title}"

            if is_player_split:
                # Win-only ladder: bare player-name outcomes, one single-outcome
                # PropLine per player (never a shared PropLine).
                lines = [
                    PropLine(outcomes=[PropOutcome(label=n_plus_over_label(player, threshold), price=price)])
                    for raw in raw_outcomes
                    if (price := _detail_price(raw)) is not None and (player := (raw.get("title") or "").strip())
                ]
            elif align_key == "nrl_player_points":
                # Cumulative "{Player} to Score N+ Points" -- split per outcome.
                lines = []
                for raw in raw_outcomes:
                    price = _detail_price(raw)
                    if price is None:
                        continue
                    parsed = palmerbet_nrl_points_outcome(raw.get("title") or "")
                    if parsed is None:
                        continue
                    player, points_threshold = parsed
                    lines.append(
                        PropLine(outcomes=[PropOutcome(label=n_plus_over_label(player, points_threshold), price=price)])
                    )
            else:
                team = palmerbet_footy_team_total_subject(title, align_key)
                outcomes = []
                for raw in raw_outcomes:
                    price = _detail_price(raw)
                    if price is None:
                        continue
                    label = _footy_norm(raw.get("title") or "")
                    if team:  # bare "Over 21.5" -> "Brisbane Broncos Over 21.5"
                        label = f"{team} {label}"
                    outcomes.append(PropOutcome(label=label, price=price))
                lines = [PropLine(outcomes=outcomes)] if outcomes else []

            if not lines:
                continue
            fallback_labels.setdefault(align_key, title)
            lines_by_key.setdefault(align_key, []).extend(lines)

        return [
            PropCategory(
                align_key=align_key,
                label=label_for(align_key, fallback=fallback_labels[align_key]),
                lines=lines,
            )
            for align_key, lines in lines_by_key.items()
        ]

    def fetch_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        """Both the moneyline overview and every match's whole-match props from
        a single paged board sweep (see base.BookieClient.fetch_board). Each
        board match already inlines its moneyline plus the Games Handicap /
        Total Games ladders (_bulk_props), so one walk builds both -- the
        overview poll and the market sweep used to page the board independently.
        The set-level markets stay behind fetch_match_props' per-match price
        calls, the same bulk-vs-per-match split fetch_all_props documents."""
        events: list[NormalizedEvent] = []
        props: dict[str, list[PropCategory]] = {}
        seen: set[str] = set()
        for match in self._all_matches():
            normalized = _to_normalized(match)
            if normalized is None or normalized.event_id in seen:
                continue
            seen.add(normalized.event_id)
            events.append(normalized)
            props[normalized.event_id] = _bulk_props(match)
        return events, props

    def fetch_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        """Whole-board sweep for the background scanner. One paged pass over the
        board yields, per match, the moneyline plus the Games Handicap / Total
        Games ladders inlined in `additionalMarkets` -- the arb-verified
        whole-match markets -- without a per-match request. Set-level markets
        (which need a price call each) are intentionally left to
        fetch_match_props' single open detail tab, the bulk-vs-per-match split
        base.py documents. A failure of the underlying paged call propagates so
        the scanner reports the bookie failed rather than showing every match
        arb-free."""
        wanted = set(event_ids)
        results: dict[str, list[PropCategory]] = {}
        for match in self._all_matches():
            event_id = match.get("eventId")
            if event_id in wanted:
                results[event_id] = _bulk_props(match)
        return results

    def fetch_match_props(self, event_id: str) -> list[PropCategory]:
        return self._fetch_match_props(event_id, sport="tennis")

    def _fetch_match_props(self, event_id: str, sport: str) -> list[PropCategory]:
        """All markets for one match. The markets list is metadata only, so each
        market's outcomes are fetched with its own price call; those run
        concurrently (a busy singles match has ~15 markets and the calls are
        independent) over the shared thread-safe Session.

        MLB's four alt-line ladder markets (_MLB_ALT_SPREAD_MARKETS/
        _MLB_ALT_TOTAL_MARKETS) route through the pairing/grouping builders
        instead of the generic one-PropLine-per-market path every other
        market (including tennis's) uses -- see their docstrings."""
        listing = self._get(f"/fixtures/sports/matches/{event_id}/markets", {"pageSize": 1000}, sport=sport)
        markets = listing.get("markets") or []

        def priced_market(market: dict) -> dict | None:
            try:
                return self._get(f"/fixtures/sports/markets/{market['id']}", sport=sport)["market"]
            except Exception:  # noqa: BLE001 -- one dead market must not lose the sheet
                return None

        # 4, not more: the per-bookie pacer (see _MIN_REQUEST_INTERVAL_SECONDS)
        # already serialises these to ~3 req/s, so extra workers would only sit
        # blocked on the pacer while spawning more per-thread sessions/tokens.
        with ThreadPoolExecutor(max_workers=4) as pool:
            detailed = list(pool.map(priced_market, markets))

        lines_by_key: dict[str, list[PropLine]] = {}
        fallback_labels: dict[str, str] = {}
        for market in detailed:
            if market is None:
                continue
            title = market.get("title") or ""
            align_key = palmerbet_align_key(title)
            raw_outcomes = market.get("outcomes") or []
            if sport == "mlb" and title in _MLB_ALT_SPREAD_MARKETS:
                lines = _mlb_alt_spread_lines(raw_outcomes)
            elif sport == "mlb" and title in _MLB_ALT_TOTAL_MARKETS:
                lines = _mlb_alt_total_lines(raw_outcomes)
            elif sport == "mlb" and (player_prop := palmerbet_mlb_player_prop(title)) is not None:
                lines = _mlb_player_prop_lines(raw_outcomes, player_prop[1])
            else:
                handicap = market.get("handicap")
                outcomes = [
                    outcome
                    for raw in raw_outcomes
                    if (outcome := _detail_outcome(raw, handicap)) is not None
                ]
                lines = [PropLine(outcomes=outcomes)] if outcomes else []
            if not lines:
                continue
            fallback_labels.setdefault(align_key, title)
            lines_by_key.setdefault(align_key, []).extend(lines)

        return [
            PropCategory(
                align_key=align_key,
                label=label_for(align_key, fallback=fallback_labels[align_key]),
                lines=lines,
            )
            for align_key, lines in lines_by_key.items()
        ]

    def match_url(self, event: NormalizedEvent) -> str | None:
        """Deep link to the match page, e.g. (real URLs the user supplied,
        reproduced exactly):
        https://www.palmerbet.com/sports/tennis/ITF-M15-Bali/Yuttana-Charoenphon-v-Yuya-Hirose/e7a010d3-fb9d-4d80-9d5f-33fc966cbda3
        https://www.palmerbet.com/sports/australian-rules/AFL/Melbourne-v-Geelong-Cats/f038ac4f-ff1a-78d3-1c1e-d5ccba6547cb

        Schema: /sports/{sport}/{competition}/{sideA-v-sideB}/{eventId} -- the
        competition and the two team/player names joined by " v ", each
        slugified (see _slug), with the eventId appended. The trailing eventId
        is what actually resolves the match (the site is a client-side-routed
        SPA that returns the same shell for every path, so the human-readable
        slugs are cosmetic), so this always builds -- event_id and competition
        are always present. Same event_id-as-resolver shape betright.py uses.

        Only sports whose "/sports/{sport}/" segment has been confirmed are in
        _URL_SPORT_SEGMENT -- a wrong-sport segment is worse than no link."""
        sport_segment = _URL_SPORT_SEGMENT.get(event.sport)
        if sport_segment is None:
            return None
        subject = _slug(f"{event.side_a} v {event.side_b}")
        return f"{SITE}/sports/{sport_segment}/{_slug(event.competition)}/{subject}/{event.event_id}"


def _rel_link(payload: dict, rel: str) -> str | None:
    for link in payload.get("_links") or []:
        if link.get("rel") == rel:
            return link.get("href")
    return None


def _is_priced(price) -> bool:
    """A real back price is always > 1.0; a suspended/blank outcome comes through
    as 0, None or 1.0 and must not be treated as odds."""
    return isinstance(price, (int, float)) and price > 1.0


def _competition(match: dict, sport: str = "tennis") -> str:
    """The tournament name is the first event-group entry in the match's `paths`
    breadcrumb (Sports > {Sport} > {tournament} > {year} > {round}); Palmerbet
    exposes no separate country/region, so region stays None."""
    _sport_id, _params, want_sport_type, tournament = _SPORT_CONFIG[sport]
    default = tournament or "Tennis"
    for path in match.get("paths") or []:
        if path.get("isEventGroup") and path.get("sportType") == want_sport_type:
            return path.get("title") or default
    return default


def _to_normalized(match: dict, sport: str = "tennis") -> NormalizedEvent | None:
    """One board match -> a moneyline NormalizedEvent, or None if it isn't a
    head-to-head fixture (an outright carries no home/away pair). A side whose
    Match Result price is suspended keeps its name but a None price, so the
    fixture still lines up with its counterpart on other bookies."""
    home, away = match.get("homeTeam"), match.get("awayTeam")
    if not home or not away or not home.get("title") or not away.get("title"):
        return None
    start_time = datetime.fromisoformat(match["startTime"].replace("Z", "+00:00"))
    odds_a = (home.get("win") or {}).get("price")
    odds_b = (away.get("win") or {}).get("price")
    return NormalizedEvent(
        bookie="palmerbet",
        event_id=match["eventId"],
        sport=sport,
        competition=_competition(match, sport),
        start_time=start_time,
        side_a=home["title"],
        side_b=away["title"],
        odds_a=odds_a if _is_priced(odds_a) else None,
        odds_b=odds_b if _is_priced(odds_b) else None,
        is_live=start_time <= datetime.now(timezone.utc),
    )


def _bulk_props(match: dict) -> list[PropCategory]:
    """The whole-match markets available inline on the board sweep: the moneyline
    (from homeTeam/awayTeam .win) and whatever `additionalMarkets` the match
    carries (Games Handicap, Total Games) -- each already outcome-and-line
    complete, so no price call is needed. This is the scanner's per-match view."""
    categories: list[PropCategory] = []

    moneyline = _moneyline_outcomes(match)
    if moneyline:
        categories.append(
            PropCategory(
                align_key="match_winner",
                label=label_for("match_winner", fallback="Match Result"),
                lines=[PropLine(outcomes=moneyline)],
            )
        )

    lines_by_key: dict[str, list[PropLine]] = {}
    fallback_labels: dict[str, str] = {}
    for market in match.get("additionalMarkets") or []:
        title = market.get("title") or ""
        align_key = palmerbet_align_key(title)
        handicap = market.get("handicap")
        outcomes = [
            outcome
            for raw in market.get("outcomes") or []
            if (outcome := _list_outcome(raw, handicap)) is not None
        ]
        if not outcomes:
            continue
        fallback_labels.setdefault(align_key, title)
        lines_by_key.setdefault(align_key, []).append(PropLine(outcomes=outcomes))

    categories.extend(
        PropCategory(
            align_key=align_key,
            label=label_for(align_key, fallback=fallback_labels[align_key]),
            lines=lines,
        )
        for align_key, lines in lines_by_key.items()
    )
    return categories


def _footy_bulk_props(match: dict, align_fn) -> list[PropCategory]:
    """The whole-match footy markets available inline on the board sweep: the
    moneyline plus the Line / Total Score ladders in `additionalMarkets` (each
    already outcome-and-price complete). The scanner's per-match view; the
    player props and per-team totals stay behind the per-match detail call, the
    same bulk-vs-per-match split as tennis/MLB."""
    categories: list[PropCategory] = []

    moneyline = _moneyline_outcomes(match)
    if moneyline:
        categories.append(
            PropCategory(
                align_key="match_winner",
                label=label_for("match_winner", fallback="Match Result"),
                lines=[PropLine(outcomes=moneyline)],
            )
        )

    lines_by_key: dict[str, list[PropLine]] = {}
    fallback_labels: dict[str, str] = {}
    for market in match.get("additionalMarkets") or []:
        title = market.get("title") or ""
        align_key = align_fn(title)
        raw_outcomes = market.get("outcomes") or []
        # Same clean-Over/Under guard as the detail path (see _FOOTY_TOTAL_KEYS).
        if align_key in _FOOTY_TOTAL_KEYS and not all(
            _looks_over_under(raw.get("title") or "") for raw in raw_outcomes if _is_priced(raw.get("price"))
        ):
            align_key = f"palmerbet_only:{title}"
        outcomes = [
            PropOutcome(label=_footy_norm(raw.get("title") or ""), price=raw["price"])
            for raw in raw_outcomes
            if _is_priced(raw.get("price"))
        ]
        if not outcomes:
            continue
        fallback_labels.setdefault(align_key, title)
        lines_by_key.setdefault(align_key, []).append(PropLine(outcomes=outcomes))

    categories.extend(
        PropCategory(
            align_key=align_key,
            label=label_for(align_key, fallback=fallback_labels[align_key]),
            lines=lines,
        )
        for align_key, lines in lines_by_key.items()
    )
    return categories


def _moneyline_outcomes(match: dict) -> list[PropOutcome]:
    outcomes: list[PropOutcome] = []
    for team in (match.get("homeTeam"), match.get("awayTeam")):
        if not team:
            continue
        price = (team.get("win") or {}).get("price")
        if _is_priced(price):
            outcomes.append(PropOutcome(label=team["title"], price=price))
    return outcomes if len(outcomes) == 2 else []


def _outcome_label(title: str, handicap) -> str:
    """Palmerbet quotes its Over/Under totals as a bare "Over"/"Under" with the
    line only on the market (Total Sets, per-set Total Games); every other
    outcome already spells the line into its own label. Re-attach the market's
    line to the bare form so it clusters ("Over" + 2.5 -> "Over 2.5"), and pass
    an already-self-describing label straight through."""
    if title in ("Over", "Under") and isinstance(handicap, (int, float)):
        return f"{title} {handicap:g}"
    return title


def _list_outcome(raw: dict, handicap) -> PropOutcome | None:
    """An outcome from the board sweep's inline `additionalMarkets`, where the
    price is a flat `price` field."""
    price = raw.get("price")
    if not _is_priced(price):
        return None
    return PropOutcome(label=_outcome_label(raw.get("title") or "", handicap), price=price)


def _detail_price(raw: dict) -> float | None:
    """The current price of an outcome from a per-market price call, where it
    lives at prices[].priceSnapshot.current (name "Fixed")."""
    for entry in raw.get("prices") or []:
        current = (entry.get("priceSnapshot") or {}).get("current")
        if _is_priced(current):
            return current
    return None


def _detail_outcome(raw: dict, handicap) -> PropOutcome | None:
    price = _detail_price(raw)
    if price is None:
        return None
    return PropOutcome(label=_outcome_label(raw.get("title") or "", handicap), price=price)


# -- Horse racing ----------------------------------------------------------


def _parse_racing_time(value: str | None) -> datetime | None:
    """Parse Palmerbet's ISO racing timestamp ("2026-07-27T02:00:00Z") to an
    aware UTC datetime, or None when absent/unparseable."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _racing_price(outcome: dict | None) -> float | None:
    """The current NSW price of a Win/Place outcome, decimal, or None. Prices
    live per state under prices[].priceSnapshot.current; only the NSW entry is
    read (see _RACING_PRICE_STATE). A 0.0/<=1.0 current means the runner isn't
    currently priced (not the same as scratched) -> None, exactly as _is_priced
    treats a suspended sports outcome."""
    if not outcome:
        return None
    for entry in outcome.get("prices") or []:
        if entry.get("name") == _RACING_PRICE_STATE:
            current = (entry.get("priceSnapshot") or {}).get("current")
            return current if _is_priced(current) else None
    return None


def _to_race_event(detail: dict) -> RaceEvent | None:
    """Build a RaceEvent from a {race-href}/markets payload. None when the race
    carries no usable Win field.

    The response's `race` object embeds two markets, "Win" and "Place"; the Win
    market's outcomes ARE the field, each carrying the saddlecloth number in
    `runnerNumber`, the horse in `title`, and its own status. An outcome
    `status` of "Inactive" is Palmerbet's scratched flag (cross-checked live
    against CrownBet's SCRATCHED for the same horse) -> RaceRunner.scratched;
    the place price is matched onto the runner by number. Prices are already
    DECIMAL, so no odds conversion is done. Barrier is NOT carried by this
    priced endpoint (it lives only on the separate, unpriced field call, and is
    display-only), so it stays None."""
    race = detail.get("race") or {}
    start = _parse_racing_time(race.get("startTime"))
    if start is None:
        return None
    number = race.get("number")
    if number is None:
        return None
    markets = {m.get("title"): m for m in race.get("markets") or []}
    win_market = markets.get("Win") or {}
    place_by_number = {
        o.get("runnerNumber"): o for o in (markets.get("Place") or {}).get("outcomes") or []
    }

    runners: list[RaceRunner] = []
    for outcome in win_market.get("outcomes") or []:
        runner_number = outcome.get("runnerNumber")
        if runner_number is None:
            continue
        scratched = (outcome.get("status") or "").lower() != "active"
        runners.append(
            RaceRunner(
                number=int(runner_number),
                name=outcome.get("title") or "",
                win_odds=_racing_price(outcome),
                place_odds=_racing_price(place_by_number.get(runner_number)),
                scratched=scratched,
            )
        )
    if not runners:
        return None

    venue = (race.get("venue") or {}).get("title") or ""
    return RaceEvent(
        bookie="palmerbet",
        event_id=str(race.get("eventId")),
        race_type="thoroughbred",
        venue=venue,
        race_number=int(number),
        start_time=start,
        runners=tuple(runners),
        country=race.get("country"),
        meeting_name=venue,
    )

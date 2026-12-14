"""Betfair Exchange (api.betfair.com) tennis client.

Reference: docs/betfair.txt. Unlike every other client in this app,
Betfair's Betting API isn't a public/guest endpoint reverse-engineered
from a HAR capture -- it's the official, authenticated Sports AP(ING)
JSON-RPC API, requiring a registered Application Key plus a logged-in
session token (see _login_locked). Credentials are read from the environment
(BETFAIR_APP_KEY / BETFAIR_USERNAME / BETFAIR_PASSWORD), loaded from a
.env file at the project root if present -- see _load_dotenv. Nothing
else in this file, or the app, needs to change once those are set.

Being an exchange, Betfair quotes both sides of the book: the best price
available to back a selection, and the best price available to *lay* it
(bet against). That IS a bid/ask spread, so it's reported exactly the way
Polymarket's and Kalshi's probability order books are (see
bookies/polymarket.py's module docstring for the convention): lay is the
bid, back the ask, the headline price is their implied-probability
midpoint, and the book is quoted alongside as "lay@back" -- e.g.
"1.98 (2.10@1.90)" under a tight spread, "2.10@1.90" when it's wide.

The midpoint isn't tradeable, so as with Polymarket/Kalshi the executable
back price is carried separately -- executable_odds_a/b on the overview,
PropOutcome.executable_price on the per-match sheet -- and that, not the
displayed midpoint, is what best-odds highlighting and arb detection read.
With no lay side offered at all (an empty ladder), there's no book to
quote and the outcome degrades to the plain back price, reading exactly
like every other bookie's.

Two price sources, user-switchable
----------------------------------
BETFAIR_APP_KEY is a *delayed* application key (getDeveloperAppKeys reports
delayData=True on it; the account's live key exists but is active=False --
that's the one Betfair charges to switch on). Everything this app reads
through RPC_URL therefore arrives stale, and measurably so. Two 2s-cadence
head-to-heads across a greyhound jump on 2026-08-06 put the delayed key at a
**median 72-78s behind** the exchange's true state, p75 118-126s, worst
observed 179s -- and it isn't a clean fixed delay: 125 of 149 consecutive
samples reported a totalMatched *lower* than a previous sample, i.e. the
delayed tier is served from a pool of replicas each lagging by its own
random amount, so consecutive polls jump backwards in time and a market
that has already suspended flaps back to OPEN (24 of 30 samples did).

The exchange's own website reads the same prices undelayed, and the switch
is the *application key*, not the session: ero.betfair.com.au (LIVE_FEED_URL,
the endpoint betfair.com.au's market pages poll) answers with
isMarketDataDelayed=false when called with the site's own app key
(LIVE_FEED_APP_KEY) AND a logged-in ssoid cookie. Verified live, all four
combinations:

    _ak=<our delay key>  + ssoid  ->  delayed      (the key sets the tier)
    _ak=<site key>       + no cookie -> delayed    (the cookie proves customer)
    _ak=<site key>       + ssoid  ->  LIVE
    _ak=<our delay key>  + no cookie -> HTTP 400

The ssoid may be the token _login_locked already mints under our own delay
key -- it is only proof of a logged-in customer, so no second credential is
needed. Measured against the same head-to-head clock the live feed sat at a
median 0s lag, never went backwards once (0 of 121 samples), and saw the
jump 50s before the delayed key did.

This is on by default (the user's call, 2026-10-16 -- a 70-180s-stale lay
side is close to useless for racing back/lay arbs near the jump). The UI's
"Betfair live prices" checkbox was removed the same day -- it's always on;
set_live_feed_enabled remains as a code-level switch (used by tests).

Racing goes one step further and has its prices PUSHED: the Exchange Stream
API under the same site key (betfair_stream.py, verified live there) streams
the board's win and place markets, and fetch_racing_board reads those books
first, polling ero only for markets the stream doesn't cover (while it's
connecting, down, or for a market whose image hasn't landed). The stream also
wakes the racing poller on every change (racing_wake), and logs every best-
price change and trade for racing history.
It is worth being clear-eyed that it uses Betfair's own web app key from
outside their web app, which is what the paid live-key activation exists to
sell. The official delayed path is kept intact underneath as the fallback so
a failure here degrades to stale prices rather than to no Betfair column at
all.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

from ..betfair_stream import BetfairStream
from ..models import NormalizedEvent, RaceEvent, RaceRunner
from ..racing import (
    GREYHOUND,
    HARNESS,
    RACING_BOARD_HORIZON,
    RACING_JUMP_GRACE,
    RACING_MAX_RACES,
    THOROUGHBRED,
    race_key,
)
from ..racing import race_key as racing_race_key  # fetch_racing_board shadows race_key locally
from ..odds_math import implied_probability
from ..props import (
    BETFAIR_AFL_PLAYER_OU_KEYS,
    PropCategory,
    PropLine,
    PropOutcome,
    betfair_afl_align_key,
    betfair_align_key,
    betfair_mlb_align_key,
    betfair_nba_align_key,
    betfair_nfl_align_key,
    betfair_nrl_align_key,
    label_for,
    n_plus_over_label,
    sets_count_threshold_labels,
)
from ..request_log import instrument_session
from ..text_normalize import name_tokens, token_overlap
from .base import BookieClient

_log = logging.getLogger(__name__)

IDENTITY_LOGIN_URL = "https://identitysso.betfair.com/api/login"
RPC_URL = "https://api.betfair.com/exchange/betting/json-rpc/v1"
# Account API -- only listCurrencyRates is used: the stream's sizes are GBP and
# the app speaks AUD (the account currency; verified via getAccountDetails).
ACCOUNT_RPC_URL = "https://api.betfair.com/exchange/account/json-rpc/v1"
GBP_RATE_TTL = 3600.0
# Racing's push feed on/off (betfair_stream.py). Only a client built through
# __init__ ever starts one, and only once fetch_racing_board runs -- the
# sports-grid clients never do, and nor do tests' hand-built clients.
RACING_STREAM_ENABLED = True
# The undelayed price source -- betfair.com.au's own market-page endpoint, and
# the app key that site sends with it. See the module docstring for the
# measurement and for why the key (not the session) is what sets the delay
# tier. Only reachable with a logged-in ssoid cookie alongside.
LIVE_FEED_URL = "https://ero.betfair.com.au/www/sports/exchange/readonly/v1/bymarket"
LIVE_FEED_APP_KEY = "nzIFcwyWhrlwYMrh"
# The projection ero needs to answer the same questions listMarketBook's
# EX_BEST_OFFERS does: market status/inplay/numberOfWinners (MARKET_STATE),
# per-runner ACTIVE/REMOVED (RUNNER_STATE) and the top-of-book ladders
# (RUNNER_EXCHANGE_PRICES_BEST). RUNNER_DESCRIPTION rides along because
# without it ero omits the runner's handicap, which the AFL/NRL player
# Over/Under lines are grouped by (_prop_lines_from_handicap_market).
LIVE_FEED_TYPES = "MARKET_STATE,RUNNER_DESCRIPTION,RUNNER_STATE,RUNNER_EXCHANGE_PRICES_BEST"
# Markets per ero call. Unlike listMarketBook's limit this is a payload-weight
# budget, not a market count: verified live, the site's own full projection
# (rules + metadata + licence) caps out at 25 markets and errors TOO_MUCH_DATA
# at 26, while the lean LIVE_FEED_TYPES projection above carried 40 *racing*
# markets -- the fattest fields there are -- and only failed at 45. So 25 is
# the same number for two-sided and racing markets with headroom either way,
# and the live path deliberately ignores _list_market_books' batch_size
# argument (which is sized for listMarketBook's very different weighting).
LIVE_FEED_BATCH_SIZE = 25
# Racing board fast path (see fetch_racing_board): how long the racing
# catalogue is reused, how often the WHOLE board is repriced (the hot races
# near the jump are repriced on every poll), and how far ahead of its time a
# race counts as hot.
RACING_CATALOGUE_TTL = 30.0
RACING_FULL_PRICE_SECONDS = 5.0
RACING_HOT_AHEAD = timedelta(minutes=5)  # = the store's NEAR_JUMP_WINDOW (was 3 min until 2026-10-17)
# ero is a browser endpoint behind Cloudflare and checks Origin/Referer.
LIVE_FEED_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:153.0) Gecko/20100101 Firefox/153.0",
    "Accept": "application/json, text/plain, */*",
    "Origin": "https://www.betfair.com.au",
    "Referer": "https://www.betfair.com.au/",
}
TENNIS_EVENT_TYPE_ID = "2"  # verified live via listEventTypes: {"id": "2", "name": "Tennis"}
# verified live via listEventTypes: {"id": "7511", "name": "Baseball"}
BASEBALL_EVENT_TYPE_ID = "7511"
# Betfair's eventTypeId 7511 covers every baseball league it lists (Korean
# Baseball, Japanese Baseball, MLB) under one id, distinguished only by each
# market's own `competition.name` -- filtered to this exactly, the same
# exclude-other-leagues-up-front pattern palmerbet.py/playup.py/crownbet.py/
# pinnacle.py already apply to their own boards.
MLB_COMPETITION_NAME = "Major League Baseball"
# AFL under eventTypeId 61420 ("Australian Rules"); NRL under 1477 ("Rugby
# League"). Both filtered by competition.name, the same exclude-other-leagues
# pattern MLB uses -- and for NRL it's load-bearing for correctness, not just
# tidiness: the "Super League" sibling's MATCH_ODDS is 3-WAY (has a Draw
# runner), so filtering to "NRL" keeps match_winner two-way (the len(runners)
# != 2 guard in _to_normalized is a second backstop). Verified live 2026-07-24.
AFL_EVENT_TYPE_ID = "61420"
AFL_COMPETITION_NAME = "AFL"
RL_EVENT_TYPE_ID = "1477"
NRL_COMPETITION_NAME = "NRL"
# NFL under eventTypeId 6423 ("American Football"), filtered by
# competition.name == "NFL" -- the same exclude-other-leagues pattern MLB/AFL/
# NRL use, and here it also excludes CFL (Canadian Football League), which
# shares the 6423 eventTypeId. Verified structurally via the live CFL board
# (same shape) on 2026-07-26; NFL per-game MATCH_ODDS markets are offseason/
# empty until the season opens ~September, so fetch_nfl_events correctly
# returns 0 games until then. marketTypeCodes=["MATCH_ODDS"] in the events
# catalogue excludes futures (SUPER_BOWL_WINNER etc.); the len(runners) != 2
# guard in _to_normalized is a second backstop.
AMERICAN_FOOTBALL_EVENT_TYPE_ID = "6423"
NFL_COMPETITION_NAME = "NFL"
# NBA under eventTypeId 7522 ("Basketball"), filtered to competition "NBA"
# (the same type carries Euroleague, CBA, NBB...). Verified live 2026-11-03.
BASKETBALL_EVENT_TYPE_ID = "7522"
NBA_COMPETITION_NAME = "NBA"
MATCH_ODDS = "MATCH_ODDS"
# Horse racing -- eventTypeId 7 ("Horse Racing") carries BOTH thoroughbred and
# harness (trots) AU cards; greyhounds are a separate eventTypeId (4339).
# Verified live 2026-07-27: within eventType 7 the market description's
# `raceType` field is "Flat" (thoroughbred) vs "Harness" (trots) -- the sole
# reliable code discriminator -- so eventType 7 is split on it rather than
# assumed thoroughbred. event.venue is the plain track name ("Ballarat", so it
# normalizes to match the other books), marketName is "R{n} {dist} {class}" (the
# race number). For thoroughbred/harness runner.runnerName is cloth-prefixed
# ("1. Deputy John Stone") and metadata carries CLOTH_NUMBER (saddlecloth) +
# STALL_DRAW (barrier); greyhounds (4339) carry NO CLOTH_NUMBER/TRAP metadata,
# so the box number is read from the same "N. " runnerName prefix instead
# (verified live: "1. Its A Chapple"). Betfair's marketBaseRate (seen 8.0 on the
# AU harness board) corroborates racing.py's per-state commission.
HORSE_RACING_EVENT_TYPE_ID = "7"
GREYHOUND_EVENT_TYPE_ID = "4339"
# The description.raceType value (eventType 7) that marks a harness/trots card;
# every other value (Flat, and the jumps codes Steeple/Hurdle) is thoroughbred.
RACING_HARNESS_RACE_TYPE = "Harness"
RACING_WIN = "WIN"
# Betfair racing PLACE markets are FAR thinner than the win markets (verified
# live 2026-07-28: away from the jump they're back-only, quoting a max-odds
# placeholder lay like back 2.2 / lay 250). The RAW best lay + its size are
# carried on the runner regardless (place_lay_odds / place_lay_size), so the
# sheet can show "lay@back" for a real two-sided place market exactly like the
# win market does; the place ARB then applies its own tightness+depth gate in
# racing.py (racing.PLACE_LAY_MAX_RATIO / PLACE_LAY_MIN_SIZE) so a phantom
# far-out lay can never seed a fabricated arb -- display and arb-eligibility are
# deliberately separate concerns.
# The separate "to be placed" (top-N finish) market per race -- its own
# marketType alongside WIN, under the SAME Betfair event as the win market, so
# the two join by event.id. Its runners carry the same CLOTH_NUMBER metadata
# (so they align to the win field by saddlecloth number), and its market
# description's `numberOfWinners` is how many places it pays (2 or 3) -- the
# figure the place back/lay arb is gated on (see racing.confirmed_place_positions).
RACING_PLACE = "PLACE"
# marketName starts "R{race number} ..."; and Betfair prefixes a racing
# runner's name with its cloth number and a dot ("1. Deputy John Stone"),
# which must be stripped or it breaks horse-name corroboration (racing.py).
_RACE_NUMBER_RE = re.compile(r"^R(\d+)\b")
_CLOTH_PREFIX_RE = re.compile(r"^\d+\.\s*")
# The saddlecloth/box number carried as the "N. " prefix of runnerName -- the
# greyhound fallback key, since eventType 4339 runners carry no CLOTH_NUMBER
# metadata (verified live). Same prefix thoroughbred/harness names also carry.
_LEADING_NUMBER_RE = re.compile(r"^(\d+)\.")
CATALOGUE_MAX_RESULTS = 1000  # listMarketCatalogue's documented hard cap; tennis never has more open MATCH_ODDS markets at once (262 live when checked)
# listMarketBook's per-request market limit with the EX_BEST_OFFERS price
# projection -- verified live: 40 markets succeeds, 50 fails with the
# API's TOO_MUCH_DATA error. This was measured on the two-sided sports'
# MATCH_ODDS markets, which carry exactly 2 runners each.
BOOK_BATCH_SIZE = 40
# Racing needs its OWN, far smaller batch: listMarketBook's response weight
# scales with the RUNNERS priced, not just the market count, and a racing WIN
# market is a full field (~12-20+ runners) versus MATCH_ODDS's 2. Forty racing
# markets in one call is ~10x the runner/price weight the 40 above was verified
# at -- a response big enough to run past the 20s RPC timeout (the "racing
# times out" symptom) and to risk the API's TOO_MUCH_DATA. Ten keeps each
# call's weight in the same ballpark as a 40-market two-sided call, so a full
# RACING_MAX_RACES board is a handful of quick calls instead of one slow one.
RACING_BOOK_BATCH_SIZE = 10
# -- Betfair Starting Price (racing history) ---------------------------------
# Each runner's actual BSP is on listMarketBook's runner `sp.actualSP` once the
# market's `bspReconciled` is true (set at the off). But reconciled is NOT
# final -- watched live 2026-10-16 (Bathurst, 1.263868197/8): a runner
# scratched at the barriers AFTER reconciliation flipped to REMOVED still
# carrying its actualSP, and every other runner's PLACE BSP was then
# re-derived (1.91 -> 1.9037, 1.51 -> 1.5065, ...). So a BSP is only read off a
# market whose status is CLOSED (settled, ~8 min after the off there), and
# REMOVED runners are dropped. CLOSED also sidesteps the delayed key's replica
# pool, which flapped a reconciled market back to OPEN/unreconciled.
# Read through the official RPC, never the live feed: ero's RUNNER_SP carries
# only the near/far projections, no actualSP (verified the same watch), and a
# settled number loses nothing to the delayed key's lag.
BSP_PRICE_DATA = ["SP_AVAILABLE", "SP_TRADED"]
# A recently-priced race's market ids are kept this long for the BSP sweep --
# the catalogue only lists markets that haven't closed yet, so a race's ids
# have to be remembered from the board poll that last saw it open.
BSP_MARKET_MEMORY = timedelta(hours=12)
# Events per listMarketCatalogue call in the whole-board props sweep. A
# tennis match carries well under 50 markets, so 20 events per call stays
# comfortably inside CATALOGUE_MAX_RESULTS -- which silently truncates
# rather than erroring, and a truncated catalogue would drop markets from
# whichever matches fell off the end.
CATALOGUE_EVENT_BATCH = 20

_AUTH_ERROR_CODES = {"INVALID_SESSION_INFORMATION", "NO_SESSION", "INVALID_APP_KEY"}

# Cents of implied probability between the lay (bid) and back (ask) sides,
# under which the midpoint is worth quoting as the headline price -- the
# same threshold and display convention as Polymarket/Kalshi (see
# bookies/polymarket.py), applied to the exchange's own book.
SPREAD_THRESHOLD_CENTS = 4

# Betfair quotes a scoreline with spaces around the dash ("M Bouzkova 6 - 0")
# where every other bookie's correct-score outcome is a bare "6-0". Left
# spaced, props.extract_point reads "6 - 3" as +3 (no sign captured across
# the space) instead of the -3 the "6-3" form parses to, landing Betfair's
# rows in different clustering buckets from everyone else's. Collapse the
# spaced dash between two score digits (only) back to the bare form.
_SPACED_SCORELINE_RE = re.compile(r"(\d)\s*-\s*(\d)")
_TRAILING_SCORELINE_RE = re.compile(r"\s+\d+\s*-\s*\d+\s*$")


def _best_contestant(fragment: str, contestants: list[str]) -> str | None:
    """The one match contestant a Betfair name fragment refers to, or None if
    it doesn't resolve to exactly one. Betfair abbreviates player names
    inconsistently across (and even within) a market -- "M Bouzkova" (a bare
    initial), "Je Bouzas Maneiro" (a two-letter stub), "Vero Podrez"/"Domi
    Salkova" (a truncated given name). None of those reliably cluster with the
    other bookies' full "Marie Bouzkova"/"Veronika Podrez" form -- a truncated
    given name in particular isn't a single-letter initial, so text_normalize's
    initial matching doesn't unify it. But against just the TWO known
    contestants of this match, a shared surname token is enough to pick the
    right one uniquely (the two players don't share a surname in practice), so
    match the fragment to whichever contestant it overlaps most and accept it
    only when that best is a strict, non-zero winner -- refuse to guess
    otherwise, same precedent as tab.py's _attribute_player_total_games."""
    if not contestants:
        return None
    fragment_tokens = name_tokens(fragment)
    ranked = sorted((token_overlap(fragment_tokens, name_tokens(c)), c) for c in contestants)
    if ranked and ranked[-1][0] > 0 and (len(ranked) == 1 or ranked[-1][0] > ranked[-2][0]):
        return ranked[-1][1]
    return None


def _recover_player_name(name: str, contestants: list[str] | None) -> str:
    """A bare Betfair runner name recovered to its full contestant name (for
    markets whose whole runner label is a player -- set winner, games
    handicap), leaving it untouched when it doesn't resolve or there are no
    contestants to match against."""
    if not contestants:
        return name
    return _best_contestant(name, contestants) or name


def _recover_correct_score_label(label: str, contestants: list[str]) -> str:
    """Like _recover_player_name, but for the scoreline-suffixed markets
    (correct score "M Bouzkova 6 - 0", set betting "M Sherif 2-0"): split the
    trailing scoreline off, recover the player fragment to its full contestant
    name, and rebuild "<full name> <bare score>". The spaced dash Betfair uses
    for correct score ("6 - 0") is collapsed to the bare "6-0" form either way
    so the score parses identically to every other bookie; falls back to that
    spacing-normalised label when the fragment doesn't resolve."""
    normalized = _SPACED_SCORELINE_RE.sub(r"\1-\2", label)
    score_match = _TRAILING_SCORELINE_RE.search(label)
    if score_match is None or not contestants:
        return normalized
    score = _SPACED_SCORELINE_RE.sub(r"\1-\2", score_match.group().strip())
    best = _best_contestant(label[: score_match.start()], contestants)
    return f"{best} {score}" if best is not None else normalized


def _response_json(response: "requests.Response", context: str):
    """response.json(), or a RuntimeError naming the HTTP status and a body
    snippet instead of the opaque "Expecting value: line 1 column 1 (char 0)"
    json.JSONDecodeError raises on a non-JSON body -- e.g. a Cloudflare
    rate-limit/challenge page in front of identitysso, which has no other
    distinguishing shape once .json() has already thrown."""
    try:
        return response.json()
    except ValueError as exc:
        snippet = response.text[:300].replace("\n", " ")
        raise RuntimeError(
            f"Betfair {context}: HTTP {response.status_code} returned non-JSON body: {snippet!r}"
        ) from exc


def _load_dotenv() -> None:
    """Reads KEY=VALUE lines from a .env file at the project root into
    os.environ, without overwriting anything already set there -- no new
    dependency needed for a format this trivial to parse."""
    env_path = Path(__file__).resolve().parents[2] / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip())


# -- Live-feed switch ---------------------------------------------------
#
# Process-wide rather than per-client on purpose: web/app.py::get_store builds
# one BetfairClient per sport and RacingStore builds another, so a flag stored
# on `self` would leave the user flipping the switch on the Overview and
# finding Racing still delayed. Same reasoning as request_log's cooldown state
# being keyed by bookie name rather than by session.
#
# `_live_feed_healthy` is what the switch's status text reports, and it is set
# by the fetch path, not by the switch: enabling the feed only states an
# intent, and whether the session is actually being served undelayed data is
# knowable solely from a real response. None = enabled but not yet exercised.
_live_feed_lock = threading.Lock()
_live_feed_enabled = True
_live_feed_healthy: bool | None = None
_live_feed_detail = ""


def live_feed_enabled() -> bool:
    with _live_feed_lock:
        return _live_feed_enabled


def set_live_feed_enabled(enabled: bool) -> None:
    """Switch Betfair's price source. Takes effect on the next fetch by any
    worker (they read live_feed_enabled() per call, so nothing needs
    restarting); the health fields reset because a state carried over from the
    previous stint would describe a feed that isn't running any more."""
    global _live_feed_enabled, _live_feed_healthy, _live_feed_detail
    with _live_feed_lock:
        if enabled != _live_feed_enabled:
            _live_feed_healthy = None
            _live_feed_detail = ""
        _live_feed_enabled = bool(enabled)


def _note_live_feed(healthy: bool, detail: str = "") -> None:
    """Record what the last live fetch actually did -- see _live_feed_healthy."""
    global _live_feed_healthy, _live_feed_detail
    with _live_feed_lock:
        _live_feed_healthy = healthy
        _live_feed_detail = detail


def live_feed_state() -> dict:
    """The switch's state for the UI: `status` is what to colour it, `label`
    the text beside the checkbox. Three states worth telling apart -- off (the
    official delayed key), live (undelayed data confirmed by a
    real response), and degraded (switched on but the fetch failed or came
    back delayed anyway, so the board is quietly running on the delayed
    fallback and the user should know)."""
    with _live_feed_lock:
        enabled, healthy, detail = _live_feed_enabled, _live_feed_healthy, _live_feed_detail
    if not enabled:
        return {"enabled": False, "status": "off", "label": "delayed (official key)", "detail": ""}
    if healthy is None:
        return {"enabled": True, "status": "pending", "label": "connecting…", "detail": ""}
    if healthy:
        return {"enabled": True, "status": "live", "label": "live", "detail": ""}
    return {
        "enabled": True,
        "status": "degraded",
        "label": "failed — using delayed",
        "detail": detail,
    }


def _live_market_nodes(payload: dict) -> list[dict]:
    """Every marketNode in an ero response, flattened out of its
    eventTypes/eventNodes nesting (which this app has no use for -- the
    catalogue already supplied event structure)."""
    nodes: list[dict] = []
    for event_type in payload.get("eventTypes") or []:
        for event_node in event_type.get("eventNodes") or []:
            nodes.extend(event_node.get("marketNodes") or [])
    return nodes


def _book_from_market_node(node: dict) -> dict:
    """One ero marketNode reshaped into the listMarketBook dict the rest of
    this module reads, so nothing downstream can tell the two sources apart.

    The two payloads carry the same facts under different nesting: ero puts
    market fields under `state` and runner fields under `state`/`exchange`,
    where listMarketBook has them flat and under `ex`. Field-for-field
    verified live against listMarketBook on the same markets at the same
    moment (racing WIN, racing PLACE, and a two-sided MATCH_ODDS): identical
    status/inplay/betDelay/numberOfWinners, identical runner sets, identical
    ladder entry keys (price/size), and -- the case that matters for racing --
    scratched runners present in both with status REMOVED rather than dropped
    from the field. Prices differ, of course; that's the point.

    numberOfWinners is the load-bearing one for racing: it's how many places a
    PLACE market pays, it is NULL in the catalogue, and _place_index reads it
    off the book. ero carries it on `state` (seen 3 on an 8+-runner field)."""
    state = node.get("state") or {}
    runners = []
    for runner in node.get("runners") or []:
        runner_state = runner.get("state") or {}
        exchange = runner.get("exchange") or {}
        runners.append(
            {
                "selectionId": runner.get("selectionId"),
                "handicap": runner.get("handicap", 0.0),
                "status": runner_state.get("status"),
                "lastPriceTraded": runner_state.get("lastPriceTraded"),
                "totalMatched": runner_state.get("totalMatched"),
                "ex": {
                    "availableToBack": exchange.get("availableToBack") or [],
                    "availableToLay": exchange.get("availableToLay") or [],
                },
            }
        )
    return {
        "marketId": node.get("marketId"),
        "isMarketDataDelayed": node.get("isMarketDataDelayed"),
        "status": state.get("status"),
        "inplay": state.get("inplay"),
        "betDelay": state.get("betDelay"),
        "numberOfWinners": state.get("numberOfWinners"),
        "totalMatched": state.get("totalMatched"),
        "runners": runners,
    }


def _actual_sps(book: dict | None, numbers: dict[int, int]) -> dict[int, float]:
    """{saddlecloth number: final BSP} off one listMarketBook market, or {}
    until the market is settled (CLOSED + reconciled -- see BSP_PRICE_DATA's
    comment for why reconciled alone isn't final). Scratched (REMOVED) runners
    are left out. `numbers` maps the market's selectionIds to saddlecloth
    numbers (from the catalogue the board read)."""
    if not book or book.get("status") != "CLOSED" or not book.get("bspReconciled"):
        return {}
    out = {}
    for runner in book.get("runners", []):
        if runner.get("status") == "REMOVED":
            continue
        sp = (runner.get("sp") or {}).get("actualSP")
        number = numbers.get(runner.get("selectionId"))
        # Betfair writes a sentinel (NaN/Infinity) for a runner with no SP --
        # only a real decimal price is kept.
        if number is not None and isinstance(sp, (int, float)) and 1.0 < sp < 1e6:
            out[number] = float(sp)
    return out


def _racing_runner_number(runner: dict) -> int | None:
    """A racing runner's saddlecloth/box number -- the cross-book alignment key
    -- from a catalogue runner dict: the CLOTH_NUMBER metadata
    (thoroughbred/harness) or, for greyhounds which carry none, the "N. " prefix
    of runnerName. None when neither yields a positive number (never invent one).
    Shared by the win and place market readers so a runner lines up across the
    two markets by the same number."""
    metadata = runner.get("metadata") or {}
    cloth = metadata.get("CLOTH_NUMBER")
    if cloth and str(cloth).isdigit() and int(cloth) > 0:
        return int(cloth)
    lead = _LEADING_NUMBER_RE.match(runner.get("runnerName") or "")
    return int(lead.group(1)) if lead and int(lead.group(1)) > 0 else None


def _selection_numbers(market: dict) -> dict[int, int]:
    """{selectionId: saddlecloth number} for one catalogue racing market."""
    out = {}
    for runner in market.get("runners", []):
        number = _racing_runner_number(runner)
        if number is not None:
            out[runner["selectionId"]] = number
    return out


def _parse_racing_time(value: str | None) -> datetime | None:
    """Betfair's marketStartTime ("2026-07-27T02:00:00.000Z") to an aware UTC
    datetime, or None when absent/unparseable."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _best_back(runner_book: dict) -> float | None:
    prices = (runner_book.get("ex") or {}).get("availableToBack") or []
    return prices[0]["price"] if prices else None


def _best_back_size(runner_book: dict) -> float | None:
    """Stake available to back at _best_back's price right now -- the same
    top-of-book EX_BEST_OFFERS entry, just its `size` instead of its `price`.
    None alongside _best_back's None (an empty ladder). This is top-of-book
    depth only: a stake bigger than this would walk to a worse price, which
    this app doesn't attempt to model (it already only ever quotes the
    top-of-book price itself -- see the module docstring)."""
    prices = (runner_book.get("ex") or {}).get("availableToBack") or []
    return prices[0].get("size") if prices else None


def _back_levels(runner_book: dict) -> tuple[tuple[float, float], ...] | None:
    """The back ladder EX_BEST_OFFERS returns (3 levels by default), best
    first, as (odds, stake): what PropOutcome.levels records for sizing."""
    prices = (runner_book.get("ex") or {}).get("availableToBack") or []
    # A 1.01 rung is a placeholder, never a real market (the same rule that
    # drops a ladder rung whose best back is 1.01).
    out = tuple((p["price"], p["size"]) for p in prices[:3] if p.get("price", 0) > 1.01 and p.get("size"))
    return out or None


def _lay_as_under_levels(runner_book: dict) -> tuple[tuple[float, float], ...] | None:
    """The lay ladder read as backing "No" (see _lay_as_under_outcome): a lay
    at L is No at L/(L-1), stakeable size * (L-1) (the layer's liability)."""
    prices = (runner_book.get("ex") or {}).get("availableToLay") or []
    out = tuple(
        (p["price"] / (p["price"] - 1.0), p["size"] * (p["price"] - 1.0))
        for p in prices[:3] if p.get("price") and 1.0 < p["price"] < 1000 and p.get("size")
    )
    return out or None


def _best_lay(runner_book: dict) -> float | None:
    """Best price currently available to *lay* (bet against) this selection
    -- the ask side of the exchange's book to _best_back's bid. Same shape,
    from the same EX_BEST_OFFERS projection; None when nobody's offering to
    take a lay right now (an empty ladder), same as _best_back."""
    prices = (runner_book.get("ex") or {}).get("availableToLay") or []
    return prices[0]["price"] if prices else None


def _best_lay_size(runner_book: dict) -> float | None:
    """Stake available to LAY at _best_lay's price right now -- the top-of-book
    availableToLay size, the depth the racing place arb's gate reads. None
    alongside an empty lay ladder."""
    prices = (runner_book.get("ex") or {}).get("availableToLay") or []
    return prices[0].get("size") if prices else None


def _price_and_display(back: float, lay: float | None) -> tuple[float, str | None, float | None, str | None]:
    """Quote a Betfair outcome the same way Polymarket/Kalshi are quoted
    (see bookies/polymarket.py's module docstring): the exchange's two
    sides ARE a bid/ask book, so `lay` is the bid (the lower probability,
    higher decimal) and `back` the ask (what buying in costs right now).

    Returns (price, display, executable_price, display_percent). Under a
    SPREAD_THRESHOLD_CENTS spread the headline is the bid/ask midpoint with
    the book alongside -- "1.98 (2.10@1.90)" -- otherwise just the book,
    "2.10@1.90". `price` is the midpoint, `executable_price` the back price
    that best-odds highlighting and arb detection actually run on.

    With no lay side offered (an empty ladder) there's no book to quote, so
    this degrades to the plain back price with no overrides and the outcome
    reads exactly like every other bookie's."""
    if lay is None:
        return back, None, None, None
    bid, ask = implied_probability(lay), implied_probability(back)
    mid = (bid + ask) / 2
    if not (0.0 < mid < 1.0):
        return back, None, None, None
    price = 1.0 / mid
    mid_pct = f"{mid * 100:.1f}%"
    if (ask - bid) * 100 < SPREAD_THRESHOLD_CENTS:
        return (
            price,
            f"{price:.2f} ({lay:.2f}@{back:.2f})",
            back,
            f"{mid_pct} ({bid * 100:.1f}%@{ask * 100:.1f}%)",
        )
    return price, f"{lay:.2f}@{back:.2f}", back, f"{bid * 100:.1f}%@{ask * 100:.1f}%"


def _outcome_from_book_runner(label: str, runner_book: dict) -> PropOutcome | None:
    """One priced PropOutcome from a listMarketBook runner, or None when
    the back ladder is empty (nothing to quote)."""
    back = _best_back(runner_book)
    if back is None:
        return None
    price, display, executable_price, display_percent = _price_and_display(back, _best_lay(runner_book))
    return PropOutcome(
        label=label,
        price=price,
        display=display,
        executable_price=executable_price,
        display_percent=display_percent,
        available_size=_best_back_size(runner_book),
        levels=_back_levels(runner_book),
    )


# Betfair's whole-match totals/handicap markets (COMBINED_TOTAL, HANDICAP)
# are ladders: one marketType, many alternate lines, and -- unlike every
# other market -- the SAME selectionId repeats once per line, with the line
# value carried on the runner's own `handicap` field (in listMarketBook)
# rather than in its name. The runner NAME is still stable per selectionId
# ("Over"/"Under", or the player), so it's taken from the catalogue; the
# line and price come from each book runner. See docs/betfair.txt section 6.
_SETS_WORD_TO_COUNT = {"two sets": 2, "three sets": 3, "four sets": 4, "five sets": 5}


def _names_by_selection(market: dict) -> dict[int, str]:
    return {r["selectionId"]: r["runnerName"] for r in market.get("runners", [])}


def _number_of_sets_line(market: dict, book: dict) -> PropLine | None:
    """Translate Betfair's "Two Sets"/"Three Sets" exhaustive-count outcomes
    into the Over/Under-threshold shape every other bookie's match_total_sets
    uses (e.g. "Under 2.5"/"Over 2.5"), so this clusters with them. Only the
    word->count parse is Betfair's own; the trust rule and threshold arithmetic
    are props.sets_count_threshold_labels, shared with ladbrokes.py and
    sportsbet.py's equivalents. None (an untranslatable shape, e.g. a
    best-of-5 "Four Sets"/"Five Sets" pair) leaves the caller to keep the
    market under its own namespaced key rather than force a lossy fit."""
    names = _names_by_selection(market)
    parsed = []
    for runner in book.get("runners", []):
        count = _SETS_WORD_TO_COUNT.get(names.get(runner["selectionId"], "").strip().lower())
        if count is None:
            return None
        parsed.append((runner, count))
    labels = sets_count_threshold_labels([count for _, count in parsed])
    if labels is None:
        return None
    outcomes = []
    for (runner, _count), label in zip(parsed, labels):
        outcome = _outcome_from_book_runner(label, runner)
        if outcome is not None:
            outcomes.append(outcome)
    return PropLine(outcomes=outcomes) if outcomes else None


def _ladder_outcome(label: str, runner_book: dict) -> PropOutcome | None:
    """A ladder rung's outcome, or None when its best back is Betfair's
    minimum price (1.01). On an alternate handicap/total rung that's never a
    market -- it's the only price on a line nobody trades (caught live
    2026-11-03: "1.01" / "990.00@1.01" on nearly every NBA alternate spread and
    total rung), and it can never be a best price, so it only cluttered every
    row. A real 1.01 favourite in a match-odds market is untouched (that path
    doesn't go through here)."""
    back = _best_back(runner_book)
    if back is None or back <= _BETFAIR_MIN_PRICE + 1e-9:
        return None
    return _outcome_from_book_runner(label, runner_book)


_BETFAIR_MIN_PRICE = 1.01


def _combined_total_lines(market: dict, book: dict) -> list[PropLine]:
    """One PropLine per alternate total ("Over 21.5"/"Under 21.5"). The
    Over and Under runners for a given line share the same `handicap` value
    (the line itself), so grouping the book runners by that value pairs each
    Over with its Under -- the mutually-exclusive/exhaustive unit arb
    detection needs (see props.build_outcome_rows)."""
    names = _names_by_selection(market)
    by_line: dict[float, list[PropOutcome]] = defaultdict(list)
    for runner in book.get("runners", []):
        line_value = runner.get("handicap")
        if line_value is None:
            continue
        outcome = _ladder_outcome(f"{names.get(runner['selectionId'], '')} {line_value:.1f}", runner)
        if outcome is not None:
            by_line[line_value].append(outcome)
    return [PropLine(outcomes=outcomes) for _, outcomes in sorted(by_line.items()) if outcomes]


def _handicap_lines(market: dict, book: dict, contestants: list[str] | None = None) -> list[PropLine]:
    """One PropLine per alternate games handicap ("Veronika Podrez -1.5"/
    "Carol Young Suh Lee +1.5"). Each line quotes one player at handicap +h
    and the other at -h; the two are complementary, so they're grouped into
    one line by keying on the handicap as seen from a single reference player
    (whichever runner comes first): a runner keeps its own signed handicap for
    its label, but the group key negates it for the non-reference player, so
    player A @ -h and player B @ +h land in the same group (their MECE pair).

    The handicap market's own runner names are abbreviated ("Vero Podrez",
    "Domi Salkova") differently from the full names other bookies quote, so
    they're recovered to the match contestants first -- otherwise a truncated
    given name spawns a duplicate row alongside the other bookies' full-name
    row at the same line (caught live: Podrez v Suh Lee, Salkova)."""
    names = _names_by_selection(market)
    runners = book.get("runners", [])
    reference_selection = runners[0]["selectionId"] if runners else None
    by_key: dict[float, list[PropOutcome]] = defaultdict(list)
    for runner in runners:
        handicap = runner.get("handicap")
        if handicap is None:
            continue
        name = _recover_player_name(names.get(runner["selectionId"], ""), contestants)
        outcome = _ladder_outcome(f"{name} {handicap:+.1f}", runner)
        if outcome is None:
            continue
        group_key = handicap if runner["selectionId"] == reference_selection else -handicap
        by_key[group_key].append(outcome)
    return [PropLine(outcomes=outcomes) for _, outcomes in sorted(by_key.items()) if outcomes]


# AFL player Over/Under markets (marketType UNDIFFERENTIATED) name the player
# only in the market ("Player Disposals - Tom Sparrow"); the two runners are a
# bare "Over 32.5 Disposals"/"Under 32.5 Disposals". Reattach the player and
# drop the trailing stat word so each outcome reads "{Player} Over 32.5" -- the
# exact form sportsbet.py's _footy_player_ou_outcomes produces, so Betfair's
# line clusters with (and arbs against) the other bookies' player props and
# their matching win-only "N+" rungs. See props.betfair_afl_align_key.
_BETFAIR_FOOTY_OU_RE = re.compile(r"\b(Over|Under)\b\s+(\d+(?:\.\d+)?)", re.IGNORECASE)


def _footy_player_from_market_name(market_name: str) -> str:
    """The player a footy player-prop market names after " - " ("Player
    Disposals - Tom Sparrow" -> "Tom Sparrow"); "" if there's no such suffix."""
    _prefix, sep, player = market_name.partition(" - ")
    return player.strip() if sep else ""


def _footy_player_ou_line(market: dict, book: dict, player: str) -> PropLine | None:
    """One PropLine for an AFL player Over/Under market, its runners rebuilt to
    "{Player} Over 32.5"/"{Player} Under 32.5" so they cluster with the other
    bookies. A runner whose name carries no Over/Under+line is dropped."""
    book_by_selection = {r["selectionId"]: r for r in book.get("runners", [])}
    outcomes = []
    for runner in market.get("runners", []):
        runner_book = book_by_selection.get(runner["selectionId"])
        if runner_book is None:
            continue
        match = _BETFAIR_FOOTY_OU_RE.search(runner.get("runnerName", ""))
        if match is None:
            continue
        label = f"{player} {match.group(1).title()} {match.group(2)}"
        outcome = _outcome_from_book_runner(label, runner_book)
        if outcome is not None:
            outcomes.append(outcome)
    return PropLine(outcomes=outcomes) if outcomes else None


def _lay_as_under_outcome(label: str, runner_book: dict) -> PropOutcome | None:
    """The "No" side of a yes/no runner, priced off the exchange's LAY book:
    laying Yes at L risks L-1 to win 1, i.e. backing No at L/(L-1). The No
    side's own bid is likewise the Yes back price B mirrored, B/(B-1). Its
    stake depth is the lay size times L-1 (the layer's liability). None when
    nobody is offering a lay (an empty availableToLay -- caught live
    2026-11-04 on Ameer Abdullah's anytime TD: back 6.2 offered, no lay)."""
    lay = _best_lay(runner_book)
    if lay is None or lay <= 1.0:
        return None
    back = _best_back(runner_book)
    under_back = lay / (lay - 1.0)
    under_lay = back / (back - 1.0) if back is not None and back > 1.0 else None
    price, display, executable_price, display_percent = _price_and_display(under_back, under_lay)
    lay_size = _best_lay_size(runner_book)
    return PropOutcome(
        label=label,
        price=price,
        display=display,
        executable_price=executable_price,
        display_percent=display_percent,
        available_size=lay_size * (lay - 1.0) if lay_size is not None else None,
        levels=_lay_as_under_levels(runner_book),
    )


def _footy_tryscorer_lines(market: dict, book: dict) -> list[PropLine]:
    """One PropLine per player for the NRL "To Score A Try" / NFL "To Score
    A Touchdown" (anytime scorer) market, whose runners are bare player names.
    Each becomes "{Player} Over 0.5" via n_plus_over_label(player, 1), plus
    "{Player} Under 0.5" priced off that runner's lay book (see
    _lay_as_under_outcome) -- an exchange runner IS a two-sided yes/no
    market. Never a PropLine shared across players, so unrelated players in
    the one market can't be read as complementary legs (same treatment as
    sportsbet.py's win-only ladders)."""
    book_by_selection = {r["selectionId"]: r for r in book.get("runners", [])}
    lines = []
    for runner in market.get("runners", []):
        runner_book = book_by_selection.get(runner["selectionId"])
        if runner_book is None:
            continue
        player = runner.get("runnerName", "")
        outcomes = [
            o
            for o in (
                _outcome_from_book_runner(n_plus_over_label(player, 1), runner_book),
                _lay_as_under_outcome(f"{player} Under 0.5", runner_book),
            )
            if o is not None
        ]
        if outcomes:
            lines.append(PropLine(outcomes=outcomes))
    return lines


class BetfairClient(BookieClient):
    name = "betfair"
    poll_interval_seconds = 15.0

    def __init__(self) -> None:
        _load_dotenv()
        self._app_key = os.environ.get("BETFAIR_APP_KEY", "")
        self._username = os.environ.get("BETFAIR_USERNAME", "")
        self._password = os.environ.get("BETFAIR_PASSWORD", "")
        self._session = requests.Session()
        instrument_session(self._session, self.name)
        # Separate session for the live feed: a different host (ero, behind
        # Cloudflare) with its own cookies, kept off the API session so an
        # ssoid cookie can never leak onto an api.betfair.com call. Logged and
        # rate-limit-cooled under the same "betfair" name, which is what we
        # want -- one book, one budget.
        self._live_session = requests.Session()
        instrument_session(self._live_session, self.name)
        self._session_token: str | None = None
        # DataStore runs this same client's poll and market-scan loops on two
        # separate threads (see datastore.py's _Poller/_Scanner),
        # so a token expiry hitting both concurrently would otherwise fire two
        # simultaneous logins -- observed live to trip Betfair/Cloudflare's
        # abuse protection on identitysso, which answers with a challenge page
        # instead of the usual JSON body. Serializing the refresh, with a
        # double-check so a thread that lost the race just reuses the token
        # its rival already fetched, keeps this to one login per expiry.
        self._auth_lock = threading.Lock()
        # race key -> (start, win market id, {selectionId: number}, place market
        # id or None, {selectionId: number}) for every race the board has
        # priced, so fetch_racing_bsp can find markets that have since left
        # the catalogue. Written by the board poller, read by the BSP sweep.
        self._bsp_markets: dict[str, tuple[datetime, str, dict, str | None, dict]] = {}
        self._bsp_lock = threading.Lock()
        # Racing board fast path (fetch_racing_board; only the racing poller
        # thread touches these): the cached catalogue as (monotonic fetched-at,
        # win market by id, race code by id, place market by race), every
        # priced market's latest book, and when the whole board was last priced.
        self._racing_cat: tuple[float, dict, dict, dict] | None = None
        self._racing_books: dict[str, dict] = {}
        self._racing_full_at = 0.0
        # Racing's push feed: created by the first fetch_racing_board (see
        # _racing_stream). racing_wake is what it sets on every change.
        self._stream_enabled = RACING_STREAM_ENABLED
        self._stream: BetfairStream | None = None
        self.racing_wake = threading.Event()
        # market id -> (history race key, "win"|"place", {selectionId: number})
        # for every market on the board, so drain_racing_stream can file the
        # stream's events under the race/runner history knows them by.
        self._stream_meta: dict[str, tuple[str, str, dict[int, int]]] = {}
        self._gbp_rate: tuple[float, float] | None = None  # (monotonic fetched-at, GBP->AUD)

    def _login_locked(self) -> None:
        """The actual login POST. Caller must hold _auth_lock."""
        response = _response_json(
            self._session.post(
                IDENTITY_LOGIN_URL,
                headers={
                    "X-Application": self._app_key,
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Accept": "application/json",
                },
                data={"username": self._username, "password": self._password},
                timeout=20,
            ),
            context="login",
        )
        if response.get("status") != "SUCCESS":
            raise RuntimeError(f"Betfair login failed: {response.get('status')} {response.get('error')}")
        self._session_token = response["token"]

    def _refresh_login(self, stale_token: str | None) -> None:
        """Re-login unless another thread already refreshed past stale_token
        while this one was waiting on the lock -- see _auth_lock."""
        with self._auth_lock:
            if self._session_token == stale_token:
                self._login_locked()

    def _rpc(self, method: str, params: dict) -> list:
        if self._session_token is None:
            self._refresh_login(None)
        for attempt in range(2):
            token = self._session_token
            response = _response_json(
                self._session.post(
                    RPC_URL,
                    headers={
                        "X-Application": self._app_key,
                        "X-Authentication": token,
                        "Content-Type": "application/json",
                    },
                    json=[{"jsonrpc": "2.0", "method": method, "params": params, "id": 1}],
                    timeout=20,
                ),
                context="RPC",
            )[0]
            if "error" not in response:
                return response["result"]
            error_code = ((response["error"].get("data") or {}).get("APINGException") or {}).get("errorCode")
            if attempt == 0 and error_code in _AUTH_ERROR_CODES:
                self._refresh_login(token)
                continue
            raise RuntimeError(f"Betfair API error: {response['error']}")
        raise RuntimeError("Betfair API error: re-auth retry exhausted")

    def _live_fetch(self, market_ids: list[str]) -> dict:
        """One ero call for up to LIVE_FEED_BATCH_SIZE markets, guaranteed to
        have come back undelayed or to have raised.

        The guarantee is the point. ero does not reject an unrecognised
        session -- it quietly answers with the delayed tier instead, exactly
        as it does for a logged-out browser, so a silently expired token would
        otherwise show stale prices under a switch that says "live". An
        all-delayed response is therefore treated as an auth failure and
        retried once through the same _refresh_login the RPC path uses (a
        market's delay tier is a property of the account, never of the market,
        so all-or-nothing is the only shape this can take)."""
        if self._session_token is None:
            self._refresh_login(None)
        for attempt in range(2):
            token = self._session_token
            response = self._live_session.get(
                LIVE_FEED_URL,
                params={
                    "_ak": LIVE_FEED_APP_KEY,
                    "alt": "json",
                    "currencyCode": "AUD",
                    "locale": "en",
                    "marketIds": ",".join(market_ids),
                    "rollupLimit": "25",
                    "rollupModel": "STAKE",
                    "types": LIVE_FEED_TYPES,
                },
                headers=LIVE_FEED_HEADERS,
                cookies={"ssoid": token or ""},
                timeout=20,
            )
            if response.status_code != 200:
                raise RuntimeError(
                    f"Betfair live feed: HTTP {response.status_code}: {response.text[:200]}"
                )
            payload = _response_json(response, context="live feed")
            nodes = _live_market_nodes(payload)
            if nodes and all(node.get("isMarketDataDelayed") for node in nodes):
                if attempt == 0:
                    self._refresh_login(token)
                    continue
                raise RuntimeError("Betfair live feed served delayed data (session not accepted)")
            return payload
        raise RuntimeError("Betfair live feed: re-auth retry exhausted")

    def _live_market_books(self, market_ids: list[str]) -> dict[str, dict]:
        """_list_market_books' result, sourced from the undelayed feed."""
        books: dict[str, dict] = {}
        for i in range(0, len(market_ids), LIVE_FEED_BATCH_SIZE):
            batch = market_ids[i : i + LIVE_FEED_BATCH_SIZE]
            for node in _live_market_nodes(self._live_fetch(batch)):
                books[node["marketId"]] = _book_from_market_node(node)
        return books

    def _list_market_books(
        self, market_ids: list[str], batch_size: int = BOOK_BATCH_SIZE
    ) -> dict[str, dict]:
        """Every caller's prices come through here, which is why the live feed
        is switched in at this one seam: _book_from_market_node hands back the
        same dict listMarketBook does, so the overview, the props sheets and
        racing all pick up undelayed prices without knowing the source changed.

        A live-feed failure falls back to the official delayed path rather than
        propagating: a stale Betfair column is worth far more than an empty
        one, and it's what the board would have shown anyway with the switch
        off. The failure is not swallowed silently though -- _note_live_feed
        puts it behind the switch's own status text (see live_feed_state), so
        "on but actually serving delayed prices" is a state the UI shows
        rather than one the user has to infer."""
        if market_ids and live_feed_enabled():
            try:
                books = self._live_market_books(market_ids)
                _note_live_feed(True)
                return books
            except Exception as exc:  # noqa: BLE001 -- deliberate: degrade to the delayed path
                _note_live_feed(False, str(exc)[:300])
        books: dict[str, dict] = {}
        for i in range(0, len(market_ids), batch_size):
            batch = market_ids[i : i + batch_size]
            for book in self._rpc(
                "SportsAPING/v1.0/listMarketBook",
                {"marketIds": batch, "priceProjection": {"priceData": ["EX_BEST_OFFERS"]}},
            ):
                books[book["marketId"]] = book
        return books

    def fetch_tennis_events(self) -> list[NormalizedEvent]:
        return self._fetch_events(TENNIS_EVENT_TYPE_ID)

    # -- MLB -----------------------------------------------------------

    def fetch_mlb_events(self) -> list[NormalizedEvent]:
        return self._fetch_events(BASEBALL_EVENT_TYPE_ID, sport="mlb", competition_name=MLB_COMPETITION_NAME)

    def fetch_mlb_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        return self._fetch_all_props(event_ids, sport="mlb")

    def fetch_mlb_match_props(self, event_id: str) -> list[PropCategory]:
        return self._fetch_match_props(event_id, sport="mlb")

    # -- AFL / NRL -----------------------------------------------------
    # Same three-method shape as MLB (bulk via _fetch_all_props; fetch_afl_board
    # falls back to base.py's events+all_props composition, like MLB does). The
    # COMBINED_TOTAL/HANDICAP ladders and the whole by-eventIds sweep are shared
    # verbatim; only the align routing and the two footy player-market shapes
    # differ -- see _build_categories/_build_market_lines.

    def fetch_afl_events(self) -> list[NormalizedEvent]:
        return self._fetch_events(AFL_EVENT_TYPE_ID, sport="afl", competition_name=AFL_COMPETITION_NAME)

    def fetch_afl_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        return self._fetch_all_props(event_ids, sport="afl")

    def fetch_afl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._fetch_match_props(event_id, sport="afl")

    def fetch_nrl_events(self) -> list[NormalizedEvent]:
        return self._fetch_events(RL_EVENT_TYPE_ID, sport="nrl", competition_name=NRL_COMPETITION_NAME)

    def fetch_nrl_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        return self._fetch_all_props(event_ids, sport="nrl")

    def fetch_nrl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._fetch_match_props(event_id, sport="nrl")

    # -- NFL -----------------------------------------------------------
    # Same three-method shape as MLB/AFL/NRL. COMBINED_TOTAL/HANDICAP ladders
    # and the whole by-eventIds sweep are shared verbatim; only the align
    # routing differs (betfair_nfl_align_key -- COMBINED_TOTAL/HANDICAP mean
    # NFL points/line here, not tennis games). NFL is offseason as of
    # 2026-07-26, so fetch_nfl_events returns 0 games until the season opens.

    def fetch_nfl_events(self) -> list[NormalizedEvent]:
        return self._fetch_events(
            AMERICAN_FOOTBALL_EVENT_TYPE_ID, sport="nfl", competition_name=NFL_COMPETITION_NAME
        )

    def fetch_nfl_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        return self._fetch_all_props(event_ids, sport="nfl")

    def fetch_nfl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._fetch_match_props(event_id, sport="nfl")

    # -- NBA -----------------------------------------------------------

    def fetch_nba_events(self) -> list[NormalizedEvent]:
        return self._fetch_events(BASKETBALL_EVENT_TYPE_ID, sport="nba", competition_name=NBA_COMPETITION_NAME)

    def fetch_nba_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        return self._fetch_all_props(event_ids, sport="nba")

    def fetch_nba_match_props(self, event_id: str) -> list[PropCategory]:
        return self._fetch_match_props(event_id, sport="nba")

    # -- Horse & greyhound racing ------------------------------------------
    # The WIN market per race is the field; unlike the two-sided sports there's
    # no MATCH_ODDS/props split. listMarketCatalogue calls cover all three AU
    # codes: eventType 7 ("Horse Racing") carries thoroughbred AND harness --
    # split apart by each market's description.raceType ("Flat"/jumps vs
    # "Harness") -- and eventType 4339 is greyhounds. Their combined soonest
    # RACING_MAX_RACES markets (within the shared horizon; see racing.py) are
    # then priced by batched listMarketBook -- the same catalogue+book pattern
    # _fetch_events uses. The executable back price is the exchange's best
    # available-to-back (_best_back); racing carries no bid/ask midpoint (the
    # dutch/back-lay is on the back price you'd actually take), and Betfair's
    # per-state racing commission is netted out downstream by racing.py.
    #
    # Each race's separate PLACE ("to be placed" / top-N finish) market is also
    # fetched -- a second catalogue pass per eventType -- and its back/lay prices
    # folded into the same runners (by saddlecloth number) alongside the win
    # prices, so the place market can be backed at a corporate and laid on Betfair
    # exactly like the win market (racing.place_back_lay_arb). Its number of
    # places (description.numberOfWinners) rides on RaceEvent.place_positions and
    # gates that arb so a top-3 is never laid against a top-2.

    def _racing_catalogue(
        self, event_type_id: str, now: datetime, market_type: str = RACING_WIN
    ) -> list[dict]:
        """The soonest AU `market_type`-market catalogue entries for one racing
        eventType, with MARKET_DESCRIPTION (for the raceType code split and the
        place market's numberOfWinners) and RUNNER_METADATA (saddlecloth/barrier).
        Capped at RACING_MAX_RACES per eventType; the caller re-caps the merged,
        code-tagged board so the overall count still honours the shared limit.
        `market_type` is RACING_WIN for the field's win prices or RACING_PLACE for
        the parallel place ("top N") market, joined back to the win race by
        event.id."""
        return self._rpc(
            "SportsAPING/v1.0/listMarketCatalogue",
            {
                "filter": {
                    "eventTypeIds": [event_type_id],
                    "marketTypeCodes": [market_type],
                    "marketCountries": ["AU"],
                    "marketStartTime": {
                        "from": (now - RACING_JUMP_GRACE).isoformat(),
                        "to": (now + RACING_BOARD_HORIZON).isoformat(),
                    },
                },
                "sort": "FIRST_TO_START",
                "maxResults": str(RACING_MAX_RACES),
                "marketProjection": [
                    "EVENT",
                    "MARKET_START_TIME",
                    "MARKET_DESCRIPTION",
                    "RUNNER_METADATA",
                ],
            },
        )

    @staticmethod
    def _racing_market_code(market: dict, event_type_id: str) -> str:
        """The canonical race_type for one catalogue market. Greyhounds are their
        own eventType; within Horse Racing the description.raceType field is the
        only reliable thoroughbred-vs-harness discriminator (see the constants)."""
        if event_type_id == GREYHOUND_EVENT_TYPE_ID:
            return GREYHOUND
        race_type = (market.get("description") or {}).get("raceType")
        return HARNESS if race_type == RACING_HARNESS_RACE_TYPE else THOROUGHBRED

    # Near a jump the store polls racing every RACING_JUMP_POLL_SECONDS
    # (BookieClient.racing_jump_poll_seconds), watched or not: Betfair's market
    # state is what dates the real off, and its in-running prices are the
    # after-the-off record. Watched live 2026-10-16 around 8 jumps: horses and
    # harness go SUSPENDED for ~1s then OPEN+inplay, AU dogs just suspend, and
    # once (Albion Park R4) the market stayed OPEN/pre-play ~2s after the race
    # had started -- a 5s poll can't see that window. To keep the fast tick cheap
    # the catalogue (which markets exist, their runners) is reused for
    # RACING_CATALOGUE_TTL, and only the HOT markets -- races from
    # RACING_JUMP_GRACE past their time to RACING_HOT_AHEAD before it, win and
    # place -- are repriced each tick (one live-feed call for a handful of
    # races); the whole board is repriced every RACING_FULL_PRICE_SECONDS.
    racing_jump_poll_seconds = 1.5

    def race_url(self, race: RaceEvent) -> str | None:
        """The race's WIN market on the exchange: https://www.betfair.com.au/exchange/plus/{horse-racing|greyhound-racing}/market/{marketId}
        (harness lists under horse-racing). Verified live 2026-10-16 for all three codes."""
        code = "greyhound-racing" if race.race_type == GREYHOUND else "horse-racing"
        return f"https://www.betfair.com.au/exchange/plus/{code}/market/{race.event_id}"

    # -- racing push feed (betfair_stream.py) ---------------------------------

    def _racing_stream(self) -> BetfairStream | None:
        """The racing stream, started on first use; None when it's switched
        off (RACING_STREAM_ENABLED, the live-feed switch) or this client wasn't
        built through __init__. Also keeps its GBP->AUD rate current -- until
        a rate is known the stream covers nothing (every size depends on it)."""
        if not getattr(self, "_stream_enabled", False) or not live_feed_enabled():
            return None
        if self._stream is None:
            self._stream = BetfairStream(
                LIVE_FEED_APP_KEY,
                token=self._stream_token,
                refresh=self._refresh_login,
                on_change=lambda _ids: self.racing_wake.set(),
            )
            self._stream.start()
            _log.info("betfair: racing stream started")
        rate = self._gbp_aud_rate()
        if rate:
            self._stream.set_rate(rate)
        return self._stream

    def _stream_token(self) -> str | None:
        if self._session_token is None:
            self._refresh_login(None)
        return self._session_token

    def _gbp_aud_rate(self) -> float | None:
        """Betfair's own GBP->AUD rate (listCurrencyRates), refreshed every
        GBP_RATE_TTL; the last good rate is kept through a failed refresh,
        which is retried a minute later."""
        cached = self._gbp_rate
        if cached is not None and time.monotonic() - cached[0] < GBP_RATE_TTL:
            return cached[1]
        try:
            if self._session_token is None:
                self._refresh_login(None)
            response = _response_json(
                self._session.post(
                    ACCOUNT_RPC_URL,
                    headers={
                        "X-Application": self._app_key,
                        "X-Authentication": self._session_token,
                        "Content-Type": "application/json",
                    },
                    json=[{"jsonrpc": "2.0", "method": "AccountAPING/v1.0/listCurrencyRates",
                           "params": {"fromCurrency": "GBP"}, "id": 1}],
                    timeout=20,
                ),
                context="currency rates",
            )[0]
            rate = next(
                (float(r["rate"]) for r in response.get("result") or [] if r.get("currencyCode") == "AUD"), None
            )
            if not rate:
                raise RuntimeError(f"no AUD rate in {str(response)[:200]}")
        except Exception as exc:  # noqa: BLE001 -- keep the last rate; ero covers the board meanwhile
            _log.warning(
                "betfair: GBP->AUD rate refresh failed (%s); %s", exc,
                f"keeping {cached[1]:.4f}" if cached else "racing stays on ero polling",
            )
            # Retry in a minute rather than on every board poll.
            self._gbp_rate = (time.monotonic() - GBP_RATE_TTL + 60.0, cached[1] if cached else 0.0)
            return cached[1] if cached and cached[1] else None
        self._gbp_rate = (time.monotonic(), rate)
        return rate

    def racing_push_live(self) -> bool:
        stream = getattr(self, "_stream", None)
        return stream is not None and stream.healthy()

    def racing_stream_summary(self) -> str | None:
        """One line for the hourly heartbeat; None without a stream."""
        stream = getattr(self, "_stream", None)
        return stream.summary() if stream is not None else None

    def drain_racing_stream(self) -> list[dict]:
        """Every best-price change and trade the stream saw since the last
        drain, filed under history's race key and saddlecloth number:
        {"kind": "quote"|"trade", "race", "number", "market": "win"|"place",
        "ts", "price", "size" (AUD), and for a quote "side": "b"|"l" and
        "initial" (its first price since streaming began -- not a move)}. Events
        for a market or runner the board doesn't (or no longer) carry are
        dropped -- there is no race to file them under."""
        stream = getattr(self, "_stream", None)
        if stream is None:
            return []
        meta = self._stream_meta
        out: list[dict] = []
        for ev in stream.cache.drain_events():
            m = meta.get(ev[2])
            if m is None:
                continue
            key, market, numbers = m
            number = numbers.get(ev[3])
            if number is None:
                continue
            if ev[0] == "quote":
                out.append({"kind": "quote", "race": key, "number": number, "market": market,
                            "ts": ev[1], "side": ev[4], "price": ev[5], "size": ev[6], "initial": ev[7]})
            else:
                out.append({"kind": "trade", "race": key, "number": number, "market": market,
                            "ts": ev[1], "price": ev[4], "size": ev[5]})
        return out

    def fetch_racing_board(self) -> list[RaceEvent]:
        now = datetime.now(timezone.utc)
        mono = time.monotonic()
        cat = self._racing_cat
        if cat is None or mono - cat[0] > RACING_CATALOGUE_TTL:
            cat = (mono, *self._racing_catalogue_board(now))
            self._racing_cat = cat
        _fetched, by_id, code_by_id, place_by_race = cat
        if not by_id:
            return []

        def race_key(m: dict) -> tuple:
            return ((m.get("event") or {}).get("id"), m.get("marketStartTime"))

        # Streamed books first: every board market is subscribed (soonest
        # first), and whatever the stream covers right now needs no ero call.
        stream = self._racing_stream()
        streamed: dict[str, dict] = {}
        if stream is not None:
            ordered: list[str] = []
            for m in sorted(by_id.values(), key=lambda m: m.get("marketStartTime") or ""):
                ordered.append(m["marketId"])
                pm = place_by_race.get(race_key(m))
                if pm:
                    ordered.append(pm["marketId"])
            stream.set_markets(ordered)
            streamed = stream.books(ordered)

        full = mono - self._racing_full_at >= RACING_FULL_PRICE_SECONDS
        if full:
            win_ids = list(by_id)
        else:
            win_ids = []
            for market_id, market in by_id.items():
                start = _parse_racing_time(market.get("marketStartTime"))
                if start is not None and now - RACING_JUMP_GRACE <= start <= now + RACING_HOT_AHEAD:
                    win_ids.append(market_id)
        place_ids = [
            pm["marketId"] for pm in (place_by_race.get(race_key(by_id[i])) for i in win_ids) if pm
        ]
        need = [i for i in win_ids + place_ids if i not in streamed]
        if need:
            # Price the win and place markets together in one batched pass (place
            # markets are just more market ids); RACING_BOOK_BATCH_SIZE keeps each
            # call's runner weight in the verified-safe range.
            fresh = self._list_market_books(need, batch_size=RACING_BOOK_BATCH_SIZE)
            self._racing_books.update(fresh)
        self._racing_books.update(streamed)
        if full:
            self._racing_full_at = mono
            wanted = set(by_id) | {pm["marketId"] for pm in place_by_race.values()}
            self._racing_books = {k: v for k, v in self._racing_books.items() if k in wanted}
        books = self._racing_books

        events: list[RaceEvent] = []
        meta: dict[str, tuple[str, str, dict[int, int]]] = {}
        for market_id, market in by_id.items():
            book = books.get(market_id)
            if book is None:
                continue
            place_market = place_by_race.get(race_key(market))
            place_book = books.get(place_market["marketId"]) if place_market else None
            event = self._to_race_event(
                market, book, code_by_id[market_id], place_market, place_book
            )
            if event is not None:
                events.append(event)
                self._remember_bsp_markets(event, market, place_market)
                key = racing_race_key(event)
                meta[market_id] = (key, "win", _selection_numbers(market))
                if place_market:
                    meta[place_market["marketId"]] = (key, "place", _selection_numbers(place_market))
        self._stream_meta = meta
        return events

    def _racing_catalogue_board(self, now: datetime) -> tuple[dict, dict, dict]:
        """(win market by id, race code by id, place market by race) for the
        soonest RACING_MAX_RACES AU races across all codes -- the catalogue half
        of fetch_racing_board, cached there for RACING_CATALOGUE_TTL."""
        # (market, race_type) for every AU race across all three codes, tagged as
        # it's read so the merged board can be sorted/capped by start time.
        tagged: list[tuple[dict, str]] = []
        for event_type_id in (HORSE_RACING_EVENT_TYPE_ID, GREYHOUND_EVENT_TYPE_ID):
            for market in self._racing_catalogue(event_type_id, now):
                tagged.append((market, self._racing_market_code(market, event_type_id)))
        if not tagged:
            return {}, {}, {}
        # Soonest RACING_MAX_RACES across the combined codes (each eventType was
        # already capped, so at most 2*MAX come back; this trims to the shared
        # limit that bounds the pricing pass).
        tagged.sort(key=lambda mt: mt[0].get("marketStartTime") or "")
        tagged = tagged[:RACING_MAX_RACES]

        code_by_id = {m["marketId"]: code for m, code in tagged}
        by_id = {m["marketId"]: m for m, _code in tagged}

        # The PLACE ("top N") market for each selected race. A Betfair racing
        # event is a MEETING, not a race -- every race at a track shares one
        # event.id (verified live 2026-07-28: Wagga R7-R10 all eventId 35870391)
        # -- so event.id ALONE collapses a whole meeting's races onto one place
        # market and cross-contaminates their prices. The race within a meeting is
        # pinned by marketStartTime: a race's WIN and PLACE markets share the exact
        # same off-time (R8 win and R8 place both 10:52), so (event.id, start) is
        # the per-race join key. Only the place markets for the races we're
        # actually showing are fetched/priced.
        def race_key(m: dict) -> tuple:
            return ((m.get("event") or {}).get("id"), m.get("marketStartTime"))

        selected_races = {race_key(m) for m in by_id.values()}
        place_by_race: dict[tuple, dict] = {}
        for event_type_id in (HORSE_RACING_EVENT_TYPE_ID, GREYHOUND_EVENT_TYPE_ID):
            for pm in self._racing_catalogue(event_type_id, now, RACING_PLACE):
                key = race_key(pm)
                if key in selected_races and key not in place_by_race:
                    place_by_race[key] = pm
        return by_id, code_by_id, place_by_race

    def _remember_bsp_markets(self, event: RaceEvent, market: dict, place_market: dict | None) -> None:
        """Note this race's win/place market ids and selection-to-number maps
        for fetch_racing_bsp (see _bsp_markets). A place market that doesn't run
        a BSP (description.bspMarket false) isn't noted, so the sweep never
        waits on a place BSP that will never come."""
        numbers = _selection_numbers
        place = place_market if place_market and (place_market.get("description") or {}).get("bspMarket") else None
        entry = (
            event.start_time,
            market["marketId"],
            numbers(market),
            place["marketId"] if place else None,
            numbers(place) if place else {},
        )
        cutoff = datetime.now(timezone.utc) - BSP_MARKET_MEMORY
        with self._bsp_lock:
            self._bsp_markets[race_key(event)] = entry
            for key in [k for k, v in self._bsp_markets.items() if v[0] < cutoff]:
                del self._bsp_markets[key]

    def fetch_racing_bsp(self, wanted: set[str]) -> dict[str, dict[str, dict[int, float]]]:
        """Actual Betfair Starting Prices for the `wanted` races this client has
        priced: {race key: {"win": {number: bsp}, "place": {number: bsp}}}. A
        race is returned only once its win market (and its place market, when
        that runs a BSP) has settled, so what comes back is final; anything not
        settled yet is simply absent and asked for again on the next sweep.
        Scratched runners are left out."""
        with self._bsp_lock:
            known = {k: self._bsp_markets[k] for k in wanted if k in self._bsp_markets}
        if not known:
            return {}
        ids = [v[1] for v in known.values()] + [v[3] for v in known.values() if v[3]]
        books: dict[str, dict] = {}
        for i in range(0, len(ids), RACING_BOOK_BATCH_SIZE):
            for book in self._rpc(
                "SportsAPING/v1.0/listMarketBook",
                {"marketIds": ids[i : i + RACING_BOOK_BATCH_SIZE], "priceProjection": {"priceData": BSP_PRICE_DATA}},
            ):
                books[book["marketId"]] = book
        out: dict[str, dict[str, dict[int, float]]] = {}
        for key, (_start, win_id, win_numbers, place_id, place_numbers) in known.items():
            win = _actual_sps(books.get(win_id), win_numbers)
            if not win:
                continue
            place: dict[int, float] = {}
            if place_id:
                place = _actual_sps(books.get(place_id), place_numbers)
                if not place:
                    continue  # place not settled yet -- record both together
            out[key] = {"win": win, "place": place}
        return out

    @staticmethod
    def _place_index(
        place_market: dict | None, place_book: dict | None
    ) -> tuple[dict[int, tuple[float | None, float | None, float | None]], int | None]:
        """({saddlecloth number: (place_back, place_lay, place_lay_size)},
        places_paid) for a race's Betfair PLACE market, keyed by the SAME number
        the win field is keyed on (so place prices attach to the right runner).
        `places_paid` is how many places the market pays (2 or 3), the figure the
        place arb is gated on downstream. ({}, None) when there is no place market.

        Live-verified 2026-07-28: numberOfWinners is NULL in the catalogue's
        MARKET_DESCRIPTION but PRESENT on the listMarketBook response (`book`) --
        3 for 8+-runner fields, 2 for 5-7 -- so it's read off the place BOOK, not
        the catalogue market. Runner number/back/lay/size come off the
        catalogue+book the same way the win market's do. The RAW best lay (+ its
        size) is returned regardless of spread -- display shows it when it's a
        real two-sided price and the arb gates it in racing.py."""
        if place_market is None or place_book is None:
            return {}, None
        book_runners = {r.get("selectionId"): r for r in place_book.get("runners", [])}
        prices: dict[int, tuple[float | None, float | None, float | None]] = {}
        for runner in place_market.get("runners", []):
            number = _racing_runner_number(runner)
            if number is None:
                continue
            br = book_runners.get(runner.get("selectionId"))
            if br is not None and br.get("status") == "ACTIVE":
                prices[number] = (_best_back(br), _best_lay(br), _best_lay_size(br))
        raw_positions = place_book.get("numberOfWinners")
        try:
            positions = int(raw_positions) if raw_positions is not None else None
        except (TypeError, ValueError):
            positions = None
        return prices, positions

    @staticmethod
    def _to_race_event(
        market: dict,
        book: dict,
        race_type: str,
        place_market: dict | None = None,
        place_book: dict | None = None,
    ) -> RaceEvent | None:
        """One RaceEvent (of the given race_type) from a WIN market's catalogue
        entry + its book, with the matching PLACE market's back/lay prices folded
        in per runner (place_market/place_book, joined by event.id upstream).
        None when the market can't be identified as a numbered race or has no
        priced field. The runner number is the CLOTH_NUMBER metadata
        (thoroughbred/harness) or, for greyhounds which carry none, the "N. "
        prefix of the runnerName (the box number); the prefix is stripped off the
        name either way so the horse/dog name corroborates cross-book."""
        number_match = _RACE_NUMBER_RE.match(market.get("marketName") or "")
        if number_match is None:
            return None  # not a numbered race (e.g. a special) -- can't align it
        event = market.get("event") or {}
        venue = event.get("venue") or ""
        start = _parse_racing_time(market.get("marketStartTime"))
        if not venue or start is None:
            return None

        # Prices only while the win market is OPEN and pre-play. The race stays
        # on the board for RACING_JUMP_GRACE after its SCHEDULED time, and past
        # the real off Betfair either trades it in running (thoroughbreds and
        # harness: a leader's lay collapses to ~1.07, the rest blow out to 790+)
        # or just suspends it (AU greyhounds never go in-play -- watched live
        # 2026-10-16, Healesville R12 sat SUSPENDED/inplay=false from the off,
        # its ladder still populated for the first poll) -- while corporates
        # keep showing their pre-jump win price. Caught live 2026-10-16, Taree
        # R3: Rupertano 2.25 back (Unibet) vs a 1.07 in-running lay 175s after
        # the scheduled off, logged as a +108% arb, and in-running quotes had
        # overwritten Betfair's closing prices on most of the day's races.
        # Blank prices read downstream like any unpriced book: no lay => no
        # arb, and history's `closing` keeps the last pre-off quote. Keyed on
        # the market's own state, never the clock, because races jump late
        # (Bathurst R3 the same afternoon traded normally 2+ minutes past its
        # scheduled time) -- those pre-off prices are real and kept.
        tradeable = book.get("status") == "OPEN" and not book.get("inplay")
        # `off`: Betfair says the race has gone (in play, or suspended/closed
        # after having been open). A pre-race suspension (a late scratching)
        # reads as off too, which is why history keeps only the LAST
        # open->off transition as the jump (racing_history.record_board).
        off = not tradeable
        # In running (OPEN + inplay) its prices are still recorded, but only as
        # ip_back/ip_lay -- for the after-the-off comparison, never as a price.
        running = book.get("status") == "OPEN" and bool(book.get("inplay"))
        place_prices, place_positions = BetfairClient._place_index(place_market, place_book)
        place_tradeable = (
            place_book is not None and place_book.get("status") == "OPEN" and not place_book.get("inplay")
        )
        if not (tradeable and place_tradeable):
            place_prices = {}
        book_runners = {r.get("selectionId"): r for r in book.get("runners", [])}
        runners: list[RaceRunner] = []
        for runner in market.get("runners", []):
            name_raw = runner.get("runnerName") or ""
            number = _racing_runner_number(runner)
            if number is None:
                continue  # no cross-book key => drop it (never invent a number)
            br = book_runners.get(runner.get("selectionId"))
            status = (br or {}).get("status")
            scratched = br is None or status == "REMOVED"
            active = br is not None and status == "ACTIVE" and tradeable
            win = _best_back(br) if active else None  # best price to BACK
            lay = _best_lay(br) if active else None    # best price to LAY (racing arb)
            place_back, place_lay, place_lay_size = place_prices.get(number, (None, None, None))
            live = running and br is not None and status == "ACTIVE"
            metadata = runner.get("metadata") or {}
            stall = metadata.get("STALL_DRAW")
            runners.append(
                RaceRunner(
                    number=number,
                    name=_CLOTH_PREFIX_RE.sub("", name_raw),
                    win_odds=win,
                    place_odds=place_back,   # Betfair's best price to BACK to place
                    scratched=scratched,
                    barrier=int(stall) if stall and str(stall).isdigit() else None,
                    lay_odds=lay,
                    place_lay_odds=place_lay,      # raw best price to LAY to place
                    place_lay_size=place_lay_size,  # depth there, for the arb gate
                    ip_back=_best_back(br) if live else None,
                    ip_lay=_best_lay(br) if live else None,
                    lay_size=_best_lay_size(br) if active else None,
                )
            )
        if not runners:
            return None
        return RaceEvent(
            bookie="betfair",
            event_id=market["marketId"],
            race_type=race_type,
            venue=venue,
            race_number=int(number_match.group(1)),
            start_time=start,
            runners=tuple(runners),
            country=event.get("countryCode"),
            meeting_name=venue,
            place_positions=place_positions,
            off=off,
        )

    def _fetch_events(
        self, event_type_id: str, sport: str = "tennis", competition_name: str | None = None
    ) -> list[NormalizedEvent]:
        catalogue = self._rpc(
            "SportsAPING/v1.0/listMarketCatalogue",
            {
                "filter": {"eventTypeIds": [event_type_id], "marketTypeCodes": [MATCH_ODDS]},
                "sort": "FIRST_TO_START",
                "maxResults": str(CATALOGUE_MAX_RESULTS),
                "marketProjection": ["EVENT", "COMPETITION", "MARKET_START_TIME", "RUNNER_DESCRIPTION"],
            },
        )
        if competition_name is not None:
            catalogue = [m for m in catalogue if (m.get("competition") or {}).get("name") == competition_name]
        if not catalogue:
            return []
        catalogue_by_id = {m["marketId"]: m for m in catalogue}
        books = self._list_market_books(list(catalogue_by_id))

        events: list[NormalizedEvent] = []
        for market_id, market in catalogue_by_id.items():
            book = books.get(market_id)
            if book is None:
                continue
            normalized = self._to_normalized(market, book, sport=sport)
            if normalized is not None:
                events.append(normalized)
        return events

    @staticmethod
    def _overview_odds(runner_book: dict) -> tuple[float | None, float | None, float | None]:
        """(odds, executable_odds, available_size) for one side of an overview
        row: the lay/back midpoint, with the back price as what's actually
        tradeable -- same split as Polymarket/Kalshi (see _price_and_display)
        -- plus the stake available at that back price right now (see
        _best_back_size). Falls back to (plain back price, None, None) with
        no lay side or an empty back ladder."""
        back = _best_back(runner_book)
        if back is None:
            return None, None, None
        price, _display, executable, _display_percent = _price_and_display(back, _best_lay(runner_book))
        return price, executable, _best_back_size(runner_book)

    @staticmethod
    def _to_normalized(market: dict, book: dict, sport: str = "tennis") -> NormalizedEvent | None:
        runners = market.get("runners", [])
        if book.get("status") != "OPEN" or len(runners) != 2:
            return None
        runner_a, runner_b = runners
        book_by_selection = {r["selectionId"]: r for r in book.get("runners", [])}
        book_a, book_b = book_by_selection.get(runner_a["selectionId"]), book_by_selection.get(runner_b["selectionId"])
        if book_a is None or book_b is None:
            return None

        event = market.get("event") or {}
        open_date = event.get("openDate")
        if not open_date:
            return None
        competition = (market.get("competition") or {}).get("name") or event.get("name", "")
        odds_a, executable_odds_a, available_size_a = BetfairClient._overview_odds(book_a)
        odds_b, executable_odds_b, available_size_b = BetfairClient._overview_odds(book_b)

        return NormalizedEvent(
            bookie="betfair",
            event_id=market["marketId"],
            sport=sport,
            competition=competition,
            start_time=datetime.fromisoformat(open_date.replace("Z", "+00:00")),
            side_a=runner_a["runnerName"],
            side_b=runner_b["runnerName"],
            odds_a=odds_a,
            odds_b=odds_b,
            executable_odds_a=executable_odds_a,
            executable_odds_b=executable_odds_b,
            available_size_a=available_size_a,
            available_size_b=available_size_b,
            levels_a=_back_levels(book_a),
            levels_b=_back_levels(book_b),
            is_live=bool(book.get("inplay")),
        )

    # Betfair Exchange's market deep link uses a lowercase per-sport slug
    # (same shape used for every sport, only the slug changes); "baseball"
    # was checked live against a real MLB marketId (200, same verification
    # bar the tennis slug was held to -- see docstring above).
    # "australian-rules" checked live against the real AFL marketId the user
    # supplied (Melbourne v Geelong), same verification bar as tennis/baseball.
    _SPORT_URL_SLUGS = {"tennis": "tennis", "mlb": "baseball", "afl": "australian-rules"}

    def match_url(self, event: NormalizedEvent) -> str | None:
        """https://www.betfair.com/exchange/plus/{sport}/market/{marketId}
        -- Betfair Exchange's standard per-sport market deep link (same
        shape used for every sport, only the sport slug changes); resolves
        live (200) for a real tennis marketId, MLB marketId, and AFL marketId."""
        slug = self._SPORT_URL_SLUGS.get(event.sport)
        if slug is None:
            return None
        return f"https://www.betfair.com/exchange/plus/{slug}/market/{event.event_id}"

    def fetch_match_props(self, event_id: str) -> list[PropCategory]:
        return self._fetch_match_props(event_id, sport="tennis")

    def _fetch_match_props(self, event_id: str, sport: str) -> list[PropCategory]:
        """event_id is the MATCH_ODDS marketId (see fetch_tennis_events).
        Betfair groups every market for a match under its own separate
        `event.id` (distinct from marketId) -- resolved here via one
        lookup, then used to sweep every market Betfair currently lists
        for that match, the same "full breakdown" approach as Betr/
        Pinnacle's own MasterEvent/related-matchups sweep."""
        seed = self._rpc(
            "SportsAPING/v1.0/listMarketCatalogue",
            {"filter": {"marketIds": [event_id]}, "maxResults": "1", "marketProjection": ["EVENT"]},
        )
        if not seed:
            return []
        betfair_event_id = seed[0]["event"]["id"]

        catalogue = self._rpc(
            "SportsAPING/v1.0/listMarketCatalogue",
            {
                "filter": {"eventIds": [betfair_event_id]},
                "maxResults": "100",
                "marketProjection": ["MARKET_DESCRIPTION", "RUNNER_DESCRIPTION"],
            },
        )
        if not catalogue:
            return []
        books = self._list_market_books([m["marketId"] for m in catalogue])
        return self._build_categories(catalogue, books, sport=sport)

    def fetch_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        return self._fetch_all_props(event_ids, sport="tennis")

    def _fetch_all_props(self, event_ids: list[str], sport: str) -> dict[str, list[PropCategory]]:
        """Every market for every requested match, in a handful of RPC
        calls for the whole board rather than three or more per match.

        Both listMarketCatalogue filters take *lists*, so one call resolves
        every MATCH_ODDS marketId to its Betfair event id and a second
        pulls every market under all of those events at once; prices then
        come from the same batched listMarketBook the per-match path uses.
        Catalogue calls are paged by maxResults, so the market sweep is
        chunked over event ids to stay under it."""
        if not event_ids:
            return {}
        seeds = self._rpc(
            "SportsAPING/v1.0/listMarketCatalogue",
            {
                "filter": {"marketIds": list(event_ids)},
                "maxResults": str(len(event_ids)),
                "marketProjection": ["EVENT"],
            },
        )
        # Betfair event id -> the MATCH_ODDS marketId this app keys the
        # match on, which is what callers asked for and expect back.
        event_id_by_betfair_event = {seed["event"]["id"]: seed["marketId"] for seed in seeds}
        if not event_id_by_betfair_event:
            return {}

        catalogue_by_event: dict[str, list[dict]] = defaultdict(list)
        betfair_event_ids = list(event_id_by_betfair_event)
        for i in range(0, len(betfair_event_ids), CATALOGUE_EVENT_BATCH):
            batch = betfair_event_ids[i : i + CATALOGUE_EVENT_BATCH]
            for market in self._rpc(
                "SportsAPING/v1.0/listMarketCatalogue",
                {
                    "filter": {"eventIds": batch},
                    "maxResults": str(CATALOGUE_MAX_RESULTS),
                    "marketProjection": ["MARKET_DESCRIPTION", "RUNNER_DESCRIPTION", "EVENT"],
                },
            ):
                catalogue_by_event[market["event"]["id"]].append(market)

        all_market_ids = [m["marketId"] for markets in catalogue_by_event.values() for m in markets]
        books = self._list_market_books(all_market_ids)

        results: dict[str, list[PropCategory]] = {}
        for betfair_event_id, catalogue in catalogue_by_event.items():
            event_id = event_id_by_betfair_event[betfair_event_id]
            categories = self._build_categories(catalogue, books, sport=sport)
            if categories:
                results[event_id] = categories
        return results

    def _build_categories(
        self, catalogue: list[dict], books: dict[str, dict], sport: str = "tennis"
    ) -> list[PropCategory]:
        """One match's markets, given its catalogue entries and the price
        books for them. `books` may cover more markets than `catalogue`
        (the whole-board sweep fetches every match's books in one batch) --
        only the ones named in `catalogue` are read."""
        catalogue_by_id = {m["marketId"]: m for m in catalogue}

        # The two full player names, taken from this match's MATCH_ODDS
        # market -- used to recover Betfair's abbreviated correct-score
        # runner names ("Je Bouzas Maneiro" -> "Jessica Bouzas Maneiro") so
        # they cluster with the other bookies. See _recover_correct_score_label.
        # Never actually consulted for MLB (baseball produces neither a
        # correct_score nor match_set_betting align_key), so this is a
        # harmless no-op there.
        match_names = [
            runner["runnerName"]
            for market in catalogue
            if (market.get("description") or {}).get("marketType") == MATCH_ODDS
            for runner in market.get("runners", [])
        ]

        lines_by_key: dict[str, list[PropLine]] = defaultdict(list)
        fallback_labels: dict[str, str] = {}
        for market_id, market in catalogue_by_id.items():
            book = books.get(market_id)
            if book is None:
                continue
            market_type = (market.get("description") or {}).get("marketType", "")
            # betfair_mlb_align_key exists because COMBINED_TOTAL/HANDICAP
            # are the SAME marketType codes tennis's own match_total_games/
            # match_games_handicap use, but mean a different unit (runs, not
            # games) for baseball -- see its docstring in props.py.
            if sport == "mlb":
                align_key = betfair_mlb_align_key(market_type)
            elif sport == "afl":
                align_key = betfair_afl_align_key(market_type, market["marketName"])
            elif sport == "nrl":
                align_key = betfair_nrl_align_key(market_type, market["marketName"])
            elif sport == "nfl":
                # COMBINED_TOTAL/HANDICAP are the same marketType codes as
                # tennis but mean NFL points/line here, so NFL needs its own
                # align function -- same collision MLB's does. See
                # props.betfair_nfl_align_key.
                align_key = betfair_nfl_align_key(market_type)
            elif sport == "nba":
                align_key = betfair_nba_align_key(market_type)
            else:
                align_key = betfair_align_key(market_type, market["marketName"])
            align_key, lines = self._build_market_lines(market, book, market_type, align_key, match_names)
            if not lines:
                continue
            fallback_labels.setdefault(align_key, market["marketName"])
            lines_by_key[align_key].extend(lines)

        return [
            PropCategory(align_key=align_key, label=label_for(align_key, fallback=fallback_labels[align_key]), lines=lines)
            for align_key, lines in lines_by_key.items()
        ]

    def _build_market_lines(
        self, market: dict, book: dict, market_type: str, align_key: str, match_names: list[str]
    ) -> tuple[str, list[PropLine]]:
        """Turn one Betfair market into (align_key, lines). Most markets are
        a single line built verbatim; the whole-match totals/handicap ladders
        (COMBINED_TOTAL/HANDICAP) fan out to one line per alternate value, and
        NUMBER_OF_SETS is translated to an Over/Under threshold -- re-namespaced
        to its own betfair_only: key if that translation doesn't hold (see
        _number_of_sets_line), the same refuse-to-guess fallback ladbrokes.py
        uses for its own set-count market."""
        # Footy player markets: the AFL 2-way Over/Under (player only in the
        # market name -- reattach it) and the NRL anytime-tryscorer (many
        # players in one win-only market -- split per player). Checked before
        # the marketType branches since these are marketType UNDIFFERENTIATED/
        # TO_SCORE, not the shared ladder codes.
        if align_key in BETFAIR_AFL_PLAYER_OU_KEYS:
            player = _footy_player_from_market_name(market["marketName"])
            line = _footy_player_ou_line(market, book, player) if player else None
            return align_key, [line] if line is not None else []
        if align_key in ("nrl_player_tries", "nfl_player_touchdowns"):
            return align_key, _footy_tryscorer_lines(market, book)
        if market_type == "COMBINED_TOTAL":
            return align_key, _combined_total_lines(market, book)
        if market_type == "HANDICAP":
            return align_key, _handicap_lines(market, book, contestants=match_names)
        if market_type == "NUMBER_OF_SETS":
            line = _number_of_sets_line(market, book)
            if line is not None:
                return align_key, [line]
            align_key = f"betfair_only:{market_type}"  # not a clean Over/Under -- keep it namespaced
        # Set betting and correct score both suffix a scoreline onto an
        # abbreviated player name, so both get contestant recovery.
        contestants = match_names if align_key.endswith("_correct_score") or align_key == "match_set_betting" else None
        line = self._build_line(market, book, contestants=contestants)
        return align_key, [line] if line is not None else []

    @staticmethod
    def _build_line(market: dict, book: dict, contestants: list[str] | None = None) -> PropLine | None:
        """`contestants` is the match's two full player names, passed for the
        scoreline-suffixed markets (correct score, set betting) so their
        abbreviated runner names can be recovered into the shared form (see
        _recover_correct_score_label); None for every other market type, whose
        runner names are used verbatim."""
        book_by_selection = {r["selectionId"]: r for r in book.get("runners", [])}
        outcomes = []
        for runner in market.get("runners", []):
            runner_book = book_by_selection.get(runner["selectionId"])
            if runner_book is None:
                continue
            label = runner["runnerName"]
            if contestants is not None:
                label = _recover_correct_score_label(label, contestants)
            outcome = _outcome_from_book_runner(label, runner_book)
            if outcome is None:
                continue
            outcomes.append(outcome)
        return PropLine(outcomes=outcomes) if outcomes else None

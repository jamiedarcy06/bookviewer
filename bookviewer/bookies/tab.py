"""TAB (api.beta.tab.com.au) tennis client.

Reference: docs/tab.txt. Fronted by the same Akamai Bot Manager cookie
family as Sportsbet, but here it's actually enforced -- a plain `requests`
call against this host doesn't get a 403 or a challenge page, it just hangs
until it times out. curl_cffi's TLS/HTTP2 impersonation (same technique as
Betr's Cloudflare gate) gets a normal 200 with no cookies sent at all --
but only with an explicit, CURRENT User-Agent string. curl_cffi's
impersonate="firefox135" spoofs that version's TLS/HTTP2 fingerprint but
defaults to a matching (and, by the time this was debugged live, stale)
"Firefox/135.0" User-Agent header; once Akamai has any reason to look
closer at a client, it checks whether the UA's claimed browser version is
plausible, and a UA trailing real current traffic gets blocked while an
identical request with a current UA string passes -- confirmed live with a
reproducible A/B/A (403/200/403) swapping only this header. HEADERS below
pins the exact UA this app's own HAR capture shows the real site sending,
rather than trusting curl_cffi's preset default to stay current.

Requests MUST go through a persistent Session, because Akamai now requires
a cookie handshake on this host: the first request of a fresh session gets
a 403 "Access Denied" edge page that *sets* a `bm_ss`/`bm_so` cookie pair,
and every subsequent request carrying those cookies returns 200. An earlier
version of this client sent fresh, stateless requests with no Session -- so
it threw the handshake cookie away every time and every call arrived as a
cold client, which is why TAB sat at 0 events. Verified live: on one
session, request 1 -> 403, requests 2 and 3 -> 200, repeatedly and from a
cold start.

Warming up against www.tab.com.au does NOT substitute for this. That host
issues a different cookie family (`_abck`, `ak_bmsc`, `bm_sz`) and a session
warmed there still gets the 403-then-200 sequence on the API host -- only
api.beta.tab.com.au can mint the `bm_ss` it wants back. This also explains
why a 403 here never looked like a bot challenge: it isn't one, it's the
handshake, and the cookie it hands over is the whole point of the response.

The cookie carries Max-Age=3600, so a long-running session re-handshakes
roughly hourly. That needs no special handling -- it surfaces as a single
403 which _get retries straight through.

Unlike every other bookie here, TAB has no single "every event for this
sport" call: the API's own `_links` advertise a `.../competitions/{comp}/
matches` shortcut that looks like it would return one competition's full
match list in one call, but it returns a hard Akamai edge-WAF 403 -- a
positive access-block rule, not a bot challenge, so there's no getting past
it (confirmed live; also, tellingly, the real web app never calls it
either). Every tournament has to be fetched individually instead.
"""
from __future__ import annotations

import re
import threading
import time
from collections import defaultdict
from dataclasses import replace as dataclass_replace
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from curl_cffi import requests as curl_requests

from ..models import (
    ExoticApproximates,
    FormStart,
    NormalizedEvent,
    RaceEvent,
    RacePool,
    RaceResult,
    RaceRunner,
    RunnerForm,
)
from ..racing import (
    EXOTIC_PRODUCTS,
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
    board_dates,
    extra_price,
    headline_totes,
    make_race_key,
    put_extra,
)
from ..props import (
    PropCategory,
    PropLine,
    PropOutcome,
    rekey_categories,
    label_for,
    n_plus_over_label,
    split_line_total_ladder,
    tab_afl_align_key,
    tab_afl_player_threshold,
    tab_align_key,
    tab_mlb_align_key,
    tab_nba_align_key,
    tab_nfl_align_key,
    tab_nrl_align_key,
    tab_nrl_player_threshold,
)
from ..request_log import instrument_session
from .base import AttemptTally, BookieClient

HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.tab.com.au/",
    "Origin": "https://www.tab.com.au",
    # Must stay a *current* browser version -- see the module docstring.
    # This is the exact UA docs/tab.txt's HAR capture shows the real site
    # sending, not curl_cffi's (potentially stale) impersonate default.
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:152.0) Gecko/20100101 Firefox/152.0",
}

BASE_URL = "https://api.beta.tab.com.au/v1/tab-info-service/sports/Tennis"
# Verified live: unlike tennis, MLB's one competition has NO tournament
# tier at all (competition.tournaments == [], but competition.hasMarkets is
# true) -- the real path is the competition's own `_links.matches` shortcut,
# which for tennis 403s (see the module docstring) but works here. That
# listing's matches carry no `markets` (an empty array) -- prices only
# appear on the per-match detail call, so unlike tennis's tournament-level
# embedding, MLB needs one call per match either way; fetch_mlb_board makes
# that one call do double duty for both the moneyline and the props.
MLB_BASE_URL = "https://api.beta.tab.com.au/v1/tab-info-service/sports/Baseball"
MLB_COMPETITION_NAME = "Major League Baseball"

# AFL (sport "AFL Football", competition "AFL") and NRL (sport "Rugby
# League", competition "NRL") -- same no-tournament-tier, per-match-detail
# path as baseball (the match listing carries no prices, so both moneyline
# and props come from the per-match call; fetch_*_board makes that one call
# do both). Verified live 2026-07-24 (see docs/tab_afl.txt / _nrl.txt).
AFL_BASE_URL = "https://api.beta.tab.com.au/v1/tab-info-service/sports/AFL%20Football"
AFL_COMPETITION_NAME = "AFL"
NRL_BASE_URL = "https://api.beta.tab.com.au/v1/tab-info-service/sports/Rugby%20League"
NRL_COMPETITION_NAME = "NRL"

# NFL (sport "American Football", competition "NFL", id 1301) -- same
# no-tournament-tier, per-match-detail path as AFL/NRL/baseball (the match
# listing carries no prices, so both moneyline and props come from the
# per-match call). Verified live 2026-07-26 (see docs/tab_nfl.txt).
NFL_BASE_URL = "https://api.beta.tab.com.au/v1/tab-info-service/sports/American%20Football"
NFL_COMPETITION_NAME = "NFL"
# NBA: sport "Basketball", competition "NBA" -- same footy-style per-match
# detail path. Verified live 2026-11-03.
NBA_BASE_URL = "https://api.beta.tab.com.au/v1/tab-info-service/sports/Basketball"
NBA_COMPETITION_NAME = "NBA"
# College (verified live 2026-11-03): "NCAA Basketball" (id 1011) under
# Basketball and "College Football" (1306) under American Football, with the
# NBA/NFL betOption names ("Head To Head", "Line", "Total Points
# Over/Under"), so they run the NBA/NFL align functions and are re-keyed.
# Two college-only differences:
#   * an NCAAB card often has NO Head To Head (Tennessee v Wofford: Line +
#     Total only), so the event is built from the HOME/AWAY contestants with
#     no moneyline instead of being dropped (its spread/total still match);
#   * the slate is big (63 college football games listed at once) and the
#     listing carries no prices, so each game's detail is re-fetched every
#     tick only inside COLLEGE_HOT_WINDOW of its start, and at most every
#     COLLEGE_COLD_REFRESH_SECONDS further out (last detail stands in between).
COLLEGE_COMPETITIONS = {
    "ncaab": (NBA_BASE_URL, "NCAA Basketball"),
    "ncaaf": (NFL_BASE_URL, "College Football"),
}
COLLEGE_HOT_WINDOW = timedelta(hours=12)
COLLEGE_COLD_REFRESH_SECONDS = 300.0

# Horse racing lives on a wholly separate path family from the sports API
# (racing/dates/{date}/meetings, then a per-race detail for the field+odds).
# The meetings listing and the per-meeting races listing carry NO runner odds
# (verified live 2026-07-26 -- the meeting/race objects have raceNumber,
# raceStartTime, scratchings, etc. but an empty/absent runners array); the only
# source of each runner's fixed win/place price is the single-race detail call.
# So a board sweep is one call per race, which is why fetch_racing_board bounds
# itself to the soonest RACING_MAX_RACES races within RACING_BOARD_HORIZON
# (shared in racing.py) rather than every race on the card -- the cap keeps the
# sweep to a couple of dozen calls instead of many hundreds.
RACING_BASE_URL = "https://api.beta.tab.com.au/v1/tab-info-service/racing"
# meeting.raceType code -> our canonical race_type. All three AU codes are
# carried (they never cross-match; racing.py). The SAME code is also a path
# segment in the per-race detail URL, so the meeting's own raceType is threaded
# through rather than assuming "R".
_RACING_TYPE_BY_CODE = {
    "R": THOROUGHBRED,  # galloping
    "H": HARNESS,       # harness / trots
    "G": GREYHOUND,
}
# Australian jurisdictions -- TAB's `location` on a meeting. Restrict to these
# so the board is the domestic card (what the other AU books also carry),
# rather than the full international feed (USA/HK/etc.) no local book prices.
RACING_AU_LOCATIONS = frozenset({"NSW", "VIC", "QLD", "SA", "WA", "TAS", "ACT", "NT"})
# TAB's same-race-multi Top-N markets (race detail `sameRaceMultiMarkets[].betOption`)
# -> extras key. "Top 1" is the win leg and is already the fixed win price.
_TOP_N_BY_BET_OPTION = {"Top 2": TOP2, "Top 3": TOP3, "Top 4": TOP4}
# raceStatus on the meetings listing once a race has a result. "Paying" is the
# declared, final result; anything else ("Normal" before the off, "Closed" between
# the jump and the result) has no placings yet.
_RESULT_STATUS = {"Paying": "final", "Interim": "interim", "Abandoned": "abandoned"}
# The two-runner exotic pools whose approximates TAB publishes per combination.
_APPROX_PRODUCTS = ("quinella", "exacta", "duet")
# How many races' dividends one fetch_racing_results call fetches (one detail call
# each). Results trickle in a few per minute, so a small cap keeps any one
# history sweep light; anything left over is picked up on the next sweep.
RACING_RESULTS_MAX_DETAILS = 12

# A 403 here means "you haven't done the cookie handshake yet" (see the
# module docstring), so the correct response is simply to repeat the request
# on the same session -- the cookie the 403 just set makes attempt 2 work.
# Three attempts covers the cold-start handshake, the hourly cookie
# expiry, and one spare.
#
# This host does NOT appear to rate limit. An earlier version of this file
# asserted at length that it did, throttled every call, and opened a
# multi-minute cooldown after repeated 403s. That was wrong, and worth
# recording so it isn't re-derived: the "degradation curve" it rested on
# (first call fine, then ~50% 403s, then a hard 0/10) was the handshake
# being lost on every stateless request, misread as a rate penalty because
# the failures correlated with how hard the endpoint was being probed. The
# retrospective tell was that idling for a full day changed nothing --
# a rate limit decays, a missing cookie doesn't. Measured after the session
# fix: 20 tournament fetches back-to-back, no spacing, 20/20 at 200 in
# 1.1 seconds.
#
# _MIN_REQUEST_INTERVAL is kept only as a small courtesy margin, not as a
# measured requirement; it is not load-bearing for correctness.
_RETRY_STATUS = 403
_MAX_ATTEMPTS = 3
_MIN_REQUEST_INTERVAL = 0.05
_TOURNAMENT_TTL = 25.0

# Joins (competition name, tournament name, match name) into one event_id --
# TAB has no single-token match id usable in a URL (the match's own `id`
# field, e.g. "AgrDvDzmr", is an unrelated short code never accepted by any
# endpoint; the URL path segment is the match's `name` field instead), and
# fetch_match_props needs all three path segments to rebuild the per-match
# URL. "|" never appears in TAB's own competition/tournament/match names
# (checked against every name in docs/tab.txt's live dumps).
_ID_SEP = "|"

# TAB's own proposition `name` strings embed a leading/trailing "S{n}"
# set-marker and a trailing unit word ("Aguilar D -3.5 Games", "S1 Over 10.5
# Games", "Daniel Merida Aguilar S1") that the shared alignment logic in
# props.py doesn't expect -- it wants a bare trailing number. Left in, these
# either fail to parse a line value at all or, worse, silently parse the
# trailing set number as if it were the line's point value. See docs/tab.txt
# section 5 and pinnacle.py's _strip_unit_suffix for the same category of fix.
_LEADING_SET_RE = re.compile(r"^S\d+\s+")
_TRAILING_SET_RE = re.compile(r"\s+S\d+$")
# "Runs" added for MLB: TAB's baseball propositions all carry a trailing unit
# word too ("Over 7.5 Runs", "Atln Over 3.5 Runs") -- without stripping it,
# the shared cross-bookie row-clustering in props.py (_subject_name, which
# expects the line value at the bare end of the label) can't find the
# trailing number at all and misreads "7.5 runs" as part of the subject,
# breaking alignment against every other bookie's bare "Over 7.5". Harmless
# for tennis, which never has a label ending in "Runs".
# "Pts" added for AFL: TAB's footy totals carry a trailing "Pts" unit ("Over
# 175.5 Pts") the same way baseball carries "Runs" -- stripped for the same
# reason (the shared row-clustering wants the line value at the bare end of
# the label). NRL totals carry no unit; harmless either way.
# "Points" (the whole word) added for NFL: TAB spells NFL total outcomes "Over
# 43.5 Points" (not the AFL "Pts" abbreviation), so the line value clusters
# only once "Points" is stripped too. Safe: no tennis/MLB/AFL/NRL outcome label
# ends in the word "Points".
_TRAILING_UNIT_RE = re.compile(r"\s+(?:Games|Sets|Runs|Pts|Points)$")

# A footy player-prop proposition carries a "(TEAM)" code suffix ("Jacob van
# Rooyen (MEL)", "Dominic Young (New)") -- stripped so the player clusters
# against another bookie's bare name.
_FOOTY_TEAM_CODE_RE = re.compile(r"\s*\([A-Za-z]{2,5}\)\s*$")


def _clean_outcome_label(name: str) -> str:
    name = _LEADING_SET_RE.sub("", name)
    name = _TRAILING_SET_RE.sub("", name)
    name = _TRAILING_UNIT_RE.sub("", name)
    return name


# "Player Total Games Over/Under" propositions identify the player with a
# short code that's neither the full display name used everywhere else
# ("Daniel Merida Aguilar") nor even a consistent abbreviation of it --
# e.g. "AguilarD" (surname kept whole, no space before the initial) next
# to "KrneevaA" (surname itself vowel-dropped: "Korneeva" -> "Krneeva").
# The same match's own payload uses yet a *third* abbreviation for the
# same player elsewhere (market `name` "...KoA PlTG..." for Korneeva) --
# there's no single canonical short form to reverse-engineer here, and
# guessing the surname back from a lossy compression risks silently
# mislabeling the market to the wrong player, which matters more than
# leaving it unmatched (same "refuse to guess" precedent as
# matching.py's ambiguous-candidate handling).
#
# What IS reliable: the match's top-level `contestants` list gives each
# player's *correctly spelled* short name per HOME/AWAY position (e.g.
# "Aguilar D", "Korneeva A") -- the same "Surname [Initial]" shape that
# text_normalize.py's initial-matching already aligns correctly against
# full names from other bookies. Two contestants in a tennis match don't
# share a first surname letter in practice, so that one letter is enough
# to attribute a proposition to the right contestant without trying to
# parse the rest of the compressed code -- and if they ever did collide,
# this bails out to the raw (unmatched) label rather than guess.
_OU_SPLIT_RE = re.compile(r"\b(?:Over|Under)\b", re.IGNORECASE)


def _attribute_player_total_games(name: str, contestants: list[dict]) -> str:
    match = _OU_SPLIT_RE.search(name)
    if not match:
        return name
    identity, rest = name[: match.start()].strip(), name[match.start() :]
    if not identity:
        return name
    initial = identity[0].lower()
    candidates = [c["name"] for c in contestants if c["name"][:1].lower() == initial]
    if len(candidates) != 1:
        return name
    return f"{candidates[0]} {rest}"


def _path_segment(text: str) -> str:
    return quote(text, safe="")


def _parse_racing_time(value: str | None) -> datetime | None:
    """Parse TAB's ISO racing timestamp ("2026-07-26T03:26:00.000Z") to an
    aware UTC datetime, or None when absent/unparseable."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _top_n_prices(detail: dict) -> dict[int, dict[str, float]]:
    """{runnerNumber: {"top2": price, ...}} from the race detail's same-race-multi
    Top-N markets (each proposition carries runnerNumber + returnWin). A
    scratched proposition is skipped; an unpriced one carries 0 and is dropped."""
    out: dict[int, dict[str, float]] = {}
    for market in detail.get("sameRaceMultiMarkets") or []:
        key = _TOP_N_BY_BET_OPTION.get(market.get("betOption"))
        if key is None:
            continue
        for prop in market.get("propositions") or []:
            number = prop.get("runnerNumber")
            if number is None or "scratch" in (prop.get("bettingStatus") or "").lower():
                continue
            put_extra(out.setdefault(int(number), {}), key, prop.get("returnWin"))
    return out


def _race_pools(detail: dict) -> tuple[RacePool, ...]:
    """The race's pools in EXOTIC_PRODUCTS order: its single-race pools plus the
    multi-race pools whose FIRST leg is this race (legNumber 1) -- so a running
    double / quaddie is listed once, on the race it starts at, not again on every
    leg it spans."""
    by_product: dict[str, RacePool] = {}
    for pool in detail.get("pools") or []:
        mapped = EXOTIC_PRODUCTS.get(pool.get("wageringProduct"))
        if mapped is None or pool.get("legNumber", 1) != 1:
            continue
        key, label = mapped
        total = pool.get("poolTotal")
        by_product[key] = RacePool(
            product=key,
            label=label,
            total=float(total) if isinstance(total, (int, float)) else None,
            open=pool.get("poolStatusCode") == "Open",
            approximates_url=(pool.get("_links") or {}).get("approximates"),
        )
    order = [k for k, _ in EXOTIC_PRODUCTS.values()]
    return tuple(sorted(by_product.values(), key=lambda p: order.index(p.product)))


def _to_approximates(payload: dict, pool: RacePool) -> ExoticApproximates:
    """One pool's approximates payload ({"approximates": [{selections, return}]})
    -> ExoticApproximates. Quinella/duet combinations are unordered, so their
    selections are sorted; an exacta's order (1st, 2nd) is kept. Zero returns
    (a combination with a scratched runner) are dropped."""
    combos: dict[tuple[int, ...], float] = {}
    for entry in payload.get("approximates") or []:
        sels = entry.get("selections") or []
        price = extra_price(entry.get("return"))
        if price is None or len(sels) < 2:
            continue
        sel = tuple(int(x) for x in sels)
        if pool.product != "exacta":
            sel = tuple(sorted(sel))
        combos[sel] = price
    return ExoticApproximates(product=pool.product, label=pool.label, pool_total=pool.total, combos=combos)


def _int_or_none(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _to_runner_form(payload: dict, race_type: str) -> RunnerForm:
    """TAB's form payload -> RunnerForm. Thoroughbred/harness/greyhound share the
    shape; fields a code doesn't have (a dog's rider, a horse's best time) are
    just absent. `runnerStarts.previousStarts` is newest first; `startSummaries`
    maps each split to {numberOfStarts, numberOfWins, numberOfPlacings}."""
    starts_block = payload.get("runnerStarts") or {}
    summary = {
        k: (v.get("numberOfStarts") or 0, v.get("numberOfWins") or 0, v.get("numberOfPlacings") or 0)
        for k, v in (starts_block.get("startSummaries") or {}).items()
        if isinstance(v, dict)
    }
    starts = []
    for st in starts_block.get("previousStarts") or []:
        weight = st.get("handicap") or st.get("weight") or st.get("handicapMetres")
        starts.append(
            FormStart(
                date=st.get("startDate") or "",
                venue=st.get("venueAbbreviation") or "",
                race_number=_int_or_none(st.get("raceNumber")),
                finish=str(st.get("finishingPosition") or ""),
                starters=_int_or_none(st.get("numberOfStarters")),
                margin=st.get("margin"),
                distance=_int_or_none(st.get("distance")),
                race_class=st.get("class"),
                track_condition=st.get("trackCondition"),
                odds=extra_price(st.get("odds")),
                rider=st.get("rider"),
                weight=str(weight) if weight not in (None, "") else None,
                position_in_run=st.get("positionInRun"),
                time=st.get("time") or st.get("mileRate"),
                winner_or_second=st.get("winnerOrSecond"),
                replay_url=(st.get("skyRacing") or {}).get("video"),
            )
        )
    return RunnerForm(
        name=payload.get("runnerName") or "",
        race_type=race_type,
        age=_int_or_none(payload.get("age")),
        sex=payload.get("sex"),
        colour=payload.get("colour"),
        sire=payload.get("sire"),
        dam=payload.get("dam"),
        trainer=payload.get("trainerName"),
        trainer_location=payload.get("trainerLocation"),
        rider=payload.get("riderOrDriver"),
        prize_money=payload.get("prizeMoney"),
        last_starts=payload.get("last20Starts"),
        comment=payload.get("formComment"),
        days_since_last_run=_int_or_none(payload.get("daysSinceLastRun")),
        summary=summary,
        starts=tuple(starts),
    )


def _placings(results) -> tuple[tuple[int, ...], ...]:
    """TAB's `results` ([[9], [6], [1], [5]] -- one list per finishing position,
    more than one number on a dead heat) as a tuple of tuples."""
    out = []
    for pos in results or []:
        if isinstance(pos, list):
            nums = tuple(int(n) for n in pos if isinstance(n, int))
            if nums:
                out.append(nums)
    return tuple(out)


def _dividends(detail: dict) -> tuple[tuple[str, tuple[int, ...], float], ...]:
    """Declared dividends off a resulted race detail: (canonical product,
    selections, $ per $1) for each pool in EXOTIC_PRODUCTS."""
    out = []
    for div in detail.get("dividends") or []:
        mapped = EXOTIC_PRODUCTS.get(div.get("wageringProduct"))
        if mapped is None:
            continue
        for pd in div.get("poolDividends") or []:
            amount = pd.get("amount")
            sels = tuple(int(x) for x in pd.get("selections") or [] if isinstance(x, int))
            if isinstance(amount, (int, float)) and amount > 0:
                out.append((mapped[0], sels, float(amount)))
    return tuple(out)


class TabClient(BookieClient):
    name = "tab"
    poll_interval_seconds = 30.0

    # Shared state is CLASS level on purpose: the moneyline poll and the market
    # scan each construct their own TabClient and run it on its own thread (see
    # web/datastore.py's _Poller/_Scanner), so per-instance state would have the
    # two independently fetching the same ~30 tournament URLs every cycle. The
    # cache lets one sweep serve both.
    _request_lock = threading.Lock()
    _last_request_at = 0.0
    _tournament_cache: dict[str, tuple[float, dict]] = {}
    _sport_cache: dict | None = None  # last good competition/tournament list
    # College details: (sport, match name) -> (fetched monotonic, detail).
    _college_detail_cache: dict[tuple[str, str], tuple[float, dict]] = {}

    def __init__(self, impersonate: str = "firefox135") -> None:
        self._impersonate = impersonate
        # Per-INSTANCE, deliberately: the session holds the Akamai handshake
        # cookie, and each TabClient runs on its own thread (see above), so
        # one session per instance keeps each thread on its own cookie jar
        # rather than sharing a curl_cffi Session across threads. The cost
        # is one extra 403 handshake per thread at startup.
        self._session = curl_requests.Session(impersonate=impersonate)
        instrument_session(self._session, self.name)

    def _get_sport(self) -> dict:
        """The competition/tournament index every sweep starts from.

        This one call is load-bearing in a way the others aren't: the ~30
        tournament fetches each cost only their own matches if they fail,
        but losing THIS one means there is nothing to iterate and the whole
        board goes empty -- which is exactly how the handshake bug surfaced
        as "TAB: 0 events" rather than as a few missing tournaments.

        So the last good response is kept and reused at ANY age when a
        fetch fails. Unlike prices, this payload is a structural index --
        which tournaments exist -- and it changes on the order of hours, so
        a stale copy costs at most a tournament that has since appeared or
        finished, while the per-tournament fetches underneath it still
        return live odds. That's strictly better than the alternative of
        showing nothing."""
        try:
            data = self._get(BASE_URL)
        except Exception:
            if TabClient._sport_cache is not None:
                return TabClient._sport_cache
            raise  # nothing cached yet -- fail loudly rather than fake an empty board
        TabClient._sport_cache = data
        return data

    def _get_tournament(self, competition_name: str, tournament_name: str) -> dict:
        """One tournament's payload, shared between the poller's moneyline
        sweep and the scanner's props sweep -- both need the identical
        response (it embeds each match's full `markets` array, see
        fetch_match_props), and without this they fetch it twice per cycle
        from two threads."""
        url = (
            f"{BASE_URL}/competitions/{_path_segment(competition_name)}"
            f"/tournaments/{_path_segment(tournament_name)}"
        )
        with self._request_lock:
            cached = TabClient._tournament_cache.get(url)
            if cached is not None and time.monotonic() - cached[0] < _TOURNAMENT_TTL:
                return cached[1]

        data = self._get(url)
        with self._request_lock:
            TabClient._tournament_cache[url] = (time.monotonic(), data)
        return data

    def fetch_tennis_events(self) -> list[NormalizedEvent]:
        """Every tennis fixture, one call per tournament.

        A tournament that still fails after _get's retries is skipped rather
        than allowed to abort the sweep: with ~30 sequential calls per cycle,
        letting any single one propagate means one unlucky tournament costs
        the *entire* board (this is what showed TAB as 0 events). One missing
        tournament costs only its own matches -- they drop out of the
        Overview's TAB column, which is the same, safe "no price from this
        bookie" state as a match TAB simply doesn't offer. It can't produce a
        wrong price or a fabricated arb.

        The top-level sport call falls back to the last good copy instead
        (see _get_sport) -- it's the one call whose loss empties the board.
        """
        sport = self._get_sport()

        events: list[NormalizedEvent] = []
        for competition in sport.get("competitions", []):
            competition_name = competition["name"]
            for tournament in competition.get("tournaments", []):
                tournament_name = tournament["name"]
                try:
                    data = self._get_tournament(competition_name, tournament_name)
                except Exception:  # noqa: BLE001 -- see docstring; one tournament must not sink the sweep
                    continue
                for match in data.get("matches", []):
                    event = self._to_normalized(match, competition_name, tournament_name)
                    if event is not None:
                        events.append(event)
        return events

    def _throttle(self) -> None:
        """Keep a small gap between calls to this host across all TabClient
        instances and threads. Precautionary only -- see _MIN_REQUEST_INTERVAL;
        no measured rate limit requires it."""
        with TabClient._request_lock:
            wait = _MIN_REQUEST_INTERVAL - (time.monotonic() - TabClient._last_request_at)
            if wait > 0:
                time.sleep(wait)
            TabClient._last_request_at = time.monotonic()

    def _get(self, url: str) -> dict:
        """One call on this instance's session, retrying a 403 so the Akamai
        cookie handshake completes (see the module docstring -- the 403 is
        what hands over the cookie that makes the next attempt succeed).

        Only a 403 is retried: a 404 or a parse failure is a real answer
        about the request, and re-sending it would just burn the poll
        interval."""
        for attempt in range(_MAX_ATTEMPTS):
            self._throttle()
            response = self._session.get(
                url, params={"jurisdiction": "NSW"}, headers=HEADERS, timeout=20
            )
            if response.status_code == _RETRY_STATUS and attempt < _MAX_ATTEMPTS - 1:
                continue  # handshake: the cookie just set makes the retry work
            response.raise_for_status()
            return response.json()
        raise AssertionError("unreachable")  # loop either returns or raises

    # -- Horse racing ------------------------------------------------------

    def race_url(self, race: RaceEvent) -> str | None:
        """https://www.tab.com.au/racing/{date}/{VENUE-NAME}/{mnemonic}/{R|H|G}/{n},
        every part but the venue taken from the event id
        ("{R|H|G}-{mnemonic}-{n}-{date}"). Verified live 2026-10-16 for all three codes."""
        parts = race.event_id.split("-", 3)
        if len(parts) != 4:
            return None
        code, mnemonic, number, date = parts
        venue = "-".join(race.venue.upper().split())
        return f"https://www.tab.com.au/racing/{date}/{quote(venue)}/{mnemonic}/{code}/{number}"

    def fetch_racing_board(self) -> list[RaceEvent]:
        """The soonest AU races across all three codes (thoroughbred, harness, greyhound) (up to RACING_MAX_RACES, within
        RACING_BOARD_HORIZON) with their full fields and decimal win/place odds.
        One meetings call per date lists the card (today and tomorrow, so late
        at night tomorrow's early races fill the board instead of it going
        empty); each surviving race then costs one detail call for its
        field+prices (the listing carries no odds). A meeting or a single race
        whose fetch fails is skipped -- one bad race must not sink the sweep,
        the same safe "no price from this book" state as a race TAB simply isn't
        pricing. The offshore books never override this; only real AU racing
        books do."""
        now = datetime.now(timezone.utc)
        # Candidates as (date, meeting, race) -- the date is needed to build
        # each race's detail URL, so tomorrow's races carry their own.
        candidates: list[tuple[str, dict, dict]] = []
        tally = AttemptTally()
        for date in board_dates(now.astimezone().date()):
            tally.attempt()
            try:
                meetings = self._get(f"{RACING_BASE_URL}/dates/{date}/meetings").get("meetings", [])
            except Exception as exc:  # noqa: BLE001 -- a bad date must not lose the other
                tally.fail(exc)
                continue
            for meeting in meetings:
                race_type = _RACING_TYPE_BY_CODE.get(meeting.get("raceType"))
                if race_type is None:
                    continue  # not one of the three AU codes we carry
                if meeting.get("location") not in RACING_AU_LOCATIONS:
                    continue
                for race in meeting.get("races", []):
                    start = _parse_racing_time(race.get("raceStartTime"))
                    if start is None:
                        continue
                    if not (now - RACING_JUMP_GRACE <= start <= now + RACING_BOARD_HORIZON):
                        continue
                    if not race.get("willHaveFixedOdds", race.get("hasFixedOdds", False)):
                        continue
                    candidates.append((date, meeting, race))
        tally.raise_if_all_failed("racing date")

        candidates.sort(key=lambda dmr: dmr[2].get("raceStartTime") or "")
        events: list[RaceEvent] = []
        tally = AttemptTally()
        for date, meeting, race in candidates[:RACING_MAX_RACES]:
            race_type = _RACING_TYPE_BY_CODE[meeting["raceType"]]
            tally.attempt()
            detail_url = (
                f"{RACING_BASE_URL}/dates/{date}/meetings/"
                f"{quote(meeting['raceType'])}/{quote(meeting['venueMnemonic'])}/"
                f"races/{race['raceNumber']}"
            )
            try:
                detail = self._get(detail_url)
            except Exception as exc:  # noqa: BLE001 -- one race must not sink the sweep
                tally.fail(exc)
                continue
            event = self._to_race_event(detail, meeting, race_type)
            if event is not None:
                # Runner form lives beneath the race detail (.../form/{number}).
                events.append(dataclass_replace(event, detail_url=detail_url))
        tally.raise_if_all_failed("racing race card")
        return events

    @staticmethod
    def _to_race_event(detail: dict, meeting: dict, race_type: str) -> RaceEvent | None:
        """Build a RaceEvent from a single-race detail payload. None when the
        race carries no usable field (no runners, or already resulted)."""
        start = _parse_racing_time(detail.get("raceStartTime"))
        if start is None:
            return None
        runners: list[RaceRunner] = []
        top_n = _top_n_prices(detail)
        fixed_statuses: set[str] = set()
        for r in detail.get("runners", []):
            number = r.get("runnerNumber")
            if number is None:
                continue
            fixed = r.get("fixedOdds") or {}
            status = (fixed.get("bettingStatus") or "").lower()
            scratched = "scratch" in status  # "Scratched" / "LateScratched"
            if fixed.get("bettingStatus") and not scratched:
                fixed_statuses.add(fixed["bettingStatus"])
            win = fixed.get("returnWin")
            place = fixed.get("returnPlace")
            # TAB's own tote pool: `parimutuel.returnWin/returnPlace` is the live
            # approximate dividend (0 while unpriced / once scratched).
            tote = r.get("parimutuel") or {}
            extras: dict[str, float] = {}
            put_extra(extras, TOTE_WIN, tote.get("returnWin"))
            put_extra(extras, TOTE_PLACE, tote.get("returnPlace"))
            extras.update(top_n.get(int(number), {}))
            runners.append(
                RaceRunner(
                    number=int(number),
                    name=r.get("runnerName") or "",
                    win_odds=float(win) if win else None,
                    place_odds=float(place) if place else None,
                    scratched=scratched,
                    barrier=r.get("barrierNumber"),
                    extras=extras,
                    totes=headline_totes(extras, "TAB pool"),
                )
            )
        if not runners:
            return None
        venue = meeting.get("meetingName") or meeting.get("venueMnemonic") or ""
        has_tote = any(TOTE_WIN in rr.extras or TOTE_PLACE in rr.extras for rr in runners)
        has_top = any(k in rr.extras for rr in runners for k in (TOP2, TOP3, TOP4))
        return RaceEvent(
            bookie="tab",
            event_id=f"{meeting.get('raceType')}-{meeting.get('venueMnemonic')}-{detail.get('raceNumber')}-{start.date().isoformat()}",
            race_type=race_type,
            venue=venue,
            race_number=int(detail["raceNumber"]),
            start_time=start,
            runners=tuple(runners),
            country=meeting.get("location"),
            meeting_name=venue,
            tote_product="TAB pool" if has_tote else None,
            top_n_product="SRM leg" if has_top else None,
            pools=_race_pools(detail),
            # TAB's own state, from this poll's detail: the fixed-odds market
            # is open while any live runner's fixedOdds.bettingStatus is
            # "Open" (then "Closed" at the jump, "Winner"/"Loser"/"Placing" at
            # the result); raceStatus ("Normal" -> "Closed" -> "Interim" ->
            # "Paying") rides along in the raw status. Values seen live
            # 2026-10-16.
            book_open=("Open" in fixed_statuses) if fixed_statuses else None,
            book_status_at=time.time() if fixed_statuses else None,  # just after the detail call
            book_status=(
                f"{detail.get('raceStatus')}/fixed {','.join(sorted(fixed_statuses))}" if fixed_statuses else None
            ),
        )

    def fetch_racing_exotics(self, race: RaceEvent) -> list[ExoticApproximates]:
        """Live approximates for the race's open two-runner pools, one call per
        pool, from the `_links.approximates` URL TAB put on each pool in the race
        detail (carried on RaceEvent.pools). See docs/tab_racing.txt."""
        out: list[ExoticApproximates] = []
        for pool in race.pools:
            if not (pool.open and pool.approximates_url and pool.product in _APPROX_PRODUCTS):
                continue
            # _get re-adds ?jurisdiction=NSW, so drop the link's own query string.
            payload = self._get(pool.approximates_url.split("?", 1)[0])
            out.append(_to_approximates(payload, pool))
        return out

    def fetch_racing_form(self, detail_url: str, number: int, race_type: str) -> RunnerForm | None:
        """GET {race detail}/form/{runnerNumber} -- the runner's career summary and
        last ~20 starts (all three codes; see docs/tab_racing.txt). Only TAB's
        own racing URLs are followed."""
        if not detail_url.startswith(RACING_BASE_URL + "/"):
            return None
        payload = self._get(f"{detail_url}/form/{int(number)}")
        if not payload or not payload.get("runnerName"):
            return None
        return _to_runner_form(payload, race_type)

    def fetch_racing_results(self, wanted: set[str]) -> list[RaceResult]:
        """Results for the wanted races (racing.race_key strings) that TAB has
        resulted. One meetings-listing call per calendar day the keys span gives
        each race's status + finishing order; each final result then costs one
        detail call for its dividends (capped at RACING_RESULTS_MAX_DETAILS per
        call -- the rest are returned on a later call). A race whose detail call
        fails still returns its placings, without dividends."""
        days = sorted({k.rsplit("|", 1)[-1] for k in wanted if "|" in k})
        found: list[tuple[str, dict, dict, datetime, str]] = []
        for day in days:
            try:
                meetings = self._get(f"{RACING_BASE_URL}/dates/{day}/meetings").get("meetings", [])
            except Exception:  # noqa: BLE001 -- a bad day must not lose the others
                continue
            for meeting in meetings:
                race_type = _RACING_TYPE_BY_CODE.get(meeting.get("raceType"))
                if race_type is None or meeting.get("location") not in RACING_AU_LOCATIONS:
                    continue
                for race in meeting.get("races", []):
                    status = _RESULT_STATUS.get(race.get("raceStatus"))
                    start = _parse_racing_time(race.get("raceStartTime"))
                    if status is None or start is None or race.get("raceNumber") is None:
                        continue
                    key = make_race_key(race_type, meeting.get("meetingName") or "", race["raceNumber"], start)
                    if key in wanted:
                        found.append((day, meeting, race, start, status))

        results: list[RaceResult] = []
        details_left = RACING_RESULTS_MAX_DETAILS
        for day, meeting, race, start, status in found:
            placings = _placings(race.get("results"))
            dividends: tuple = ()
            if status == "final":
                if details_left <= 0:
                    continue  # over the per-call cap -- fetched whole on a later call
                details_left -= 1
                try:
                    detail = self._get(
                        f"{RACING_BASE_URL}/dates/{day}/meetings/"
                        f"{quote(meeting['raceType'])}/{quote(meeting['venueMnemonic'])}/"
                        f"races/{race['raceNumber']}"
                    )
                    dividends = _dividends(detail)
                    placings = _placings(detail.get("results")) or placings
                except Exception:  # noqa: BLE001 -- placings alone are still worth keeping
                    pass
            results.append(
                RaceResult(
                    race_type=_RACING_TYPE_BY_CODE[meeting["raceType"]],
                    venue=meeting.get("meetingName") or "",
                    race_number=int(race["raceNumber"]),
                    start_time=start,
                    status=status,
                    placings=placings,
                    dividends=dividends,
                )
            )
        return results

    @staticmethod
    def _to_normalized(match: dict, competition_name: str, tournament_name: str) -> NormalizedEvent | None:
        head_to_head = next(
            (m for m in match.get("markets", []) if m.get("betOption") == "Head To Head"), None
        )
        if head_to_head is None:
            return None
        props_by_position = {p.get("position"): p for p in head_to_head.get("propositions", [])}
        home, away = props_by_position.get("HOME"), props_by_position.get("AWAY")
        if home is None or away is None:
            return None

        event_id = _ID_SEP.join((competition_name, tournament_name, match["name"]))
        return NormalizedEvent(
            bookie="tab",
            event_id=event_id,
            sport="tennis",
            competition=tournament_name,
            start_time=datetime.fromisoformat(match["startTime"].replace("Z", "+00:00")),
            side_a=home["name"],
            side_b=away["name"],
            odds_a=home["returnWin"] if home.get("isOpen", True) else None,
            odds_b=away["returnWin"] if away.get("isOpen", True) else None,
            is_live=bool(match.get("inPlay")),
            region=competition_name,
        )

    # -- MLB ---------------------------------------------------------------

    @staticmethod
    def _to_normalized_mlb(match: dict) -> NormalizedEvent | None:
        head_to_head = next(
            (m for m in match.get("markets", []) if m.get("betOption") == "Head To Head"), None
        )
        if head_to_head is None:
            return None
        props_by_position = {p.get("position"): p for p in head_to_head.get("propositions", [])}
        home, away = props_by_position.get("HOME"), props_by_position.get("AWAY")
        if home is None or away is None:
            return None

        return NormalizedEvent(
            bookie="tab",
            event_id=match["name"],  # e.g. "Atlanta v San Diego" -- unique within the one fixed MLB competition
            sport="mlb",
            competition=MLB_COMPETITION_NAME,
            start_time=datetime.fromisoformat(match["startTime"].replace("Z", "+00:00")),
            side_a=home["name"],
            side_b=away["name"],
            odds_a=home["returnWin"] if home.get("isOpen", True) else None,
            odds_b=away["returnWin"] if away.get("isOpen", True) else None,
            is_live=bool(match.get("inPlay")),
            region=MLB_COMPETITION_NAME,
        )

    def _get_mlb_match(self, match_name: str) -> dict:
        return self._get(
            f"{MLB_BASE_URL}/competitions/{_path_segment(MLB_COMPETITION_NAME)}/matches/{_path_segment(match_name)}"
        )

    def fetch_mlb_events(self) -> list[NormalizedEvent]:
        events, _props = self.fetch_mlb_board()
        return events

    def fetch_mlb_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        """MLB twin of fetch_board -- see its docstring. Unlike tennis, MLB's
        competition has no tournament tier and its match-listing carries no
        prices at all (see MLB_BASE_URL's comment), so both the moneyline
        AND every match's props can only come from the same per-match detail
        call -- this makes that one call do both jobs instead of fetching
        each match twice (once from a fetch_mlb_events pass, once from a
        fetch_mlb_all_props pass)."""
        listing = self._get(f"{MLB_BASE_URL}/competitions/{_path_segment(MLB_COMPETITION_NAME)}/matches")
        events: list[NormalizedEvent] = []
        props: dict[str, list[PropCategory]] = {}
        seen: set[str] = set()
        for match_stub in listing.get("matches", []):
            match_name = match_stub["name"]
            seen.add(match_name)
            # A transient per-match failure standins the last-good detail so the
            # match's moneyline doesn't blank off the overview while the book
            # still lists it -- see BookieClient._detail_or_last_good.
            detail = self._detail_or_last_good(match_name, lambda n=match_name: self._get_mlb_match(n))
            if detail is None:
                continue
            event = self._to_normalized_mlb(detail)
            if event is None:
                continue
            events.append(event)
            categories = self._build_categories(detail, lambda bet_option, _market_name: tab_mlb_align_key(bet_option))
            if categories:
                props[event.event_id] = categories
        self._prune_last_good_detail(seen)
        return events, props

    def fetch_mlb_match_props(self, event_id: str) -> list[PropCategory]:
        detail = self._get_mlb_match(event_id)
        return self._build_categories(detail, lambda bet_option, _market_name: tab_mlb_align_key(bet_option))

    def fetch_mlb_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        """Defined as its own method (rather than inheriting the default
        one-per-match loop) purely so web/datastore.py's bulk-client check
        (_is_bulk_client, which tests whether this method is overridden)
        routes TAB's MLB board through the combined fetch_mlb_board above
        instead of a separate poll+scan pair that would each redo the exact
        same per-match calls. The body itself is the same honest per-match
        loop the default would run -- there's no bulk shortcut for MLB the
        way tennis's tournament-level embedding gives one."""
        results: dict[str, list[PropCategory]] = {}
        for event_id in event_ids:
            try:
                results[event_id] = self.fetch_mlb_match_props(event_id)
            except Exception:  # noqa: BLE001 -- one bad match must not lose the whole sweep
                continue
        return results

    # -- AFL / NRL ---------------------------------------------------------

    @staticmethod
    def _to_normalized_footy(match: dict, competition_name: str, sport: str) -> NormalizedEvent | None:
        """Footy twin of _to_normalized_mlb -- same Head To Head (2-way, no
        draw) HOME/AWAY read, event_id is the bare match name (unique within
        the one competition)."""
        head_to_head = next(
            (m for m in match.get("markets", []) if m.get("betOption") == "Head To Head"), None
        )
        if head_to_head is None:
            return None
        props_by_position = {p.get("position"): p for p in head_to_head.get("propositions", [])}
        home, away = props_by_position.get("HOME"), props_by_position.get("AWAY")
        if home is None or away is None:
            return None
        return NormalizedEvent(
            bookie="tab",
            event_id=match["name"],
            sport=sport,
            competition=competition_name,
            start_time=datetime.fromisoformat(match["startTime"].replace("Z", "+00:00")),
            side_a=home["name"],
            side_b=away["name"],
            odds_a=home["returnWin"] if home.get("isOpen", True) else None,
            odds_b=away["returnWin"] if away.get("isOpen", True) else None,
            is_live=bool(match.get("inPlay")),
            region=competition_name,
        )

    def _footy_board(
        self, base_url: str, competition_name: str, sport: str, align_fn, threshold_fn
    ) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        listing = self._get(f"{base_url}/competitions/{_path_segment(competition_name)}/matches")
        events: list[NormalizedEvent] = []
        props: dict[str, list[PropCategory]] = {}
        seen: set[str] = set()
        for match_stub in listing.get("matches", []):
            match_name = match_stub["name"]
            seen.add(match_name)
            # Standin the last-good detail on a transient failure so the match's
            # moneyline doesn't blank off the overview (see
            # BookieClient._detail_or_last_good).
            detail = self._detail_or_last_good(
                match_name,
                lambda n=match_name: self._get(
                    f"{base_url}/competitions/{_path_segment(competition_name)}/matches/{_path_segment(n)}"
                ),
            )
            if detail is None:
                continue
            event = self._to_normalized_footy(detail, competition_name, sport)
            if event is None:
                continue
            events.append(event)
            categories = self._build_footy_categories(detail, align_fn, threshold_fn)
            if categories:
                props[event.event_id] = categories
        self._prune_last_good_detail(seen)
        return events, props

    def _footy_match_props(
        self, base_url: str, competition_name: str, match_name: str, align_fn, threshold_fn
    ) -> list[PropCategory]:
        detail = self._get(
            f"{base_url}/competitions/{_path_segment(competition_name)}/matches/{_path_segment(match_name)}"
        )
        return self._build_footy_categories(detail, align_fn, threshold_fn)

    def fetch_afl_events(self) -> list[NormalizedEvent]:
        return self._footy_board(AFL_BASE_URL, AFL_COMPETITION_NAME, "afl", tab_afl_align_key, tab_afl_player_threshold)[0]

    def fetch_afl_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        return self._footy_board(AFL_BASE_URL, AFL_COMPETITION_NAME, "afl", tab_afl_align_key, tab_afl_player_threshold)

    def fetch_afl_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        return {eid: props for eid in event_ids for props in [self._safe_footy_props(AFL_BASE_URL, AFL_COMPETITION_NAME, eid, tab_afl_align_key, tab_afl_player_threshold)] if props is not None}

    def fetch_afl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._footy_match_props(AFL_BASE_URL, AFL_COMPETITION_NAME, event_id, tab_afl_align_key, tab_afl_player_threshold)

    def fetch_nrl_events(self) -> list[NormalizedEvent]:
        return self._footy_board(NRL_BASE_URL, NRL_COMPETITION_NAME, "nrl", tab_nrl_align_key, tab_nrl_player_threshold)[0]

    def fetch_nrl_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        return self._footy_board(NRL_BASE_URL, NRL_COMPETITION_NAME, "nrl", tab_nrl_align_key, tab_nrl_player_threshold)

    def fetch_nrl_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        return {eid: props for eid in event_ids for props in [self._safe_footy_props(NRL_BASE_URL, NRL_COMPETITION_NAME, eid, tab_nrl_align_key, tab_nrl_player_threshold)] if props is not None}

    def fetch_nrl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._footy_match_props(NRL_BASE_URL, NRL_COMPETITION_NAME, event_id, tab_nrl_align_key, tab_nrl_player_threshold)

    # -- NFL ---------------------------------------------------------------
    # Verbatim twin of the AFL/NRL blocks -- same no-tournament-tier,
    # per-match-detail path (_footy_board / _footy_match_props). NFL has no
    # player-threshold markets yet, so threshold_fn is a constant None; it's
    # never invoked because no NFL align key contains "_player_". See
    # docs/tab_nfl.txt.
    def fetch_nfl_events(self) -> list[NormalizedEvent]:
        return self._footy_board(NFL_BASE_URL, NFL_COMPETITION_NAME, "nfl", tab_nfl_align_key, lambda _bo: None)[0]

    def fetch_nfl_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        return self._footy_board(NFL_BASE_URL, NFL_COMPETITION_NAME, "nfl", tab_nfl_align_key, lambda _bo: None)

    def fetch_nfl_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        return {eid: props for eid in event_ids for props in [self._safe_footy_props(NFL_BASE_URL, NFL_COMPETITION_NAME, eid, tab_nfl_align_key, lambda _bo: None)] if props is not None}

    def fetch_nfl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._footy_match_props(NFL_BASE_URL, NFL_COMPETITION_NAME, event_id, tab_nfl_align_key, lambda _bo: None)

    # -- NBA ---------------------------------------------------------------
    def fetch_nba_events(self) -> list[NormalizedEvent]:
        return self._footy_board(NBA_BASE_URL, NBA_COMPETITION_NAME, "nba", tab_nba_align_key, lambda _bo: None)[0]

    def fetch_nba_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        return self._footy_board(NBA_BASE_URL, NBA_COMPETITION_NAME, "nba", tab_nba_align_key, lambda _bo: None)

    def fetch_nba_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        return {eid: props for eid in event_ids for props in [self._safe_footy_props(NBA_BASE_URL, NBA_COMPETITION_NAME, eid, tab_nba_align_key, lambda _bo: None)] if props is not None}

    def fetch_nba_match_props(self, event_id: str) -> list[PropCategory]:
        return self._footy_match_props(NBA_BASE_URL, NBA_COMPETITION_NAME, event_id, tab_nba_align_key, lambda _bo: None)

    # -- College -----------------------------------------------------------

    @staticmethod
    def _college_align(sport: str):
        pro = tab_nba_align_key if sport == "ncaab" else tab_nfl_align_key
        return pro

    @staticmethod
    def _to_normalized_college(match: dict, competition_name: str, sport: str) -> NormalizedEvent | None:
        event = TabClient._to_normalized_footy(match, competition_name, sport)
        if event is not None:
            return event
        by_position = {c.get("position"): c.get("name") for c in match.get("contestants", [])}
        home, away = by_position.get("HOME"), by_position.get("AWAY")
        if not home or not away or not match.get("startTime"):
            return None
        return NormalizedEvent(
            bookie="tab",
            event_id=match["name"],
            sport=sport,
            competition=competition_name,
            start_time=datetime.fromisoformat(match["startTime"].replace("Z", "+00:00")),
            side_a=home,
            side_b=away,
            odds_a=None,
            odds_b=None,
            is_live=bool(match.get("inPlay")),
            region=competition_name,
        )

    def _college_detail(self, sport: str, base_url: str, competition_name: str, stub: dict) -> dict | None:
        name = stub["name"]
        key = (sport, name)
        cached = TabClient._college_detail_cache.get(key)
        try:
            start = datetime.fromisoformat(stub["startTime"].replace("Z", "+00:00"))
            hot = start - datetime.now(timezone.utc) <= COLLEGE_HOT_WINDOW
        except (KeyError, TypeError, ValueError):
            hot = True
        if cached is not None and not hot and time.monotonic() - cached[0] < COLLEGE_COLD_REFRESH_SECONDS:
            return cached[1]
        detail = self._detail_or_last_good(
            name,
            lambda n=name: self._get(
                f"{base_url}/competitions/{_path_segment(competition_name)}/matches/{_path_segment(n)}"
            ),
        )
        if detail is not None:
            TabClient._college_detail_cache[key] = (time.monotonic(), detail)
        return detail

    def _college_board(self, sport: str) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        base_url, competition_name = COLLEGE_COMPETITIONS[sport]
        align_fn = self._college_align(sport)
        listing = self._get(f"{base_url}/competitions/{_path_segment(competition_name)}/matches")
        events: list[NormalizedEvent] = []
        props: dict[str, list[PropCategory]] = {}
        listed = set()
        for stub in listing.get("matches", []):
            listed.add((sport, stub["name"]))
            detail = self._college_detail(sport, base_url, competition_name, stub)
            if detail is None:
                continue
            event = self._to_normalized_college(detail, competition_name, sport)
            if event is None:
                continue
            events.append(event)
            categories = rekey_categories(self._build_footy_categories(detail, align_fn, lambda _bo: None), sport)
            if categories:
                props[event.event_id] = categories
        for key in [k for k in TabClient._college_detail_cache if k[0] == sport and k not in listed]:
            TabClient._college_detail_cache.pop(key, None)
        self._prune_last_good_detail({name for _sport, name in listed})
        return events, props

    def fetch_ncaab_events(self) -> list[NormalizedEvent]:
        return self._college_board("ncaab")[0]

    def fetch_ncaab_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        return self._college_board("ncaab")

    def fetch_ncaab_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        props = self._college_board("ncaab")[1]
        return {e: props[e] for e in event_ids if e in props}

    def fetch_ncaab_match_props(self, event_id: str) -> list[PropCategory]:
        base_url, competition_name = COLLEGE_COMPETITIONS["ncaab"]
        return rekey_categories(
            self._footy_match_props(base_url, competition_name, event_id, tab_nba_align_key, lambda _bo: None), "ncaab"
        )

    def fetch_ncaaf_events(self) -> list[NormalizedEvent]:
        return self._college_board("ncaaf")[0]

    def fetch_ncaaf_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        return self._college_board("ncaaf")

    def fetch_ncaaf_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        props = self._college_board("ncaaf")[1]
        return {e: props[e] for e in event_ids if e in props}

    def fetch_ncaaf_match_props(self, event_id: str) -> list[PropCategory]:
        base_url, competition_name = COLLEGE_COMPETITIONS["ncaaf"]
        return rekey_categories(
            self._footy_match_props(base_url, competition_name, event_id, tab_nfl_align_key, lambda _bo: None), "ncaaf"
        )

    def _safe_footy_props(self, base_url, competition_name, match_name, align_fn, threshold_fn):
        try:
            return self._footy_match_props(base_url, competition_name, match_name, align_fn, threshold_fn)
        except Exception:  # noqa: BLE001 -- one bad match must not lose the whole sweep
            return None

    def _build_footy_categories(self, data: dict, align_fn, threshold_fn) -> list[PropCategory]:
        """One footy match's markets. Line/totals ship one already-priced
        2-way market with the value in the proposition name (generic path,
        cleaned); per-team totals re-attach the team from the abbreviated code
        ("Newc Over 17.5") the same way MLB team totals do; win-only "N+"
        player ladders bundle every player into one market, so each
        proposition becomes its own single-outcome Over N-0.5 line (converting
        "N+" -> "Over N-0.5") -- never one shared PropLine, which would forge a
        false many-leg market."""
        contestants = data.get("contestants", [])
        team_total_keys = {"nrl_team_total_points", "nrl_team_total_tries", "afl_team_total_points"}
        # Line/total align keys whose "Pick Your Own ..." ladder markets bundle
        # every value's legs into one market -- split them per line value so
        # each 2-leg pair clusters with (and can arb against) the main Line/Total
        # at that value, instead of one flat many-leg PropLine that would poison
        # the main market's arb (props.build_outcome_rows). The main single-value
        # Line/Total markets split to one PropLine unchanged.
        splittable_keys = {
            "nrl_line", "nrl_total_points", "nrl_first_half_line", "nrl_second_half_line",
            "nba_line", "nba_total_points", "nfl_line", "nfl_total_points",
        }
        home_away = {c.get("position"): c.get("name") for c in contestants}

        lines_by_key: dict[str, list[PropLine]] = defaultdict(list)
        fallback_labels: dict[str, str] = {}
        for market in data.get("markets", []):
            bet_option = market["betOption"]
            align_key = align_fn(bet_option)
            props = [p for p in market.get("propositions", []) if p.get("isOpen", True)]
            if not props:
                continue
            fallback_labels.setdefault(align_key, bet_option)

            if "_player_" in align_key:
                threshold = threshold_fn(bet_option)
                if threshold is None:
                    continue
                for p in props:
                    player = _FOOTY_TEAM_CODE_RE.sub("", p["name"])
                    lines_by_key[align_key].append(
                        PropLine(outcomes=[PropOutcome(label=n_plus_over_label(player, threshold), price=p["returnWin"])])
                    )
            elif align_key in team_total_keys:
                outcomes = [
                    PropOutcome(label=_clean_outcome_label(_attribute_player_total_games(p["name"], contestants)), price=p["returnWin"])
                    for p in props
                ]
                lines_by_key[align_key].append(PropLine(outcomes=outcomes))
            elif align_key in splittable_keys:
                outcomes = [PropOutcome(label=_clean_outcome_label(p["name"]), price=p["returnWin"]) for p in props]
                lines_by_key[align_key].extend(split_line_total_ladder(outcomes))
            elif align_key.endswith("_team_total_points"):
                # "Home/Away Total Points O/U": NBA spells the team in the label
                # ("Detroit Over 109.5"), NFL doesn't ("Over 16.5") -- prefix the
                # HOME/AWAY contestant wherever the label opens with Over/Under.
                team = home_away.get("HOME" if bet_option.startswith("Home") else "AWAY")
                outcomes = []
                for p in props:
                    label = _clean_outcome_label(p["name"])
                    if label.split(" ", 1)[0].lower() in ("over", "under"):
                        if not team:
                            continue
                        label = f"{team} {label}"
                    outcomes.append(PropOutcome(label=label, price=p["returnWin"]))
                if outcomes:
                    lines_by_key[align_key].append(PropLine(outcomes=outcomes))
            else:
                outcomes = [PropOutcome(label=_clean_outcome_label(p["name"]), price=p["returnWin"]) for p in props]
                # A namespaced per-team market named only Home/Away ("1st Half
                # Home Points O/U": bare "Over 7.5") gets that contestant's name.
                side = re.search(r"\b(Home|Away)\b", bet_option)
                team = side and home_away.get(side.group(1).upper())
                if team:
                    outcomes = [
                        dataclass_replace(o, label=f"{team} {o.label}") if o.label.split(" ", 1)[0].lower() in ("over", "under") else o
                        for o in outcomes
                    ]
                lines_by_key[align_key].append(PropLine(outcomes=outcomes))

        return [
            PropCategory(align_key=k, label=label_for(k, fallback=fallback_labels[k]), lines=lines)
            for k, lines in lines_by_key.items()
        ]

    def match_url(self, event: NormalizedEvent) -> str | None:
        """Tennis: https://www.tab.com.au/sports/betting/Tennis/competitions/{competition}/tournaments/{tournament}/matches/{matchName}
        AFL: https://www.tab.com.au/sports/betting/AFL%20Football/competitions/AFL/matches/{matchName}
        Confirmed against real page paths (tennis via this app's own captured
        `webPagePath` analytics param; AFL against the Melbourne v Geelong URL
        the user supplied) -- not guessed. See docs/tab.txt section 6.

        The two sports differ in shape: tennis packs competition|tournament|
        match into event_id and carries a tournament tier in the path; AFL's
        event_id is the bare match name under a single fixed competition (no
        tournament tier). MLB has no confirmed page URL, so it gets no link."""
        if event.sport == "tennis":
            competition_name, tournament_name, match_name = event.event_id.split(_ID_SEP)
            return (
                f"https://www.tab.com.au/sports/betting/Tennis"
                f"/competitions/{_path_segment(competition_name)}"
                f"/tournaments/{_path_segment(tournament_name)}"
                f"/matches/{_path_segment(match_name)}"
            )
        if event.sport == "afl":
            # AFL lives under the "AFL Football" sport with the bare "AFL"
            # competition; event_id is the match name (see _to_normalized_footy).
            return (
                f"https://www.tab.com.au/sports/betting/{_path_segment('AFL Football')}"
                f"/competitions/{_path_segment(event.competition)}"
                f"/matches/{_path_segment(event.event_id)}"
            )
        return None

    def fetch_match_props(self, event_id: str) -> list[PropCategory]:
        """All markets for one match. The per-match endpoint returns the
        same markets array already embedded in the tournament call this
        client's fetch_tennis_events uses -- but a dedicated per-match call
        is what a detail-tab fetch naturally wants (fresh, single-match
        data), same shape as every other bookie's fetch_match_props. See
        docs/tab.txt section 3."""
        competition_name, tournament_name, match_name = event_id.split(_ID_SEP)
        data = self._get(
            f"{BASE_URL}/competitions/{_path_segment(competition_name)}"
            f"/tournaments/{_path_segment(tournament_name)}"
            f"/matches/{_path_segment(match_name)}"
        )
        return self._build_categories(data, tab_align_key)

    def fetch_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        """Every market for every requested match, from the same
        per-tournament calls fetch_tennis_events already makes -- those
        responses embed each match's full `markets` array (see
        fetch_match_props above and docs/tab.txt section 3), so a
        whole-board sweep costs one call per *tournament* rather than one
        per match.

        Only the tournaments that actually contain a requested match are
        fetched, so a sweep of a handful of matches doesn't pull the whole
        board either."""
        wanted = set(event_ids)
        tournaments = {
            (competition_name, tournament_name)
            for event_id in wanted
            for competition_name, tournament_name, _match in [event_id.split(_ID_SEP)]
        }

        results: dict[str, list[PropCategory]] = {}
        for competition_name, tournament_name in tournaments:
            try:
                data = self._get_tournament(competition_name, tournament_name)
            except Exception:  # noqa: BLE001 -- partial board beats none; same reasoning as fetch_tennis_events
                continue
            for match in data.get("matches", []):
                event_id = _ID_SEP.join((competition_name, tournament_name, match["name"]))
                if event_id in wanted:
                    results[event_id] = self._build_categories(match, tab_align_key)
        return results

    def _build_categories(self, data: dict, align_key_fn) -> list[PropCategory]:
        """One match's markets -- `data` is either the per-match response or
        one entry of a tournament's `matches` array; both carry the same
        `markets`/`contestants` shape. `align_key_fn(bet_option, market_name)`
        is tab_align_key for tennis or tab_mlb_align_key (ignoring
        market_name -- see its docstring) for MLB."""
        contestants = data.get("contestants", [])

        lines_by_key: dict[str, list[PropLine]] = defaultdict(list)
        fallback_labels: dict[str, str] = {}
        for market in data.get("markets", []):
            bet_option = market["betOption"]
            align_key = align_key_fn(bet_option, market["name"])
            outcomes = []
            for p in market.get("propositions", []):
                if not p.get("isOpen", True):
                    continue
                name = p["name"]
                if align_key in ("player_games_won", "team_total_runs"):
                    # Same fix, same reason, different sport: MLB's Team Total
                    # Runs propositions carry the same kind of compressed
                    # identity code ("Atln Over 3.5 Runs", "SnDg Over 1.5
                    # Runs") that player_games_won's short player codes do --
                    # verified live, it left every one of TAB's team-total
                    # rows unpaired with every other bookie's (which spell the
                    # team out in full), splitting one bet into two rows on
                    # the sheet. contestants' first-letter attribution works
                    # identically here (MLB has two contestants, not two-plus
                    # players, but the same "only substitute on a unique
                    # match" safety rule applies).
                    name = _attribute_player_total_games(name, contestants)
                outcomes.append(PropOutcome(label=_clean_outcome_label(name), price=p["returnWin"]))
            if not outcomes:
                continue
            fallback_labels.setdefault(align_key, bet_option)
            lines_by_key[align_key].append(PropLine(outcomes=outcomes))

        return [
            PropCategory(align_key=align_key, label=label_for(align_key, fallback=fallback_labels[align_key]), lines=lines)
            for align_key, lines in lines_by_key.items()
        ]

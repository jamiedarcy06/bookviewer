"""PointsBet (api.au.pointsbet.com) tennis client.

Reference: docs/pointsbet.txt. The API needs no key, cookie or auth header,
but it *is* gated on TLS fingerprint: a plain `requests` call -- even with
the web app's exact Accept/Origin/Referer headers -- gets a 403 HTML page
back (verified live), while curl_cffi's browser impersonation gets a normal
200. Same situation as betr.py, so the same tool is used here.

There is no single "all tennis events" endpoint. `/events/all-featured`
returns only the handful the site promotes (9 of 228 live when this was
written), so the overview instead lists the tennis competitions and fetches
each one's events -- ~30 requests per poll, measured at ~2s total, well
inside the poll interval.

HTTP caching (see `_get`). Unlike PlayUp/nextbet, this API sits behind
Cloudflare and every response is edge-cacheable and carries the validators to
prove it: `Cache-Control: public, max-age=N` (25s on the competitions listing,
6s on an event) plus `Last-Modified`, and a conditional re-GET returns a 0-byte
`304` (verified live -- a 112 KB event body collapses to nothing on
revalidation). A burst probe couldn't provoke a 429 even at ~2600 req/60s
against already-cached URLs, so the throttle that does bite is origin load from
sweeping many *distinct, uncached* matches at once, not raw request count.
`_get` therefore does exactly what a browser does with these headers: it holds
a small per-URL cache and, within a response's own `max-age`, serves the cached
parse WITHOUT touching the network at all (this is what lets the 15s overview
poll skip the competitions call entirely on the tick that lands inside its 25s
window); once stale it revalidates with If-None-Match/If-Modified-Since and
reuses the cached body on the 0-byte 304. No pacing/backoff is layered on top
(PlayUp needs that; this book demonstrably doesn't) -- the reactive post-429
cooldown in request_log.py remains the sole backstop for the rare origin
throttle. The cache is shared by the poll and scan threads that share this one
client (see web/datastore.py), so it's lock-guarded.
"""
from __future__ import annotations

import re
from urllib.parse import quote
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from curl_cffi import requests as curl_requests

from ..http_cache import ConditionalGetCache
from ..models import NormalizedEvent, RaceEvent, RaceRunner
from ..racing import (
    GREYHOUND,
    HARNESS,
    RACING_BOARD_HORIZON,
    RACING_JUMP_GRACE,
    RACING_MAX_RACES,
    THOROUGHBRED,
)
from ..props import (
    pointsbet_ncaaf_align_key,
    as_sport_key,
    POINTSBET_MLB_PLAYER_PROP_EVENT_CLASSES,
    PropCategory,
    PropLine,
    PropOutcome,
    extract_point,
    label_for,
    mlb_player_over_label,
    n_plus_over_label,
    pointsbet_afl_align_key,
    pointsbet_align_key,
    pointsbet_footy_player_threshold,
    pointsbet_nba_align_key,
    pointsbet_nfl_align_key,
    pointsbet_nrl_align_key,
)
from ..text_normalize import name_tokens
from ..request_log import instrument_session
from .base import BookieClient

COMPETITIONS_URL = "https://api.au.pointsbet.com/api/v2/sports/tennis/competitions"
COMPETITION_EVENTS_URL = "https://api.au.pointsbet.com/api/mes/v3/events/featured/competition/{key}"
EVENT_URL = "https://api.au.pointsbet.com/api/mes/v3/events/{key}"
# Verified live: same shape as tennis's, "baseball" sport slug, covers
# every baseball league PointsBet carries (MLB, MLB Futures, NPB, KBO,
# CPBL) in one competitions listing -- filtered to competitionName == "MLB".
MLB_COMPETITIONS_URL = "https://api.au.pointsbet.com/api/v2/sports/baseball/competitions"
MLB_COMPETITION_NAME = "MLB"
# MLB's moneyline eventClass, verified live -- tennis's is "Match Result".
MLB_MONEYLINE_EVENT_CLASS = "Moneyline OF"
MLB_TEAM_TOTAL_ALIGN_KEY = "team_total_runs"

# AFL sport slug "aussie-rules" (competition "AFL"), NRL "rugby-league"
# (competition "NRL"). Same no-prices-in-listing shape as baseball, so the
# footy board fetches each match's detail once for moneyline + props.
AFL_COMPETITIONS_URL = "https://api.au.pointsbet.com/api/v2/sports/aussie-rules/competitions"
AFL_COMPETITION_NAME = "AFL"
NRL_COMPETITIONS_URL = "https://api.au.pointsbet.com/api/v2/sports/rugby-league/competitions"
NRL_COMPETITION_NAME = "NRL"

# NFL sport slug "american-football" (competition "NFL"). Same no-prices-in-
# listing shape as baseball/footy, so the board fetches each match's detail
# once for moneyline + props. CRITICAL: NFL's moneyline eventClass is plain
# "Moneyline" -- NOT footy's "Match Result" and NOT MLB's "Moneyline OF" --
# verified live 2026-07-26. Passing the wrong class blanks every NFL moneyline
# off the overview, so _footy_board is parametrized on it below.
NFL_COMPETITIONS_URL = "https://api.au.pointsbet.com/api/v2/sports/american-football/competitions"
NFL_COMPETITION_NAME = "NFL"
NFL_MONEYLINE_EVENT_CLASS = "Moneyline"
# NBA: sport slug "basketball", competition "NBA", moneyline eventClass
# "Moneyline" like NFL. Verified live 2026-11-03.
NBA_COMPETITIONS_URL = "https://api.au.pointsbet.com/api/v2/sports/basketball/competitions"
NBA_COMPETITION_NAME = "NBA"
# College (verified live 2026-11-03). Basketball: competition "NCAA" (7179;
# women's is "NCAAW ..."), NBA-named markets ("Point Spread", "Total"; often
# no moneyline at all). Football is split over "NCAAF", "NCAAF MAC" and
# "NCAA Division I <conference>/Extra Games" competitions, and runs on a
# different feed from the NFL (see props.pointsbet_ncaaf_align_key; moneyline
# class "Win Match Including Overtime"). The listing has no prices, so each
# game's detail is refreshed every tick only inside COLLEGE_HOT_WINDOW of its
# start and at most every COLLEGE_COLD_REFRESH_SECONDS further out.
COLLEGE_HOT_WINDOW = timedelta(hours=12)
COLLEGE_COLD_REFRESH_SECONDS = 300.0
_COLLEGE_MONEYLINE_CLASS = {"ncaab": NFL_MONEYLINE_EVENT_CLASS, "ncaaf": "Win Match Including Overtime"}


def _is_college_competition(sport: str, name: str) -> bool:
    low = name.lower()
    if "futures" in low or "women" in low or "ncaaw" in low:
        return False
    if sport == "ncaab":
        return name == "NCAA"
    return name in ("NCAAF", "NCAAF MAC") or name.startswith("NCAA Division I")

# Horse racing lives on a wholly separate, first-class racing product
# (api/racing/v4), not the sports API the other codes use. The "nextup" feed
# is a single rolling, globally-time-sorted index of the SOONEST upcoming races
# across every code/country -- and, unlike TAB/Sportsbet's meetings listings,
# it embeds each race's full field AND its FixedWin/FixedPlc prices when asked
# (runnerCount>0), so the WHOLE board comes from ONE call with no per-race
# detail fan-out. Verified live 2026-07-26 (see docs/pointsbet_racing.txt). It's
# a rolling index, not a date-keyed feed, so fetch_racing_board horizon-filters
# it (not board_dates) and takes the soonest RACING_MAX_RACES. The racingType/
# region query params the web app sends do NOT actually restrict the response
# (it returns every code and country regardless), so the thoroughbred/AU filter
# is done client-side on racingType/countryName.
RACING_NEXTUP_URL = "https://api.au.pointsbet.com/api/racing/v4/races/nextup"
# raceCount is a generous cap on the globally-sorted list (the feed returns only
# races that currently have fixed odds, ~85 at a quiet time), runnerCount a
# per-race field cap comfortably above any AU field (max 24).
RACING_NEXTUP_PARAMS = {
    "racingType": "7",
    "region": "3",
    "raceCount": "500",
    "runnerCount": "50",
    "fixedPricesOnly": "true",
}
# nextup's per-race `racingType` string -> our canonical race_type. All three
# AU codes are carried (they never cross-match; racing.py); any other value is
# skipped rather than guessed.
_RACING_TYPE_BY_RACINGTYPE = {
    "Thoroughbred": THOROUGHBRED,
    "Harness": HARNESS,
    "Greyhound": GREYHOUND,
}
RACING_AU_COUNTRY = "Australia"  # `countryName`; restrict to the domestic card
RACING_FIXED_WIN_MARKET = "FixedWin"
RACING_FIXED_PLACE_MARKET = "FixedPlc"

# A win-only footy ladder rung names the player then the threshold ("Jack
# Steele 4+"). Team-total keys whose Over/Under legs share a subject and so
# must group by (subject, point), not pair different subjects like a line.
_FOOTY_NPLUS_RE = re.compile(r"^(.+?)\s+(\d+)\+$")
_FOOTY_TEAM_TOTAL_KEYS = frozenset({"nrl_team_total_points", "nrl_team_total_tries"})
# Per-team totals across the footy codes and the US leagues (the US ones are
# "HOMETEAM Total"/"AWAYTEAM Total": bare Over/Under, team re-attached).
_TEAM_TOTAL_KEYS = _FOOTY_TEAM_TOTAL_KEYS | {
    f"{sport}_team_total_points" for sport in ("nba", "nfl", "ncaab", "ncaaf")
}

HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Origin": "https://pointsbet.com.au",
    "Referer": "https://pointsbet.com.au/",
}

# Runaway guard on the competition-events pagination: no tennis competition
# observed live needed a second page at all (the largest had 18 events on
# page 1 and a null `nextPage`), so this only exists so a server-side
# pagination bug can't spin the poller forever.
_MAX_PAGES = 20

# "Surname, First" -- how PointsBet writes a player in `homeTeam`/`awayTeam`
# on some feeds ("Kopriva, Vit") but not others ("Mayar Sherif"). Doubles
# pairs join two players with "/" and each half is flipped independently.
_SURNAME_FIRST_RE = re.compile(r"^([^,]+),\s*(.+)$")

# Its own "Vit Kopriva Match Total Games" market names the player but prices
# a bare "Over 11.5"/"Under 11.5" -- the same re-attachment sportsbet.py and
# ladbrokes.py do for their equivalents, so props.py's outcome clustering
# (which keys off the outcome label, never the market name) can tell the two
# players' ladders apart and line them up with other bookies'.
_PLAYER_TOTAL_GAMES_NAME_RE = re.compile(r"^(.+?) Match Total Games$")

# "San Diego Padres Total Runs" -- team_total_runs' bare Over/Under outcomes
# need this reattached, same shape as _PLAYER_TOTAL_GAMES_NAME_RE's tennis
# equivalent, verified live against "Total Runs - HOMETEAM OF"/"Total Runs
# - AWAYTEAM OF"'s eventName.
_MLB_TEAM_TOTAL_NAME_RE = re.compile(r"^(.+?) Total Runs$")

_TRAILING_NUMBER_RE = re.compile(r"\(?([+-]?\d+\.?\d*)\)?\s*$")
_OU_WORDS = frozenset({"over", "under"})


def _display_name(side: str) -> str:
    """PointsBet's own two feeds disagree about name order, and neither field
    is reliable on its own: `homeTeam` is "Kopriva, Vit" on one feed and
    "Mayar Sherif" on the other, while the Match Result outcome names -- the
    obvious alternative -- are generated by a naive flip that mangles doubles
    ("Etcheverry T M / Kestelboim M" becomes "M Etcheverry T/M Kestelboim",
    "Dev, S D Prajwal" becomes "Prajwal Dev  S D"). The comma is the one
    unambiguous signal, so homeTeam/awayTeam is used and flipped only where a
    comma actually says "surname first". Verified across a full sweep of the
    live schedule (228 events, singles and doubles, both feeds).
    """
    players = []
    for part in side.split("/"):
        part = part.strip()
        match = _SURNAME_FIRST_RE.match(part)
        players.append(f"{match.group(2).strip()} {match.group(1).strip()}" if match else part)
    return " / ".join(players)


def _leg_slot(outcome: dict) -> tuple:
    """The identity a leg occupies within one betting line: the player it's
    about, or -- for a market whose outcomes name no player ("Over 9.5") --
    the Over/Under side. Two outcomes sharing a slot cannot belong to the same
    line, which is what `_split_lines` uses to take the ladders apart."""
    subject = name_tokens(_TRAILING_NUMBER_RE.sub("", outcome["name"])) - _OU_WORDS
    if subject:
        return ("player", subject)
    tokens = name_tokens(outcome["name"])
    marker = "over" if "over" in tokens else "under" if "under" in tokens else None
    return ("ou", marker, outcome["points"])


def _split_lines(outcomes: list[dict]) -> list[list[dict]]:
    """Split one PointsBet market into one PropLine per actual betting line.

    This matters for arb correctness, not cosmetics. On the OddsFactory feed a
    whole ladder arrives as a *single* market: "Total Games Over/Under" holds
    Over/Under 21.5, 22.5 and 23.5 as six outcomes of one market, and "Set 1
    Game Handicap" holds both directions of the +/-1.5 line plus the 2.5 line
    as six more. props.build_outcome_rows treats one PropLine as one bookie's
    own claim that those legs are a mutually exclusive, exhaustive market, so
    handing it a six-leg blob would be a false claim -- and worse than merely
    wrong here: when two lines disagree about what an outcome's complement is,
    build_outcome_rows drops *both* candidate markets, so one bad blob would
    also suppress genuine arbs other bookies had priced correctly in the same
    category. (The Betgenius feed already ships each line as its own market,
    where this is a no-op.)

    Lines are separated first by the line value each outcome carries
    (`points`, signed from that outcome's own side, so a handicap's two halves
    are +1.5/-1.5 and share abs 1.5), then by slot collision within that
    value -- which is what pulls "Kopriva +1.5 / Buse -1.5" apart from the
    opposite-direction "Kopriva -1.5 / Buse +1.5" sharing the same 1.5.
    """
    buckets: dict[float, list[tuple[set, list[dict]]]] = defaultdict(list)
    ordered: list[list[dict]] = []
    for outcome in outcomes:
        slot = _leg_slot(outcome)
        for taken, legs in buckets[abs(outcome["points"])]:
            if slot not in taken:
                taken.add(slot)
                legs.append(outcome)
                break
        else:
            legs = [outcome]
            buckets[abs(outcome["points"])].append(({slot}, legs))
            ordered.append(legs)
    return ordered


def _footy_slot(label: str) -> tuple:
    """A leg's identity within one line value, derived from the LABEL (footy's
    points field is unreliable -- 0 on NRL). A named subject (a team on a
    handicap) keys by that subject; a bare Over/Under keys by side. Two legs
    sharing a slot can't share a line -- what keeps a handicap's two teams in
    one line while a ladder's repeats split off."""
    subject = name_tokens(_TRAILING_NUMBER_RE.sub("", label)) - _OU_WORDS
    if subject:
        return ("subj", frozenset(subject))
    tokens = name_tokens(label)
    return ("ou", "over" if "over" in tokens else "under" if "under" in tokens else None)


def _footy_by_point(outcomes: list[dict]) -> list[list[dict]]:
    """Split a footy line/total market into one line per distinct value, pairing
    the two TRULY-complementary legs. A total pairs Over N with Under N; a
    handicap pairs a favourite "{T1} -N" with the OTHER team's underdog
    "{T2} +N" -- requiring OPPOSITE SIGNS and different teams, not merely
    different subjects at the same magnitude. A symmetric "Pick Your Own Line"
    quotes both teams at both -N and +N, so a subject-only pairing would wrongly
    marry "{T1} -N" to "{T2} -N" (two favourites) and fabricate a huge arb (the
    two prices are two unrelated bets). An outcome with no line value, or a
    favourite with no complementary underdog, becomes its own single leg."""
    over_by_mag: dict[float, list[dict]] = defaultdict(list)
    under_by_mag: dict[float, list[dict]] = defaultdict(list)
    neg: list[tuple[float, frozenset, dict]] = []
    pos: list[tuple[float, frozenset, dict]] = []
    ordered: list[list[dict]] = []
    for outcome in outcomes:
        point = extract_point(outcome["name"])
        if point is None:
            ordered.append([outcome])
            continue
        tokens = name_tokens(outcome["name"])
        if "over" in tokens:
            over_by_mag[abs(point)].append(outcome)
        elif "under" in tokens:
            under_by_mag[abs(point)].append(outcome)
        elif point < 0:
            neg.append((point, name_tokens(_TRAILING_NUMBER_RE.sub("", outcome["name"])) - _OU_WORDS, outcome))
        elif point > 0:
            pos.append((point, name_tokens(_TRAILING_NUMBER_RE.sub("", outcome["name"])) - _OU_WORDS, outcome))
        else:
            ordered.append([outcome])
    for mag in list(over_by_mag) + [m for m in under_by_mag if m not in over_by_mag]:
        overs, unders = over_by_mag.get(mag, []), under_by_mag.get(mag, [])
        for i in range(max(len(overs), len(unders))):
            leg = ([overs[i]] if i < len(overs) else []) + ([unders[i]] if i < len(unders) else [])
            if leg:
                ordered.append(leg)
    used: set[int] = set()
    for point, subj, outcome in neg:
        idx = next((j for j, (p2, s2, _) in enumerate(pos) if p2 == -point and j not in used and s2 != subj), None)
        if idx is not None:
            used.add(idx)
            ordered.append([outcome, pos[idx][2]])
        else:
            ordered.append([outcome])
    ordered.extend([o] for j, (_, _, o) in enumerate(pos) if j not in used)
    return ordered


def _footy_by_subject(outcomes: list[dict], threshold_from_class: int | None) -> list[PropLine]:
    """One PropLine per (subject, line) -- for per-team totals (a team's own
    Over/Under, which share a subject and so must NOT be split apart the way a
    handicap's two teams are) and for player props. A win-only rung is
    converted to the shared "Over N-0.5" shape: "{Player} N+" reads its
    threshold from the label; a bare-player market ("Anytime Tryscorer") reads
    it from `threshold_from_class`; an explicit "{Player} Over X" pair passes
    through and pairs with its Under on the shared (subject, line)."""
    groups: dict[tuple, list[PropOutcome]] = defaultdict(list)
    order: list[tuple] = []
    for outcome in outcomes:
        name = outcome["name"]
        if match := _FOOTY_NPLUS_RE.match(name):
            label = n_plus_over_label(match.group(1), int(match.group(2)))
        elif threshold_from_class is not None:
            label = n_plus_over_label(name, threshold_from_class)
        else:
            label = name
        subject = frozenset(name_tokens(_TRAILING_NUMBER_RE.sub("", label)) - _OU_WORDS)
        key = (subject, extract_point(label))
        if key not in groups:
            order.append(key)
        groups[key].append(PropOutcome(label=label, price=outcome["price"]))
    return [PropLine(outcomes=groups[key]) for key in order]


_MLB_PLAYER_PROP_LADDER_RE = re.compile(r"^(.+?)\s+(\d+)\+$")


def _mlb_player_prop_lines(outcomes: list[dict]) -> list[PropLine]:
    """One PropLine per (player, point) for the MLB player/pitcher-prop
    markets in POINTSBET_MLB_PLAYER_PROP_EVENT_CLASSES.

    `_split_lines` above is the wrong tool here: it was built for tennis's
    two-subject handicaps, where the two DIFFERENT players sharing a line
    value are exactly the two legs of one bet, so it only starts a new line
    on a slot collision. These MLB markets bundle every PLAYER's own
    Over/Under pair (or every player's own "N+" win-only rung) into one
    28-outcome array -- since no two players' outcomes ever collide on slot,
    `_split_lines` would pack them all into a single line, making unrelated
    players look like complementary legs of one market (exactly the trap
    props.is_verified_market's docstring warns about). Grouping explicitly
    by (subject, point) instead keeps every player's own line to itself.

    `points` is already the correct threshold on every outcome here --
    including the win-only "N+" ladder rungs (e.g. "Chris Sale 3+" carries
    points=2.5, not 3), so those only need their name's trailing "N+"
    reworded to match the Over/Under convention every other bookie's
    equivalent uses (mlb_player_over_label); the real O/U pairs ("A. Riley
    Over 0.5"/"A. Riley Under 0.5") are already in exactly that shape and
    pass through unchanged."""
    by_group: dict[tuple, list[PropOutcome]] = defaultdict(list)
    for outcome in outcomes:
        name = outcome["name"]
        if match := _MLB_PLAYER_PROP_LADDER_RE.match(name):
            player, threshold = match.group(1), int(match.group(2))
            subject_key = frozenset(name_tokens(player))
            label = mlb_player_over_label(player, threshold)
        else:
            subject_key = frozenset(name_tokens(_TRAILING_NUMBER_RE.sub("", name)) - _OU_WORDS)
            label = name
        by_group[(subject_key, outcome["points"])].append(PropOutcome(label=label, price=outcome["price"]))
    return [PropLine(outcomes=outs) for outs in by_group.values()]


def _parse_racing_time(value: str | None) -> datetime | None:
    """Parse PointsBet's racing ISO timestamp ("2026-07-27T02:00:00Z") to an
    aware UTC datetime, or None when absent/unparseable."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _to_normalized(
    event: dict, sport: str = "tennis", money_line_event_class: str = "Match Result"
) -> NormalizedEvent | None:
    # Futures/outright "events" ("Wimbledon Men's 2027 Outrights") are listed
    # in the same tennis feed as real matches and carry an empty awayTeam --
    # the one field that separates them, since their `name` is otherwise a
    # normal-looking string. Nothing downstream can use a one-sided event.
    home, away = event.get("homeTeam"), event.get("awayTeam")
    if not home or not away:
        return None

    # Outcome key "1" is homeTeam and "2" is awayTeam -- checked against all
    # 218 live events that had this market, zero exceptions. The market is
    # absent on some in-play events (which then show blank, as elsewhere).
    # MLB's moneyline eventClass is "Moneyline OF" (OddsFactory-fed), not
    # tennis's "Match Result" -- verified live, same key-1/key-2 convention.
    money_line = next(
        (m for m in event.get("fixedOddsMarkets", []) if m["eventClass"] == money_line_event_class), None
    )
    odds_by_key: dict[str, float] = {}
    if money_line is not None and money_line.get("isOpenForBetting", True):
        for outcome in money_line.get("outcomes", []):
            if outcome.get("isOpenForBetting", True):
                odds_by_key[outcome["key"]] = outcome["price"]

    return NormalizedEvent(
        bookie="pointsbet",
        event_id=str(event["key"]),
        sport=sport,
        competition=event["competitionName"],
        start_time=datetime.fromisoformat(event["startsAt"].replace("Z", "+00:00")),
        side_a=_display_name(home),
        side_b=_display_name(away),
        odds_a=odds_by_key.get("1"),
        odds_b=odds_by_key.get("2"),
        is_live=event.get("isLive", False),
        region=event.get("localeName"),
    )


class PointsbetClient(BookieClient):
    name = "pointsbet"
    poll_interval_seconds = 15.0

    def __init__(self, impersonate: str = "firefox135") -> None:
        self._session = curl_requests.Session(impersonate=impersonate)
        instrument_session(self._session, self.name)
        # Per-URL conditional-GET cache (see the module docstring and
        # http_cache.py). Shared by the poll and scan threads that share this one
        # client; ConditionalGetCache is internally lock-guarded.
        self._cache = ConditionalGetCache()
        # College detail cache: sport -> event key -> (fetched monotonic, detail).
        self._college_cache: dict[str, dict[str, tuple[float, dict]]] = {}

    def fetch_tennis_events(self) -> list[NormalizedEvent]:
        events: list[NormalizedEvent] = []
        seen_event_keys: set[str] = set()
        for competition_key in self._competition_keys():
            for event in self._competition_events(competition_key):
                if event["key"] in seen_event_keys:
                    continue
                seen_event_keys.add(event["key"])
                normalized = _to_normalized(event)
                if normalized is not None:
                    events.append(normalized)
        return events

    def _competition_keys(self, url: str = COMPETITIONS_URL, name_filter: str | None = None) -> list[str]:
        """Every competition (of whichever sport `url` names), deduped. The
        listing groups competitions by "locale" (country) and repeats the
        promoted ones under a synthetic "Featured" locale as well, so the
        same competition key shows up more than once -- ~30 unique across
        ~50 listed entries for tennis, live. `name_filter`, when given,
        keeps only competitions with that exact name -- MLB's baseball
        listing also carries NPB/KBO/CPBL/MLB Futures under the same sport."""
        payload = self._get(url)
        keys: dict[str, None] = {}  # insertion-ordered set
        for locale in payload.get("locales", []):
            for competition in locale.get("competitions", []):
                if name_filter is not None and competition["name"] != name_filter:
                    continue
                keys.setdefault(competition["key"], None)
        return list(keys)

    def fetch_mlb_events(self) -> list[NormalizedEvent]:
        events, _props = self.fetch_mlb_board()
        return events

    def fetch_mlb_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        """MLB twin of fetch_board -- see its docstring. Unlike tennis,
        MLB's competition-events listing carries NO prices at all
        (fixedOddsMarkets is always [] there, verified live) -- both the
        moneyline and every match's props can only come from the per-match
        detail call (EVENT_URL), which conveniently returns the exact same
        event shape (homeTeam/awayTeam/competitionName/startsAt) the
        listing does, PLUS fixedOddsMarkets -- so one call per match builds
        both instead of fetching each match twice."""
        events: list[NormalizedEvent] = []
        props: dict[str, list[PropCategory]] = {}
        seen_event_keys: set[str] = set()
        for competition_key in self._competition_keys(MLB_COMPETITIONS_URL, name_filter=MLB_COMPETITION_NAME):
            for stub in self._competition_events(competition_key):
                event_key = stub["key"]
                if event_key in seen_event_keys:
                    continue
                seen_event_keys.add(event_key)
                # A transient failure here standins the last-good detail (so the
                # match's moneyline doesn't blank off the overview) as long as
                # the book still lists it -- see BookieClient._detail_or_last_good.
                detail = self._detail_or_last_good(
                    event_key, lambda k=event_key: self._get(EVENT_URL.format(key=k))
                )
                if detail is None:
                    continue
                normalized = _to_normalized(detail, sport="mlb", money_line_event_class=MLB_MONEYLINE_EVENT_CLASS)
                if normalized is None:
                    continue
                events.append(normalized)
                categories = self._build_categories(detail, MLB_TEAM_TOTAL_ALIGN_KEY, _MLB_TEAM_TOTAL_NAME_RE)
                if categories:
                    props[normalized.event_id] = categories
        self._prune_last_good_detail(seen_event_keys)
        return events, props

    def fetch_mlb_match_props(self, event_id: str) -> list[PropCategory]:
        payload = self._get(EVENT_URL.format(key=event_id))
        return self._build_categories(payload, MLB_TEAM_TOTAL_ALIGN_KEY, _MLB_TEAM_TOTAL_NAME_RE)

    def fetch_mlb_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        """Defined as its own method purely so web/datastore.py's bulk-
        client check (which tests whether this is overridden) routes MLB
        through fetch_mlb_board above instead of a separate poll+scan pair
        that would redo the exact same per-match calls -- same reasoning as
        tab.py's identical override."""
        results: dict[str, list[PropCategory]] = {}
        for event_id in event_ids:
            try:
                results[event_id] = self.fetch_mlb_match_props(event_id)
            except Exception:  # noqa: BLE001 -- one bad match must not lose the whole sweep
                continue
        return results

    def _competition_events(self, competition_key: str) -> list[dict]:
        events: list[dict] = []
        page = 1
        while page <= _MAX_PAGES:
            payload = self._get(COMPETITION_EVENTS_URL.format(key=competition_key), params={"page": page})
            events += payload.get("events", [])
            if not payload.get("nextPage"):
                break
            page += 1
        return events

    def _get(self, url: str, params: dict | None = None) -> dict:
        """A GET that behaves like a browser toward PointsBet's Cloudflare cache:
        serve a still-fresh response from our own cache with NO request, and once
        stale revalidate with conditional headers so an unchanged board comes back
        as a 0-byte 304 rather than a full re-download. The cache policy lives in
        http_cache.ConditionalGetCache (see its and this module's docstring); this
        just supplies the closure that actually performs PointsBet's GET.
        """
        cache_key = (url, tuple(sorted(params.items())) if params else ())

        def do_request(conditional: dict):
            return self._session.get(
                url, params=params, headers={**HEADERS, **conditional}, timeout=20
            )

        return self._cache.get(cache_key, do_request)

    def match_url(self, event: NormalizedEvent) -> str | None:
        """https://pointsbet.com.au/sports/aussie-rules/{competition}/{eventKey}
        The trailing event key (event_id here, PointsBet's numeric event
        `key`) is what resolves the match. Confirmed against the Melbourne v
        Geelong AFL page URL the user supplied (competition "AFL"). Restricted
        to AFL: only that sport's page URL has been verified -- the
        "/aussie-rules/" segment is sport-specific, so an unconfirmed sport
        gets None rather than a wrong-sport link (base.py)."""
        if event.sport != "afl":
            return None
        return f"https://pointsbet.com.au/sports/aussie-rules/{event.competition}/{event.event_id}"

    # -- Horse racing ------------------------------------------------------

    def race_url(self, race: RaceEvent) -> str | None:
        """https://pointsbet.com.au/racing/{Thoroughbred|Harness|Greyhound}/AUS/{Venue}/race/{eventId}. Verified live 2026-10-16 for all three codes."""
        code = {THOROUGHBRED: "Thoroughbred", HARNESS: "Harness", GREYHOUND: "Greyhound"}.get(race.race_type)
        if code is None:
            return None
        return f"https://pointsbet.com.au/racing/{code}/AUS/{quote(race.venue)}/race/{race.event_id}"

    def fetch_racing_board(self) -> list[RaceEvent]:
        """The soonest AU races across all three codes (thoroughbred, harness, greyhound) (up to RACING_MAX_RACES, within
        RACING_BOARD_HORIZON) with their full fields and decimal fixed win/place
        odds.

        Unlike TAB/Sportsbet (a meetings listing with no odds, then one detail
        call per race), PointsBet's "nextup" feed is a SINGLE call that already
        embeds every race's field and its FixedWin/FixedPlc prices -- so the
        whole board is one download, no per-race fan-out. It's a rolling,
        globally time-sorted index of the soonest upcoming races across every
        code/country, so this horizon-filters it to AU thoroughbred and takes
        the soonest RACING_MAX_RACES (see RACING_NEXTUP_URL). A race whose parse
        yields no usable field is skipped -- the same safe "no price from this
        book" state as one PointsBet isn't pricing. Only real AU racing books
        override this. Verified live 2026-07-26; see docs/pointsbet_racing.txt."""
        now = datetime.now(timezone.utc)
        try:
            board = self._get(RACING_NEXTUP_URL, params=RACING_NEXTUP_PARAMS)
        except Exception:  # noqa: BLE001 -- reported by the engine's poll wrapper as a failed tick
            return []
        candidates: list[tuple[datetime, dict, str]] = []  # (start, race, race_type)
        for race in board or []:
            race_type = _RACING_TYPE_BY_RACINGTYPE.get(race.get("racingType"))
            if race_type is None:
                continue  # not one of the three AU codes we carry
            if race.get("countryName") != RACING_AU_COUNTRY:
                continue
            start = _parse_racing_time(race.get("advertisedStartTimeUtc"))
            if start is None:
                continue
            if not (now - RACING_JUMP_GRACE <= start <= now + RACING_BOARD_HORIZON):
                continue
            candidates.append((start, race, race_type))

        candidates.sort(key=lambda sr: sr[0])
        events: list[RaceEvent] = []
        for start, race, race_type in candidates[:RACING_MAX_RACES]:
            event = self._to_race_event(race, start, race_type)
            if event is not None:
                events.append(event)
        return events

    @staticmethod
    def _to_race_event(race: dict, start: datetime, race_type: str) -> RaceEvent | None:
        """Build a RaceEvent from one nextup race entry. None when the race
        carries no usable field (no runners with a saddlecloth number).

        Win/place prices live in the sibling FixedWin/FixedPlc `markets`, keyed
        to each runner by `runnerId` -- joined here. Only an "Open" market's
        prices are read (a Suspended one right before the jump carries stale
        prices, so its runners fall to win/place None rather than being treated
        as live). Prices are already DECIMAL, so no odds conversion. A price of
        0/absent leaves that side None (report the price when present, carry
        `scratched` separately for the dutch to exclude -- same rule as tab.py)."""
        win_by_id: dict[str, float] = {}
        place_by_id: dict[str, float] = {}
        for market in race.get("markets", []):
            if market.get("status") != "Open":
                continue
            target = (
                win_by_id if market.get("marketType") == RACING_FIXED_WIN_MARKET
                else place_by_id if market.get("marketType") == RACING_FIXED_PLACE_MARKET
                else None
            )
            if target is None:  # e.g. SameRaceMulti -- not a straight win/place market
                continue
            for sel in market.get("selections", []):
                runner_id = sel.get("runnerId")
                if runner_id is not None:
                    target[runner_id] = sel.get("price")

        runners: list[RaceRunner] = []
        for r in race.get("runners", []):
            number = r.get("number")
            if number is None:  # no saddlecloth number => no cross-bookie key; never invent one
                continue
            runner_id = r.get("runnerId")
            win = win_by_id.get(runner_id)
            place = place_by_id.get(runner_id)
            runners.append(
                RaceRunner(
                    number=int(number),
                    name=r.get("runnerName") or "",
                    win_odds=float(win) if win else None,
                    place_odds=float(place) if place else None,
                    scratched=bool(r.get("isScratched")),
                    barrier=r.get("barrier"),
                )
            )
        if not runners:
            return None

        venue = race.get("venue") or ""
        # The book's own betting state, refetched every poll: the race's
        # tradingStatus and its FixedWin market's status ("Open" both while
        # taking bets; the FixedWin market goes "Suspended" at the jump). Open
        # only while both say so. (nextup drops a race soon after it closes.)
        trading = race.get("tradingStatus")
        fixed_win = next(
            (m.get("status") for m in race.get("markets", []) if m.get("marketType") == RACING_FIXED_WIN_MARKET),
            None,
        )
        return RaceEvent(
            bookie="pointsbet",
            event_id=str(race.get("raceId")),
            race_type=race_type,
            venue=venue,
            race_number=int(race["number"]),
            start_time=start,
            runners=tuple(runners),
            country=race.get("countryName"),
            meeting_name=venue,
            book_open=(trading == "Open" and fixed_win == "Open") if trading or fixed_win else None,
            book_status=f"{trading}/FixedWin {fixed_win}" if trading or fixed_win else None,
            book_status_at=time.time() if trading or fixed_win else None,  # one nextup call, parsed at once
        )

    # -- AFL / NRL ---------------------------------------------------------

    def _footy_board(
        self,
        competitions_url: str,
        competition_name: str,
        sport: str,
        align_fn,
        money_line_event_class: str = "Match Result",
    ) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        events: list[NormalizedEvent] = []
        props: dict[str, list[PropCategory]] = {}
        seen: set[str] = set()
        for competition_key in self._competition_keys(competitions_url, name_filter=competition_name):
            for stub in self._competition_events(competition_key):
                event_key = stub["key"]
                if event_key in seen:
                    continue
                seen.add(event_key)
                # Standin the last-good detail on a transient failure so the
                # match's moneyline doesn't blank off the overview (see
                # BookieClient._detail_or_last_good).
                detail = self._detail_or_last_good(
                    event_key, lambda k=event_key: self._get(EVENT_URL.format(key=k))
                )
                if detail is None:
                    continue
                normalized = _to_normalized(detail, sport=sport, money_line_event_class=money_line_event_class)
                if normalized is None:
                    continue
                events.append(normalized)
                categories = self._build_footy_categories(detail, align_fn)
                if categories:
                    props[normalized.event_id] = categories
        self._prune_last_good_detail(seen)
        return events, props

    def fetch_afl_events(self) -> list[NormalizedEvent]:
        return self._footy_board(AFL_COMPETITIONS_URL, AFL_COMPETITION_NAME, "afl", pointsbet_afl_align_key)[0]

    def fetch_afl_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        return self._footy_board(AFL_COMPETITIONS_URL, AFL_COMPETITION_NAME, "afl", pointsbet_afl_align_key)

    def fetch_afl_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        return self._footy_all_props(event_ids, pointsbet_afl_align_key)

    def fetch_afl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._build_footy_categories(self._get(EVENT_URL.format(key=event_id)), pointsbet_afl_align_key)

    def fetch_nrl_events(self) -> list[NormalizedEvent]:
        return self._footy_board(NRL_COMPETITIONS_URL, NRL_COMPETITION_NAME, "nrl", pointsbet_nrl_align_key)[0]

    def fetch_nrl_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        return self._footy_board(NRL_COMPETITIONS_URL, NRL_COMPETITION_NAME, "nrl", pointsbet_nrl_align_key)

    def fetch_nrl_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        return self._footy_all_props(event_ids, pointsbet_nrl_align_key)

    def fetch_nrl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._build_footy_categories(self._get(EVENT_URL.format(key=event_id)), pointsbet_nrl_align_key)

    # -- NFL ---------------------------------------------------------------
    # NFL reuses the footy board path (same no-prices-in-listing detail shape),
    # but its moneyline eventClass is plain "Moneyline" -- passed explicitly so
    # _footy_board doesn't fall back to footy's "Match Result" and blank the
    # overview odds. Its markets (Moneyline / Point Spread / Total) all route
    # through _build_footy_categories' generic match_winner / *_line /
    # *_total_points groupings unchanged.

    def fetch_nba_events(self) -> list[NormalizedEvent]:
        return self.fetch_nba_board()[0]

    def fetch_nba_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        return self._footy_board(
            NBA_COMPETITIONS_URL, NBA_COMPETITION_NAME, "nba", pointsbet_nba_align_key,
            money_line_event_class=NFL_MONEYLINE_EVENT_CLASS,
        )

    def fetch_nba_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        return self._footy_all_props(event_ids, pointsbet_nba_align_key)

    def fetch_nba_match_props(self, event_id: str) -> list[PropCategory]:
        return self._build_footy_categories(self._get(EVENT_URL.format(key=event_id)), pointsbet_nba_align_key)

    def fetch_nfl_events(self) -> list[NormalizedEvent]:
        return self.fetch_nfl_board()[0]

    def fetch_nfl_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        return self._footy_board(
            NFL_COMPETITIONS_URL,
            NFL_COMPETITION_NAME,
            "nfl",
            pointsbet_nfl_align_key,
            money_line_event_class=NFL_MONEYLINE_EVENT_CLASS,
        )

    def fetch_nfl_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        return self._footy_all_props(event_ids, pointsbet_nfl_align_key)

    def fetch_nfl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._build_footy_categories(self._get(EVENT_URL.format(key=event_id)), pointsbet_nfl_align_key)

    # -- College ---------------------------------------------------------

    @staticmethod
    def _college_align(sport: str):
        if sport == "ncaab":
            return lambda event_class: as_sport_key(pointsbet_nba_align_key(event_class), "ncaab")
        return pointsbet_ncaaf_align_key

    def _college_board(self, sport: str) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        url = NBA_COMPETITIONS_URL if sport == "ncaab" else NFL_COMPETITIONS_URL
        align_fn = self._college_align(sport)
        payload = self._get(url)
        keys: dict[str, None] = {}
        for locale in payload.get("locales", []):
            for competition in locale.get("competitions", []):
                if _is_college_competition(sport, competition["name"]):
                    keys.setdefault(competition["key"], None)
        now = datetime.now(timezone.utc)
        events: list[NormalizedEvent] = []
        props: dict[str, list[PropCategory]] = {}
        seen: set[str] = set()
        cache = self._college_cache.setdefault(sport, {})
        for competition_key in keys:
            for stub in self._competition_events(competition_key):
                event_key = stub["key"]
                if event_key in seen:
                    continue
                seen.add(event_key)
                cached = cache.get(event_key)
                try:
                    hot = datetime.fromisoformat(stub["startsAt"].replace("Z", "+00:00")) - now <= COLLEGE_HOT_WINDOW
                except (KeyError, TypeError, ValueError):
                    hot = True
                if cached is not None and not hot and time.monotonic() - cached[0] < COLLEGE_COLD_REFRESH_SECONDS:
                    detail = cached[1]
                else:
                    detail = self._detail_or_last_good(
                        event_key, lambda k=event_key: self._get(EVENT_URL.format(key=k))
                    )
                    if detail is not None:
                        cache[event_key] = (time.monotonic(), detail)
                if detail is None:
                    continue
                normalized = _to_normalized(detail, sport=sport, money_line_event_class=_COLLEGE_MONEYLINE_CLASS[sport])
                if normalized is None:
                    continue
                events.append(normalized)
                categories = self._build_footy_categories(detail, align_fn)
                if categories:
                    props[normalized.event_id] = categories
        for key in [k for k in cache if k not in seen]:
            cache.pop(key, None)
        self._prune_last_good_detail(seen)
        return events, props

    def fetch_ncaab_events(self) -> list[NormalizedEvent]:
        return self._college_board("ncaab")[0]

    def fetch_ncaab_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        return self._college_board("ncaab")

    def fetch_ncaab_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        props = self._college_board("ncaab")[1]
        return {e: props[e] for e in event_ids if e in props}

    def fetch_ncaab_match_props(self, event_id: str) -> list[PropCategory]:
        return self._build_footy_categories(self._get(EVENT_URL.format(key=event_id)), self._college_align("ncaab"))

    def fetch_ncaaf_events(self) -> list[NormalizedEvent]:
        return self._college_board("ncaaf")[0]

    def fetch_ncaaf_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        return self._college_board("ncaaf")

    def fetch_ncaaf_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        props = self._college_board("ncaaf")[1]
        return {e: props[e] for e in event_ids if e in props}

    def fetch_ncaaf_match_props(self, event_id: str) -> list[PropCategory]:
        return self._build_footy_categories(self._get(EVENT_URL.format(key=event_id)), self._college_align("ncaaf"))

    def _footy_all_props(self, event_ids: list[str], align_fn) -> dict[str, list[PropCategory]]:
        results: dict[str, list[PropCategory]] = {}
        for event_id in event_ids:
            try:
                results[event_id] = self._build_footy_categories(self._get(EVENT_URL.format(key=event_id)), align_fn)
            except Exception:  # noqa: BLE001 -- one bad match must not lose the whole sweep
                continue
        return results

    def _build_footy_categories(self, payload: dict, align_fn) -> list[PropCategory]:
        """AFL/NRL markets. The line value is read from the outcome LABEL, not
        the `points` field, because NRL's feed reports points=0 on every
        outcome (verified live) -- extract_point handles both feeds uniformly.

        Three groupings, by market kind:
          * match_winner -> one PropLine of both teams (the 2-way moneyline).
          * line / whole-game & half totals -> _footy_by_point: split a ladder
            into one PropLine per line value, pairing the two complementary
            legs (a handicap's two teams, or a total's Over/Under).
          * per-team totals and player props -> _footy_by_subject: group by
            (subject, line), so a team's own Over/Under pair together and a
            win-only "N+" rung becomes its own converted Over N-0.5 line."""
        threshold_by_class = pointsbet_footy_player_threshold  # bare-name try markets
        # Some per-team markets ship one market per side ("Home/Away Team Tries
        # Over/Under") with bare Over/Under selections -- the team is the
        # payload's home/away, reattached below so each side clusters per team.
        home_team, away_team = payload.get("homeTeam"), payload.get("awayTeam")
        lines_by_key: dict[str, list[PropLine]] = defaultdict(list)
        fallback_labels: dict[str, str] = {}
        for market in payload.get("fixedOddsMarkets", []):
            if not market.get("isOpenForBetting", True):
                continue
            event_class = market["eventClass"]
            align_key = align_fn(event_class)
            priced = [
                o
                for o in market.get("outcomes", [])
                if o.get("isOpenForBetting", True) and not o.get("isHidden", False)
            ]
            if not priced:
                continue
            # Prepend the side's real team to a "Home/Away Team ..." market's bare
            # Over/Under so it clusters with the other books' team totals.
            side_team = (
                home_team if event_class.startswith(("Home Team", "HOMETEAM"))
                else away_team if event_class.startswith(("Away Team", "AWAYTEAM")) else None
            )
            if side_team and align_key in _TEAM_TOTAL_KEYS:
                priced = [{**o, "name": f"{side_team} {o['name']}"} for o in priced]
            elif align_key.startswith("pointsbet_only:") and (
                side := re.search(r"(?i)\b(home|away)(?:team)?\b", event_class)
            ):
                team = home_team if side.group(1).lower() == "home" else away_team
                if team:
                    priced = [
                        {**o, "name": f"{team} {o['name']}"} if re.match(r"(?i)^(?:over|under)\b", o["name"]) else o
                        for o in priced
                    ]
            fallback_labels.setdefault(align_key, market.get("eventName", event_class))

            if align_key == "match_winner":
                lines_by_key[align_key].append(
                    PropLine(outcomes=[PropOutcome(label=o["name"], price=o["price"]) for o in priced])
                )
            elif "_player_" in align_key or align_key in _TEAM_TOTAL_KEYS:
                threshold = threshold_by_class(event_class) if "_player_" in align_key else None
                lines_by_key[align_key].extend(_footy_by_subject(priced, threshold))
            elif align_key.endswith("_line") or align_key.endswith("_total_points") or align_key.endswith("_total_tries"):
                for legs in _footy_by_point(priced):
                    lines_by_key[align_key].append(
                        PropLine(outcomes=[PropOutcome(label=o["name"], price=o["price"]) for o in legs])
                    )
            else:  # namespaced -- render as-is, never arb-checked
                lines_by_key[align_key].append(
                    PropLine(outcomes=[PropOutcome(label=o["name"], price=o["price"]) for o in priced])
                )

        return [
            PropCategory(align_key=k, label=label_for(k, fallback=fallback_labels[k]), lines=lines)
            for k, lines in lines_by_key.items()
        ]

    def fetch_match_props(self, event_id: str) -> list[PropCategory]:
        """All markets for one match. Unlike Betr/Sportsbet there's no
        per-market-group fan-out: `/api/mes/v3/events/{key}` returns every
        market for the event in one response (15 of them on a typical
        pre-match singles event)."""
        payload = self._get(EVENT_URL.format(key=event_id))
        return self._build_categories(payload, "player_games_won", _PLAYER_TOTAL_GAMES_NAME_RE)

    def _build_categories(
        self, payload: dict, prefix_align_key: str, prefix_re: re.Pattern
    ) -> list[PropCategory]:
        """`prefix_align_key`/`prefix_re` is the one align_key whose
        outcomes are bare and need a name re-attached from the market's own
        eventName -- player_games_won ("Vit Kopriva Match Total Games") for
        tennis, team_total_runs ("San Diego Padres Total Runs") for MLB."""
        lines_by_key: dict[str, list[PropLine]] = defaultdict(list)
        fallback_labels: dict[str, str] = {}
        for market in payload.get("fixedOddsMarkets", []):
            if not market.get("isOpenForBetting", True):
                continue
            event_name = market["eventName"]
            align_key = pointsbet_align_key(market["eventClass"], event_name)

            name_prefix = None
            if align_key == prefix_align_key:
                if name_match := prefix_re.match(event_name):
                    name_prefix = name_match.group(1)

            priced = [
                outcome
                for outcome in market.get("outcomes", [])
                if outcome.get("isOpenForBetting", True) and not outcome.get("isHidden", False)
            ]
            if market["eventClass"] in POINTSBET_MLB_PLAYER_PROP_EVENT_CLASSES:
                fallback_labels.setdefault(align_key, event_name)
                lines_by_key[align_key].extend(_mlb_player_prop_lines(priced))
                continue
            for legs in _split_lines(priced):
                outcomes = [
                    PropOutcome(
                        label=f"{name_prefix} {leg['name']}" if name_prefix else leg["name"],
                        price=leg["price"],
                    )
                    for leg in legs
                ]
                fallback_labels.setdefault(align_key, event_name)
                lines_by_key[align_key].append(PropLine(outcomes=outcomes))

        return [
            PropCategory(align_key=align_key, label=label_for(align_key, fallback=fallback_labels[align_key]), lines=lines)
            for align_key, lines in lines_by_key.items()
        ]

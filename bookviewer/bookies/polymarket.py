"""Polymarket (gamma-api.polymarket.com) tennis client.

Reference: docs/polymarket.txt. Unlike Pinnacle/Betr, Polymarket doesn't
quote decimal/American odds -- each outcome is a share priced 0-1 (its
implied probability) with its own order-book bid/ask, and Gamma conveniently
already surfaces the market-level bestBid/bestAsk/spread alongside the
outcome list, so no separate CLOB order-book call is needed at all.

A 2-outcome market's bestBid/bestAsk apply to outcome index 0; index 1's
book is the complement (bid_1 = 1 - ask_0, ask_1 = 1 - bid_0), verified live
against a real moneyline market (mid_0 landed exactly on outcomePrices[0]).

Display rule (per user spec): if the spread is under 4 cents, show the
decimal odds of the bid/ask midpoint as the headline price, with the
bid/offer it came from alongside in brackets -- "1.52 (1.45@1.60)".
Otherwise the midpoint isn't trustworthy, so there's no headline price --
just each side's own implied odds, as "bid@offer" (e.g. "3.45@1.72"),
flagged via PropOutcome.display so the UI can grey it out (see
web/render.py, which tells the two apart by whether a "(" follows a price).
"""
from __future__ import annotations

import dataclasses

import json
import re
from datetime import datetime, timezone

import requests

from ..models import NormalizedEvent
from ..props import (
    PropCategory,
    PropLine,
    PropOutcome,
    label_for,
    polymarket_align_key,
    polymarket_mlb_align_key,
    polymarket_college_align_key,
    polymarket_nba_align_key,
    polymarket_nfl_align_key,
)
from ..request_log import instrument_session
from .base import BookieClient

GAMMA_BASE = "https://gamma-api.polymarket.com"
TENNIS_TAG_SLUG = "tennis"
# MLB has no equivalent tag_slug carrying individual games (tag_slug=mlb only
# surfaces season-long futures -- World Series/MVP/etc). Per-game events live
# under Gamma's "mlb" *series* instead (GET /series?search=MLB -> id 3,
# recurrence "daily"); GET /events?series_id=3 is the live game-by-game board,
# verified against today's slate (see polymarket_mlb_align_key's docstring).
MLB_SERIES_ID = 3
# NFL's per-game board lives under a *season-scoped* series, NOT the evergreen
# one MLB uses. Caught live 2026-08-07, first check after the season opened: the
# rollout pinned series id 1 (slug "nfl", ticker "nfl") because it's the obvious
# analog of MLB_SERIES_ID and looked right while the board was offseason-empty
# -- but series 1 holds only *archived 2021* games (all closed), so
# /events?series_id=1&closed=false&active=true returns zero forever, which the
# offseason made indistinguishable from "correct, just no games yet". The live
# board is series "nfl-2026" (id 12185); next season it becomes "nfl-2027", so
# the id is resolved by slug at runtime rather than pinned -- a pinned id would
# silently empty the column again every September.
#
# tag_slug=nfl (like tag_slug=mlb) still returns only season-long futures and
# novelty markets, never individual games, so the series route remains the only
# one that works. See docs/polymarket_nfl.txt.
NFL_SERIES_SLUG_TEMPLATE = "nfl-{year}"
# The NFL season straddles the new year (Jan/Feb playoffs belong to the season
# named for the *previous* year), so January and February resolve to year-1.
NFL_SEASON_ROLLOVER_MONTH = 3
# Gamma's /events endpoint silently caps each response at 100 regardless of
# the requested limit -- verified live (limit=500 still returns only 100,
# and offset=100 keeps yielding fresh events). Requesting a larger limit and
# trusting "page shorter than requested" to mean "done" was undercounting:
# the first 100-row page always looked short vs. a 500 ask, so pagination
# stopped after page one and silently dropped every event past #100.
PAGE_SIZE = 100

# Cents, not probability -- matches how Polymarket's own UI quotes prices.
SPREAD_THRESHOLD_CENTS = 4

# A book spanning this much of the 0-1 probability range has no real orders
# behind it -- it's a listing with a token bid near zero and a token ask
# near one ("0.01@0.99", give or take a cent or two either side).
# Polymarket lists prop markets for nearly every tennis match this way and
# its own website hides them.
#
# 0.90 is where the live board splits, not a guess. Median reported
# liquidity by spread bucket, over 3376 tennis markets:
#
#     0.80-0.85    38        0.90-0.95    10.8
#     0.85-0.90    26        0.95-1.00     0.4
#
# Below 0.90 books carry real money (hundreds to thousands); at and above
# it they collapse to nothing, and that band alone holds 1899 of the 3376.
#
# Such outcomes still render, greyed, where another bookie prices the same
# market -- it's informative that the exchange lists it at all. They're
# flagged via PropOutcome.has_book only so a category made of nothing else
# can be dropped instead of shown as a phantom row (props.has_any_real_book).
DEAD_BOOK_MIN_SPREAD = 0.90

# "tennis_completed_match" is a live/settlement "did the match finish"
# market, not a wager comparable to anything Pinnacle/Betr offer -- skip it
# rather than let it show up as unlabelled noise in the sheet.
_SKIPPED_MARKET_TYPES = {"tennis_completed_match"}
# NBA player props sit in the GAME event itself (verified live 2026-11-04 on
# 76ers vs. Pistons): "Tyrese Maxey: Points O/U 23.5", outcomes Yes/No (Yes =
# Over) with the line in `line`. Built by _nfl_player_categories(sport="nba"),
# so the generic builder skips them.
_NBA_PLAYER_MARKETS = {
    "points": ("player_points", None),
    "rebounds": ("player_rebounds", None),
    "assists": ("player_assists", None),
    "threes": ("player_threes", None),
}

_BARE_OU_RE = re.compile(r"^(Over|Under)$", re.IGNORECASE)

# align_keys whose outcome index 0 gets the market's own `line` value and
# index 1 gets its negation (see _outcome_label) -- true of every handicap-
# shaped market across all three sports (tennis's set handicap, MLB's run line
# and its first-5-innings sibling, NFL's point spread), verified against the
# same index-0/index-1 convention polymarket_align_key's module docstring
# already establishes. Membership is what keeps each rung of a ladder a
# DISTINCT row -- see polymarket_nfl_align_key for what dropping nfl_line
# would fabricate.
_HANDICAP_ALIGN_KEYS = {
    "match_set_handicap", "game_run_line", "first5_run_line", "nfl_line", "nba_line",
    "ncaab_line", "ncaaf_line",
} | {f"{sport}_{period}_line" for sport in ("nba", "nfl", "ncaab", "ncaaf") for period in ("h1", "q1")}
# "Jaguars Team Total: O/U 10.5" -> "Jaguars" (bare Over/Under outcomes).
_TEAM_TOTAL_QUESTION_RE = re.compile(r"^(.+?) Team Total: O/U")

# NBA: per-game board is the season series "nba-{year}" (2026-27 season =
# "nba-2026", id 10345 on 2026-11-03), the same per-season pattern as NFL; the
# evergreen series "nba" (id 2) is empty. The season runs Oct-Jun, so Jan-Jul
# resolve to year-1.
NBA_SERIES_SLUG_TEMPLATE = "nba-{year}"
NBA_SEASON_ROLLOVER_MONTH = 8
# College: CBB lives under the EVERGREEN series "ncaa-cbb" (id 10470 on
# 2026-11-03; the "cbb"/"ncaab" series are empty) -- a slug with no {year},
# which _resolve_season_series simply looks up as-is. CFB uses the season
# series "cfb-{year}" (2026 season = "cfb-2026", id 12756), rolling over like
# the NFL. Both verified live 2026-11-03.
#
# College sides come straight from the moneyline's `outcomes` order (see
# _events_from's by_outcomes): CBB `teams[].name` is a "School Mascot" string
# that can differ from the outcome string ("Evansville Purple Aces" vs the
# outcome "Evansville Aces"), and CFB `teams[].name` is the bare mascot -- in
# one game BOTH teams were "Broncos" (Boise State v Western Michigan). The
# outcomes are what bestBid/bestAsk index, so they are the only safe labels.
COLLEGE_SERIES = {"ncaab": ("ncaa-cbb", 8), "ncaaf": ("cfb-{year}", 3)}


def _parse_game_start(raw: str) -> datetime:
    """"2026-07-18 20:00:00+00" -> a real datetime. Polymarket's
    gameStartTime is space-separated with a bare 2-digit UTC offset, not
    strict ISO 8601 -- normalize both before handing to fromisoformat."""
    normalized = raw.replace(" ", "T", 1)
    if re.search(r"[+-]\d{2}$", normalized):
        normalized += ":00"
    return datetime.fromisoformat(normalized)


def _find_market(event: dict, sports_market_type: str) -> dict | None:
    for market in event.get("markets", []):
        if market.get("sportsMarketType") == sports_market_type:
            return market
    return None


def _side_names(event: dict, market: dict, by_alias: bool = False) -> tuple[str, str, bool]:
    """Prefer the event's home/away-tagged teams (explicit and reliable);
    fall back to the market's own outcomes order if teams is missing.

    Also returns whether side_a (the name picked as "a") is the market's own
    outcomes[0] -- the index bestBid/bestAsk are actually quoted against (see
    module docstring). Home/away order and the market's own outcomes order
    are NOT always the same: caught live on a San Diego Padres @ Atlanta
    Braves game where outcomes was ["San Diego Padres", "Atlanta Braves"]
    (away first) but home ("Atlanta Braves") was picked as side_a --
    _events_from used to always price side_a off outcomes[0]/bestAsk
    regardless, so Atlanta Braves (the ~73% favourite on every other bookie)
    was quoted at San Diego's own ~31% price and vice versa. That silently
    fabricated a moneyline arb (two prices for the same real side treated as
    opposite sides) wherever home/away disagreed with outcomes order --
    the caller must price side_a/side_b off whichever index this says they
    actually are, not assume index 0 is always side_a.

    `by_alias` (NFL): unlike MLB/tennis, NFL markets list `outcomes` by team
    *alias* ("Bills", "Chiefs"), not by the full teams[].name ("Buffalo
    Bills"). Comparing the full name against the alias-valued outcomes[0]
    would make the `a_is_outcome0` guard above always read False, silently
    re-introducing the exact price/side swap it exists to prevent. When
    by_alias is set, the outcome<->team match is done on teams[].alias (which
    equals the outcome string) while side_a/side_b keep the full names for
    cross-bookie name matching. Verified structurally 2026-07-26 (offseason)."""
    teams = event.get("teams") or []
    names = json.loads(market["outcomes"])
    if by_alias:
        by_ordering = {t["ordering"]: t for t in teams if t.get("ordering") in ("home", "away")}
        if "home" in by_ordering and "away" in by_ordering:
            home, away = by_ordering["home"], by_ordering["away"]
            side_a, side_b = home.get("name"), away.get("name")
            # Match by alias (== the outcome string); fall back to full name
            # only if a team somehow lacks an alias, so the guard degrades to
            # the MLB-style name comparison rather than raising.
            home_key = home.get("alias") or home.get("name")
            return side_a, side_b, home_key == names[0]
        return names[0], names[1], True
    by_ordering = {t["ordering"]: t["name"] for t in teams if t.get("ordering") in ("home", "away")}
    if "home" in by_ordering and "away" in by_ordering:
        side_a, side_b = by_ordering["home"], by_ordering["away"]
    else:
        side_a, side_b = names[0], names[1]
    return side_a, side_b, side_a == names[0]


def _competition(event: dict) -> str:
    league = (event.get("eventMetadata") or {}).get("league")
    if league:
        return league
    title = event.get("title", "")
    return title.split(": ", 1)[0] if ": " in title else title


def _implied(probability: float) -> float | None:
    return 1.0 / probability if probability > 0.0 else None


def _is_dead_book(spread: float) -> bool:
    """Whether this market's order book has no real orders behind it.
    Judged on the market's own spread, which is the same from either
    outcome's side (index 1's book is index 0's complement), so both
    outcomes of a market always agree."""
    return spread >= DEAD_BOOK_MIN_SPREAD


def _outcome_price_and_display(
    index: int, best_bid_0: float, best_ask_0: float, spread: float
) -> tuple[float, str, float, str] | None:
    bid, ask = (best_bid_0, best_ask_0) if index == 0 else (1.0 - best_ask_0, 1.0 - best_bid_0)
    mid = (bid + ask) / 2
    if not (0.0 < mid < 1.0):
        return None
    price = 1.0 / mid
    bid_implied, ask_implied = _implied(bid), _implied(ask)
    # What's actually tradeable right now is the ask (what it costs to buy
    # into this outcome immediately) -- the mid is a headline display
    # number only, never something you can execute at. Best-odds
    # comparisons across bookies use this, not `price` (see web/render.py).
    executable = ask_implied if ask_implied is not None else price
    # bid/ask are themselves implied probabilities (0-1) -- Polymarket's
    # native unit -- so the percent-mode display is just those numbers as
    # percentages, not a round-trip through decimal odds and back.
    mid_pct = f"{mid * 100:.1f}%"
    if spread * 100 < SPREAD_THRESHOLD_CENTS:
        # Narrow book -- trust the midpoint as the headline price, with the
        # bid/offer it was computed from alongside in brackets. A cell with
        # a leading number before the "(" is how the UI tells this apart
        # from the no-midpoint fallback below (see web/render.py).
        if bid_implied is None or ask_implied is None:
            return price, f"{price:.2f}", executable, mid_pct
        return (
            price,
            f"{price:.2f} ({bid_implied:.2f}@{ask_implied:.2f})",
            executable,
            f"{mid_pct} ({bid * 100:.1f}%@{ask * 100:.1f}%)",
        )
    if bid_implied is None or ask_implied is None:
        return price, f"{price:.2f}", executable, mid_pct
    return price, f"{bid_implied:.2f}@{ask_implied:.2f}", executable, f"{bid * 100:.1f}%@{ask * 100:.1f}%"


def _tennis_align_key(sports_market_type: str, market: dict) -> str:
    return polymarket_align_key(sports_market_type, market.get("question", ""))


def _mlb_align_key(sports_market_type: str, market: dict) -> str:
    return polymarket_mlb_align_key(sports_market_type)


def _nfl_align_key(sports_market_type: str, market: dict) -> str:
    return polymarket_nfl_align_key(sports_market_type)


def _nba_align_key(sports_market_type: str, market: dict) -> str:
    return polymarket_nba_align_key(sports_market_type)


def _outcome_label(name: str, index: int, line: float | None, is_handicap: bool) -> str:
    if is_handicap and line is not None:
        point = line if index == 0 else -line
        return f"{name} {point:+.1f}"
    if _BARE_OU_RE.match(name) and line is not None:
        return f"{name} {line:.1f}"
    return name


# NFL player props live in two SIBLING events per game, in the same season
# series as the game itself (verified live 2026-11-04 on Jaguars vs. Ravens):
# "{game slug}-player-props" (O/U yardage/receptions/passing ladders, anytime
# and 2+ touchdowns, team-first TD) and "{game slug}-first-td-scorer" (one
# Yes/No market per player). Neither carries a moneyline, so _events_from
# drops them as games; their markets are folded onto the game here.
NFL_PLAYER_SIBLING_SUFFIXES = ("-player-props", "-first-td-scorer")
# sportsMarketType -> (us_player_props stat suffix, fixed Over point or None)
_NFL_PLAYER_MARKETS = {
    "passing_yards": ("player_pass_yards", None),
    "passing_touchdowns": ("player_pass_tds", None),
    "passing_attempts": ("player_pass_attempts", None),
    "passing_completions": ("player_pass_completions", None),
    "rushing_yards": ("player_rush_yards", None),
    "receiving_yards": ("player_rec_yards", None),
    "receptions": ("player_receptions", None),
    "longest_reception": ("player_longest_reception", None),
    "anytime_touchdowns": ("player_touchdowns", 0.5),
    "two_plus_touchdowns": ("player_touchdowns", 1.5),
    "first_touchdowns": ("player_first_td", None),
    "team_first_touchdowns": ("player_team_first_td", None),
}
_FIRST_TD_QUESTION_RE = re.compile(r"^Will (.+?) score the first touchdown\?$")


def _nfl_player_categories(sibling_events: list[dict], sport: str = "nfl", table: dict | None = None) -> list[PropCategory]:
    """The game's player props from its sibling events (see
    NFL_PLAYER_SIBLING_SUFFIXES), labelled the us_player_props way: "{Player}
    Over 9.5" for an O/U (or a Yes/No anytime/2+ TD at 0.5/1.5, No = Under),
    the bare player for a first-TD / team-first-TD Yes (its No is dropped --
    those markets are many-way, display-only)."""
    lines_by_key: dict[str, list[PropLine]] = {}
    for event in sibling_events:
        for market in event.get("markets", []):
            spec = (table if table is not None else _NFL_PLAYER_MARKETS).get(market.get("sportsMarketType"))
            if spec is None or not market.get("active") or market.get("closed") or market.get("archived"):
                continue
            best_bid, best_ask, spread = market.get("bestBid"), market.get("bestAsk"), market.get("spread")
            if best_bid is None or best_ask is None or spread is None:
                continue
            stat, fixed_point = spec
            question = market.get("question", "")
            if stat == "player_first_td":
                hit = _FIRST_TD_QUESTION_RE.match(question)
                player = hit.group(1) if hit else None
            else:
                player = question.split(":", 1)[0].strip() if ":" in question else None
            if not player:
                continue
            line = PolymarketClient._build_line(market, f"{sport}_{stat}", best_bid, best_ask, spread)
            if line is None:
                continue
            relabelled = []
            for o in line.outcomes:
                word = o.label.split()[0].lower() if o.label else ""
                if stat in ("player_first_td", "player_team_first_td"):
                    if word == "yes":
                        relabelled.append(dataclasses.replace(o, label=player))
                    continue
                if fixed_point is not None:
                    side = {"yes": "Over", "no": "Under"}.get(word)
                    point = fixed_point
                else:
                    side = {"over": "Over", "under": "Under", "yes": "Over", "no": "Under"}.get(word)
                    point = market.get("line")
                if side is None or point is None:
                    continue
                relabelled.append(dataclasses.replace(o, label=f"{player} {side} {float(point):.1f}"))
            if relabelled:
                lines_by_key.setdefault(f"{sport}_{stat}", []).append(PropLine(outcomes=relabelled))
    return [
        PropCategory(align_key=key, label=label_for(key, fallback=key), lines=lines)
        for key, lines in lines_by_key.items()
    ]


def _siblings_by_game_slug(raw_events: list[dict]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for event in raw_events:
        slug = event.get("slug") or ""
        for suffix in NFL_PLAYER_SIBLING_SUFFIXES:
            if slug.endswith(suffix):
                out.setdefault(slug[: -len(suffix)], []).append(event)
    return out


class PolymarketClient(BookieClient):
    name = "polymarket"
    poll_interval_seconds = 15.0

    def __init__(self) -> None:
        self._session = requests.Session()
        instrument_session(self._session, self.name)
        self._slug_by_event_id: dict[str, str] = {}
        # Resolved NFL season-series id, cached for the process's life -- the
        # slug->id lookup is one extra request and the answer only changes
        # between seasons (see NFL_SERIES_SLUG_TEMPLATE).
        self._nfl_series_id: int | None = None
        self._season_series_ids: dict[str, int] = {}

    def _get_json(self, url: str, **kwargs):
        """GET + raise_for_status() before .json() -- see pinnacle.py's
        identical helper for why: an unchecked .json() on an error response
        can hand a malformed/unexpected body straight to code that assumes
        the normal shape, surfacing as a confusing crash far from the actual
        HTTP failure instead of a clear error at the point it happened."""
        response = self._session.get(url, **kwargs)
        response.raise_for_status()
        return response.json()

    def _fetch_events(self) -> list[dict]:
        events: list[dict] = []
        offset = 0
        while True:
            page = self._get_json(
                f"{GAMMA_BASE}/events",
                params={
                    "tag_slug": TENNIS_TAG_SLUG,
                    "closed": "false",
                    "active": "true",
                    "limit": PAGE_SIZE,
                    "offset": offset,
                },
                timeout=20,
            )
            events.extend(page)
            if len(page) < PAGE_SIZE:
                break
            offset += PAGE_SIZE
        return events

    def fetch_tennis_events(self) -> list[NormalizedEvent]:
        return self._events_from(self._fetch_events(), sport="tennis")

    def fetch_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        """Both the moneyline overview and every match's props from a single
        walk of the paged /events listing (see base.BookieClient.fetch_board) --
        each event already carries its full `markets` array, so the overview
        poll and the market sweep no longer each page through the board
        independently."""
        raw_events = self._fetch_events()
        events = self._events_from(raw_events, sport="tennis")
        wanted = {e.event_id for e in events}
        props = {
            event_id: self._build_categories(event, _tennis_align_key)
            for event in raw_events
            if (event_id := str(event["id"])) in wanted
        }
        return events, props

    def _fetch_mlb_events_raw(self) -> list[dict]:
        events: list[dict] = []
        offset = 0
        while True:
            page = self._get_json(
                f"{GAMMA_BASE}/events",
                params={
                    "series_id": MLB_SERIES_ID,
                    "closed": "false",
                    "active": "true",
                    "limit": PAGE_SIZE,
                    "offset": offset,
                },
                timeout=20,
            )
            events.extend(page)
            if len(page) < PAGE_SIZE:
                break
            offset += PAGE_SIZE
        return events

    def fetch_mlb_events(self) -> list[NormalizedEvent]:
        return self._events_from(self._fetch_mlb_events_raw(), sport="mlb")

    def fetch_mlb_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        """MLB twin of fetch_board -- see its docstring."""
        raw_events = self._fetch_mlb_events_raw()
        events = self._events_from(raw_events, sport="mlb")
        wanted = {e.event_id for e in events}
        props = {
            event_id: self._build_categories(event, _mlb_align_key)
            for event in raw_events
            if (event_id := str(event["id"])) in wanted
        }
        return events, props

    def fetch_mlb_match_props(self, event_id: str) -> list[PropCategory]:
        event = self._get_json(f"{GAMMA_BASE}/events/{event_id}", timeout=20)
        return self._build_categories(event, _mlb_align_key)

    def fetch_mlb_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        """Same one-paged-walk shortcut as fetch_all_props, over the MLB
        series instead of the tennis tag."""
        wanted = set(event_ids)
        return {
            event_id: self._build_categories(event, _mlb_align_key)
            for event in self._fetch_mlb_events_raw()
            if (event_id := str(event["id"])) in wanted
        }

    def _resolve_nfl_series_id(self) -> int | None:
        """The current NFL season series' id, looked up by slug ("nfl-2026").

        Unlike MLB's evergreen series 3, Polymarket files NFL games under a
        per-season series, so the id must be re-derived each season (see
        NFL_SERIES_SLUG_TEMPLATE). Tries this season's slug, then last
        season's, so the lookup keeps working through the offseason gap
        before the new season's series is created. Returns None if neither
        exists, which reads downstream as an empty board rather than an
        error -- the same way an out-of-season sport reads everywhere else.
        """
        if self._nfl_series_id is not None:
            return self._nfl_series_id
        now = datetime.now(timezone.utc)
        season = now.year if now.month >= NFL_SEASON_ROLLOVER_MONTH else now.year - 1
        for year in (season, season - 1):
            slug = NFL_SERIES_SLUG_TEMPLATE.format(year=year)
            matches = self._get_json(
                f"{GAMMA_BASE}/series", params={"slug": slug, "limit": 5}, timeout=20
            )
            for series in matches:
                if (series.get("slug") or "") == slug and series.get("id") is not None:
                    self._nfl_series_id = int(series["id"])
                    return self._nfl_series_id
        return None

    def _fetch_nfl_events_raw(self) -> list[dict]:
        """NFL twin of _fetch_mlb_events_raw -- the same paged /events walk,
        keyed on the NFL *season* series resolved by slug (see
        _resolve_nfl_series_id) instead of MLB's fixed one. Between seasons
        this returns an empty list (no open per-game events); that's expected
        and correct, the board repopulates ~August."""
        series_id = self._resolve_nfl_series_id()
        if series_id is None:
            return []
        events: list[dict] = []
        offset = 0
        while True:
            page = self._get_json(
                f"{GAMMA_BASE}/events",
                params={
                    "series_id": series_id,
                    "closed": "false",
                    "active": "true",
                    "limit": PAGE_SIZE,
                    "offset": offset,
                },
                timeout=20,
            )
            events.extend(page)
            if len(page) < PAGE_SIZE:
                break
            offset += PAGE_SIZE
        return events

    def fetch_nfl_events(self) -> list[NormalizedEvent]:
        # by_alias=True: NFL markets list `outcomes` by team alias, not full
        # name -- see _side_names' by_alias branch for why this matters.
        return self._events_from(self._fetch_nfl_events_raw(), sport="nfl", by_alias=True)

    def fetch_nfl_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        """NFL twin of fetch_board -- see its docstring. Moneyline-only per
        game (Polymarket carries no per-game spread/total)."""
        raw_events = self._fetch_nfl_events_raw()
        events = self._events_from(raw_events, sport="nfl", by_alias=True)
        return events, self._nfl_props(raw_events, {e.event_id for e in events})

    def _nfl_props(self, raw_events: list[dict], wanted: set[str]) -> dict[str, list[PropCategory]]:
        siblings = _siblings_by_game_slug(raw_events)
        return {
            event_id: self._build_categories(event, _nfl_align_key)
            + _nfl_player_categories(siblings.get(event.get("slug"), []))
            for event in raw_events
            if (event_id := str(event["id"])) in wanted
        }

    def fetch_nfl_match_props(self, event_id: str) -> list[PropCategory]:
        event = self._get_json(f"{GAMMA_BASE}/events/{event_id}", timeout=20)
        siblings: list[dict] = []
        if event.get("slug"):
            for suffix in NFL_PLAYER_SIBLING_SUFFIXES:
                siblings.extend(
                    self._get_json(f"{GAMMA_BASE}/events", params={"slug": event["slug"] + suffix}, timeout=20) or []
                )
        return self._build_categories(event, _nfl_align_key) + _nfl_player_categories(siblings)

    def fetch_nfl_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        """Same one-paged-walk shortcut as fetch_all_props, over the NFL
        series instead of the tennis tag (player-prop siblings included)."""
        return self._nfl_props(self._fetch_nfl_events_raw(), set(event_ids))

    # -- NBA -----------------------------------------------------------

    def _resolve_season_series(self, template: str, rollover_month: int) -> int | None:
        if template in self._season_series_ids:
            return self._season_series_ids[template]
        now = datetime.now(timezone.utc)
        season = now.year if now.month >= rollover_month else now.year - 1
        for year in (season, season - 1):
            slug = template.format(year=year)
            for series in self._get_json(f"{GAMMA_BASE}/series", params={"slug": slug, "limit": 5}, timeout=20):
                if (series.get("slug") or "") == slug and series.get("id") is not None:
                    self._season_series_ids[template] = int(series["id"])
                    return self._season_series_ids[template]
        return None

    def _fetch_series_raw(self, series_id: int | None) -> list[dict]:
        if series_id is None:
            return []
        events: list[dict] = []
        offset = 0
        while True:
            page = self._get_json(
                f"{GAMMA_BASE}/events",
                params={"series_id": series_id, "closed": "false", "active": "true", "limit": PAGE_SIZE, "offset": offset},
                timeout=20,
            )
            events.extend(page)
            if len(page) < PAGE_SIZE:
                break
            offset += PAGE_SIZE
        return events

    # -- College ---------------------------------------------------------

    def _fetch_college_raw(self, sport: str) -> list[dict]:
        template, rollover = COLLEGE_SERIES[sport]
        return self._fetch_series_raw(self._resolve_season_series(template, rollover))

    def _college_board(self, sport: str) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        raw_events = self._fetch_college_raw(sport)
        events = self._events_from(raw_events, sport=sport, by_outcomes=True)
        wanted = {e.event_id for e in events}

        def align(sports_market_type: str, market: dict) -> str:
            return polymarket_college_align_key(sports_market_type, sport)

        props = {
            event_id: self._build_categories(event, align)
            for event in raw_events
            if (event_id := str(event["id"])) in wanted
        }
        return events, props

    def fetch_ncaab_events(self) -> list[NormalizedEvent]:
        return self._events_from(self._fetch_college_raw("ncaab"), sport="ncaab", by_outcomes=True)

    def fetch_ncaab_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        return self._college_board("ncaab")

    def fetch_ncaab_match_props(self, event_id: str) -> list[PropCategory]:
        event = self._get_json(f"{GAMMA_BASE}/events/{event_id}", timeout=20)
        return self._build_categories(event, lambda t, m: polymarket_college_align_key(t, "ncaab"))

    def fetch_ncaab_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        props = self._college_board("ncaab")[1]
        return {e: props[e] for e in event_ids if e in props}

    def fetch_ncaaf_events(self) -> list[NormalizedEvent]:
        return self._events_from(self._fetch_college_raw("ncaaf"), sport="ncaaf", by_outcomes=True)

    def fetch_ncaaf_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        return self._college_board("ncaaf")

    def fetch_ncaaf_match_props(self, event_id: str) -> list[PropCategory]:
        event = self._get_json(f"{GAMMA_BASE}/events/{event_id}", timeout=20)
        return self._build_categories(event, lambda t, m: polymarket_college_align_key(t, "ncaaf"))

    def fetch_ncaaf_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        props = self._college_board("ncaaf")[1]
        return {e: props[e] for e in event_ids if e in props}

    def _nba_categories(self, event: dict) -> list[PropCategory]:
        """The game's markets plus its player props (_NBA_PLAYER_MARKETS)."""
        cats = [
            c for c in self._build_categories(event, _nba_align_key)
            if c.align_key.split(":", 1)[-1] not in _NBA_PLAYER_MARKETS
        ]
        return cats + _nfl_player_categories([event], "nba", _NBA_PLAYER_MARKETS)

    def _fetch_nba_events_raw(self) -> list[dict]:
        return self._fetch_series_raw(self._resolve_season_series(NBA_SERIES_SLUG_TEMPLATE, NBA_SEASON_ROLLOVER_MONTH))

    def fetch_nba_events(self) -> list[NormalizedEvent]:
        # by_alias: NBA outcomes are the team aliases ("Pistons"), as NFL's are.
        return self._events_from(self._fetch_nba_events_raw(), sport="nba", by_alias=True)

    def fetch_nba_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        raw_events = self._fetch_nba_events_raw()
        events = self._events_from(raw_events, sport="nba", by_alias=True)
        wanted = {e.event_id for e in events}
        props = {
            event_id: self._nba_categories(event)
            for event in raw_events
            if (event_id := str(event["id"])) in wanted
        }
        return events, props

    def fetch_nba_match_props(self, event_id: str) -> list[PropCategory]:
        event = self._get_json(f"{GAMMA_BASE}/events/{event_id}", timeout=20)
        return self._nba_categories(event)

    def fetch_nba_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        wanted = set(event_ids)
        return {
            event_id: self._nba_categories(event)
            for event in self._fetch_nba_events_raw()
            if (event_id := str(event["id"])) in wanted
        }

    def _events_from(
        self, raw_events: list[dict], sport: str = "tennis", by_alias: bool = False, by_outcomes: bool = False
    ) -> list[NormalizedEvent]:
        events: list[NormalizedEvent] = []
        for event in raw_events:
            market = _find_market(event, "moneyline")
            if market is None or not market.get("active") or market.get("closed") or market.get("archived"):
                continue
            best_bid, best_ask = market.get("bestBid"), market.get("bestAsk")
            if best_bid is None or best_ask is None:
                continue
            game_start = market.get("gameStartTime") or event.get("startDate")
            if not game_start:
                continue

            if by_outcomes:
                names = json.loads(market["outcomes"])
                if len(names) != 2:
                    continue
                side_a, side_b, a_is_outcome0 = names[0], names[1], True
            else:
                side_a, side_b, a_is_outcome0 = _side_names(event, market, by_alias=by_alias)
            # bestBid/bestAsk are quoted against outcomes[0]; side_a is only
            # outcomes[0] when a_is_outcome0 says so (see _side_names) --
            # otherwise side_a is actually the complement (outcomes[1]) and
            # must be priced off 1-bestAsk/1-bestBid instead, or its price
            # and its opposite side's get swapped (caught live -- see
            # _side_names).
            ask_a = best_ask if a_is_outcome0 else 1.0 - best_bid
            bid_a = best_bid if a_is_outcome0 else 1.0 - best_ask
            mid_a = (bid_a + ask_a) / 2
            odds_a = 1.0 / mid_a if 0.0 < mid_a < 1.0 else None
            odds_b = 1.0 / (1.0 - mid_a) if 0.0 < mid_a < 1.0 else None
            # What you can actually buy each side for right now -- side A
            # backs at its own ask, side B (the complement) backs at 1 minus
            # side A's bid -- used by arb.py, which must never compare
            # against the non-tradeable midpoint.
            executable_odds_a = _implied(ask_a)
            executable_odds_b = _implied(1.0 - bid_a)

            # Outcome token ids, aligned to side_a/side_b so an on-demand arb
            # plan can pull each side's live CLOB depth (see
            # NormalizedEvent.book_token_id_a/b). token_ids follow outcomes
            # order; side_a is outcomes[0] only when a_is_outcome0, else it's
            # the complement -- the same flip applied to the prices above.
            token_ids = json.loads(market["clobTokenIds"]) if market.get("clobTokenIds") else []
            token_0 = token_ids[0] if len(token_ids) > 0 else None
            token_1 = token_ids[1] if len(token_ids) > 1 else None
            book_token_id_a = token_0 if a_is_outcome0 else token_1
            book_token_id_b = token_1 if a_is_outcome0 else token_0

            event_id = str(event["id"])
            self._slug_by_event_id[event_id] = event["slug"]
            events.append(
                NormalizedEvent(
                    bookie=self.name,
                    event_id=event_id,
                    sport=sport,
                    competition=_competition(event),
                    start_time=_parse_game_start(game_start),
                    side_a=side_a,
                    side_b=side_b,
                    odds_a=odds_a,
                    odds_b=odds_b,
                    is_live=False,
                    volume=event.get("volume"),
                    executable_odds_a=executable_odds_a,
                    executable_odds_b=executable_odds_b,
                    book_token_id_a=book_token_id_a,
                    book_token_id_b=book_token_id_b,
                    # (conditionId, token) per side: the +EV moneyline's
                    # order-book ref (props.moneyline_category_from_event).
                    book_ref_a=(market["conditionId"], book_token_id_a)
                    if market.get("conditionId") and book_token_id_a else None,
                    book_ref_b=(market["conditionId"], book_token_id_b)
                    if market.get("conditionId") and book_token_id_b else None,
                )
            )
        return events

    def match_url(self, event: NormalizedEvent) -> str | None:
        """https://polymarket.com/event/{slug} -- the real slug straight
        from the API, not a reconstructed guess."""
        slug = self._slug_by_event_id.get(event.event_id)
        return f"https://polymarket.com/event/{slug}" if slug else None

    def fetch_match_props(self, event_id: str) -> list[PropCategory]:
        event = self._get_json(f"{GAMMA_BASE}/events/{event_id}", timeout=20)
        return self._build_categories(event, _tennis_align_key)

    def fetch_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        """Every market for every requested event, from the same paged
        /events listing fetch_tennis_events already walks -- each entry
        there carries its full `markets` array, so the per-event call in
        fetch_match_props re-fetches an object this listing already has.
        A whole-board sweep therefore costs the same handful of paged
        requests as the ordinary poll, not one call per match."""
        wanted = set(event_ids)
        return {
            event_id: self._build_categories(event, _tennis_align_key)
            for event in self._fetch_events()
            if (event_id := str(event["id"])) in wanted
        }

    def _build_categories(self, event: dict, align_key_fn) -> list[PropCategory]:
        """`align_key_fn(sports_market_type, market) -> align_key` maps one
        market to a shared align_key. Parametrized rather than calling
        polymarket_align_key directly so this same builder -- and _build_line
        below, which is fully sport-agnostic already -- serves both
        fetch_*_props families; see fetch_mlb_match_props etc., which pass a
        polymarket_mlb_align_key-backed function instead."""
        lines_by_key: dict[str, list[PropLine]] = {}
        fallback_labels: dict[str, str] = {}
        for market in event.get("markets", []):
            sports_market_type = market.get("sportsMarketType")
            if sports_market_type in _SKIPPED_MARKET_TYPES:
                continue
            if not market.get("active") or market.get("closed") or market.get("archived"):
                continue
            best_bid, best_ask, spread = market.get("bestBid"), market.get("bestAsk"), market.get("spread")
            if best_bid is None or best_ask is None or spread is None:
                continue

            align_key = align_key_fn(sports_market_type, market)
            line = self._build_line(market, align_key, best_bid, best_ask, spread)
            if line is None:
                continue
            if align_key.endswith("_team_total_points"):
                hit = _TEAM_TOTAL_QUESTION_RE.match(market.get("question", ""))
                if hit is None:
                    continue  # can't tell whose total it is -- don't guess
                team = hit.group(1).strip()
                line = PropLine(outcomes=[dataclasses.replace(o, label=f"{team} {o.label}") for o in line.outcomes])
            elif align_key.startswith("polymarket_only:") and sports_market_type:
                # Namespaced (display-only) US period markets: a 2nd-half/Q2-Q4
                # spread gets its line the same index-0/1 way the aligned ones do
                # (every *_spreads rung follows it -- see _HANDICAP_ALIGN_KEYS),
                # a half team total its team, so the rows say what they are.
                if sports_market_type.endswith("_spreads") and market.get("line") is not None:
                    names = json.loads(market["outcomes"])
                    point = float(market["line"])
                    relabelled = []
                    for o in line.outcomes:
                        if o.label in names:  # index 0 takes the line, index 1 its negation
                            signed = point if names.index(o.label) == 0 else -point
                            o = dataclasses.replace(o, label=f"{o.label} {signed:+.1f}")
                        relabelled.append(o)
                    line = PropLine(outcomes=relabelled)
                elif sports_market_type == "exact_margin":
                    hit = re.match(r"^Exact Margin: (.+)$", market.get("question", ""))
                    if not hit:
                        continue
                    band = hit.group(1).strip()
                    band = "Draw" if band.lower() == "tie" else band
                    line = PropLine(outcomes=[dataclasses.replace(o, label=band) for o in line.outcomes if o.label == "Yes"])
                    if not line.outcomes:
                        continue
                elif sports_market_type == "team_touchdowns":
                    # "Jaguars Total Touchdowns: O/U 2.5" -> "Jaguars Over 2.5"
                    hit = re.match(r"^(.+?) Total Touchdowns: O/U", market.get("question", ""))
                    if hit:
                        team = hit.group(1).strip()
                        line = PropLine(outcomes=[dataclasses.replace(o, label=f"{team} {o.label}") for o in line.outcomes])
                elif sports_market_type.endswith("_team_totals"):
                    hit = re.match(r"^(.+?) (?:1H |2H )?Team Total: O/U", market.get("question", ""))
                    if hit:
                        team = hit.group(1).strip()
                        line = PropLine(outcomes=[dataclasses.replace(o, label=f"{team} {o.label}") for o in line.outcomes])
            lines_by_key.setdefault(align_key, []).append(line)
            fallback_labels.setdefault(align_key, market.get("question", sports_market_type))

        return [
            PropCategory(align_key=align_key, label=label_for(align_key, fallback=fallback_labels[align_key]), lines=lines)
            for align_key, lines in lines_by_key.items()
        ]

    @staticmethod
    def _build_line(market: dict, align_key: str, best_bid: float, best_ask: float, spread: float) -> PropLine | None:
        names = json.loads(market["outcomes"])
        line = market.get("line")
        is_handicap = align_key in _HANDICAP_ALIGN_KEYS
        has_book = not _is_dead_book(spread)
        # Drill-down identifiers so the detail sheet can open this exact
        # market's live book/tape from a Polymarket cell (see
        # PropOutcome.book_condition_id, web/book_api.py). Both
        # are JSON-encoded strings on the market object, token ids aligned
        # with `outcomes` order. Absent on the odd market that predates order
        # books -- then the cell simply isn't drillable.
        condition_id = market.get("conditionId")
        token_ids = json.loads(market["clobTokenIds"]) if market.get("clobTokenIds") else []

        outcomes = []
        for index, name in enumerate(names):
            priced = _outcome_price_and_display(index, best_bid, best_ask, spread)
            if priced is None:
                continue
            price, display, executable_price, display_percent = priced
            label = _outcome_label(name, index, line, is_handicap)
            token_id = token_ids[index] if index < len(token_ids) else None
            outcomes.append(
                PropOutcome(
                    label=label,
                    price=price,
                    display=display,
                    executable_price=executable_price,
                    display_percent=display_percent,
                    has_book=has_book,
                    book_condition_id=condition_id if token_id is not None else None,
                    book_token_id=token_id,
                )
            )
        return PropLine(outcomes=outcomes) if outcomes else None

"""Kalshi (api.elections.kalshi.com) tennis client.

Reference: docs/kalshi.txt. Unlike the other exchange in this app
(Polymarket), Kalshi's per-match "moneyline" isn't one 2-outcome market
with a single order book -- it's two independent binary ("will X win?")
markets, one per player, each with its own real yes_bid/yes_ask -- so no
Polymarket-style index-1-is-the-complement trick is needed; each side's
own book is used directly.

Despite the "elections" host, the production trade-api/v2 serves every
Kalshi category including Sports -- verified live, no auth required for
market-data reads (only trading/portfolio endpoints need a key). Only the
two main-tour singles series are polled (KXATPMATCH, KXWTAMATCH) to match
the tour-level coverage the other bookies in this app quote; Kalshi also
lists Challenger/ITF/doubles series under separate tickers, deliberately
left out here.

Each match's own event_ticker (e.g. "KXATPMATCH-26JUL19RUBDAR") is used
directly as event_id -- it already uniquely identifies the match and lets
fetch_match_props derive every sibling per-match series (Exact Match Score,
Set Winner, Total Games, Game Spread) by substituting the series prefix onto
the same {code} suffix, verified live to follow this pattern for both tours
(see _TENNIS_PROP_SERIES). The one wrinkle: the Set Winner series carries an
extra trailing "-{set number}" the moneyline ticker doesn't
(KX{ATP,WTA}SETWINNER-{code}-1, -2, ...), so its siblings are found by code
prefix rather than an exact ticker.
"""
from __future__ import annotations

import dataclasses

import re
import logging
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

from ..models import NormalizedEvent
from .. import us_teams
from ..props import (
    PropCategory,
    PropLine,
    PropOutcome,
    kalshi_align_key,
    kalshi_college_align_key,
    kalshi_mlb_align_key,
    kalshi_nba_align_key,
    kalshi_nfl_align_key,
    label_for,
)
from ..request_log import instrument_session
from .base import BookieClient

_log = logging.getLogger(__name__)

API_BASE = "https://api.elections.kalshi.com/trade-api/v2"
PAGE_SIZE = 200
# Min gap between ANY two Kalshi requests, across every sport's client (see
# KalshiClient.__init__). Measured live 2026-10-15: ~10 nested-market calls in
# 2s draw a 429, while 45 sent at 0.5s spacing all pass. Every sport's full
# board tick is 18 series calls, so at 0.6s it drains in ~11s -- inside the 15s
# poll even with tennis, MLB and NFL all open at once.
# Raised to 1.0 on 2026-11-03: the user's predictfun app polls Kalshi from
# the same IP, and NBA+NFL boards here (6 series/tick) were drawing 429s at 0.6.
_MIN_REQUEST_INTERVAL_SECONDS = 1.0

# MLB moneyline series -- same shape as the tennis tour series (mutually-
# exclusive, one yes-framed binary market per team). Verified live.
MLB_MONEYLINE_SERIES = "KXMLBGAME"

# Every other MLB market series, sharing the SAME event-code suffix as the
# moneyline event for the same game (e.g. KXMLBGAME-26JUL231840KCDET's
# sibling props are KXMLBSPREAD-26JUL231840KCDET, KXMLBTOTAL-..., etc --
# verified live) -- exactly the series-prefix-substitution pattern
# _TENNIS_PROP_SERIES uses for tennis, just more series.
# KXMLBF5 is included even though it has no align_key mapping (see
# kalshi_mlb_align_key) so it's still fetched and rendered, namespaced.
MLB_PROP_SERIES = (
    "KXMLBF5",
    "KXMLBSPREAD",
    "KXMLBTOTAL",
    "KXMLBRFI",
    "KXMLBEXTRAS",
    "KXMLBF5SPREAD",
    "KXMLBF5TOTAL",
    "KXMLBTEAMTOTAL",
)

# NFL moneyline series -- same shape as the MLB/tennis tour series
# (mutually_exclusive=True, one yes-framed binary market per team). Verified
# live 2026-07-26. MONEYLINE-ONLY for this rollout: the spread/total series
# (KXNFLSPREAD/KXNFLTOTAL/KXNFLTEAMTOTAL) have ZERO open markets this far out
# and their ladder wording is unverified, so there is deliberately no
# NFL_PROP_SERIES sibling list -- anything but the moneyline stays namespaced
# via kalshi_nfl_align_key. Also unlike MLB, an NFL ticker embeds NO time
# (e.g. "KXNFLGAME-26AUG13DETCIN"), so the MLB ticker-time correction must not
# run for NFL -- it's gated on sport=="mlb", so sport="nfl" skips it and uses
# occurrence_datetime directly. See docs/kalshi_nfl.txt.
NFL_MONEYLINE_SERIES = "KXNFLGAME"

# US-league series (NBA, and NFL now its spread/total series are open):
# moneyline series, then the ladder series sharing its event-code suffix.
# Verified live 2026-11-03.
_US_SERIES = {
    "nfl": ("KXNFLGAME", ("KXNFLSPREAD", "KXNFLTOTAL"), kalshi_nfl_align_key),
    "nba": ("KXNBAGAME", ("KXNBASPREAD", "KXNBATOTAL"), kalshi_nba_align_key),
    # College (verified live 2026-11-03, see kalshi_college_align_key). The
    # game series' own occurrence_datetime is UNRELIABLE for college football:
    # checked against ESPN's schedule, ~70% of KXNCAAFGAME games were right
    # (start+3h like the pros) but the rest carried a placeholder (every Nov 7
    # game "23:00Z", real kickoffs 17:00-00:30Z) or a stamp a whole day early
    # (KXNCAAFGAME-26NOV03BALLMASS for a Wed Nov 4 ET game, whose spread
    # sibling is KXNCAAFSPREAD-26NOV04BALLMASS -- the codes don't even
    # agree). The spread/total events were exact for every game (63/63), so a
    # college game takes its start from its ladder sibling, joined by TEAM
    # PAIR (see _college_join), whenever one is listed.
    "ncaab": ("KXNCAAMBGAME", ("KXNCAAMBSPREAD", "KXNCAAMBTOTAL"), kalshi_college_align_key),
    "ncaaf": ("KXNCAAFGAME", ("KXNCAAFSPREAD", "KXNCAAFTOTAL"), kalshi_college_align_key),
}
_COLLEGE = frozenset({"ncaab", "ncaaf"})
# Kalshi's occurrence_datetime on NBA/NFL game markets is the EXPECTED END,
# exactly 3h after the scheduled start -- verified 2026-11-03 against ESPN's
# schedule for every listed game (NFL Sunday 1pm ET = 18:00Z, Kalshi 21:00Z;
# NBA 7pm ET tip = 00:00Z, Kalshi 03:00Z). The real start is that minus 3h.
_US_OCCURRENCE_OFFSET = timedelta(hours=3)
# Spread/total ladder listings are re-read at most this often (the moneyline
# listing every tick): Kalshi 429s bursts, the user's predictfun app shares
# this IP's budget, and alt-line ladders move slower than the moneyline. A
# failed re-read keeps serving the last listing.
_US_LADDER_TTL_SECONDS = 90.0
# NFL player-prop series, sharing the game's event code ("KXNFLTD-26NOV05JACBAL"
# alongside "KXNFLGAME-26NOV05JACBAL"). Every one but the first-TD series is a
# ladder of yes/no markets "{Player}: N+" with strike_type "greater" and
# floor_strike N-0.5 -- one market is one player's Over/Under at that point
# (No = Under). KXNFLFIRSTTD is one "structured" Yes market per player (plus
# D/ST and "No Touchdown"). All verified live 2026-11-04 on JAC @ BAL.
# Deliberately NOT listed: KXNFLLADDERREC (a custom ladder) and
# KXNFLRSHYDSPROT ("protected" rushing yards -- different settlement).
_US_PLAYER_SERIES = {
    # Order = cold-start listing priority (see _refresh_player_series):
    # the most-quoted props first.
    "nfl": {
        "KXNFLTD": "player_touchdowns",
        "KXNFLRECYDS": "player_rec_yards",
        "KXNFLRSHYDS": "player_rush_yards",
        "KXNFLPASSYDS": "player_pass_yards",
        "KXNFLREC": "player_receptions",
        "KXNFLPASSTDS": "player_pass_tds",
        "KXNFLFIRSTTD": "player_first_td",
        "KXNFLPASSCOMP": "player_pass_completions",
        "KXNFLPASSATT": "player_pass_attempts",
        "KXNFLRSHATT": "player_rush_attempts",
    },
    # Same "{Player}: N+" greater ladder (KXNBAPTS-26NOV04PHIDET-...: "Cade
    # Cunningham: 20+", floor_strike 19.5), verified live 2026-11-04. The
    # double/triple-double and first-basket series aren't read (unverified).
    "nba": {
        "KXNBAPTS": "player_points",
        "KXNBAREB": "player_rebounds",
        "KXNBAAST": "player_assists",
        "KXNBA3PT": "player_threes",
        "KXNBAPRA": "player_pra",
        "KXNBAPR": "player_pts_reb",
        "KXNBAPA": "player_pts_ast",
        "KXNBARA": "player_reb_ast",
        "KXNBASTL": "player_steals",
        "KXNBABLK": "player_blocks",
    },
}
# Player series are many and slow-moving next to the moneyline, and this IP's
# Kalshi budget is mostly the predictfun app's (see poll_interval_seconds): each
# is re-listed at most this often, and at most one stale series per board tick.
_US_PLAYER_TTL_SECONDS = 600.0
_US_SPREAD_RE = re.compile(r"^(.+?) wins by over ([\d.]+) points?$")

# yes_sub_title text shapes, verified live against a real game's full sweep
# of each series (see docs/kalshi_mlb.txt):
#   KXMLBSPREAD:    "Detroit wins by over 1.5 runs"
#   KXMLBF5SPREAD:  "Detroit -1.5 first 5 innings"
#   KXMLBTEAMTOTAL: "Detroit over 1.5 runs scored"
_KALSHI_SPREAD_RE = re.compile(r"^(.+?) wins by over ([\d.]+) runs?$")
_KALSHI_F5_SPREAD_RE = re.compile(r"^(.+?) -([\d.]+) first 5 innings$")
_KALSHI_TEAM_TOTAL_RE = re.compile(r"^(.+?) over ([\d.]+) runs scored$")

# Main ATP/WTA tour singles moneyline series -- see module docstring for
# why Challenger/ITF/doubles series aren't polled.
TOUR_SERIES = ("KXATPMATCH", "KXWTAMATCH")

# Every per-match prop series Kalshi lists for a tennis match, keyed by the
# moneyline series -- verified live 2026-07-23 against real ATP/WTA matches.
# Each shares the moneyline event's {code} suffix (KXATPGTOTAL-{code}, etc);
# the Set Winner series additionally carries a trailing "-{set number}"
# (KXATPSETWINNER-{code}-1/-2/...). The "kind" selects how a series' markets
# become PropCategories in _tennis_categories_for:
#   "exact"     mutually-exclusive multi-outcome -> one match_set_betting line
#   "setwinner" one mutually-exclusive 2-way event PER SET -> set{n}_winner
#   "total"     over/under games ladder -> match_total_games (see kalshi_align_key)
#   "spread"    games handicap ladder  -> match_games_handicap
# Listed per tour (not derived from a shared suffix set) because the two tours
# genuinely differ: WTA currently lists no game total/spread series, and adding
# an empty series would only cost a wasted listing request. New verified series
# get added here, never guessed ahead of the live sweep that confirms them.
_TENNIS_PROP_SERIES = {
    "KXATPMATCH": [
        ("KXATPEXACTMATCH", "exact"),
        ("KXATPSETWINNER", "setwinner"),
        ("KXATPGTOTAL", "total"),
        ("KXATPGSPREAD", "spread"),
    ],
    "KXWTAMATCH": [
        ("KXWTAEXACTMATCH", "exact"),
        ("KXWTASETWINNER", "setwinner"),
    ],
}

# Best-of-5 (men's slams) reaches set 5; probing 1..5 covers every format.
_MAX_SETS = 5

# yes_sub_title of a KX{ATP,WTA}GSPREAD rung, e.g. "Alexander Bublik -5.5
# games" -- verified live; the games margin also arrives as floor_strike, but
# the favoured player is only in this text, so it's parsed the same way the
# MLB spread ladder parses its team out of yes_sub_title.
_TENNIS_GSPREAD_RE = re.compile(r"^(.+?) -([\d.]+) games?$")

# The site URL path slug for each per-match series (series title, lowercased,
# spaces -> dashes) -- verified live 2026-07-23 that
# https://kalshi.com/markets/{series_lc}/{slug}/{event_ticker_lc} resolves to
# the real match page (Kalshi in fact canonicalises a wrong middle slug back
# from the event code, but the verified slug is used regardless). See match_url.
_SERIES_SLUG = {
    "KXATPMATCH": "atp-tennis-match",
    "KXWTAMATCH": "wta-tennis-match",
    "KXMLBGAME": "professional-baseball-game",
    "KXNFLGAME": "professional-football-game",
    "KXNBAGAME": "professional-basketball-game",
    "KXNCAAMBGAME": "college-basketball-game",
    "KXNCAAFGAME": "college-football-game",
}


def _tennis_ladder_labels(kind: str, market: dict, players: tuple[str, str] | None) -> tuple[str, str] | None:
    """(own_label, other_label) for one tennis games-ladder rung's Yes/No
    pair, in the same bare "{subject} {signed line}" / "Over|Under {line}"
    shape props.extract_point/_ou_marker cluster on across bookies -- None if
    the rung's shape isn't one of the confirmed ones. The No side is the
    mathematical complement of the Yes side (.5 lines, no push), exactly as
    _mlb_ladder_labels' is."""
    if kind == "total":
        strike = market.get("floor_strike")
        if strike is None:
            return None
        return f"Over {float(strike):.1f}", f"Under {float(strike):.1f}"
    if kind == "spread":
        if match := _TENNIS_GSPREAD_RE.match(market.get("yes_sub_title", "")):
            player, strike = match.group(1), float(match.group(2))
            if (opponent := _opponent(player, players)) is not None:
                return f"{player} -{strike:.1f}", f"{opponent} +{strike:.1f}"
        return None
    return None

# Cents, not probability -- same display convention as Polymarket (see
# bookies/polymarket.py) since Kalshi quotes prices the same way (dollars
# 0-1 representing probability).
SPREAD_THRESHOLD_CENTS = 4


def _price_and_display(bid: float, ask: float) -> tuple[float, str, float, str] | None:
    mid = (bid + ask) / 2
    if not (0.0 < mid < 1.0):
        return None
    price = 1.0 / mid
    bid_implied = 1.0 / bid if bid > 0.0 else None
    ask_implied = 1.0 / ask if ask > 0.0 else None
    # The ask is what actually costs to buy into this outcome right now --
    # best-odds comparisons across bookies use this, not the midpoint (see
    # models.NormalizedEvent.executable_odds_a and arb.py).
    executable = ask_implied if ask_implied is not None else price
    mid_pct = f"{mid * 100:.1f}%"
    if bid_implied is None or ask_implied is None:
        return price, f"{price:.2f}", executable, mid_pct
    if (ask - bid) * 100 < SPREAD_THRESHOLD_CENTS:
        return (
            price,
            f"{price:.2f} ({bid_implied:.2f}@{ask_implied:.2f})",
            executable,
            f"{mid_pct} ({bid * 100:.1f}%@{ask * 100:.1f}%)",
        )
    return price, f"{bid_implied:.2f}@{ask_implied:.2f}", executable, f"{bid * 100:.1f}%@{ask * 100:.1f}%"


def _parse_time(raw: str) -> datetime:
    return datetime.fromisoformat(raw.replace("Z", "+00:00"))


# MLB moneyline tickers embed the game's own scheduled local time in their
# code, e.g. "KXMLBGAME-26JUL251310KCDET" -- verified live: `13:10` there
# matches rules_primary's literal "...originally scheduled for Jul 25, 2026
# at 1:10 PM EDT" for every one of a live 35-event sweep. Kalshi's own
# `occurrence_datetime` field on the same market is WRONG for every single
# one of that sweep -- always exactly 3 hours later than the correct EDT
# conversion of that same embedded time (20:10Z vs the correct 17:10Z for
# the example above), as if Kalshi computed it against Pacific instead of
# Eastern time server-side. This is a bug in Kalshi's own API response, not
# our parsing -- so for MLB the ticker's embedded local time (read as
# America/New_York, which folds in EDT/EST correctly across the season) is
# used as the source of truth instead of occurrence_datetime. A 3-hour drift
# is small enough that some fixtures still matched by luck against other
# bookies' correct times (inside matching.py's tolerance window) while
# others didn't -- this was silently producing missed matches for MLB.
_MLB_TICKER_TIME_RE = re.compile(r"-(\d{2})([A-Z]{3})(\d{2})(\d{4})")
_MONTH_ABBR = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}
_EASTERN = ZoneInfo("America/New_York")


def _mlb_start_time_from_ticker(event_ticker: str) -> datetime | None:
    match = _MLB_TICKER_TIME_RE.search(event_ticker)
    if not match:
        return None
    yy, mon, dd, hhmm = match.groups()
    month = _MONTH_ABBR.get(mon)
    if month is None:
        return None
    local = datetime(2000 + int(yy), month, int(dd), int(hhmm[:2]), int(hhmm[2:]), tzinfo=_EASTERN)
    return local.astimezone(timezone.utc)


def _teams_from_title(title: str) -> tuple[str, str] | None:
    """"Kansas City vs Detroit: Spread" -> ("Kansas City", "Detroit").
    Verified live: every MLB event's `title` (unlike the abbreviated
    `sub_title`, "KC vs DET (Jul 23)") spells both team names in full,
    ahead of a ": {series label}" suffix -- used only to recover the
    OPPONENT'S name for the ladder series whose Yes/No pair spans two
    different teams (see _mlb_ladder_labels); returns None rather than
    guessing if the shape doesn't match."""
    head = title.split(":", 1)[0]
    parts = head.split(" vs ")
    if len(parts) != 2:
        return None
    return parts[0].strip(), parts[1].strip()


def _opponent(team: str, teams: tuple[str, str] | None) -> str | None:
    if teams is None:
        return None
    a, b = teams
    if team == a:
        return b
    if team == b:
        return a
    return None  # team didn't exactly match either half of the title -- never guess


def _mlb_ladder_labels(
    series: str, market: dict, teams: tuple[str, str] | None
) -> tuple[str, str] | None:
    """(own_label, other_label) for one ladder market's Yes/No pair -- None
    if this series/market shape isn't one of the confirmed ones (see
    kalshi_mlb_align_key's docstring for why each pairing is a valid
    mathematical complement, not a guess)."""
    if series in ("KXMLBRFI", "KXMLBEXTRAS"):
        return "Yes", "No"
    if series in ("KXMLBTOTAL", "KXMLBF5TOTAL"):
        strike = market.get("floor_strike")
        if strike is None:
            return None
        return f"Over {float(strike):.1f}", f"Under {float(strike):.1f}"
    if series == "KXMLBTEAMTOTAL":
        if match := _KALSHI_TEAM_TOTAL_RE.match(market.get("yes_sub_title", "")):
            team, strike = match.group(1), float(match.group(2))
            return f"{team} Over {strike:.1f}", f"{team} Under {strike:.1f}"
        return None
    if series == "KXMLBSPREAD":
        if match := _KALSHI_SPREAD_RE.match(market.get("yes_sub_title", "")):
            team, strike = match.group(1), float(match.group(2))
            if (opponent := _opponent(team, teams)) is not None:
                return f"{team} -{strike:.1f}", f"{opponent} +{strike:.1f}"
        return None
    if series == "KXMLBF5SPREAD":
        if match := _KALSHI_F5_SPREAD_RE.match(market.get("yes_sub_title", "")):
            team, strike = match.group(1), float(match.group(2))
            if (opponent := _opponent(team, teams)) is not None:
                return f"{team} -{strike:.1f}", f"{opponent} +{strike:.1f}"
        return None
    return None


def _size(market: dict, key: str) -> float | None:
    """A top-of-book size (`yes_ask_size_fp` / `yes_bid_size_fp`: $1
    contracts, verified live 2026-11-04), None when absent or zero."""
    try:
        size = float(market[key])
    except (KeyError, TypeError, ValueError):
        return None
    return size if size > 0 else None


def _ladder_line(market: dict, own_label: str, other_label: str) -> PropLine | None:
    """One ladder market's complete 2-outcome PropLine, built entirely from
    its own yes/no order books -- see kalshi_mlb_align_key's docstring for
    why the No side is a valid complement, not a separate market lookup."""
    outcomes = []
    ticker = market.get("ticker")
    # Depth behind each side's ask: Yes's own ask size; No's ask is
    # 1 - yes_bid, so its size is the Yes bid's. Each side carries its
    # order-book ref (ticker, "yes"/"no") -- rest_depth.py records the full
    # ladder off GET /markets/orderbooks.
    for label, bid_key, ask_key, size_key, side in (
        (own_label, "yes_bid_dollars", "yes_ask_dollars", "yes_ask_size_fp", "yes"),
        (other_label, "no_bid_dollars", "no_ask_dollars", "yes_bid_size_fp", "no"),
    ):
        try:
            bid = float(market[bid_key])
            ask = float(market[ask_key])
        except (KeyError, TypeError, ValueError):
            continue
        priced = _price_and_display(bid, ask)
        if priced is None:
            continue
        price, display, executable_price, display_percent = priced
        outcomes.append(
            PropOutcome(
                label=label,
                price=price,
                display=display,
                executable_price=executable_price,
                display_percent=display_percent,
                available_size=_size(market, size_key),
                book_condition_id=ticker if ticker else None,
                book_token_id=side if ticker else None,
            )
        )
    return PropLine(outcomes=outcomes) if outcomes else None


class KalshiClient(BookieClient):
    name = "kalshi"
    # 30s (was 15s): on 2026-11-03 Kalshi 429'd this IP at only 9-14 req/min
    # from here, because the user's predictfun app spends most of the same
    # IP's Kalshi budget. Kalshi is a fair-value input here, not a book the
    # user bets, so it yields; last-good prices stand during any park.
    poll_interval_seconds = 30.0

    def __init__(self) -> None:
        self._session = requests.Session()
        # Paced: Kalshi 429s on BURSTS -- caught live when the tennis/MLB/NFL
        # stores' board fetches (each a back-to-back run of series calls) landed
        # in the same couple of seconds, then the 30s park blanked every sport.
        # The pacer is keyed by bookie name, so this one stream spans every
        # sport's client.
        instrument_session(self._session, self.name, min_interval=_MIN_REQUEST_INTERVAL_SECONDS, cooldown_default=60.0)
        self._ladder_cache: dict[str, tuple[float, list[dict]]] = {}

    def _fetch_series_events(self, series: str) -> list[dict]:
        events: list[dict] = []
        cursor = None
        while True:
            params = {
                "series_ticker": series,
                "status": "open",
                "with_nested_markets": "true",
                "limit": PAGE_SIZE,
            }
            if cursor:
                params["cursor"] = cursor
            response = self._session.get(f"{API_BASE}/events", params=params, timeout=20)
            # request_log hands a 429/5xx back as a normal response; without this
            # its error body has no "events", so the series silently read as
            # empty and every match in it vanished from the board for a tick.
            response.raise_for_status()
            page = response.json()
            page_events = page.get("events", [])
            events.extend(page_events)
            cursor = page.get("cursor")
            if not cursor or not page_events:
                break
        return events

    def fetch_tennis_events(self) -> list[NormalizedEvent]:
        events: list[NormalizedEvent] = []
        for series in TOUR_SERIES:
            for event in self._fetch_series_events(series):
                normalized = self._to_normalized(event)
                if normalized is not None:
                    events.append(normalized)
        return events

    def fetch_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        """Both the moneyline overview and every match's props from one walk of
        each series listing (see base.BookieClient.fetch_board). The moneyline
        events are built from the two tour listings, then every per-match prop
        series (see _TENNIS_PROP_SERIES) is listed once more for the props --
        one listing per series for the whole board, versus one call per series
        per match the separate overview poll and market sweep would make."""
        by_ticker: dict[str, dict] = {}
        events: list[NormalizedEvent] = []
        for series in TOUR_SERIES:
            for event in self._fetch_series_events(series):
                by_ticker[event["event_ticker"]] = event
                normalized = self._to_normalized(event)
                if normalized is not None:
                    events.append(normalized)
        for series in TOUR_SERIES:
            for prop_series, _kind in _TENNIS_PROP_SERIES.get(series, []):
                for event in self._fetch_series_events(prop_series):
                    by_ticker[event["event_ticker"]] = event

        props: dict[str, list[PropCategory]] = {}
        for event in events:
            series, _, code = event.event_id.partition("-")
            categories = self._tennis_categories_for(series, code, by_ticker)
            if categories:
                props[event.event_id] = categories
        return events, props

    # -- MLB -------------------------------------------------------------

    def fetch_mlb_events(self) -> list[NormalizedEvent]:
        events: list[NormalizedEvent] = []
        for event in self._fetch_series_events(MLB_MONEYLINE_SERIES):
            normalized = self._to_normalized(event, sport="mlb")
            if normalized is not None:
                events.append(normalized)
        return events

    def fetch_mlb_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        """MLB twin of fetch_board -- see its docstring. One listing for the
        moneyline series plus one per prop series (see MLB_PROP_SERIES) for
        the whole board, instead of two calls per match."""
        by_ticker: dict[str, dict] = {}
        events: list[NormalizedEvent] = []
        for event in self._fetch_series_events(MLB_MONEYLINE_SERIES):
            by_ticker[event["event_ticker"]] = event
            normalized = self._to_normalized(event, sport="mlb")
            if normalized is not None:
                events.append(normalized)
        for series in MLB_PROP_SERIES:
            for event in self._fetch_series_events(series):
                by_ticker[event["event_ticker"]] = event

        props: dict[str, list[PropCategory]] = {}
        for event in events:
            _, _, code = event.event_id.partition("-")
            categories = self._mlb_categories_for(code, by_ticker)
            if categories:
                props[event.event_id] = categories
        return events, props

    def fetch_mlb_match_props(self, event_id: str) -> list[PropCategory]:
        _, _, code = event_id.partition("-")
        by_ticker: dict[str, dict] = {}
        moneyline_event = self._get_event(event_id)
        if moneyline_event is not None:
            by_ticker[event_id] = moneyline_event
        for series in MLB_PROP_SERIES:
            event = self._get_event(f"{series}-{code}")
            if event is not None:
                by_ticker[f"{series}-{code}"] = event
        return self._mlb_categories_for(code, by_ticker)

    def fetch_mlb_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        """Same one-paged-listing-per-series shortcut as fetch_all_props."""
        by_ticker: dict[str, dict] = {}
        for series in (MLB_MONEYLINE_SERIES, *MLB_PROP_SERIES):
            for event in self._fetch_series_events(series):
                by_ticker[event["event_ticker"]] = event

        results: dict[str, list[PropCategory]] = {}
        for event_id in event_ids:
            _, _, code = event_id.partition("-")
            categories = self._mlb_categories_for(code, by_ticker)
            if categories:
                results[event_id] = categories
        return results

    def _mlb_categories_for(self, code: str, by_ticker: dict[str, dict]) -> list[PropCategory]:
        """Every MLB category for one game, from sibling series events
        already in hand -- a missing series event just drops its category,
        same tolerance as _tennis_categories_for's prop-series siblings."""
        categories: list[PropCategory] = []
        moneyline_event = by_ticker.get(f"{MLB_MONEYLINE_SERIES}-{code}")
        if moneyline_event is not None:
            line = self._build_line(moneyline_event.get("markets", []))
            if line is not None:
                categories.append(
                    PropCategory(align_key="match_winner", label="Match Winner", lines=[line])
                )

        for series in MLB_PROP_SERIES:
            event = by_ticker.get(f"{series}-{code}")
            if event is None:
                continue
            align_key = kalshi_mlb_align_key(series)
            fallback_label = event.get("title", series)
            if event.get("mutually_exclusive"):
                # KXMLBF5's shape (3 yes-framed binary markets: team/team/tie)
                # -- same builder as the tennis/MLB moneyline, just reused
                # for a category kalshi_mlb_align_key leaves namespaced.
                line = self._build_line(event.get("markets", []))
                if line is not None:
                    categories.append(
                        PropCategory(align_key=align_key, label=label_for(align_key, fallback=fallback_label), lines=[line])
                    )
                continue
            teams = _teams_from_title(event.get("title", ""))
            lines: list[PropLine] = []
            for market in event.get("markets", []):
                labels = _mlb_ladder_labels(series, market, teams)
                if labels is None:
                    continue
                line = _ladder_line(market, *labels)
                if line is not None:
                    lines.append(line)
            if lines:
                categories.append(
                    PropCategory(align_key=align_key, label=label_for(align_key, fallback=fallback_label), lines=lines)
                )
        return categories

    # -- NFL / NBA -------------------------------------------------------
    #
    # One shared US-league path: the moneyline series gives the overview, and
    # each ladder series (spread/total, see _US_SERIES) is listed once per
    # board tick and joined back onto the game by its event-code suffix.

    def _us_events(self, sport: str, by_ticker: dict[str, dict] | None = None) -> list[NormalizedEvent]:
        game_series = _US_SERIES[sport][0]
        events: list[NormalizedEvent] = []
        for event in self._fetch_series_events(game_series):
            if by_ticker is not None:
                by_ticker[event["event_ticker"]] = event
            normalized = self._to_normalized(event, sport=sport)
            if normalized is not None:
                events.append(normalized)
        return events

    def _us_board(self, sport: str) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        by_ticker: dict[str, dict] = {}
        events = self._us_events(sport, by_ticker)
        for series in _US_SERIES[sport][1]:
            cached = self._ladder_cache.get(series)
            if cached is None or time.monotonic() - cached[0] > _US_LADDER_TTL_SECONDS:
                try:
                    cached = (time.monotonic(), self._fetch_series_events(series))
                    self._ladder_cache[series] = cached
                except Exception as exc:  # noqa: BLE001 -- a ladder listing failing keeps the moneyline
                    _log.debug("kalshi %s listing failed: %s", series, exc)
                    if cached is None:
                        continue  # nothing cached yet: no ladder this tick
            for event in cached[1]:
                by_ticker[event["event_ticker"]] = event
        self._refresh_player_series(sport)
        for series in _US_PLAYER_SERIES.get(sport, {}):
            for event in (self._ladder_cache.get(series) or (0.0, []))[1]:
                by_ticker[event["event_ticker"]] = event
        if sport in _COLLEGE:
            events = self._college_join(sport, events, by_ticker)
        props: dict[str, list[PropCategory]] = {}
        for event in events:
            _, _, code = event.event_id.partition("-")
            categories = self._us_categories_for(sport, code, by_ticker)
            if categories:
                props[event.event_id] = categories
        return events, props

    def _refresh_player_series(self, sport: str) -> None:
        """Re-list the stalest player-prop series if it's past its TTL -- one
        per call, so a board tick adds at most one request (see
        _US_PLAYER_TTL_SECONDS). A failed listing keeps the last one.

        Ties (every never-listed series reads 0.0) go by _US_PLAYER_SERIES
        order, not ticker name: alphabetically KXNFLTD -- the anytime TD, the
        most-quoted prop -- came LAST of ten, so after a restart it took ~8 min
        (one series per tick, plus 429 parks) before Kalshi showed any anytime
        TD (caught live 2026-11-04, BAL v JAX)."""
        stale = [
            (cached[0] if (cached := self._ladder_cache.get(series)) else 0.0, rank, series)
            for rank, series in enumerate(_US_PLAYER_SERIES.get(sport, {}))
        ]
        stale = [item for item in stale if time.monotonic() - item[0] > _US_PLAYER_TTL_SECONDS]
        if not stale:
            return
        _when, _rank, series = min(stale)
        try:
            self._ladder_cache[series] = (time.monotonic(), self._fetch_series_events(series))
        except Exception as exc:  # noqa: BLE001 -- keep the last listing
            _log.debug("kalshi %s listing failed: %s", series, exc)

    def _player_categories(self, sport: str, code: str, by_ticker: dict[str, dict]) -> list[PropCategory]:
        """One game's player props from its _US_PLAYER_SERIES events, labelled
        the us_player_props way ("Mark Andrews Over 0.5" / "... Under 0.5";
        the bare player for a first-TD Yes)."""
        categories: list[PropCategory] = []
        for series, stat in _US_PLAYER_SERIES.get(sport, {}).items():
            event = by_ticker.get(f"{series}-{code}")
            if event is None:
                continue
            key = f"{sport}_{stat}"
            lines: list[PropLine] = []
            first_td: list[PropOutcome] = []
            for market in event.get("markets", []):
                if market.get("status") not in (None, "active"):
                    continue
                title = (market.get("yes_sub_title") or "").strip()
                if stat == "player_first_td":
                    line = _ladder_line(market, title, f"{title} (No)")
                    if title and line is not None and line.outcomes and line.outcomes[0].label == title:
                        first_td.append(line.outcomes[0])
                    continue
                strike = market.get("floor_strike")
                player = title.split(":", 1)[0].strip() if ":" in title else ""
                if strike is None or market.get("strike_type") != "greater" or not player:
                    continue
                point = float(strike)
                line = _ladder_line(market, f"{player} Over {point:.1f}", f"{player} Under {point:.1f}")
                if line is not None:
                    lines.append(line)
            if first_td:
                lines.append(PropLine(outcomes=first_td))
            if lines:
                categories.append(PropCategory(align_key=key, label=label_for(key, fallback=event.get("title", series)), lines=lines))
        return categories

    @staticmethod
    def _pair(sport: str, a: str, b: str) -> frozenset[str] | None:
        ca, cb = us_teams.resolve(sport, a), us_teams.resolve(sport, b)
        return frozenset((ca, cb)) if ca and cb and ca != cb else None

    def _college_join(
        self, sport: str, events: list[NormalizedEvent], by_ticker: dict[str, dict]
    ) -> list[NormalizedEvent]:
        """College: re-time each game off its spread/total sibling, and alias
        that sibling under the game's own code when the codes disagree (see
        _US_SERIES). Siblings are found by resolved TEAM PAIR from the event
        title ("Ball St. vs UMass: Spread"); a pair listed twice in one ladder
        series is ambiguous and not used."""
        _game_series, ladder_series, _align = _US_SERIES[sport]
        by_pair: dict[tuple[str, frozenset[str]], dict | None] = {}
        for ticker, event in list(by_ticker.items()):
            series = ticker.partition("-")[0]
            if series not in ladder_series:
                continue
            teams = _teams_from_title(event.get("title", ""))
            pair = self._pair(sport, *teams) if teams else None
            if pair is None:
                continue
            key = (series, pair)
            by_pair[key] = None if key in by_pair else event
        out: list[NormalizedEvent] = []
        for event in events:
            _, _, code = event.event_id.partition("-")
            pair = self._pair(sport, event.side_a, event.side_b)
            start = None
            for series in ladder_series:
                sibling = by_ticker.get(f"{series}-{code}")
                if sibling is None and pair is not None:
                    sibling = by_pair.get((series, pair))
                    if sibling is not None:
                        by_ticker[f"{series}-{code}"] = sibling
                if sibling is not None and start is None:
                    raw = next((m.get("occurrence_datetime") for m in sibling.get("markets", [])
                                if m.get("occurrence_datetime")), None)
                    if raw:
                        start = _parse_time(raw) - _US_OCCURRENCE_OFFSET
            out.append(dataclasses.replace(event, start_time=start) if start is not None else event)
        return out

    def _us_match_props(self, sport: str, event_id: str) -> list[PropCategory]:
        _, _, code = event_id.partition("-")
        game_series, ladder_series, _align = _US_SERIES[sport]
        by_ticker: dict[str, dict] = {}
        for series in (game_series, *ladder_series):
            ticker = f"{series}-{code}"
            if (event := self._get_event(ticker)) is not None:
                by_ticker[ticker] = event
        # Player props from the board's cached listings (see
        # _refresh_player_series) -- ten more live requests per sheet refresh
        # would blow this IP's shared Kalshi budget.
        for series in _US_PLAYER_SERIES.get(sport, {}):
            for event in (self._ladder_cache.get(series) or (0.0, []))[1]:
                if event.get("event_ticker") == f"{series}-{code}":
                    by_ticker[event["event_ticker"]] = event
        return self._us_categories_for(sport, code, by_ticker)

    def _us_categories_for(self, sport: str, code: str, by_ticker: dict[str, dict]) -> list[PropCategory]:
        game_series, ladder_series, align_fn = _US_SERIES[sport]
        categories: list[PropCategory] = []
        moneyline_event = by_ticker.get(f"{game_series}-{code}")
        if moneyline_event is not None:
            line = self._build_line(moneyline_event.get("markets", []))
            if line is not None:
                align_key = align_fn(game_series)
                categories.append(
                    PropCategory(align_key=align_key, label=label_for(align_key, fallback="Match Winner"), lines=[line])
                )
        for series in ladder_series:
            event = by_ticker.get(f"{series}-{code}")
            if event is None:
                continue
            teams = _teams_from_title(event.get("title", ""))
            is_total = series.endswith("TOTAL")
            lines: list[PropLine] = []
            for market in event.get("markets", []):
                if market.get("status") not in (None, "active"):
                    continue
                if is_total:
                    strike = market.get("floor_strike")
                    if strike is None or market.get("strike_type") != "greater":
                        continue
                    labels = (f"Over {float(strike):.1f}", f"Under {float(strike):.1f}")
                else:
                    match = _US_SPREAD_RE.match(market.get("yes_sub_title", ""))
                    if not match:
                        continue
                    team, strike = match.group(1), float(match.group(2))
                    if (opponent := _opponent(team, teams)) is None:
                        continue
                    labels = (f"{team} -{strike:.1f}", f"{opponent} +{strike:.1f}")
                line = _ladder_line(market, *labels)
                if line is not None:
                    lines.append(line)
            if lines:
                align_key = align_fn(series)
                categories.append(
                    PropCategory(align_key=align_key, label=label_for(align_key, fallback=event.get("title", series)), lines=lines)
                )
        categories.extend(self._player_categories(sport, code, by_ticker))
        return categories

    def fetch_nfl_events(self) -> list[NormalizedEvent]:
        return self._us_events("nfl")

    def fetch_nfl_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        return self._us_board("nfl")

    def fetch_nfl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._us_match_props("nfl", event_id)

    def fetch_nfl_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        _events, props = self._us_board("nfl")
        return {eid: props[eid] for eid in event_ids if eid in props}

    # College: the board (with its ladder join) is the only consistent view,
    # since a game's start time comes from its ladder sibling.
    def fetch_ncaab_events(self) -> list[NormalizedEvent]:
        return self._us_board("ncaab")[0]

    def fetch_ncaab_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        return self._us_board("ncaab")

    def fetch_ncaab_match_props(self, event_id: str) -> list[PropCategory]:
        return self._us_board("ncaab")[1].get(event_id, [])

    def fetch_ncaab_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        _events, props = self._us_board("ncaab")
        return {eid: props[eid] for eid in event_ids if eid in props}

    def fetch_ncaaf_events(self) -> list[NormalizedEvent]:
        return self._us_board("ncaaf")[0]

    def fetch_ncaaf_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        return self._us_board("ncaaf")

    def fetch_ncaaf_match_props(self, event_id: str) -> list[PropCategory]:
        return self._us_board("ncaaf")[1].get(event_id, [])

    def fetch_ncaaf_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        _events, props = self._us_board("ncaaf")
        return {eid: props[eid] for eid in event_ids if eid in props}

    def fetch_nba_events(self) -> list[NormalizedEvent]:
        return self._us_events("nba")

    def fetch_nba_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        return self._us_board("nba")

    def fetch_nba_match_props(self, event_id: str) -> list[PropCategory]:
        return self._us_match_props("nba", event_id)

    def fetch_nba_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        _events, props = self._us_board("nba")
        return {eid: props[eid] for eid in event_ids if eid in props}

    @staticmethod
    def _to_normalized(event: dict, sport: str = "tennis") -> NormalizedEvent | None:
        markets = event.get("markets", [])
        if len(markets) != 2 or not event.get("mutually_exclusive"):
            return None
        market_a, market_b = markets
        if market_a.get("market_type") != "binary" or market_b.get("market_type") != "binary":
            return None
        side_a, side_b = market_a.get("yes_sub_title"), market_b.get("yes_sub_title")
        start_raw = market_a.get("occurrence_datetime")
        if not side_a or not side_b or not start_raw:
            return None

        odds_a, executable_a = KalshiClient._mid_odds(market_a)
        odds_b, executable_b = KalshiClient._mid_odds(market_b)
        competition = (event.get("product_metadata") or {}).get("competition", "")

        start_time = _parse_time(start_raw)
        if sport == "mlb":
            # occurrence_datetime is wrong on Kalshi's side for MLB -- see
            # _mlb_start_time_from_ticker's docstring. Prefer the ticker's own
            # embedded time; only fall back to the (known-bad) API field if a
            # ticker somehow doesn't match the expected shape.
            start_time = _mlb_start_time_from_ticker(event["event_ticker"]) or start_time
        elif sport in _US_SERIES:
            start_time = start_time - _US_OCCURRENCE_OFFSET

        return NormalizedEvent(
            bookie="kalshi",
            event_id=event["event_ticker"],
            sport=sport,
            competition=competition,
            start_time=start_time,
            side_a=side_a,
            side_b=side_b,
            odds_a=odds_a,
            odds_b=odds_b,
            is_live=False,
            volume=KalshiClient._event_volume(markets),
            executable_odds_a=executable_a,
            executable_odds_b=executable_b,
            available_size_a=_size(market_a, "yes_ask_size_fp"),
            available_size_b=_size(market_b, "yes_ask_size_fp"),
            # Each side is its own market's Yes (rest_depth.py's ref).
            book_ref_a=(market_a["ticker"], "yes") if market_a.get("ticker") else None,
            book_ref_b=(market_b["ticker"], "yes") if market_b.get("ticker") else None,
        )

    @staticmethod
    def _event_volume(markets: list[dict]) -> float | None:
        """Contracts traded in the last 24h across the match's two binary
        markets, used as its size figure. Kalshi has no event-level volume
        like Polymarket, so the per-market `volume_24h` counts (each side's
        own independent order book -- see _to_normalized) are summed. Each
        contract settles at $1, so the contract count is directly
        comparable to Polymarket's USD volume. Returns None if no market
        reports a numeric volume_24h."""
        total = 0.0
        found = False
        for market in markets:
            try:
                total += float(market["volume_24h"])
                found = True
            except (KeyError, TypeError, ValueError):
                continue
        return total if found else None

    @staticmethod
    def _mid_odds(market: dict) -> tuple[float | None, float | None]:
        try:
            bid = float(market["yes_bid_dollars"])
            ask = float(market["yes_ask_dollars"])
        except (KeyError, TypeError, ValueError):
            return None, None
        mid = (bid + ask) / 2
        if not (0.0 < mid < 1.0):
            return None, None
        odds = 1.0 / mid
        executable = 1.0 / ask if ask > 0.0 else odds
        return odds, executable

    def _get_event(self, ticker: str) -> dict | None:
        response = self._session.get(f"{API_BASE}/events/{ticker}", params={"with_nested_markets": "true"}, timeout=20)
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json().get("event")

    def fetch_match_props(self, event_id: str) -> list[PropCategory]:
        series, _, code = event_id.partition("-")
        by_ticker: dict[str, dict] = {}
        moneyline_event = self._get_event(event_id)
        if moneyline_event is not None:
            by_ticker[event_id] = moneyline_event
        for prop_series, kind in _TENNIS_PROP_SERIES.get(series, []):
            if kind == "setwinner":
                # The one series whose sibling ticker isn't {series}-{code}: each
                # set is its own event with a trailing "-{n}" -- probe 1.._MAX_SETS
                # and let the 404 path drop the sets a match hasn't reached.
                for set_n in range(1, _MAX_SETS + 1):
                    ticker = f"{prop_series}-{code}-{set_n}"
                    if (event := self._get_event(ticker)) is not None:
                        by_ticker[ticker] = event
            else:
                ticker = f"{prop_series}-{code}"
                if (event := self._get_event(ticker)) is not None:
                    by_ticker[ticker] = event
        return self._tennis_categories_for(series, code, by_ticker)

    def fetch_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        """Every market for every requested match, from the same paged
        series listings fetch_tennis_events already walks -- they're
        requested `with_nested_markets=true`, so each event arrives with
        its markets attached and the per-event calls in fetch_match_props
        are re-fetching what the listing already returned.

        Cost is one paged listing per series (the moneyline series plus each
        of its per-match prop series, see _TENNIS_PROP_SERIES) for the whole
        board, instead of one call per series per match. Only the series
        actually needed by the requested ids' tours are listed."""
        series_wanted = {event_id.partition("-")[0] for event_id in event_ids}
        by_ticker: dict[str, dict] = {}
        for series in series_wanted:
            listings = [series] + [ps for ps, _kind in _TENNIS_PROP_SERIES.get(series, [])]
            for listing in listings:
                for event in self._fetch_series_events(listing):
                    by_ticker[event["event_ticker"]] = event

        results: dict[str, list[PropCategory]] = {}
        for event_id in event_ids:
            series, _, code = event_id.partition("-")
            categories = self._tennis_categories_for(series, code, by_ticker)
            if categories:
                results[event_id] = categories
        return results

    def _tennis_categories_for(self, series: str, code: str, by_ticker: dict[str, dict]) -> list[PropCategory]:
        """Every category Kalshi lists for one tennis match, from sibling
        series events already in hand -- a missing series event just drops
        its category, the same tolerance as the 404 path in fetch_match_props.
        The build shape per series is selected by its "kind" in
        _TENNIS_PROP_SERIES (moneyline is handled first, outside the loop)."""
        categories: list[PropCategory] = []
        moneyline_event = by_ticker.get(f"{series}-{code}")
        if moneyline_event is not None:
            line = self._build_line(moneyline_event.get("markets", []))
            if line is not None:
                align_key = kalshi_align_key(series)
                categories.append(
                    PropCategory(align_key=align_key, label=label_for(align_key, fallback="Match Winner"), lines=[line])
                )

        for prop_series, kind in _TENNIS_PROP_SERIES.get(series, []):
            if kind == "setwinner":
                categories.extend(self._set_winner_categories(prop_series, code, by_ticker))
                continue
            event = by_ticker.get(f"{prop_series}-{code}")
            if event is None:
                continue
            align_key = kalshi_align_key(prop_series)
            if kind == "exact":
                line = self._build_line(event.get("markets", []))
                if line is not None:
                    categories.append(
                        PropCategory(align_key=align_key, label=label_for(align_key, fallback="Exact Match Score"), lines=[line])
                    )
                continue
            # "total"/"spread": a ladder of independent Yes/No rungs, each a
            # verified two-way complement (see _tennis_ladder_labels).
            players = _teams_from_title(event.get("title", ""))
            lines: list[PropLine] = []
            for market in event.get("markets", []):
                labels = _tennis_ladder_labels(kind, market, players)
                if labels is None:
                    continue
                line = _ladder_line(market, *labels)
                if line is not None:
                    lines.append(line)
            if lines:
                categories.append(
                    PropCategory(align_key=align_key, label=label_for(align_key, fallback=event.get("title", prop_series)), lines=lines)
                )
        return categories

    def _set_winner_categories(self, prop_series: str, code: str, by_ticker: dict[str, dict]) -> list[PropCategory]:
        """One set{n}_winner category per Set Winner event in hand for this
        match. Each set is its own mutually-exclusive 2-way event keyed
        {prop_series}-{code}-{n}; the set number rides on the ticker, so it's
        read from there (not the series) to build the set{n}_winner key."""
        prefix = f"{prop_series}-{code}-"
        set_events: dict[int, dict] = {}
        for ticker, event in by_ticker.items():
            suffix = ticker[len(prefix):] if ticker.startswith(prefix) else ""
            if suffix.isdigit():
                set_events[int(suffix)] = event
        categories: list[PropCategory] = []
        for set_n, event in sorted(set_events.items()):
            line = self._build_line(event.get("markets", []))
            if line is not None:
                align_key = f"set{set_n}_winner"
                categories.append(
                    PropCategory(align_key=align_key, label=label_for(align_key, fallback=f"Set {set_n} Winner"), lines=[line])
                )
        return categories

    def match_url(self, event: NormalizedEvent) -> str | None:
        """https://kalshi.com/markets/{series_lc}/{slug}/{event_ticker_lc} --
        verified live to resolve to the real match page for tennis (ATP/WTA)
        and MLB. None for any series without a confirmed slug, rather than
        guessing one."""
        series = event.event_id.partition("-")[0]
        slug = _SERIES_SLUG.get(series)
        if slug is None:
            return None
        return f"https://kalshi.com/markets/{series.lower()}/{slug}/{event.event_id.lower()}"

    @staticmethod
    def _build_line(markets: list[dict]) -> PropLine | None:
        outcomes = []
        for market in markets:
            try:
                bid = float(market["yes_bid_dollars"])
                ask = float(market["yes_ask_dollars"])
            except (KeyError, TypeError, ValueError):
                continue
            priced = _price_and_display(bid, ask)
            if priced is None:
                continue
            price, display, executable_price, display_percent = priced
            outcomes.append(
                PropOutcome(
                    label=market.get("yes_sub_title", ""),
                    price=price,
                    display=display,
                    executable_price=executable_price,
                    display_percent=display_percent,
                    available_size=_size(market, "yes_ask_size_fp"),
                )
            )
        return PropLine(outcomes=outcomes) if outcomes else None

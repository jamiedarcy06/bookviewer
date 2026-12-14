"""Pinnacle (guest.api.arcadia.pinnacle.com) tennis client.

Reference: docs/pinnacle.txt. No Cloudflare bot-management gate on this
guest endpoint (unlike Betr's), so a plain `requests.Session` is enough --
see the conversation history for the curl_cffi vs requests comparison.
"""
from __future__ import annotations

import re
from datetime import datetime

import requests

from collections import defaultdict

from ..models import NormalizedEvent
from ..odds_math import american_to_decimal
from ..props import (
    PropCategory,
    PropLine,
    PropOutcome,
    label_for,
    pinnacle_afl_align_key,
    pinnacle_align_key,
    as_sport_key,
    pinnacle_nba_align_key,
    pinnacle_nfl_align_key,
    pinnacle_nrl_align_key,
)
from ..text_normalize import slugify
from ..request_log import instrument_session
from .base import BookieClient

TENNIS_SPORT_ID = 33
# Verified live: sport id 3 is "Baseball", covering MLB plus Korea
# Professional Baseball/Chinese Taipei/Nippon Professional Baseball under
# the same sport -- filtered down to league name == "MLB" in _events_from,
# the same way palmerbet.py/playup.py/crownbet.py exclude their own sport's
# other leagues.
BASEBALL_SPORT_ID = 3
MLB_LEAGUE_NAME = "MLB"
# Verified live: sport id 39 is "Aussie Rules" (one league, the AFL), 26 is
# "Rugby League" (NRL plus Super League etc. -- filtered to NRL). Both serve
# only the whole-game moneyline/spread/total, all units "Regular" (the same
# string baseball uses, which is why they need their own align functions --
# see pinnacle_afl_align_key). See docs/pinnacle_afl.txt / _nrl.txt.
AFL_SPORT_ID = 39
AFL_LEAGUE_NAME = "Aussie Rules Football (AFL)"
RL_SPORT_ID = 26
NRL_LEAGUE_NAME = "NRL"
# Verified live 2026-07-26: sport id 15 is "Football" (Pinnacle's name for
# American football; soccer is sport 29). Its board carries three priced
# leagues -- "NCAA" (college), "NFL", "Canadian Football" -- filtered to NFL by
# league name, exactly as MLB filters baseball to "MLB". NFL serves only the
# whole-game moneyline/spread/total plus a per-team total, all units "Regular"
# (the same string baseball uses, hence its own align function -- see
# pinnacle_nfl_align_key). See docs/pinnacle_nfl.txt.
FOOTBALL_SPORT_ID = 15
NFL_LEAGUE_NAME = "NFL"
# NFL is fetched league-scoped (league 889 "NFL") WITH specials: player props
# are "special" child matchups (parentId = the game, special.category "Player
# Props", description "Derrick Henry Total Rushing Yards", participants
# Over/Under, units = the stat) whose O/U markets only come back with
# withSpecials=true -- the sport-wide board omits them. Same two requests,
# ~1s. Verified live 2026-11-04 (33 player props on Jaguars @ Ravens).
NFL_LEAGUE_ID = 889
# units -> us_player_props stat suffix, each seen live 2026-11-04. A units
# string not listed stays pinnacle_only (still labelled with its player).
_FOOTBALL_PLAYER_UNITS = {
    "Passing Yards": "player_pass_yards",
    "Touchdown Passes": "player_pass_tds",
    "Rushing Yards": "player_rush_yards",
    "Receiving Yards": "player_rec_yards",
    "Receptions": "player_receptions",
}
NFL_PLAYER_UNITS = {u: f"nfl_{k}" for u, k in _FOOTBALL_PLAYER_UNITS.items()}
# College football (league 880) lists the same "Player Props" specials --
# "Jason Wright Total Rushing Yards", seen live 2026-11-04.
NCAAF_PLAYER_UNITS = {u: f"ncaaf_{k}" for u, k in _FOOTBALL_PLAYER_UNITS.items()}
# NBA (league 487) lists the same specials shape -- "Dylan Harper Total Pts &
# Rebs & Asts", participants Over/Under, one O/U market each (maxRiskStake
# ~250). None existed on 2026-11-04; 101 across the slate on 2026-11-07, these
# five units only. NCAAB (league 493) still has none (checked 2026-11-07), so
# its specials stay unread.
NBA_PLAYER_UNITS = {
    "Points": "nba_player_points",
    "Rebounds": "nba_player_rebounds",
    "Assists": "nba_player_assists",
    "Threes Made": "nba_player_threes",
    "Pts & Rebs & Asts": "nba_player_pra",
}
_COLLEGE_PLAYER_UNITS = {"ncaaf": NCAAF_PLAYER_UNITS}
# NBA: league 487 ("NBA", group "USA") on sport 4 "Basketball". Fetched by
# LEAGUE rather than by sport -- the basketball sport board is ~3,700 markets
# across ~150 fixtures in 40-odd leagues (NCAA, B.League, CBA, ...), of which
# the NBA is a dozen games, so the league-scoped endpoints (same response
# shape) cut each poll to a fraction. Verified live 2026-11-03.
NBA_LEAGUE_ID = 487
NBA_LEAGUE_NAME = "NBA"
# College, league-scoped like the NBA (verified live 2026-11-03): basketball
# league 493 "NCAA" (group "USA"; the separate "Philippines - NCAA" is league
# 228036, never fetched) and football league 880 "NCAA". Both carry the same
# period-0 "Regular" moneyline/spread/total as the pros, plus "special"
# futures/Yes-No props, which _events_from drops.
COLLEGE_LEAGUES = {"ncaab": (493, "NCAA", "nba"), "ncaaf": (880, "NCAA", "nfl")}
API_KEY = "CmX2KcMrXuFmNg6YFbmTxE0y9CIrOi0R"

# The per-sport path segment for match_url (the "/en/{sport}/" part). Tennis
# was verified against real search-indexed URLs; AFL's "aussie-rules" segment
# against the Melbourne v Geelong page URL the user supplied (league name
# "Aussie Rules Football (AFL)" slugifies to "aussie-rules-football-afl",
# matching that URL's league segment). MLB stays absent until a real MLB page
# URL confirms its segment. Module-level so match_url stays free of instance
# state (callable unbound, as its tests do).
_URL_SPORT_SEGMENT = {"tennis": "tennis", "afl": "aussie-rules"}

_UNIT_SUFFIX_RE = re.compile(r"\s*\((?:Games|Sets)\)$")


def _strip_unit_suffix(name: str) -> str:
    return _UNIT_SUFFIX_RE.sub("", name)


def _max_stake(market: dict) -> float | None:
    """The market's published maxRiskStake (guest API `limits`, USD) -- the
    most Pinnacle takes on it; recorded with +EV spells as a liquidity /
    sharpness signal (1800 on an NBA moneyline vs 300 on a team total, live
    2026-11-05)."""
    for lim in market.get("limits") or ():
        if lim.get("type") == "maxRiskStake" and lim.get("amount"):
            return float(lim["amount"])
    return None


class PinnacleClient(BookieClient):
    name = "pinnacle"
    poll_interval_seconds = 10.0

    def __init__(self) -> None:
        self._session = requests.Session()
        instrument_session(self._session, self.name)
        self._session.headers.update({"X-API-Key": API_KEY, "Accept": "application/json"})

    def _get_json(self, url: str, **kwargs):
        """GET + raise_for_status() before .json(). Caught live: under
        load-induced 503s from this guest endpoint, an unchecked .json() on
        an error page's body (Pinnacle's 503 body is itself valid JSON -- a
        bare string, not the expected list) silently returned that string in
        place of the matchups/markets list. Nothing downstream expected a
        str, so it surfaced three call-frames away as a cryptic
        `'str' object has no attribute 'get'` instead of a clear HTTP error
        at the point the response actually went bad. raise_for_status() here
        turns a 503 into an immediate, legible HTTPError instead."""
        response = self._session.get(url, **kwargs)
        response.raise_for_status()
        return response.json()

    def _fetch_board_raw(self, sport_id: int = TENNIS_SPORT_ID) -> tuple[list[dict], list[dict]]:
        """The two league-wide calls both the overview and the whole-board
        props sweep are built from -- fetched once here so fetch_board can
        serve both without downloading them twice (see fetch_board)."""
        matchups = self._get_json(
            f"https://guest.api.arcadia.pinnacle.com/0.1/sports/{sport_id}/matchups",
            params={"withSpecials": "false"},
            timeout=15,
        )
        markets = self._get_json(
            f"https://guest.api.arcadia.pinnacle.com/0.1/sports/{sport_id}/markets/straight",
            params={"primaryOnly": "false", "withSpecials": "false"},
            timeout=15,
        )
        return matchups, markets

    def fetch_tennis_events(self) -> list[NormalizedEvent]:
        return self._events_from(*self._fetch_board_raw())

    def fetch_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        """Both the moneyline overview and every match's props from the same
        two league-wide calls, fetched once (see base.BookieClient.fetch_board).
        Halves a bulk cycle's cost: the overview poll and the market sweep each
        used to fetch these same two endpoints independently."""
        matchups, markets = self._fetch_board_raw()
        events = self._events_from(matchups, markets)
        props = self._props_from(matchups, markets, [e.event_id for e in events])
        return events, props

    # -- MLB -----------------------------------------------------------

    def fetch_mlb_events(self) -> list[NormalizedEvent]:
        return self._events_from(
            *self._fetch_board_raw(BASEBALL_SPORT_ID), sport="mlb", league_name=MLB_LEAGUE_NAME
        )

    def fetch_mlb_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        matchups, markets = self._fetch_board_raw(BASEBALL_SPORT_ID)
        events = self._events_from(matchups, markets, sport="mlb", league_name=MLB_LEAGUE_NAME)
        props = self._props_from(matchups, markets, [e.event_id for e in events])
        return events, props

    def fetch_mlb_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        matchups, markets = self._fetch_board_raw(BASEBALL_SPORT_ID)
        return self._props_from(matchups, markets, event_ids)

    def fetch_mlb_match_props(self, event_id: str) -> list[PropCategory]:
        """Pinnacle's per-matchup endpoints are addressed purely by numeric
        matchupId, with no sport parameter anywhere -- verified live that
        calling fetch_match_props unmodified against an MLB matchup id
        already returns its baseball markets correctly (pinnacle_align_key's
        MLB branch keys off the "Regular" units string, which tennis never
        produces). Pure delegation, same pattern ladbrokes.py/playup.py use."""
        return self.fetch_match_props(event_id)

    def _events_from(
        self,
        matchups: list[dict],
        markets: list[dict],
        sport: str = "tennis",
        league_name: str | None = None,
    ) -> list[NormalizedEvent]:
        # moneyline, full-match (period 0) only -- set-betting/game-handicap
        # markets aren't relevant to a match-result comparison. Verified live
        # that baseball's period-0 moneyline is genuinely two-way (home/away,
        # no draw) same as tennis's -- the 3-way home/away/draw "1st inning
        # result" market lives at period 3, already excluded by the period==0
        # filter here.
        moneyline_by_matchup: dict[int, dict[str, float]] = {}
        max_stake_by_matchup: dict[int, float | None] = {}
        for m in markets:
            if m.get("type") != "moneyline" or m.get("period") != 0 or m.get("status") != "open":
                continue
            prices = {p["designation"]: p["price"] for p in m["prices"]}
            if "home" in prices and "away" in prices:
                moneyline_by_matchup[m["matchupId"]] = prices
                max_stake_by_matchup[m["matchupId"]] = _max_stake(m)

        events: list[NormalizedEvent] = []
        for m in matchups:
            if not m.get("hasMarkets") or m.get("parentId"):
                continue
            if league_name is not None and (m.get("league") or {}).get("name") != league_name:
                # A shared sport id carries other leagues (baseball's Korea/
                # Japan/Taiwan; rugby league's Super League) -- genuinely
                # different competitions, not outrights, so excluded up front
                # rather than swept and dropped. league_name is None only for
                # tennis (single sport id, no sibling-league filter needed).
                continue
            if league_name is not None and m.get("units") != "Regular":
                # Caught live: a top-level (parentId None), 2-participant,
                # MLB-league "matchup" that isn't a real game at all -- e.g.
                # id 1632814433, "Home Runs (5 Games)" vs "Away Runs (5
                # Games)", units "Daily Total". A derivative/novelty bet on
                # aggregate runs across the day's slate, not a fixture, so it
                # has no real team names to match against another bookie and
                # would otherwise surface as a bogus unmatched "match" in the
                # Overview grid. Every genuine MLB/AFL/NRL game matchup carries
                # units "Regular" -- gated to the league-filtered sports
                # (baseball/aussie-rules/rugby-league) since tennis's own child
                # matchups (already excluded above via parentId) are what carry
                # non-"Regular" units on that side.
                continue
            if league_name is not None and m.get("type") == "special":
                # Futures and Yes/No props ("Yes" v "No", a 100-team title
                # winner) share the league's top level with the games; caught
                # live on the NCAA football league 2026-11-03.
                continue
            participants = m.get("participants", [])
            if len(participants) != 2:
                continue
            home = next((p for p in participants if p["alignment"] == "home"), participants[0])
            away = next((p for p in participants if p["alignment"] == "away"), participants[1])

            prices = moneyline_by_matchup.get(m["id"])
            odds_a = american_to_decimal(prices["home"]) if prices else None
            odds_b = american_to_decimal(prices["away"]) if prices else None

            events.append(
                NormalizedEvent(
                    bookie=self.name,
                    event_id=str(m["id"]),
                    sport=sport,
                    competition=m["league"]["name"],
                    start_time=datetime.fromisoformat(m["startTime"].replace("Z", "+00:00")),
                    side_a=home["name"],
                    side_b=away["name"],
                    odds_a=odds_a,
                    odds_b=odds_b,
                    is_live=bool(m.get("isLive")),
                    max_stake_a=max_stake_by_matchup.get(m["id"]) if prices else None,
                    max_stake_b=max_stake_by_matchup.get(m["id"]) if prices else None,
                )
            )
        return events

    def match_url(self, event: NormalizedEvent) -> str | None:
        """https://www.pinnacle.com/en/{sport}/{league-slug}/{sideA}-vs-{sideB}/{matchupId}/
        Verified against real Pinnacle URLs (tennis via search-indexed pages;
        AFL against the Melbourne v Geelong page URL the user supplied), not
        guessed. The matchupId is the authoritative part; the slugs are
        best-effort (Pinnacle's own client-side routing is what ultimately
        decides whether an imperfect slug still resolves, which isn't
        something this app can verify without a real browser). Only sports
        whose "/en/{sport}/" segment has been confirmed are in
        _URL_SPORT_SEGMENT -- a wrong-sport segment is worse than no link."""
        sport_segment = _URL_SPORT_SEGMENT.get(event.sport)
        if sport_segment is None:
            return None
        league_slug = slugify(event.competition)
        side_a_slug = slugify(event.side_a)
        side_b_slug = slugify(event.side_b)
        return f"https://www.pinnacle.com/en/{sport_segment}/{league_slug}/{side_a_slug}-vs-{side_b_slug}/{event.event_id}/"

    def fetch_match_props(self, event_id: str) -> list[PropCategory]:
        """All markets for one matchup. Pinnacle splits a tennis event's
        props across two 'related' matchups sharing the same participants
        -- one scored in Sets (match winner, set handicap, total sets), one
        in Games (games handicap/total, player games won) -- see
        docs/pinnacle.txt and bookviewer/props.py."""
        return self._match_props(event_id, pinnacle_align_key)

    def _match_props(self, event_id: str, align_fn, player_units: dict[str, str] | None = None) -> list[PropCategory]:
        """fetch_match_props' body, parameterized by which align function
        maps (units, type, period) to a key -- so AFL/NRL, whose game matchup
        carries the same "Regular" units string as baseball, get their own
        mapping instead of being read as MLB run-line/total (see
        pinnacle_afl_align_key)."""
        related = self._get_json(
            f"https://guest.api.arcadia.pinnacle.com/0.1/matchups/{event_id}/related", timeout=15
        )
        markets = self._get_json(
            f"https://guest.api.arcadia.pinnacle.com/0.1/matchups/{event_id}/markets/related/straight",
            timeout=15,
        )

        return self._build_categories(markets, related, align_fn, player_units)

    # -- AFL / NRL ---------------------------------------------------------

    def fetch_afl_events(self) -> list[NormalizedEvent]:
        return self._events_from(
            *self._fetch_board_raw(AFL_SPORT_ID), sport="afl", league_name=AFL_LEAGUE_NAME
        )

    def fetch_afl_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        matchups, markets = self._fetch_board_raw(AFL_SPORT_ID)
        events = self._events_from(matchups, markets, sport="afl", league_name=AFL_LEAGUE_NAME)
        props = self._props_from(matchups, markets, [e.event_id for e in events], pinnacle_afl_align_key)
        return events, props

    def fetch_afl_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        matchups, markets = self._fetch_board_raw(AFL_SPORT_ID)
        return self._props_from(matchups, markets, event_ids, pinnacle_afl_align_key)

    def fetch_afl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._match_props(event_id, pinnacle_afl_align_key)

    def fetch_nrl_events(self) -> list[NormalizedEvent]:
        return self._events_from(
            *self._fetch_board_raw(RL_SPORT_ID), sport="nrl", league_name=NRL_LEAGUE_NAME
        )

    def fetch_nrl_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        matchups, markets = self._fetch_board_raw(RL_SPORT_ID)
        events = self._events_from(matchups, markets, sport="nrl", league_name=NRL_LEAGUE_NAME)
        props = self._props_from(matchups, markets, [e.event_id for e in events], pinnacle_nrl_align_key)
        return events, props

    def fetch_nrl_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        matchups, markets = self._fetch_board_raw(RL_SPORT_ID)
        return self._props_from(matchups, markets, event_ids, pinnacle_nrl_align_key)

    def fetch_nrl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._match_props(event_id, pinnacle_nrl_align_key)

    # -- NFL (American football) -- verbatim twin of the NRL block, filtered to
    # the NFL league on Pinnacle's "Football" (sport 15) board.

    def fetch_nfl_events(self) -> list[NormalizedEvent]:
        return self._events_from(
            *self._fetch_league_raw(NFL_LEAGUE_ID, with_specials=True), sport="nfl", league_name=NFL_LEAGUE_NAME
        )

    def fetch_nfl_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        matchups, markets = self._fetch_league_raw(NFL_LEAGUE_ID, with_specials=True)
        events = self._events_from(matchups, markets, sport="nfl", league_name=NFL_LEAGUE_NAME)
        props = self._props_from(
            matchups, markets, [e.event_id for e in events], pinnacle_nfl_align_key, NFL_PLAYER_UNITS
        )
        return events, props

    def fetch_nfl_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        matchups, markets = self._fetch_league_raw(NFL_LEAGUE_ID, with_specials=True)
        return self._props_from(matchups, markets, event_ids, pinnacle_nfl_align_key, NFL_PLAYER_UNITS)

    def fetch_nfl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._match_props(event_id, pinnacle_nfl_align_key, NFL_PLAYER_UNITS)

    # -- NBA (basketball) -- league-scoped board (see NBA_LEAGUE_ID).

    def _fetch_league_raw(self, league_id: int, with_specials: bool = False) -> tuple[list[dict], list[dict]]:
        specials = {"withSpecials": "true"} if with_specials else {}
        matchups = self._get_json(
            f"https://guest.api.arcadia.pinnacle.com/0.1/leagues/{league_id}/matchups", params=specials, timeout=15
        )
        markets = self._get_json(
            f"https://guest.api.arcadia.pinnacle.com/0.1/leagues/{league_id}/markets/straight",
            params={"primaryOnly": "false", **specials},
            timeout=15,
        )
        return matchups, markets

    # -- College (league-scoped, see COLLEGE_LEAGUES): the NBA/NFL align
    # functions re-keyed onto the college vocabulary (same Regular-units
    # period-0 markets).

    def _college_align(self, sport: str):
        pro = pinnacle_nba_align_key if COLLEGE_LEAGUES[sport][2] == "nba" else pinnacle_nfl_align_key

        def align(units, market_type, period):
            # College basketball plays halves: period 1 is the 1st half,
            # verified live 2026-11-04 (Northern Arizona @ UNLV: spread
            # -12/-10.5, total 73/71.5 and team totals 42.5/30.5 on exactly
            # the books' 1st-half lines).
            if sport == "ncaab" and units == "Regular" and period == 1:
                hit = {"spread": "h1_line", "total": "h1_total_points", "team_total": "h1_team_total_points"}.get(market_type)
                if hit:
                    return f"ncaab_{hit}"
            return as_sport_key(pro(units, market_type, period), sport)

        return align

    def _college_board(self, sport: str) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        league_id, league_name, _pro = COLLEGE_LEAGUES[sport]
        units = _COLLEGE_PLAYER_UNITS.get(sport)
        matchups, markets = self._fetch_league_raw(league_id, with_specials=units is not None)
        events = self._events_from(matchups, markets, sport=sport, league_name=league_name)
        props = self._props_from(matchups, markets, [e.event_id for e in events], self._college_align(sport), units)
        return events, props

    def fetch_ncaab_events(self) -> list[NormalizedEvent]:
        league_id, league_name, _pro = COLLEGE_LEAGUES["ncaab"]
        return self._events_from(*self._fetch_league_raw(league_id), sport="ncaab", league_name=league_name)

    def fetch_ncaab_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        return self._college_board("ncaab")

    def fetch_ncaab_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        league_id, _name, _pro = COLLEGE_LEAGUES["ncaab"]
        return self._props_from(*self._fetch_league_raw(league_id), event_ids, self._college_align("ncaab"))

    def fetch_ncaab_match_props(self, event_id: str) -> list[PropCategory]:
        return self._match_props(event_id, self._college_align("ncaab"))

    def fetch_ncaaf_events(self) -> list[NormalizedEvent]:
        league_id, league_name, _pro = COLLEGE_LEAGUES["ncaaf"]
        return self._events_from(*self._fetch_league_raw(league_id), sport="ncaaf", league_name=league_name)

    def fetch_ncaaf_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        return self._college_board("ncaaf")

    def fetch_ncaaf_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        league_id, _name, _pro = COLLEGE_LEAGUES["ncaaf"]
        return self._props_from(
            *self._fetch_league_raw(league_id, with_specials=True), event_ids, self._college_align("ncaaf"),
            NCAAF_PLAYER_UNITS,
        )

    def fetch_ncaaf_match_props(self, event_id: str) -> list[PropCategory]:
        return self._match_props(event_id, self._college_align("ncaaf"), NCAAF_PLAYER_UNITS)

    def fetch_nba_events(self) -> list[NormalizedEvent]:
        return self._events_from(
            *self._fetch_league_raw(NBA_LEAGUE_ID, with_specials=True), sport="nba", league_name=NBA_LEAGUE_NAME
        )

    def fetch_nba_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        matchups, markets = self._fetch_league_raw(NBA_LEAGUE_ID, with_specials=True)
        events = self._events_from(matchups, markets, sport="nba", league_name=NBA_LEAGUE_NAME)
        props = self._props_from(
            matchups, markets, [e.event_id for e in events], pinnacle_nba_align_key, NBA_PLAYER_UNITS
        )
        return events, props

    def fetch_nba_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        matchups, markets = self._fetch_league_raw(NBA_LEAGUE_ID, with_specials=True)
        return self._props_from(matchups, markets, event_ids, pinnacle_nba_align_key, NBA_PLAYER_UNITS)

    def fetch_nba_match_props(self, event_id: str) -> list[PropCategory]:
        return self._match_props(event_id, pinnacle_nba_align_key, NBA_PLAYER_UNITS)

    def fetch_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        """Every market for every requested matchup in two requests total --
        the same two league-wide calls fetch_tennis_events already makes.

        `/sports/{id}/markets/straight?primaryOnly=false` returns every
        straight market for the whole tennis board (~2400 of them live),
        including those on the "Games"/"Sets" child matchups the per-match
        path reaches via /matchups/{id}/related -- verified live: 111 of the
        112 child matchups on the board were represented. So a whole-board
        sweep costs the same two calls as one match, and the per-match
        endpoint stays for the detail tab, which wants fresh single-match
        data rather than a board snapshot.
        """
        matchups, markets = self._fetch_board_raw()
        return self._props_from(matchups, markets, event_ids)

    def _props_from(
        self,
        matchups: list[dict],
        markets: list[dict],
        event_ids: list[str],
        align_fn=pinnacle_align_key,
        player_units: dict[str, str] | None = None,
    ) -> dict[str, list[PropCategory]]:
        # A child matchup's markets belong to its parent's match, so fold
        # each matchup onto its root id before bucketing markets by match.
        root_of = {m["id"]: m.get("parentId") or m["id"] for m in matchups}
        markets_by_root: dict[int, list[dict]] = defaultdict(list)
        for market in markets:
            root = root_of.get(market["matchupId"])
            if root is not None:
                markets_by_root[root].append(market)

        results: dict[str, list[PropCategory]] = {}
        for event_id in event_ids:
            root = int(event_id)
            own_markets = markets_by_root.get(root)
            if not own_markets:
                continue  # nothing listed for this match -- leave its key absent
            related = [m for m in matchups if root_of.get(m["id"]) == root]
            results[event_id] = self._build_categories(own_markets, related, align_fn, player_units)
        return results

    def _build_categories(
        self,
        markets: list[dict],
        related: list[dict],
        align_fn=pinnacle_align_key,
        player_units: dict[str, str] | None = None,
    ) -> list[PropCategory]:
        """Turn one match's straight markets into categories. `related` is
        that match's own matchups (the parent plus its Games/Sets children),
        which is where the units and participant names come from.

        `player_units` (NFL, see NFL_PLAYER_UNITS) turns the "Player Props"
        special children into "{Player} Over 66.5" lines on the shared player
        vocabulary; without it specials are never fetched in the first place."""
        units_by_matchup = {m["id"]: m.get("units", "") for m in related}
        # Pinnacle's "Games"/"Sets" sub-matchups annotate participant names
        # with a "(Games)"/"(Sets)" suffix (e.g. "Barbora Palicova (Games)")
        # -- cosmetic, and redundant next to the category label, so strip it.
        participants_by_matchup = {
            m["id"]: {p["alignment"]: _strip_unit_suffix(p["name"]) for p in m.get("participants", [])}
            for m in related
        }

        lines_by_key: dict[str, list[PropLine]] = defaultdict(list)
        fallback_labels: dict[str, str] = {}
        player_specials = {
            m["id"]: m for m in related if (m.get("special") or {}).get("category") == "Player Props"
        } if player_units is not None else {}
        for market in markets:
            # Checked BEFORE the status gate: a special's market carries no
            # "status" field at all (verified live), so that gate drops it.
            if (special := player_specials.get(market["matchupId"])) is not None:
                if (line := self._player_line(special, market)) is not None:
                    units = special.get("units", "")
                    key = player_units.get(units) or f"pinnacle_only:player:{units}"
                    lines_by_key[key].append(line)
                    fallback_labels.setdefault(key, f"Player {units}")
                continue
            if market.get("status") != "open":
                continue
            units = units_by_matchup.get(market["matchupId"], "")
            align_key = align_fn(units, market["type"], market["period"])
            participants = participants_by_matchup.get(market["matchupId"], {})
            lines_by_key[align_key].append(self._build_line(market, participants))
            period_desc = "Match" if market["period"] == 0 else f"Period {market['period']}"
            fallback_labels.setdefault(align_key, f"{units} {market['type'].title()} ({period_desc})")

        return [
            PropCategory(
                align_key=align_key,
                label=label_for(align_key, fallback=fallback_labels[align_key]),
                lines=lines,
            )
            for align_key, lines in lines_by_key.items()
        ]

    @staticmethod
    def _player_line(special: dict, market: dict) -> PropLine | None:
        """One player-prop special's O/U market -> "{Player} Over 66.5" /
        "{Player} Under 66.5". The player is the special's description minus
        its " Total {units}" tail ("Bhayshul Tuten Total Rushing Yards");
        Over/Under come from the participant ids each price points at."""
        if market.get("type") != "total" or market.get("period") != 0:
            return None
        units = special.get("units", "")
        description = (special.get("special") or {}).get("description", "")
        tail = f" Total {units}"
        if not units or not description.endswith(tail):
            return None
        player = description[: -len(tail)].strip()
        side_by_id = {p["id"]: p.get("name", "") for p in special.get("participants", [])}
        outcomes = []
        for price in market.get("prices", []):
            side = side_by_id.get(price.get("participantId"))
            points = price.get("points")
            if side not in ("Over", "Under") or points is None:
                continue
            outcomes.append(PropOutcome(
                label=f"{player} {side} {points:.1f}", price=american_to_decimal(price["price"]),
                max_stake=_max_stake(market),
            ))
        return PropLine(outcomes=outcomes) if len(outcomes) == 2 else None

    @staticmethod
    def _build_line(market: dict, participants: dict[str, str]) -> PropLine:
        player_prefix = ""
        if market["type"] == "team_total":
            # team_total markets are split one-per-player; the key's last
            # segment ("home"/"away") says which, e.g. "s;0;tt;11.5;home".
            side = market["key"].rsplit(";", 1)[-1]
            player_prefix = f"{participants.get(side, side.title())} "

        outcomes = []
        for price in market["prices"]:
            designation = price["designation"]
            points = price.get("points")
            if designation in ("home", "away"):
                name = participants.get(designation, designation.title())
                label = f"{name} {points:+.1f}" if points is not None else name
            elif designation in ("over", "under"):
                label = f"{player_prefix}{designation.title()} {points:.1f}" if points is not None else f"{player_prefix}{designation.title()}"
            else:
                label = f"{player_prefix}{designation.title()}"
            outcomes.append(PropOutcome(label=label, price=american_to_decimal(price["price"]), max_stake=_max_stake(market)))
        return PropLine(outcomes=outcomes)

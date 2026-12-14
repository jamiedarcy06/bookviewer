"""Polymarket US (polymarket.us) -- the CFTC-regulated US exchange, a separate
venue from international Polymarket (bookies/polymarket.py): its own order
books, its own fee and its own public gateway. Read off the anonymous gateway
(https://gateway.polymarket.us, no key; docs.polymarket.us). Everything below
was verified live 2026-11-04 against every game inside the horizon (25 NBA,
15 NFL, 53 CBB, 125 CFB games, ~25k markets):

  * ONE instrument per market. Buying it is the market's "long" side (the
    first listed team, Over, Yes); the other side is a short of the same
    instrument. The book (`/v1/markets/{slug}/book`) is the long side's, and
    `bestBidQuote`/`bestAskQuote` on every market listing match it, so
        long:  bid = bestBid,      ask = bestAsk
        short: bid = 1 - bestAsk,  ask = 1 - bestBid
    (ex.binary_line). The `marketSides[].price` fields are NOT both asks
    (the long one read the bid on spreads), so they are never used.
    CAVEAT (checked 2026-11-04 against `/book`): the listing's best quotes
    carry no size and include DUST -- 0.01-share orders (minimumTradeQty is
    0.01), e.g. "Trae Young 30+ points" listed ask 2c while the first real
    offer was 13c x 150. ~25% of NBA player-prop books were off by >= 5c
    that way (NFL props ~0). The websocket needs an API key, so the board
    can't filter it. (`/book` per market was noted as "a few a minute" on
    2026-11-04; 20 back-to-back reads were all 200 on 2026-11-06, and
    rest_depth.py now polls it, paced, to record Poly US depth on the tape.) ev.py contains it: a no-bid leg says nothing, Poly US alone is
    never a confident fair, and a 1c/2c dust book against another venue
    trips the 5c cross check (1 of 968 NBA prop fairs blanked; none moved
    by dust past 4pp).
  * `/v2/leagues/{nba|nfl|cbb|cfb}/events` lists a league's games in
    start-time order with only their moneyline market (fresh, uncached), so
    it is paged until past the horizon every tick and prices the overview.
    The full market list (spreads/totals/periods/props: up to ~700 markets
    for an NFL game) comes only from `/v1/events/slug/{slug}`, ~100 KB
    gzipped and Cloudflare-cached `max-age=30`. Those are refreshed a bounded
    batch per tick (DETAIL_BUDGET), soonest-starting and most overdue first,
    and never inside the 30s cache window. (`/v1/markets?gameId=` returns
    nothing, so there is no cheaper per-game read.)
  * Spreads: the long side's own `description` is its signed handicap
    ("+25.50"/"-1.50", always == `line`, the short side's the negation) and
    its `team` the team it belongs to. Totals: long = "Over". Team totals:
    long = Over, `team` = the team. Player props are "N+" milestones
    (`title` "Cade Cunningham 4+ assists", `line` 4) = Over N-0.5.
  * Settlement read off each market's own rules: full game, 2nd half and
    team totals include overtime; quarters (Q4 too) are regulation only; the
    NFL moneyline settles $0.50 on a tie, the same as international
    Polymarket's moneyline (match_winner). Half/quarter winners are separate
    team / Tie binaries (three-way) and are not read; nor are race-to,
    margin, double result, fantasy points, scrimmage yards, field goals,
    offensive/pass/rush team yards or most-passing-yards.
  * Taker fee 0.0695 x C x p x (1 - p) (docs.polymarket.us/fees, effective
    2026-10-19) -- see arb.after_fee_price.
  * Public limit 25 req/s per IP (docs api-reference/rate-limits); paced far
    below that.

It needs a US-KYC'd account to trade, so it is a fair-value source here
(ev.EXCHANGES), not a USABLE_BOOKIES book.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import requests

from .. import us_teams
from ..models import NormalizedEvent
from ..props import PropCategory, PropLine
from ..request_log import instrument_session
from . import _exchange as ex
from .base import BookieClient

_log = logging.getLogger(__name__)

GATEWAY = "https://gateway.polymarket.us"
LEAGUES = {"nba": "nba", "nfl": "nfl", "ncaab": "cbb", "ncaaf": "cfb"}
_COLLEGE = frozenset({"ncaab", "ncaaf"})
_FOOTBALL = frozenset({"nfl", "ncaaf"})
OPEN = "MARKET_STATUS_OPEN"

# Event detail pages fetched per tick per sport. Cloudflare caches each for
# 30s, so refetching sooner gains nothing (DETAIL_MIN_AGE).
DETAIL_BUDGET = 6
DETAIL_MIN_AGE = 30.0
LISTING_PAGE = 100
LISTING_MAX_PAGES = 6

# sportsMarketType -> (align-key suffix, shape). Shapes:
#   spread   long side's description = its signed handicap, side.team = team
#   total    long "Over" / short "Under" at `line`
#   team_ou  long "Over" / short "Under" at `line`, long side.team = team
#   yes_ou   Yes/No read as "Over {line}"/"Under {line}"
#   team_yes_ou  the same with long side.team prefixed
#   yesno    Yes/No kept as-is (line must be 0.5)
BASKETBALL_MARKETS = {
    "basketball_team_full_game_spread": ("line", "spread"),
    "basketball_team_full_game_total": ("total_points", "total"),
    "basketball_team_first_half_spread": ("h1_line", "spread"),
    "basketball_team_first_half_total": ("h1_total_points", "total"),
    "basketball_team_total_points": ("team_total_points", "team_ou"),
    "basketball_game_overtime": ("overtime", "yesno"),
}
FOOTBALL_MARKETS = {
    "football_team_full_game_spread": ("line", "spread"),
    "football_team_full_game_total": ("total_points", "total"),
    "football_team_first_half_spread": ("h1_line", "spread"),
    "football_game_first_half_total": ("h1_total_points", "total"),
    "football_team_first_quarter_spread": ("q1_line", "spread"),
    "football_game_first_quarter_total": ("q1_total_points", "total"),
    "football_team_second_quarter_spread": ("q2_line", "spread"),
    "football_game_second_quarter_total": ("q2_total_points", "total"),
    "football_team_third_quarter_spread": ("q3_line", "spread"),
    "football_game_third_quarter_total": ("q3_total_points", "total"),
    "football_team_fourth_quarter_spread": ("q4_line", "spread"),
    "football_game_fourth_quarter_total": ("q4_total_points", "total"),
    # 2nd half includes overtime (each market's rules), as props.h2_* means.
    "football_team_second_half_spread": ("h2_line", "spread"),
    "football_game_second_half_total": ("h2_total_points", "total"),
    "football_team_points_full_game_total": ("team_total_points", "team_ou"),
    "football_team_first_half_total": ("h1_team_total_points", "team_ou"),
    "football_team_second_half_total": ("h2_team_total_points", "team_ou"),
    "football_game_total_touchdowns": ("total_touchdowns", "yes_ou"),
    "football_team_total_touchdowns": ("team_total_touchdowns", "team_yes_ou"),
    "football_game_overtime": ("overtime", "yesno"),
    "football_game_total_two_point_conversions": ("two_point_conversion", "yesno"),
    "football_game_first_quarter_both_teams_score_points": ("q1_both_teams_score", "yesno"),
    "football_game_second_quarter_both_teams_score_points": ("q2_both_teams_score", "yesno"),
    "football_game_third_quarter_both_teams_score_points": ("q3_both_teams_score", "yesno"),
    "football_game_fourth_quarter_both_teams_score_points": ("q4_both_teams_score", "yesno"),
}
# Player "N+" milestones -> us_player_props stat (Over N-0.5). Football
# touchdowns exclude passing TDs (the market's rules): the books' anytime TD.
PLAYER_MARKETS = {
    "basketball_player_points": "player_points",
    "basketball_player_rebounds": "player_rebounds",
    "basketball_player_assists": "player_assists",
    "basketball_player_threes": "player_threes",
    "basketball_player_points_rebounds_assists": "player_pra",
    "basketball_player_steals": "player_steals",
    "basketball_player_blocks": "player_blocks",
    "football_player_passing_yards": "player_pass_yards",
    "football_player_passing_touchdowns": "player_pass_tds",
    "football_player_passing_attempts": "player_pass_attempts",
    "football_player_passing_completions": "player_pass_completions",
    "football_player_interceptions_thrown": "player_interceptions",
    "football_player_rushing_yards": "player_rush_yards",
    "football_player_rushing_attempts": "player_rush_attempts",
    "football_player_receiving_yards": "player_rec_yards",
    "football_player_receptions": "player_receptions",
    "football_player_longest_reception": "player_longest_reception",
    "football_player_touchdowns": "player_touchdowns",
}
# Many-way scorer lists (display-only): each player is its own Yes/No market;
# only the Yes leg is kept, labelled with the bare player.
SCORER_MARKETS = {
    "football_player_first_touchdown": ("player_first_td", re.compile(r"^(?P<player>.+?) scores the first touchdown$")),
    "football_player_team_first_touchdown": (
        "player_team_first_td", re.compile(r"^(?P<player>.+?) scores their team['’]s first touchdown$")),
}
_MILESTONE = re.compile(r"^(?P<player>.+?) (?P<n>\d+)\+ ")


def _f(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _quote(market: dict, key: str) -> float | None:
    q = market.get(key) or {}
    p = _f(q.get("value")) if isinstance(q, dict) else None
    return p if p is not None and 0.0 < p < 1.0 else None


def _parse_time(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def _sides(market: dict) -> tuple[dict, dict] | None:
    sides = market.get("marketSides") or []
    longs = [s for s in sides if s.get("long") is True]
    shorts = [s for s in sides if s.get("long") is False]
    if len(longs) != 1 or len(shorts) != 1:
        return None
    return longs[0], shorts[0]


def _tag(line: PropLine | None, slug: str | None, long_label: str) -> PropLine | None:
    """Stamp each outcome with its market slug and side ("long"/"short") as
    the drill-down ref (PropOutcome.book_condition_id/book_token_id) the +EV
    dropdown's live depth reads (web/book_api.polyus_ask_ladder). Sides are
    told apart by label: binary_line drops a side with no ask, so position
    isn't reliable."""
    if line is None or not slug:
        return line
    return PropLine(outcomes=[
        replace(o, book_condition_id=slug, book_token_id="long" if o.label == long_label else "short")
        for o in line.outcomes
    ])


def resolve_team(sport: str, team: dict | None) -> str | None:
    """Canonical full team name for a Poly US `team` object, or None. College
    tries "{school} {mascot}" first (the school's own mascot pins it), then
    the school alone; the two must not disagree."""
    if not team:
        return None
    name, mascot = (team.get("name") or "").strip(), (team.get("alias") or "").strip()
    codes = set()
    if sport in _COLLEGE and name and mascot:
        if code := us_teams.resolve(sport, f"{name} {mascot}"):
            codes.add(code)
    for cand in (name, mascot if sport not in _COLLEGE else None):
        if cand and (code := us_teams.resolve(sport, cand)):
            codes.add(code)
            break
    if len(codes) != 1:
        return None
    return us_teams.full_name(sport, next(iter(codes)))


def categories_for(sport: str, markets: list[dict], teams: dict[int, str]) -> list[PropCategory]:
    """Every mapped market of one game as PropCategories. `teams` maps the
    game's two Poly US team ids to canonical names (from its moneyline)."""
    table = FOOTBALL_MARKETS if sport in _FOOTBALL else BASKETBALL_MARKETS
    names = set(teams.values())
    by_key: dict[str, list[PropLine]] = {}

    def add(key: str, line: PropLine | None) -> None:
        if line is not None and line.outcomes:
            by_key.setdefault(key, []).append(line)

    for m in markets:
        if m.get("status") != OPEN or not m.get("active") or m.get("closed") or m.get("archived"):
            continue
        smt = m.get("sportsMarketType") or ""
        sides = _sides(m)
        if sides is None:
            continue
        long, short = sides
        bid, ask = _quote(m, "bestBidQuote"), _quote(m, "bestAskQuote")
        if bid is None and ask is None:
            continue
        line_v = _f(m.get("line"))
        slug = m.get("slug")

        if smt in PLAYER_MARKETS:
            hit = _MILESTONE.match((m.get("title") or "").strip())
            if not hit or line_v is None or float(hit.group("n")) != line_v:
                continue
            player, point = hit.group("player").strip(), line_v - 0.5
            over = f"{player} Over {point:.1f}"
            add(f"{sport}_{PLAYER_MARKETS[smt]}", _tag(ex.binary_line(
                over, f"{player} Under {point:.1f}", bid, ask), slug, over))
            continue
        if smt in SCORER_MARKETS:
            key, rx = SCORER_MARKETS[smt]
            hit = rx.match((m.get("title") or "").strip())
            if hit and (o := ex.outcome(hit.group("player").strip(), bid, ask)):
                if slug:
                    o = replace(o, book_condition_id=slug, book_token_id="long")
                by_key.setdefault(f"{sport}_{key}", [PropLine(outcomes=[])])[0].outcomes.append(o)
            continue
        spec = table.get(smt)
        if spec is None:
            continue
        suffix, shape = spec
        key = f"{sport}_{suffix}"
        if shape == "spread":
            own, opp = _f(long.get("description")), _f(short.get("description"))
            team = teams.get(long.get("teamId"))
            other = teams.get(short.get("teamId"))
            if (own is None or opp is None or abs(own + opp) > 1e-9 or team is None or other is None
                    or team == other or not ex.is_half_line(own)):
                continue
            la, lb = ex.spread_labels(team, other, own)
            add(key, _tag(ex.binary_line(la, lb, bid, ask), slug, la))
        elif shape in ("total", "team_ou", "yes_ou", "team_yes_ou"):
            want = ("Yes", "No") if shape in ("yes_ou", "team_yes_ou") else ("Over", "Under")
            if (long.get("description"), short.get("description")) != want:
                continue
            if line_v is None or not ex.is_half_line(line_v):
                continue
            o, u = ex.total_labels(abs(line_v))
            if shape in ("team_ou", "team_yes_ou"):
                team = teams.get(long.get("teamId"))
                if team is None:
                    continue
                o, u = f"{team} {o}", f"{team} {u}"
            add(key, _tag(ex.binary_line(o, u, bid, ask), slug, o))
        elif shape == "yesno":
            if (long.get("description"), short.get("description")) != ("Yes", "No"):
                continue
            if line_v is not None and abs(line_v - 0.5) > 1e-9:
                continue
            add(key, _tag(ex.binary_line("Yes", "No", bid, ask), slug, "Yes"))
    return [c for key, lines in by_key.items() if (c := ex.category(key, lines, key))]


def moneyline(sport: str, market: dict | None) -> tuple[dict[int, str], PropLine | None, str | None, str | None]:
    """(team id -> canonical name, the moneyline PropLine, long team, short
    team) for a game's moneyline market. Unresolved teams leave the map
    empty (the game is then listed under its raw names, unpaired)."""
    if not market:
        return {}, None, None, None
    sides = _sides(market)
    if sides is None:
        return {}, None, None, None
    long, short = sides
    a, b = resolve_team(sport, long.get("team")), resolve_team(sport, short.get("team"))
    if a is None or b is None or a == b:
        if a is None or b is None:
            _log.info("polymarket_us %s: unresolved team(s) %r / %r", sport,
                      (long.get("team") or {}).get("name"), (short.get("team") or {}).get("name"))
        raw_a = (long.get("team") or {}).get("name") or long.get("description")
        raw_b = (short.get("team") or {}).get("name") or short.get("description")
        return {}, None, raw_a, raw_b
    teams = {long.get("teamId"): a, short.get("teamId"): b}
    line = None
    if market.get("status") == OPEN:
        line = _tag(ex.binary_line(a, b, _quote(market, "bestBidQuote"), _quote(market, "bestAskQuote")),
                    market.get("slug"), a)
    return teams, line, a, b


class PolymarketUsClient(BookieClient):
    name = "polymarket_us"
    poll_interval_seconds = 15.0

    def __init__(self) -> None:
        self._session = requests.Session()
        # ~4 req/s at most, against a 25 req/s per-IP limit.
        instrument_session(self._session, self.name, min_interval=0.25, cooldown_default=30.0)
        self._lock = threading.Lock()
        # sport -> slug -> (fetched monotonic, markets)
        self._details: dict[str, dict[str, tuple[float, list[dict]]]] = {}

    # -- http --------------------------------------------------------------

    def _get(self, path: str, params: dict | None = None) -> dict:
        response = self._session.get(f"{GATEWAY}{path}", params=params, timeout=20)
        response.raise_for_status()
        return response.json() or {}

    def _listing(self, sport: str, until: datetime) -> list[dict]:
        out: list[dict] = []
        for page in range(LISTING_MAX_PAGES):
            events = self._get(f"/v2/leagues/{LEAGUES[sport]}/events",
                               {"limit": LISTING_PAGE, "offset": page * LISTING_PAGE}).get("events") or []
            out.extend(events)
            last = _parse_time(events[-1].get("startTime")) if events else None
            if len(events) < LISTING_PAGE or last is None or last > until:
                break
        return out

    def _refresh_details(self, sport: str, wanted: list[tuple[dict, datetime]], now_utc: datetime) -> None:
        mono = time.monotonic()
        details = self._details.setdefault(sport, {})
        live = {e["slug"] for e, _s in wanted}
        for slug in [s for s in details if s not in live]:
            del details[slug]

        def priority(item):
            e, start = item
            hit = details.get(e["slug"])
            if hit is None:
                return (1, 1e9 - (start - now_utc).total_seconds())  # never read: soonest first
            age = mono - hit[0]
            if age < DETAIL_MIN_AGE:
                return (-1, 0.0)
            hours = max((start - now_utc).total_seconds() / 3600.0, 0.0)
            return (0, age / (1.0 + hours / 6.0))

        ranked = sorted(wanted, key=priority, reverse=True)
        for e, _start in ranked[:DETAIL_BUDGET]:
            if priority((e, _start))[0] < 0:
                break
            try:
                event = self._get(f"/v1/events/slug/{e['slug']}").get("event") or {}
            except Exception as exc:  # noqa: BLE001 -- keep the last read, stop this tick
                _log.debug("polymarket_us detail %s: %s", e.get("slug"), exc)
                break
            details[e["slug"]] = (time.monotonic(), event.get("markets") or [])

    # -- board -------------------------------------------------------------

    def _board(self, sport: str) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        with self._lock:
            now = datetime.now(timezone.utc)
            until = now + ex.horizon(sport)
            wanted: list[tuple[dict, datetime]] = []
            for e in self._listing(sport, until):
                start = _parse_time(e.get("startTime") or e.get("startDate"))
                if (start is None or start > until or not e.get("active") or e.get("closed")
                        or e.get("archived") or not e.get("slug")):
                    continue
                if start < now - timedelta(hours=6) and not e.get("live"):
                    continue  # a finished game the listing still carries
                wanted.append((e, start))
            self._refresh_details(sport, wanted, now)

            events: list[NormalizedEvent] = []
            props: dict[str, list[PropCategory]] = {}
            for e, start in wanted:
                ml_market = next((m for m in e.get("markets") or []
                                  if (m.get("sportsMarketType") or "").endswith("_full_game_winner")), None)
                teams, ml_line, side_a, side_b = moneyline(sport, ml_market)
                if not side_a or not side_b:
                    continue
                is_live = bool(e.get("live")) or (e.get("period") not in (None, "", "NS") and start <= now)
                events.append(ex.event_from_moneyline(
                    self.name, e["slug"], sport, LEAGUES[sport].upper(), start, side_a, side_b,
                    ml_line, is_live=is_live, volume=_f(e.get("volume")),
                ))
                if not teams:
                    continue
                cats = []
                if ml_line is not None:
                    cats.append(ex.category("match_winner", [ml_line], "Moneyline"))
                hit = self._details.get(sport, {}).get(e["slug"])
                if hit:
                    cats.extend(categories_for(sport, hit[1], teams))
                cats = [c for c in cats if c]
                if cats:
                    props[e["slug"]] = cats
            return events, props

    def _match_props(self, sport: str, slug: str) -> list[PropCategory]:
        """One game's markets straight from its own event page (one request,
        skipped inside the 30s cache window) -- what an opened detail sheet
        asks for, without re-reading the whole board."""
        with self._lock:
            details = self._details.setdefault(sport, {})
            hit = details.get(slug)
            if hit is None or time.monotonic() - hit[0] >= DETAIL_MIN_AGE:
                try:
                    event = self._get(f"/v1/events/slug/{slug}").get("event") or {}
                    hit = (time.monotonic(), event.get("markets") or [])
                    details[slug] = hit
                except Exception as exc:  # noqa: BLE001 -- fall back to the last read
                    _log.debug("polymarket_us detail %s: %s", slug, exc)
            if not hit:
                return []
            markets = hit[1]
        ml_market = next((m for m in markets if (m.get("sportsMarketType") or "").endswith("_full_game_winner")), None)
        teams, ml_line, _a, _b = moneyline(sport, ml_market)
        if not teams:
            return []
        cats = [ex.category("match_winner", [ml_line], "Moneyline")] if ml_line is not None else []
        cats.extend(categories_for(sport, markets, teams))
        return [c for c in cats if c]

    # -- BookieClient ------------------------------------------------------

    def fetch_tennis_events(self) -> list[NormalizedEvent]:
        return []

    def fetch_match_props(self, event_id: str) -> list[PropCategory]:
        return []

    def fetch_nba_board(self):
        return self._board("nba")

    def fetch_nba_events(self) -> list[NormalizedEvent]:
        return self._board("nba")[0]

    def fetch_nba_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        props = self._board("nba")[1]
        return {e: props[e] for e in event_ids if e in props}

    def fetch_nba_match_props(self, event_id: str) -> list[PropCategory]:
        return self._match_props("nba", event_id)

    def fetch_nfl_board(self):
        return self._board("nfl")

    def fetch_nfl_events(self) -> list[NormalizedEvent]:
        return self._board("nfl")[0]

    def fetch_nfl_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        props = self._board("nfl")[1]
        return {e: props[e] for e in event_ids if e in props}

    def fetch_nfl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._match_props("nfl", event_id)

    def fetch_ncaab_board(self):
        return self._board("ncaab")

    def fetch_ncaab_events(self) -> list[NormalizedEvent]:
        return self._board("ncaab")[0]

    def fetch_ncaab_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        props = self._board("ncaab")[1]
        return {e: props[e] for e in event_ids if e in props}

    def fetch_ncaab_match_props(self, event_id: str) -> list[PropCategory]:
        return self._match_props("ncaab", event_id)

    def fetch_ncaaf_board(self):
        return self._board("ncaaf")

    def fetch_ncaaf_events(self) -> list[NormalizedEvent]:
        return self._board("ncaaf")[0]

    def fetch_ncaaf_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        props = self._board("ncaaf")[1]
        return {e: props[e] for e in event_ids if e in props}

    def fetch_ncaaf_match_props(self, event_id: str) -> list[PropCategory]:
        return self._match_props("ncaaf", event_id)

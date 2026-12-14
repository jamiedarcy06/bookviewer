"""Novig (api.novig.com) -- a peer-to-peer US sports exchange, read off its
anonymous public V3 catalog. Ported from the predictfun app's adapter
(../predictfun/app/adapters/novig.py), whose docstring has the full story;
the parts that matter here:

  * Every market is a two-outcome contract book. A resting order BUYS the
    outcome it is filed under, so for outcome A of a market:
        bid(A) = best order on A,  ask(A) = 1 - best order on B.
  * Events are described "Away @ Home" in full names; market descriptions and
    outcome names use short names ("ARI @ SEA t35.5", "SEA +4.5"). A spread
    outcome's own name carries its signed line ("SEA +4.5" is SEA's handicap).
  * The request budget is the constraint: listing every market is ONE call,
    but each market's book is one more, and the public edge throttles to ~1.6
    req/s after a ~15 burst (429 Retry-After). An NFL game carries ~40 markets
    (full alternate ladders), so books are refreshed a bounded batch per tick
    (BOOK_BUDGET_PER_TICK), most valuable and most overdue first -- moneyline,
    then rungs near even money -- and every other market keeps its last book.
    A stalled or rate-limited Novig therefore costs freshness on a few rungs,
    never a hung worker.

Only .5 lines are kept (a whole line can push, so its two sides aren't
exhaustive). Verified live 2026-11-03 against the NFL board (NBA games are
listed nearer tip-off with the same market vocabulary).
"""
from __future__ import annotations

import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone

import requests

from .. import us_teams
from ..models import NormalizedEvent
from ..props import PropCategory
from ..request_log import instrument_session
from . import _exchange as ex
from .base import BookieClient

_log = logging.getLogger(__name__)

PUBLIC = "https://api.novig.com/v3/public"
CONTRACTS_PER_SHARE = 100.0
LIVE_STATUSES = ("OPEN_PREGAME", "OPEN_INGAME")
LEAGUES = {"nba": "NBA", "nfl": "NFL", "ncaab": "NCAAB", "ncaaf": "NCAAF"}
# Only games starting inside this window are priced at all -- the book budget
# is far too small to spend on next month's slate.
# Catalog (events + market list) refresh cadence; books refresh every tick.
CATALOG_TTL_SECONDS = 60.0
# Books fetched per tick per sport. Novig's public limit (~1.6 req/s) is per
# IP, and the user's predictfun app polls Novig from the same machine at up to
# ~1.3 req/s -- so this client deliberately takes only a sliver (~0.4 req/s
# across both sports), spending it on the moneyline and near-even rungs first
# (see _priority). Starving the market-maker of its budget would cost far more
# than a slower Novig column here.
BOOK_BUDGET_PER_TICK = 5
# College gets a smaller slice of that same fixed budget (the pacer is per
# bookie, so adding sports never raises Novig's total rate -- it only splits
# it): NCAAF alone lists ~3,750 rungs, and the NBA/NFL stay the priority.
BOOK_BUDGET_BY_SPORT = {"ncaab": 2, "ncaaf": 2}
_COLLEGE = frozenset({"ncaab", "ncaaf"})

# Player props (verified live 2026-11-04): every market is "{Player} {strike}
# {TYPE}" with outcomes "Over {strike}"/"Under {strike}" (a double-double is
# "... 0.5 DOUBLE_DOUBLE", Over = yes). marketType -> us_player_props stat.
# FIRST_TOUCHDOWN_SCORER (one Yes/No per player) is not read: many-way,
# display-only, and not worth the book requests.
PLAYER_TYPES = {
    "nfl": {
        "PASSING_YARDS": "player_pass_yards", "PASSING_TOUCHDOWNS": "player_pass_tds",
        "PASSING_ATTEMPTS": "player_pass_attempts", "PASSING_COMPLETIONS": "player_pass_completions",
        "INTERCEPTIONS_THROWN": "player_interceptions", "RUSHING_YARDS": "player_rush_yards",
        "RUSHING_ATTEMPTS": "player_rush_attempts", "RECEIVING_YARDS": "player_rec_yards",
        "RECEPTIONS": "player_receptions", "RUSHING_AND_RECEIVING_YARDS": "player_rush_rec_yards",
        "PASSING_AND_RUSHING_YARDS": "player_pass_rush_yards", "TOUCHDOWNS": "player_touchdowns",
        "LONGEST_RECEPTION": "player_longest_reception", "LONGEST_RUSH": "player_longest_rush",
        "LONGEST_COMPLETION": "player_longest_pass",
    },
    "nba": {
        "POINTS": "player_points", "REBOUNDS": "player_rebounds", "ASSISTS": "player_assists",
        "THREE_POINTERS_MADE": "player_threes", "POINTS_REBOUNDS_ASSISTS": "player_pra",
        "POINTS_REBOUNDS": "player_pts_reb", "POINTS_ASSISTS": "player_pts_ast",
        "REBOUNDS_ASSISTS": "player_reb_ast", "STEALS": "player_steals", "BLOCKS": "player_blocks",
        "DOUBLE_DOUBLE": "player_double_double", "TRIPLE_DOUBLE": "player_triple_double",
    },
}
# Props never spend the book budget (priced from catalog bids); the weight only
# matters if one is ever passed to _refresh_books.
PROP_PRIORITY_WEIGHT = 0.3

_SHORT_PAIR = re.compile(r"^(?P<away>.+?) @ (?P<home>.+?) t\d+(?:\.\d+)?$")
_SIGNED = re.compile(r"^(?P<team>.+?)\s+(?P<line>[+-]\d+(?:\.\d+)?)$")


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


class NovigClient(BookieClient):
    name = "novig"
    poll_interval_seconds = 15.0

    def __init__(self) -> None:
        self._session = requests.Session()
        # <=0.4 req/s (see BOOK_BUDGET_PER_TICK); a 429 parks the client 30s
        # (predictfun learned Novig's 1s Retry-After is too short to clear it).
        instrument_session(self._session, self.name, min_interval=2.5, cooldown_default=30.0)
        self._lock = threading.Lock()
        self._catalog: dict[str, tuple[float, list[dict], dict[str, list[dict]]]] = {}
        # market id -> (book, fetched monotonic)
        self._books: dict[str, tuple[dict, float]] = {}
        # market id -> last mid of outcome one (priority hint)
        self._mid_hint: dict[str, float] = {}

    # -- http --------------------------------------------------------------

    def _get(self, path: str, params: dict | None = None) -> dict:
        response = self._session.get(f"{PUBLIC}/{path}", params=params, timeout=10)
        response.raise_for_status()
        return response.json() or {}

    def _paged(self, path: str, params: dict) -> list[dict]:
        out: list[dict] = []
        after = None
        for _ in range(10):
            payload = self._get(path, {**params, **({"after": after} if after else {})})
            items = payload.get("items") or []
            out.extend(items)
            after = payload.get("next")
            if not after or not items:
                break
        return out

    # -- catalog -----------------------------------------------------------

    def _catalog_for(self, sport: str) -> tuple[list[dict], dict[str, list[dict]]]:
        now = time.monotonic()
        cached = self._catalog.get(sport)
        if cached and now - cached[0] < CATALOG_TTL_SECONDS:
            return cached[1], cached[2]
        league = LEAGUES[sport]
        events = [
            e for e in self._paged("catalog/events", {"limit": 200})
            if e.get("league") == league and e.get("status") in LIVE_STATUSES
        ]
        markets: dict[str, list[dict]] = {}
        for m in self._paged("catalog/markets", {
            "league": league,
            "marketType": ",".join(("MONEY", "SPREAD", "TOTAL", *PLAYER_TYPES.get(sport, {}))),
            "eventStatus": ",".join(LIVE_STATUSES),
            "limit": 5000,
        }):
            if m.get("eventId") and (m.get("status") or "").upper() == "OPEN":
                m["_listed_at"] = now  # when its catalog bids were read (see _sides)
                markets.setdefault(m["eventId"], []).append(m)
        self._catalog[sport] = (now, events, markets)
        return events, markets

    # -- books -------------------------------------------------------------

    def _priority(self, market: dict, now: float) -> float:
        mid = market["marketId"]
        age = now - self._books[mid][1] if mid in self._books else 1e6
        if market.get("marketType") == "MONEY":
            weight = 4.0
        elif any(market.get("marketType") in t for t in PLAYER_TYPES.values()):
            weight = PROP_PRIORITY_WEIGHT
        else:
            hint = self._mid_hint.get(mid)
            if hint is None:
                weight = 1.5
            elif 0.25 <= hint <= 0.75:
                weight = 2.5
            else:
                weight = 0.2  # deep alt rung: rarely useful, refresh rarely
        return age * weight

    def _refresh_books(self, markets: list[dict], budget: int = BOOK_BUDGET_PER_TICK) -> None:
        now = time.monotonic()
        ranked = sorted(markets, key=lambda m: self._priority(m, now), reverse=True)
        for market in ranked[:budget]:
            mid = market["marketId"]
            try:
                book = self._get(f"catalog/markets/{mid}/book", {"depth": 3})
            except Exception as exc:  # noqa: BLE001 -- 429/cooldown/network: keep last book, stop this tick
                _log.debug("novig book %s: %s", mid, exc)
                break
            self._books[mid] = (book, time.monotonic())

    @staticmethod
    def _best(orders: list[dict] | None) -> tuple[float | None, float | None]:
        best_p, size = None, 0.0
        for o in orders or []:
            p, q = _f(o.get("price")), _f(o.get("qty"))
            if p is None or not q:
                continue
            if best_p is None or p > best_p + 1e-12:
                best_p, size = p, q / CONTRACTS_PER_SHARE
            elif abs(p - best_p) < 1e-12:
                size += q / CONTRACTS_PER_SHARE
        return best_p, (size or None)

    @staticmethod
    def _ask_levels(other_bids: list[dict] | None) -> tuple[tuple[float, float], ...] | None:
        """One outcome's ask ladder (PropOutcome.levels: (decimal odds, $),
        best first, <= 3 levels) off the OTHER outcome's resting bids:
        buying this side at 1 - p hits a bid at p on the other, for the same
        shares, so a level costs shares x (1 - p) dollars. The book was
        fetched with depth=3 all along; until 2026-11-06 only its best price
        and size were kept, so Novig's recorded depth was one level."""
        by_price: dict[float, float] = {}
        for o in other_bids or []:
            p, q = _f(o.get("price")), _f(o.get("qty"))
            if p is None or not q or not 0.0 < p < 1.0:
                continue
            key = round(p, 6)
            by_price[key] = by_price.get(key, 0.0) + q / CONTRACTS_PER_SHARE
        out = tuple((round(1.0 / (1.0 - p), 4), round(sh * (1.0 - p), 2))
                    for p, sh in sorted(by_price.items(), reverse=True)[:3])
        return out or None

    def _sides(self, market: dict) -> tuple[tuple, tuple] | None:
        """((bid, ask, size, ask levels) for outcome one, same for outcome
        two). Levels only off a fetched book (the catalog carries one bid)."""
        hit = self._books.get(market["marketId"])
        outs = market.get("outcomes") or []
        if len(outs) != 2:
            return None
        lv1 = lv2 = None
        if hit and hit[1] >= market.get("_listed_at", 0.0):
            orders = (hit[0] or {}).get("orders") or {}
            b1, s1 = self._best(orders.get(outs[0]["outcomeId"]))
            b2, s2 = self._best(orders.get(outs[1]["outcomeId"]))
            lv1 = self._ask_levels(orders.get(outs[1]["outcomeId"]))
            lv2 = self._ask_levels(orders.get(outs[0]["outcomeId"]))
        else:
            # No book, or one older than the latest catalog read: the catalog
            # listing itself carries each
            # outcome's best resting bid ({"bid": {"price": "0.94", "qty":
            # 77000}}, seen live 2026-11-04), refreshed every catalog read
            # (CATALOG_TTL_SECONDS) -- so every market, player props included,
            # is priced without a per-market book request.
            def _bid(o):
                bid = o.get("bid") or {}
                p, q = _f(bid.get("price")), _f(bid.get("qty"))
                return (p, q / CONTRACTS_PER_SHARE) if p is not None and q else (None, None)
            (b1, s1), (b2, s2) = _bid(outs[0]), _bid(outs[1])
            if b1 is None and b2 is None:
                return None
        ask1 = 1.0 - b2 if b2 is not None else None
        ask2 = 1.0 - b1 if b1 is not None else None
        if b1 is not None and ask1 is not None:
            self._mid_hint[market["marketId"]] = (b1 + ask1) / 2.0
        return (b1, ask1, s2, lv1), (b2, ask2, s1, lv2)

    # -- board -------------------------------------------------------------

    def _board(self, sport: str) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        with self._lock:  # one sport's tick at a time; the budget is shared
            events, markets = self._catalog_for(sport)
            now = datetime.now(timezone.utc)
            wanted = []
            for e in events:
                start = datetime.fromtimestamp(int(e.get("startsTs") or 0) / 1000.0, tz=timezone.utc)
                if start - now <= ex.horizon(sport):
                    wanted.append((e, start))
            prop_types = PLAYER_TYPES.get(sport, {})
            self._refresh_books(
                # Player props are priced off the catalog's own bids (see
                # _sides) -- no book request is ever spent on them.
                [m for e, _s in wanted for m in markets.get(e["eventId"], []) if m.get("marketType") not in prop_types],
                BOOK_BUDGET_BY_SPORT.get(sport, BOOK_BUDGET_PER_TICK),
            )
            out_events: list[NormalizedEvent] = []
            props: dict[str, list[PropCategory]] = {}
            for e, start in wanted:
                desc = e.get("description") or ""
                if " @ " not in desc:
                    continue
                away_raw, home_raw = (x.strip() for x in desc.split(" @ ", 1))
                home = ex.team_label(sport, home_raw)
                away = ex.team_label(sport, away_raw)
                built = self._categories(sport, markets.get(e["eventId"], []), home, away)
                ml = next((c for c in built if c.align_key == "match_winner"), None)
                out_events.append(ex.event_from_moneyline(
                    self.name, e["eventId"], sport, LEAGUES[sport], start, home, away,
                    ml.lines[0] if ml else None, is_live=e.get("status") == "OPEN_INGAME",
                ))
                if built:
                    props[e["eventId"]] = built
            return out_events, props

    def _categories(self, sport: str, markets: list[dict], home: str, away: str) -> list[PropCategory]:
        # short names off any "X @ Y t<line>" total market
        short_home = short_away = None
        for m in markets:
            hit = _SHORT_PAIR.match((m.get("description") or "").strip())
            if hit:
                short_away, short_home = hit.group("away").strip(), hit.group("home").strip()
                break
        def full(short: str | None) -> str | None:
            if short is None:
                return None
            if short_home and short.lower() == short_home.lower():
                return home
            if short_away and short.lower() == short_away.lower():
                return away
            if sport in _COLLEGE:
                # College short codes are ambiguous across ~360 schools
                # ("OSU" is Ohio State, Oklahoma State or Oregon State; seen
                # live: "OSU +11.5" v "ORE"), so they're only ever read
                # positionally off this game's own "AWAY @ HOME t<line>" total.
                return None
            code = us_teams.resolve(sport, short)
            return us_teams.full_name(sport, code) if code else None

        ml_lines, spread_lines, total_lines = [], [], []
        prop_types = PLAYER_TYPES.get(sport, {})
        prop_lines: dict[str, list] = {}
        for m in markets:
            sides = self._sides(m)
            if sides is None:
                continue
            (b1, a1, s1, l1), (b2, a2, s2, l2) = sides
            outs = m["outcomes"]
            kind = m.get("marketType")
            if kind in prop_types:
                strike = _f(m.get("strike"))
                desc = (m.get("description") or "").strip()
                tail = f" {m.get('strike')} {kind}"
                if strike is None or not desc.endswith(tail):
                    continue
                player = desc[: -len(tail)].strip()
                n1, n2 = (outs[0].get("name") or "").lower(), (outs[1].get("name") or "").lower()
                if not player or not (n1.startswith("over") and n2.startswith("under")):
                    continue
                over, under = f"{player} Over {abs(strike):.1f}", f"{player} Under {abs(strike):.1f}"
                prop_lines.setdefault(f"{sport}_{prop_types[kind]}", []).append(
                    ex.two_way_line(over, b1, a1, under, b2, a2, s1, s2, l1, l2)
                )
                continue
            if kind == "MONEY":
                n1, n2 = full(outs[0].get("name")), full(outs[1].get("name"))
                if not n1 or not n2 or n1 == n2 or {n1, n2} != {home, away}:
                    continue
                ml_lines.append(ex.two_way_line(n1, b1, a1, n2, b2, a2, s1, s2, l1, l2))
            elif kind == "TOTAL":
                line = _f(m.get("strike"))
                if line is None or not ex.is_half_line(line):
                    continue
                if not (outs[0].get("name") or "").lower().startswith("over"):
                    continue
                o, u = ex.total_labels(abs(line))
                total_lines.append(ex.two_way_line(o, b1, a1, u, b2, a2, s1, s2, l1, l2))
            elif kind == "SPREAD":
                hit = _SIGNED.match((outs[0].get("name") or "").strip())
                if not hit:
                    continue
                own = float(hit.group("line"))
                team = full(hit.group("team"))
                if team is None or not ex.is_half_line(own):
                    continue
                other = away if team == home else home if team == away else None
                if other is None:
                    continue
                la, lb = ex.spread_labels(team, other, own)
                spread_lines.append(ex.two_way_line(la, b1, a1, lb, b2, a2, s1, s2, l1, l2))
        cats = [
            ex.category("match_winner", ml_lines[:1], "Moneyline"),
            ex.category(f"{sport}_line", spread_lines, "Spread"),
            ex.category(f"{sport}_total_points", total_lines, "Total"),
            *(ex.category(key, lines, key) for key, lines in prop_lines.items()),
        ]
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
        return self._board("nba")[1].get(event_id, [])

    def fetch_ncaab_board(self):
        return self._board("ncaab")

    def fetch_ncaab_events(self) -> list[NormalizedEvent]:
        return self._board("ncaab")[0]

    def fetch_ncaab_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        props = self._board("ncaab")[1]
        return {e: props[e] for e in event_ids if e in props}

    def fetch_ncaab_match_props(self, event_id: str) -> list[PropCategory]:
        return self._board("ncaab")[1].get(event_id, [])

    def fetch_ncaaf_board(self):
        return self._board("ncaaf")

    def fetch_ncaaf_events(self) -> list[NormalizedEvent]:
        return self._board("ncaaf")[0]

    def fetch_ncaaf_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        props = self._board("ncaaf")[1]
        return {e: props[e] for e in event_ids if e in props}

    def fetch_ncaaf_match_props(self, event_id: str) -> list[PropCategory]:
        return self._board("ncaaf")[1].get(event_id, [])

    def fetch_nfl_board(self):
        return self._board("nfl")

    def fetch_nfl_events(self) -> list[NormalizedEvent]:
        return self._board("nfl")[0]

    def fetch_nfl_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        props = self._board("nfl")[1]
        return {e: props[e] for e in event_ids if e in props}

    def fetch_nfl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._board("nfl")[1].get(event_id, [])

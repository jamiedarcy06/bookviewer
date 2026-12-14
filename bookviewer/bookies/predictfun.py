"""predict.fun (api.predict.fun/v1) -- a prediction-market exchange, read with
the user's read-only PREDICTFUN_API_KEY (x-api-key, from .env). Ported from
the predictfun app's adapter (../predictfun/app/adapters/predictfun.py).

One GET /categories?tagIds=<league tag> walk per tick returns every fixture
with every market's top of book INLINE (bestBid/bestAsk per outcome), so a
whole league is one or two requests. League tags: NBA 78, NFL 45.

Market shapes, verified live 2026-11-03:
  SPORTS_MONEYLINE  two outcomes, one per team (outcome.team / variantData.team
                    names the competitor; the outcome name is an abbreviation)
  SPORTS_SPREADS    "Spread -1.5"; `variantDetails.sports.line` is outcomes[0]'s
                    own handicap, outcomes[1] takes the negation. Both
                    orientations are listed as separate markets.
  SPORTS_TOTALS     outcomes "Over 24.5"/"Under 24.5", line in variantDetails.
Each outcome carries its own bid and ask (no complement construction needed).
Player-prop categories ("...-player-props", SPORTS_PROPS) are skipped.
predict.fun charges a 2% taker fee (feeRateBps 200) -- displayed prices are
raw; the EV engine treats predict.fun as a reference exchange.

Rate limit: 250 requests/min on the General bucket, shared with the user's
predictfun app if it's running -- this client spends ~2 per 15s tick.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone

import requests

from ..models import NormalizedEvent
from ..props import PropCategory
from ..request_log import instrument_session
from . import _exchange as ex
from .base import BookieClient

_log = logging.getLogger(__name__)

BASE = "https://api.predict.fun/v1"
# College tags from GET /tags (2026-11-03): "NCAAM" (82, child of Basketball
# 114 -- men's; there is no women's tag) and "College Football" (16, child of
# Football 115).
LEAGUE_TAGS = {"nba": ("78", "NBA"), "nfl": ("45", "NFL"), "ncaab": ("82", "NCAAB"), "ncaaf": ("16", "NCAAF")}


def _api_key() -> str | None:
    from .betfair import _load_dotenv

    _load_dotenv()
    return os.environ.get("PREDICTFUN_API_KEY") or None


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _team_name(outcome: dict, school: bool = False) -> str | None:
    """The competitor an outcome is for. `school` (college): its `alias`
    ("Texas State"), because a college team's `name` is the bare mascot
    ("Bobcats") -- dozens of schools share one (verified live 2026-11-03 on
    College Football; NCAAM names are "School Mascot" with the same alias)."""
    team = (
        outcome.get("team")
        or (outcome.get("variantData") or {}).get("team")
        or ((outcome.get("variantDetails") or {}).get("sports") or {}).get("team")
        or {}
    )
    if school:
        # NCAAM teams have no alias but a "School Mascot" name; a CFB team
        # without one falls back to its mascot, which never resolves (so the
        # game stays unmatched rather than guessed).
        return team.get("alias") or team.get("name")
    return team.get("name")


def _book(outcome: dict) -> tuple[float | None, float | None, float | None]:
    bid = (outcome.get("bestBid") or {}).get("price")
    ask = outcome.get("bestAsk") or {}
    return _num(bid), _num(ask.get("price")), _num(ask.get("size"))


class PredictfunClient(BookieClient):
    name = "predictfun"
    poll_interval_seconds = 15.0

    def __init__(self) -> None:
        self._session = requests.Session()
        instrument_session(self._session, self.name, min_interval=0.3)
        self._key = _api_key()

    def _categories(self, tag: str) -> list[dict]:
        out: list[dict] = []
        cursor = None
        for _ in range(10):
            params = {"tagIds": tag, "status": "OPEN", "first": 100}
            if cursor:
                params["after"] = cursor
            response = self._session.get(f"{BASE}/categories", params=params,
                                         headers={"x-api-key": self._key or ""}, timeout=20)
            response.raise_for_status()
            payload = response.json() or {}
            rows = payload.get("data") or []
            out.extend(rows)
            cursor = payload.get("cursor")
            if not cursor or len(rows) < 100:
                break
        return out

    def _board(self, sport: str) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        if not self._key:
            return [], {}
        tag, league = LEAGUE_TAGS[sport]
        school = sport in ("ncaab", "ncaaf")
        now = datetime.now(timezone.utc)
        events: list[NormalizedEvent] = []
        props: dict[str, list[PropCategory]] = {}
        for c in self._categories(tag):
            starts = c.get("startsAt")
            markets = c.get("markets") or []
            if not starts or not any(m.get("marketType") == "SPORTS_MONEYLINE" for m in markets):
                continue  # futures / player-prop categories
            start = datetime.fromisoformat(starts.replace("Z", "+00:00"))
            if start - now > ex.horizon(sport):
                continue
            teams = ((c.get("variantDetails") or {}).get("sports") or {}).get("teams") or []
            if school:
                # variantDetails' teams carry only the mascot; the school is
                # the alias on the category's own `teams`, joined by team id.
                alias = {t.get("id"): t.get("alias") for t in c.get("teams") or [] if t.get("alias")}
                home = next((alias.get(t.get("id")) or t.get("name") for t in teams if t.get("isHome") is True), None)
                away = next((alias.get(t.get("id")) or t.get("name") for t in teams if t.get("isHome") is False), None)
            else:
                home = next((t.get("name") for t in teams if t.get("isHome") is True), None)
                away = next((t.get("name") for t in teams if t.get("isHome") is False), None)
            ml, sp, tot = [], [], []
            for m in markets:
                if (m.get("tradingStatus") or "OPEN") != "OPEN":
                    continue
                outs = m.get("outcomes") or []
                if len(outs) != 2:
                    continue
                (b1, a1, s1), (b2, a2, s2) = _book(outs[0]), _book(outs[1])
                kind = m.get("marketType")
                if kind == "SPORTS_MONEYLINE":
                    n1, n2 = ex.team_label(sport, _team_name(outs[0], school)), ex.team_label(sport, _team_name(outs[1], school))
                    if n1 and n2 and n1 != n2:
                        ml.append(ex.two_way_line(n1, b1, a1, n2, b2, a2, s1, s2))
                elif kind == "SPORTS_SPREADS":
                    line = _num(((m.get("variantDetails") or {}).get("sports") or {}).get("line"))
                    n1, n2 = ex.team_label(sport, _team_name(outs[0], school)), ex.team_label(sport, _team_name(outs[1], school))
                    if line is None or not ex.is_half_line(line) or not n1 or not n2 or n1 == n2:
                        continue
                    la, lb = ex.spread_labels(n1, n2, line)
                    sp.append(ex.two_way_line(la, b1, a1, lb, b2, a2, s1, s2))
                elif kind == "SPORTS_TOTALS":
                    line = _num(((m.get("variantDetails") or {}).get("sports") or {}).get("line"))
                    if line is None or not ex.is_half_line(line):
                        continue
                    if not (outs[0].get("name") or "").lower().startswith("over"):
                        continue
                    o, u = ex.total_labels(line)
                    tot.append(ex.two_way_line(o, b1, a1, u, b2, a2, s1, s2))
            cats = [x for x in (
                ex.category("match_winner", ml[:1], "Moneyline"),
                ex.category(f"{sport}_line", sp, "Spread"),
                ex.category(f"{sport}_total_points", tot, "Total"),
            ) if x]
            mlc = next((x for x in cats if x.align_key == "match_winner"), None)
            side_a = ex.team_label(sport, home) or (mlc.lines[0].outcomes[0].label if mlc else None)
            side_b = ex.team_label(sport, away) or (
                mlc.lines[0].outcomes[1].label if mlc and len(mlc.lines[0].outcomes) > 1 else None
            )
            if not side_a or not side_b:
                continue
            eid = c.get("slug") or str(c.get("id"))
            events.append(ex.event_from_moneyline(
                self.name, eid, sport, league, start, side_a, side_b,
                mlc.lines[0] if mlc else None, is_live=start <= now,
            ))
            if cats:
                props[eid] = cats
        return events, props

    def match_url(self, event: NormalizedEvent) -> str | None:
        return f"https://predict.fun/market/{event.event_id}"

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

    def fetch_nfl_board(self):
        return self._board("nfl")

    def fetch_nfl_events(self) -> list[NormalizedEvent]:
        return self._board("nfl")[0]

    def fetch_nfl_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        props = self._board("nfl")[1]
        return {e: props[e] for e in event_ids if e in props}

    def fetch_nfl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._board("nfl")[1].get(event_id, [])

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

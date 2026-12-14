"""Pascal (data.pascal.trade) -- an order-driven prediction-market exchange,
read off its anonymous market-data API. Ported from the predictfun app's
adapter (../predictfun/app/adapters/pascal.py).

  * GET /markets is the whole listing in one unpaginated call (~5 MB on
    2026-11-03), so it's re-read on a slow clock (LISTING_TTL_SECONDS) and
    prices come from GET /books (50 symbols a call) every tick.
  * Every game market is typed (`display_attributes.market_type`): sport,
    period ("full_game" for NBA/NFL), home/away names and the market family.
    Each market is ONE binary whose Yes side is the proposition and whose No
    side is its exact complement:
        moneyline {outcome: home|away}      Yes = that side wins
        spread    {team: home|away, line}   Yes = that team covers its own line
        total_points {line}                 Yes = Over
    so each becomes a two-way line built from one book (No bid/ask = 1 - Yes
    ask/bid). Verified live 2026-11-03 (NBA and NFL full_game markets).
  * Pascal charges a 2% taker fee on the trade; the displayed prices are the
    raw book (the EV engine treats Pascal as a reference, not a book to bet).
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone

import requests

from ..models import NormalizedEvent
from ..props import PropCategory
from ..request_log import instrument_session
from . import _exchange as ex
from .base import BookieClient

_log = logging.getLogger(__name__)

BASE = "https://data.pascal.trade/api/v1"
SPORTS = {"nba": ("basketball", "NBA"), "nfl": ("football", "NFL")}
LISTING_TTL_SECONDS = 300.0
BOOK_BATCH = 50

# The listing is shared by both sports' clients (it's one 5 MB call for the
# whole venue), so it's cached at module level, not per instance.
_listing_lock = threading.Lock()
_listing: tuple[float, list[dict]] | None = None


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


class PascalClient(BookieClient):
    name = "pascal"
    poll_interval_seconds = 10.0

    def __init__(self) -> None:
        self._session = requests.Session()
        instrument_session(self._session, self.name, min_interval=0.2)

    def _get(self, path: str, params: dict | None = None, timeout: float = 15) -> dict:
        response = self._session.get(f"{BASE}{path}", params=params, timeout=timeout)
        response.raise_for_status()
        return response.json() or {}

    def _markets(self) -> list[dict]:
        global _listing
        with _listing_lock:
            if _listing is not None and time.monotonic() - _listing[0] < LISTING_TTL_SECONDS:
                return _listing[1]
            try:
                rows = self._get("/markets", timeout=40).get("data") or []
            except Exception:
                if _listing is not None:  # keep the stale listing rather than blank the board
                    return _listing[1]
                raise
            _listing = (time.monotonic(), rows)
            return rows

    def _books(self, symbols: list[str]) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for i in range(0, len(symbols), BOOK_BATCH):
            chunk = symbols[i:i + BOOK_BATCH]
            books = (self._get("/books", {"symbols": ",".join(chunk)}).get("data") or {}).get("books") or {}
            for sym, bk in books.items():
                bids = sorted(((_num(p), _num(s)) for p, s in bk.get("bids") or []), key=lambda x: -(x[0] or 0))
                asks = sorted(((_num(p), _num(s)) for p, s in bk.get("asks") or []), key=lambda x: x[0] or 9)
                out[sym] = {
                    "bid": bids[0][0] if bids else None, "bid_size": bids[0][1] if bids else None,
                    "ask": asks[0][0] if asks else None, "ask_size": asks[0][1] if asks else None,
                }
        return out

    def _board(self, sport: str) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        pascal_sport, league = SPORTS[sport]
        now = datetime.now(timezone.utc)
        games: dict[str, dict] = {}
        for row in self._markets():
            da = row.get("display_attributes") or {}
            mt = da.get("market_type") or {}
            if mt.get("kind") != "sports" or mt.get("sport") != pascal_sport or mt.get("period") != "full_game":
                continue
            if league not in (da.get("tags") or []):
                continue
            gid = (da.get("game_page") or {}).get("game_id") or row.get("symbol", "").split("_ML")[0]
            try:
                start = datetime.fromtimestamp(int(da.get("expected_event_start_time_ms")) / 1000, tz=timezone.utc)
            except (TypeError, ValueError, OSError):
                continue
            if start - now > ex.horizon(sport) or start <= now:  # pre-match only: in-play books here are thin/settling
                continue
            teams = mt.get("teams") or {}
            g = games.setdefault(gid, {"start": start, "home": teams.get("home_name"),
                                       "away": teams.get("away_name"), "markets": []})
            g["markets"].append((row["symbol"], mt.get("market") or {}))
        books = self._books([sym for g in games.values() for sym, _m in g["markets"]])

        events: list[NormalizedEvent] = []
        props: dict[str, list[PropCategory]] = {}
        for gid, g in games.items():
            home, away = ex.team_label(sport, g["home"]), ex.team_label(sport, g["away"])
            if not home or not away:
                continue
            ml, sp, tot = [], [], []
            for sym, m in g["markets"]:
                bk = books.get(sym)
                if not bk:
                    continue
                bid, ask = bk["bid"], bk["ask"]
                kind = m.get("type")
                if kind == "moneyline" and m.get("outcome") in ("home", "away"):
                    yes = home if m["outcome"] == "home" else away
                    no = away if yes == home else home
                    ml.append(ex.binary_line(yes, no, bid, ask, bk["bid_size"], bk["ask_size"]))
                elif kind == "total_points":
                    line = _num(m.get("line"))
                    if line is None or not ex.is_half_line(line):
                        continue
                    o, u = ex.total_labels(line)
                    tot.append(ex.binary_line(o, u, bid, ask, bk["bid_size"], bk["ask_size"]))
                elif kind == "spread" and m.get("team") in ("home", "away"):
                    line = _num(m.get("line"))
                    if line is None or not ex.is_half_line(line):
                        continue
                    team = home if m["team"] == "home" else away
                    other = away if team == home else home
                    la, lb = ex.spread_labels(team, other, line)
                    sp.append(ex.binary_line(la, lb, bid, ask, bk["bid_size"], bk["ask_size"]))
            cats = [c for c in (
                ex.category("match_winner", ml[:1], "Moneyline"),
                ex.category(f"{sport}_line", sp, "Spread"),
                ex.category(f"{sport}_total_points", tot, "Total"),
            ) if c]
            mlc = next((c for c in cats if c.align_key == "match_winner"), None)
            events.append(ex.event_from_moneyline(
                self.name, gid, sport, league, g["start"], home, away, mlc.lines[0] if mlc else None,
                is_live=g["start"] <= now,
            ))
            if cats:
                props[gid] = cats
        return events, props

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

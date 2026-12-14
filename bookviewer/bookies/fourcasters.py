"""4casters (4casters.io) -- the peer-to-peer betting exchange itself, from its
own authenticated API (docs.4casters.io). Not 4codds: that is 4casters'
odds-shopping screen, bookies/fourcodds.py.

Credential: FOURCASTERS_API_KEY (from .env), sent bare in `Authorization` on
REST and on the websocket handshake. No key = the column stays empty.

Transport -- streamed, not polled:

  * REST `GET /exchange/v2/getOrderbook?league=X` seeds every game's book
    (one call per league: NBA, NBA-PROPS, NFL, NFL-PROPS, NCAAB, NCAAF,
    NCAAF-PROPS) and is re-read every SNAPSHOT_SECONDS to pick up new games
    and heal anything the stream missed (and on every reconnect);
  * `wss://streaming-api.4casters.io/price-stream`, subscribed to those
    leagues, pushes `orderUpdate`s. Verified live 2026-11-04: an update's
    `sideOrders` is EVERY order now resting on that one (game, market, side,
    line) -- a full replacement (an update with 0 orders = that line's last
    order went), so the book is a dict of those slices, each replaced whole.
    A snapshot never overwrites a slice the stream updated after the
    snapshot request was sent.

One connection serves all four sport stores (get_store builds one client per
sport): the feed is a module-level singleton, started by the first client.
fetch_*_board builds from memory -- no request -- and is cached until the
league's book changes.

Book semantics (verified live 2026-11-04 on the NBA board):

  * every array is priced for the TAKER of that side: `awayMoneylines` are
    prices you can back the away team at. Best away -185 vs best home +180
    sums to 100.6%; read the other way (maker prices) the book would be
    crossed, which a matching engine can't rest. Every same-line pair on the
    board summed above 100%;
  * a spread order's `spread` is its own team's handicap (home +4.5 @ +103
    with `mainHomeSpread` 4.5);
  * `sumUntaken` = bet / (taker decimal - 1) exactly, i.e. the TAKER's
    stake still fillable at that price (the maker's remaining risk is the
    taker's win) -- dollars, so depth is the sum of it at the best price;
  * taker commission is 1% of winnings (docs' fills: win 99 vs
    winWithoutCommission 100), netted out by arb.after_fee_price.

Each outcome carries a probability bid/ask like the other exchanges
(_exchange.outcome): ask = the side's best taker price, bid = 1 - the other
side's best at the same line.

Props are child games named "PLAYER (STAT)" under their `parentGameID`, with
over/under arrays; the stat names are 4codds' own (4codds is built on this
exchange), so they map with the same hand-verified table
(fourcodds._PROP_STATS, football prefixed "TOTAL "). "TEAM TOTAL POINTS"
children are the team totals ({sport}_team_total_points, "{Team} Over 108.5").
"""
from __future__ import annotations

import dataclasses
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone

import requests

from ..models import NormalizedEvent
from ..props import PropCategory, PropLine, fast_replace
from ..request_log import instrument_session
from . import _exchange as ex
from .base import BookieClient

# Prop stat names per league (4casters' 'PLAYER (STAT)' child games).
_FOOTBALL_PROP_STATS = {
    "Touchdowns": "player_touchdowns",
    "Receiving yards": "player_rec_yards",
    "Receptions": "player_receptions",
    "Rushing yards": "player_rush_yards",
    "Passing yards": "player_pass_yards",
    "Touchdown passes": "player_pass_tds",
    "Team total points": "team_total_points",
}
_BASKETBALL_PROP_STATS = {
    "Points": "player_points",
    "Rebounds": "player_rebounds",
    "Assists": "player_assists",
    "3 point fg": "player_threes",
    "P+r+a": "player_pra",
    "Team total points": "team_total_points",
}
_PROP_STATS = {"nfl": _FOOTBALL_PROP_STATS, "ncaaf": _FOOTBALL_PROP_STATS, "nba": _BASKETBALL_PROP_STATS}


def _title(name: str) -> str:
    """"BRIAN THOMAS JR." -> "Brian Thomas Jr.", "JA'KOBI LANE" -> "Ja'kobi Lane" (names_match ignores case)."""
    return " ".join(w[:1].upper() + w[1:].lower() if w.isupper() else w for w in (name or "").split())


_log = logging.getLogger(__name__)

API = "https://api.4casters.io"
STREAM_URL = "wss://streaming-api.4casters.io/price-stream"
# League codes on the exchange, per sport: the game board first, then its props.
LEAGUES = {
    "nba": ("NBA", "NBA-PROPS"),
    "nfl": ("NFL", "NFL-PROPS"),
    "ncaab": ("NCAAB",),
    "ncaaf": ("NCAAF", "NCAAF-PROPS"),
}
SNAPSHOT_SECONDS = 120.0
COMMISSION = 0.01  # taker commission on winnings (see module docstring)
_ARRAYS = ("awayMoneylines", "homeMoneylines", "awaySpreads", "homeSpreads", "over", "under")
_PROP_NAME = re.compile(r"^(?P<who>.*?)\s*\((?P<stat>[^()]*)\)\s*$")


def _api_key() -> str | None:
    from .betfair import _load_dotenv

    _load_dotenv()
    return os.environ.get("FOURCASTERS_API_KEY") or None


def _decimal(american) -> float | None:
    try:
        o = float(american)
    except (TypeError, ValueError):
        return None
    if o >= 100:
        return 1.0 + o / 100.0
    if o <= -100:
        return 1.0 + 100.0 / -o
    return None


def _slice_key(order: dict) -> tuple | None:
    """(game, market, side, line) of one order -- the unit the stream
    replaces. Side = the participant for moneyline/spread, OU for a total."""
    kind = order.get("type")
    if kind == "moneyline":
        return order.get("gameID"), kind, order.get("participantID"), None
    if kind == "spread":
        return order.get("gameID"), kind, order.get("participantID"), order.get("spread")
    if kind == "total":
        return order.get("gameID"), kind, order.get("OU"), order.get("total")
    return None


def ladder(orders: list[dict], now: float | None = None, depth: int = 3) -> tuple[tuple[float, float], ...]:
    """The slice's best `depth` taker price levels, best (highest decimal)
    first: ((decimal odds, $ stakeable = summed sumUntaken there), ...).
    Same order filters as best_quote, whose top level this is."""
    now = time.time() if now is None else now
    by_price: dict[float, float] = {}
    for o in orders or ():
        if o.get("mockOrder"):
            continue
        untaken = o.get("sumUntaken") or 0.0
        if untaken <= 0.005:
            continue
        exp = o.get("expiry")
        if exp:
            try:
                if datetime.fromisoformat(exp.replace("Z", "+00:00")).timestamp() <= now:
                    continue
            except ValueError:
                pass
        dec = _decimal(o.get("odds"))
        if dec is None:
            continue
        k = round(dec, 9)
        by_price[k] = by_price.get(k, 0.0) + untaken
    return tuple((p, round(by_price[p], 2)) for p in sorted(by_price, reverse=True)[:depth])


def best_quote(orders: list[dict], now: float | None = None) -> tuple[float | None, float | None]:
    """(ask probability, $ stakeable) at the best taker price in one slice:
    the highest decimal odds among live orders, and the summed `sumUntaken`
    of every order at exactly that price. Expired / mock / empty orders are
    skipped."""
    now = time.time() if now is None else now
    best, size = None, 0.0
    for o in orders or ():
        if o.get("mockOrder"):
            continue
        untaken = o.get("sumUntaken") or 0.0
        if untaken <= 0.005:
            continue
        exp = o.get("expiry")
        if exp:
            try:
                if datetime.fromisoformat(exp.replace("Z", "+00:00")).timestamp() <= now:
                    continue
            except ValueError:
                pass
        dec = _decimal(o.get("odds"))
        if dec is None:
            continue
        if best is None or dec > best + 1e-12:
            best, size = dec, untaken
        elif abs(dec - best) < 1e-12:
            size += untaken
    if best is None:
        return None, None
    return 1.0 / best, round(size, 2)


class _Feed:
    """The shared book: REST snapshots + the price stream, one per process."""

    def __init__(self, key: str) -> None:
        self._key = key
        self._lock = threading.Lock()
        self.games: dict[str, dict] = {}  # game id -> its game object (no order arrays)
        self.slices: dict[tuple, tuple[list[dict], float]] = {}  # slice -> (orders, set at)
        self.version: dict[str, int] = {}  # league -> bumped on every change
        self.game_version: dict[str, int] = {}  # game id -> bumped when ITS book changes (_bump)
        self._league_of: dict[str, str] = {}  # game id -> league (for stream routing)
        self._session = requests.Session()
        self._session.headers.update({"Authorization": key, "User-Agent": "bookviewer/1.0"})
        instrument_session(self._session, "fourcasters", min_interval=0.5)
        self._resnap = threading.Event()
        self.ready = threading.Event()  # set once every league has been snapshotted
        self.connected = False
        self.last_message = 0.0

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        threading.Thread(target=self._snapshot_loop, name="fourcasters-snapshot", daemon=True).start()
        threading.Thread(target=self._stream_loop, name="fourcasters-stream", daemon=True).start()

    def _leagues(self) -> list[str]:
        return [lg for lgs in LEAGUES.values() for lg in lgs]

    def _snapshot_loop(self) -> None:
        while True:
            for league in self._leagues():
                try:
                    self.snapshot(league)
                except Exception as exc:  # noqa: BLE001 -- keep the last book; retry next round
                    _log.warning("4casters snapshot %s failed: %s", league, exc)
            self.ready.set()
            self._resnap.wait(SNAPSHOT_SECONDS)
            self._resnap.clear()

    def snapshot(self, league: str) -> None:
        sent = time.time()
        r = self._session.get(f"{API}/exchange/v2/getOrderbook", params={"league": league}, timeout=30)
        r.raise_for_status()
        games = ((r.json() or {}).get("data") or {}).get("games") or []
        self.apply_snapshot(league, games, sent)

    def apply_snapshot(self, league: str, games: list[dict], sent: float) -> None:
        fresh: dict[tuple, list[dict]] = {}
        metas = {}
        for g in games:
            gid = g.get("id")
            if not gid:
                continue
            metas[gid] = {k: v for k, v in g.items() if k not in _ARRAYS}
            for arr in _ARRAYS:
                for o in g.get(arr) or ():
                    key = _slice_key({**o, "gameID": gid})
                    if key is not None:
                        fresh.setdefault(key, []).append(o)
        with self._lock:
            gone = [gid for gid, lg in self._league_of.items() if lg == league and gid not in metas]
            for gid in gone:
                self.games.pop(gid, None)
                self._league_of.pop(gid, None)
            for gid, meta in metas.items():
                self.games[gid] = meta
                self._league_of[gid] = league
            ids = set(metas)
            for key in [k for k in self.slices if k[0] in ids or k[0] in gone]:
                # A slice the stream set after this request went out is newer.
                if self.slices[key][1] < sent and key not in fresh:
                    del self.slices[key]
            for key, orders in fresh.items():
                held = self.slices.get(key)
                if held is None or held[1] < sent:
                    self.slices[key] = (orders, sent)
            for gid in (*metas, *gone):
                self._bump(gid)
            self.version[league] = self.version.get(league, 0) + 1

    def _stream_loop(self) -> None:
        import websocket  # websocket-client

        backoff = 1.0
        while True:
            ws = websocket.WebSocketApp(
                STREAM_URL,
                header=[f"Authorization: {self._key}"],
                on_open=self._on_open,
                on_message=self._on_message,
                on_error=lambda _ws, e: _log.info("4casters stream error: %s", e),
            )
            started = time.time()
            try:
                # The docs' liveness rule: ping every ~10s, dead after >30s
                # with no pong. A 5s timeout dropped the socket every ~35s
                # inside the busy server process (pong reads lag behind the
                # GIL), each drop costing a full resnapshot.
                # skip_utf8_validation: websocket-client validates every frame's
                # UTF-8 in pure Python -- 55% of this thread (2026-11-06);
                # json.loads rejects bad text anyway.
                ws.run_forever(ping_interval=30, ping_timeout=25, skip_utf8_validation=True)
            except Exception as exc:  # noqa: BLE001
                _log.info("4casters stream crashed: %s", exc)
            self.connected = False
            if time.time() - started > 60:
                backoff = 1.0
            time.sleep(backoff)
            backoff = min(backoff * 2, 60.0)

    def _on_open(self, ws) -> None:
        ws.send(json.dumps({"type": "subscribe", "gameIDs": [], "leagueIDs": self._leagues(),
                            "sportIDs": [], "replace": True}))
        self.connected = True
        self._resnap.set()  # heal whatever changed while we were away

    def _on_message(self, _ws, raw) -> None:
        self.last_message = time.time()
        try:
            kind, payload = json.loads(raw)
        except (ValueError, TypeError):
            return
        if kind == "orderUpdate":
            self.apply_update(payload)
        elif kind == "gameUpdate" and payload.get("id"):
            with self._lock:
                gid = payload["id"]
                if gid in self.games:
                    self.games[gid].update({k: v for k, v in payload.items() if k not in _ARRAYS})
                    if payload.get("messageType") == "marketClosed":
                        self.games[gid]["isMarketOpen"] = False
                    self._bump(gid)
                    lg = self._league_of.get(gid)
                    if lg:
                        self.version[lg] = self.version.get(lg, 0) + 1

    def apply_update(self, payload: dict) -> None:
        key = _slice_key(payload)
        if key is None or not key[0]:
            return
        orders = payload.get("sideOrders") or []
        with self._lock:
            held = self.slices.get(key)
            self.slices[key] = (orders, time.time())
            if held is None or held[0] != orders:
                self._bump(key[0])
            league = self._league_of.get(key[0]) or (payload.get("league") or "").upper()
            self.version[league] = self.version.get(league, 0) + 1

    def _bump(self, gid: str) -> None:
        """A game's own version (lock held): its meta or one of its slices
        really changed. FourcastersClient rebuilds only games whose own --
        or a child's -- version moved."""
        gv = getattr(self, "game_version", None)
        if gv is None:
            gv = self.game_version = {}
        gv[gid] = gv.get(gid, 0) + 1

    # -- reads -------------------------------------------------------------

    def read(self, leagues: tuple[str, ...]) -> tuple[tuple, dict[str, dict], dict[tuple, list[dict]]]:
        """(version stamp, games, slices) for these leagues, copied out."""
        with self._lock:
            stamp = tuple(self.version.get(lg, 0) for lg in leagues)
            games = {gid: dict(g) for gid, g in self.games.items() if self._league_of.get(gid) in leagues}
            slices = {k: v[0] for k, v in self.slices.items() if k[0] in games}
        return stamp, games, slices

    def read_changed(self, leagues: tuple[str, ...], have: dict[str, tuple]):
        """(games, {top-level game id: signature}, {game id: its slices
        and its children's} for only the games whose signature isn't in
        `have`). A signature = the game's version + each child's (a prop
        child game is one player's stat)."""
        with self._lock:
            gv = getattr(self, "game_version", {})
            games = {gid: dict(g) for gid, g in self.games.items() if self._league_of.get(gid) in leagues}
            children: dict[str, list[str]] = {}
            for gid, g in games.items():
                if g.get("parentGameID"):
                    children.setdefault(g["parentGameID"], []).append(gid)
            sigs = {}
            for gid, g in games.items():
                if g.get("parentGameID"):
                    continue
                kids = sorted(children.get(gid, ()))
                sigs[gid] = (gv.get(gid, 0), tuple((c, gv.get(c, 0)) for c in kids))
            want = {gid for gid, sig in sigs.items() if have.get(gid) != sig}
            ids_of = {gid: {gid, *children.get(gid, ())} for gid in want}
            owner = {i: gid for gid, ids in ids_of.items() for i in ids}
            slices: dict[str, dict[tuple, list[dict]]] = {gid: {} for gid in want}
            for k, v in self.slices.items():
                o = owner.get(k[0])
                if o is not None:
                    slices[o][k] = v[0]
        return games, sigs, slices, children


_feed: _Feed | None = None
_feed_lock = threading.Lock()


def _shared_feed() -> _Feed | None:
    global _feed
    with _feed_lock:
        if _feed is None:
            key = _api_key()
            if not key:
                return None
            _feed = _Feed(key)
            _feed.start()
        return _feed


def build_board(sport: str, games: dict[str, dict], slices: dict[tuple, list[dict]],
                now: datetime | None = None) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
    """Events + props for one sport from a copy of the book. Pure (tested
    against a captured snapshot)."""
    now = now or datetime.now(timezone.utc)
    now_ts = now.timestamp()
    board_league = LEAGUES[sport][0]

    def quote(gid, kind, side, line):
        orders = slices.get((gid, kind, side, line)) or []
        return (*best_quote(orders, now_ts), ladder(orders, now_ts))

    def pair(label_a, qa, label_b, qb) -> PropLine | None:
        (ask_a, size_a, lv_a), (ask_b, size_b, lv_b) = qa, qb
        bid_a = 1.0 - ask_b if ask_b is not None else None
        bid_b = 1.0 - ask_a if ask_a is not None else None
        line = ex.two_way_line(label_a, bid_a, ask_a, label_b, bid_b, ask_b, size_a, size_b)
        if line is None:
            return None
        levels = {label_a: lv_a, label_b: lv_b}
        return PropLine(outcomes=[
            fast_replace(o, levels=levels.get(o.label) or None) for o in line.outcomes
        ])

    index: dict[tuple, set] = {}
    for k in slices:
        if k[3] is not None:
            index.setdefault(k[:3], set()).add(k[3])

    def lines_of(gid, kind, side):
        return index.get((gid, kind, side), set())

    children: dict[str, list[dict]] = {}
    for g in games.values():
        if g.get("parentGameID"):
            children.setdefault(g["parentGameID"], []).append(g)

    events: list[NormalizedEvent] = []
    props: dict[str, list[PropCategory]] = {}
    for gid, g in games.items():
        if g.get("league") != board_league or g.get("parentGameID"):
            continue
        if g.get("live") or g.get("ended") or g.get("isMarketOpen") is False:
            continue
        try:
            start = datetime.fromisoformat((g.get("start") or "").replace("Z", "+00:00"))
        except ValueError:
            continue
        if start <= now or start - now > ex.horizon(sport):
            continue
        parts = {p.get("homeAway"): p for p in g.get("participants") or ()}
        home_p, away_p = parts.get("home"), parts.get("away")
        if not home_p or not away_p:
            continue
        home = ex.team_label(sport, home_p.get("longName"))
        away = ex.team_label(sport, away_p.get("longName"))
        if not home or not away:
            continue
        hid, aid = home_p.get("id"), away_p.get("id")

        cats: list[PropCategory] = []
        ml = pair(home, quote(gid, "moneyline", hid, None), away, quote(gid, "moneyline", aid, None))
        if (c := ex.category("match_winner", [ml], "Moneyline")):
            cats.append(c)
        spreads = []
        for h in sorted(lines_of(gid, "spread", hid) | {-x for x in lines_of(gid, "spread", aid)}):
            la, lb = ex.spread_labels(home, away, float(h))
            spreads.append(pair(la, quote(gid, "spread", hid, h), lb, quote(gid, "spread", aid, -h)))
        if (c := ex.category(f"{sport}_line", spreads, "Spread")):
            cats.append(c)
        totals = []
        for t in sorted(lines_of(gid, "total", "over") | lines_of(gid, "total", "under")):
            o, u = ex.total_labels(float(t))
            totals.append(pair(o, quote(gid, "total", "over", t), u, quote(gid, "total", "under", t)))
        if (c := ex.category(f"{sport}_total_points", totals, "Total")):
            cats.append(c)

        by_key: dict[str, list[PropLine]] = {}
        stats = _PROP_STATS.get(sport, {})
        for child in children.get(gid, ()):
            if child.get("live") or child.get("ended") or child.get("isMarketOpen") is False:
                continue
            m = _PROP_NAME.match(child.get("eventName") or "")
            if not m:
                continue
            stat = m.group("stat").strip()
            stat = stat[len("TOTAL "):] if stat.upper().startswith("TOTAL ") and stat.upper() != "TOTAL" else stat
            suffix = stats.get(stat.capitalize())
            if suffix is None:
                continue
            raw = m.group("who").strip()
            who = ex.team_label(sport, raw) if suffix == "team_total_points" else _title(raw)
            cid = child["id"]
            for t in sorted(lines_of(cid, "total", "over") | lines_of(cid, "total", "under")):
                line = pair(f"{who} Over {float(t):.1f}", quote(cid, "total", "over", t),
                            f"{who} Under {float(t):.1f}", quote(cid, "total", "under", t))
                if line is not None:
                    by_key.setdefault(f"{sport}_{suffix}", []).append(line)
        for key, lines in by_key.items():
            if (c := ex.category(key, lines, key)):
                cats.append(c)

        mlc = next((c for c in cats if c.align_key == "match_winner"), None)
        events.append(ex.event_from_moneyline(
            "fourcasters", gid, sport, board_league, start, home, away, mlc.lines[0] if mlc else None,
        ))
        if cats:
            props[gid] = cats
    return events, props


class FourcastersClient(BookieClient):
    name = "fourcasters"
    # Reads memory only (the stream keeps it current), so a short cadence
    # costs no requests; the build is cached until the league's book moves.
    poll_interval_seconds = 2.0

    def __init__(self) -> None:
        # sport -> {game id: ((signature, minute), (events, props))}
        self._games: dict[str, dict[str, tuple]] = {}
        self._out: dict[str, tuple[tuple, tuple]] = {}

    def _board(self, sport: str):
        """Each game is rebuilt only when its own book (or a child prop
        game's) moved, or once a minute: the league-wide cache was dropped by
        every order update, so every 2s poll rebuilt the whole league -- the
        top CPU user once bestbook's was fixed (2026-11-06). build_board is
        run on one game (and its children) at a time."""
        feed = _shared_feed()
        if feed is None:
            return [], {}
        # A cold start reads nothing until the first snapshots land (~7 REST
        # calls): wait for them once rather than report an empty board.
        feed.ready.wait(20)
        minute = int(time.time() // 60)  # games drift out of the horizon / start over time
        cache = self._games.setdefault(sport, {})
        have = {gid: sig for gid, ((sig, m), _) in cache.items() if m == minute}
        games, sigs, slices, children = feed.read_changed(LEAGUES[sport], have)
        now = datetime.now(timezone.utc)
        new: dict[str, tuple] = {}
        for gid, sig in sigs.items():
            hit = cache.get(gid)
            if hit is not None and hit[0] == (sig, minute):
                new[gid] = hit
                continue
            sub = {gid: games[gid], **{c: games[c] for c in children.get(gid, ()) if c in games}}
            new[gid] = ((sig, minute), build_board(sport, sub, slices.get(gid, {}), now))
        self._games[sport] = new
        out_sig = tuple((gid, id(v[1])) for gid, v in new.items())
        prev = self._out.get(sport)
        if prev is not None and prev[0] == out_sig:
            return prev[1]
        events = [e for _, (evs, _p) in new.values() for e in evs]
        props = {k: v for _, (_e, ps) in new.values() for k, v in ps.items()}
        board = (events, props)
        self._out[sport] = (out_sig, board)
        return board

    def fetch_tennis_events(self) -> list[NormalizedEvent]:
        return []

    def fetch_match_props(self, event_id: str) -> list[PropCategory]:
        return []

    def _events(self, sport):
        return self._board(sport)[0]

    def _all_props(self, sport, event_ids):
        props = self._board(sport)[1]
        return {e: props[e] for e in event_ids if e in props}

    def _match_props(self, sport, event_id):
        return self._board(sport)[1].get(event_id, [])

    def fetch_nba_board(self):
        return self._board("nba")

    def fetch_nba_events(self):
        return self._events("nba")

    def fetch_nba_all_props(self, event_ids):
        return self._all_props("nba", event_ids)

    def fetch_nba_match_props(self, event_id):
        return self._match_props("nba", event_id)

    def fetch_nfl_board(self):
        return self._board("nfl")

    def fetch_nfl_events(self):
        return self._events("nfl")

    def fetch_nfl_all_props(self, event_ids):
        return self._all_props("nfl", event_ids)

    def fetch_nfl_match_props(self, event_id):
        return self._match_props("nfl", event_id)

    def fetch_ncaab_board(self):
        return self._board("ncaab")

    def fetch_ncaab_events(self):
        return self._events("ncaab")

    def fetch_ncaab_all_props(self, event_ids):
        return self._all_props("ncaab", event_ids)

    def fetch_ncaab_match_props(self, event_id):
        return self._match_props("ncaab", event_id)

    def fetch_ncaaf_board(self):
        return self._board("ncaaf")

    def fetch_ncaaf_events(self):
        return self._events("ncaaf")

    def fetch_ncaaf_all_props(self, event_ids):
        return self._all_props("ncaaf", event_ids)

    def fetch_ncaaf_match_props(self, event_id):
        return self._match_props("ncaaf", event_id)

"""+EV archive: how every recorded +EV bet (ev_history.py) actually settled.

Two halves:

* `ResultsFetcher` (a thread started next to the EvRecorder) fetches each
  finished US game's result from ESPN's public site API -- the same source
  as bookviewer/data/college_teams.json, so college identity lines up by
  construction -- and stores it in the `results` table of the archive
  database (ev_archive.sqlite3 next to the history; see "Storage" below for
  why the archive never reads the history's spells at request time): final
  score, every period's points per team (overtime periods after the
  regulation ones), and the box score's per-player stats. Only archived
  games are fetched, once each after they're final; a postponed/cancelled
  game is stored with its status (its bets void).
* `materialize()` (same thread) collapses each game's spells into one row
  per bet (match, market, outcome, book -- a bet that dipped in and out of
  +EV ten times is one opportunity, not ten) once the game has started;
  `archive()` reads those back, attaches the game's result and settles each
  bet with `settle()`, a pure function of (market, outcome, result).

Settlement is deliberately conservative: anything it can't read with
certainty is "unsettled" with the reason, never guessed.
  - Game markets: moneyline (a tie pushes), full-game / half / quarter
    spreads, totals and team totals, odd/even, overtime -- all from the
    period line scores. h1 = the first half of regulation; h2 includes
    overtime (as every mapped book's h2 market says); quarters are
    regulation quarters. 50-50 period moneylines and three-ways are not
    settled.
  - Player props from the box score, full game (ESPN's box score includes
    overtime). Basketball: a player ESPN lists as did-not-play voids (every
    book voids a non-participant); one not in the box at all is unsettled.
    Football: ESPN only lists players who recorded a stat, so a player
    missing from it could be inactive (void) or active with nothing
    (Under wins) -- unsettled. Anytime touchdowns = rushing + receiving +
    kick/punt return + max(defensive, interception-return) touchdowns.
    Period player props (h1_, q1_) and longest pass have no box-score
    source: unsettled.

P/L is per 1-unit stake at the price first seen +EV, net of the book's fee
(open_net, the price EV was computed on): won = open_net - 1, lost = -1,
push/void = 0.

Each bet also carries `rises`: its running maximum EV over time, [[ts,
price, net, fair, ev, x], ...] (see bet_rises). The page's "Bet at EV >= T"
filter bets each one at the first entry with ev >= T -- the moment it first
reached T, not its open (user's call, 2026-11-05: a bet opening at +2% and
later reaching +3.2% is taken at +3.2%; one opening at +4% is taken at +4%).

And `path` (since 2026-11-06, see bet_path): every reading of the bet's
price / fair / EV / stakeable depth the history kept, which the archive
page's backtest controls replay in the browser (bet window before kickoff,
minimum liquidity, odds range, reaction delay, ...). It supersedes `rises`
on the page (the rises are in it).
"""
from __future__ import annotations

import gzip
import json
import logging
import re
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta, timezone
from pathlib import Path

from functools import lru_cache

import requests

from . import us_teams
from .ev import KELLY_BANKROLL
from .ev_history import TRACE_EV
from .text_normalize import names_match, normalize_text

_log = logging.getLogger(__name__)

ESPN = "https://site.api.espn.com/apis/site/v2/sports"
LEAGUE_PATH = {
    "nba": "basketball/nba",
    "nfl": "football/nfl",
    "ncaab": "basketball/mens-college-basketball",
    "ncaaf": "football/college-football",
}
# Scoreboard queries per sport (ESPN's default college board is only the
# featured games): D1 men's basketball = group 50; FBS = 80, FCS = 81.
SCOREBOARD_QUERIES = {
    "nba": [{}],
    "nfl": [{}],
    "ncaab": [{"groups": 50, "limit": 1000}],
    "ncaaf": [{"groups": 80, "limit": 1000}, {"groups": 81, "limit": 1000}],
}
REGULATION_PERIODS = {"nba": 4, "nfl": 4, "ncaaf": 4, "ncaab": 2}
# How far a book's start time can sit from ESPN's for the same game: NCAAF
# books stamp TBA kickoffs with placeholders up to a day out (CLAUDE.md).
START_TOLERANCE = {"ncaaf": 36 * 3600}
DEFAULT_START_TOLERANCE = 6 * 3600
# Don't look for a result before the game can plausibly be over.
MIN_GAME_SECONDS = {"nba": 2.25 * 3600, "ncaab": 2 * 3600, "nfl": 3 * 3600, "ncaaf": 3.25 * 3600}
GIVE_UP_SECONDS = 5 * 86400
RETRY_SECONDS = 15 * 60
LOOP_SECONDS = 120

FINAL, VOID_STATUSES = "final", ("postponed", "canceled", "cancelled", "forfeit")


# ---------------------------------------------------------------------------
# ESPN parsing (pure)
# ---------------------------------------------------------------------------

def _num(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _status(event: dict) -> str:
    t = ((event.get("status") or {}).get("type")) or {}
    name = (t.get("name") or "").upper()
    if t.get("completed") and "FINAL" in name:
        return FINAL
    for s in VOID_STATUSES:
        if s.upper() in name:
            return s
    return (t.get("state") or "pre").lower()


def parse_scoreboard_event(sport: str, event: dict) -> dict | None:
    """One ESPN scoreboard event -> our result dict (no players yet), or None
    if a side doesn't resolve to a canonical team (non-D1 opponents)."""
    comp = (event.get("competitions") or [{}])[0]
    sides = {}
    for c in comp.get("competitors") or []:
        team = c.get("team") or {}
        code = None
        for name in (team.get("displayName"), f"{team.get('location', '')} {team.get('name', '')}".strip()):
            if name and (code := us_teams.resolve(sport, name)):
                break
        if code is None:
            return None
        sides[c.get("homeAway")] = {
            "code": code,
            "name": team.get("displayName") or code,
            "score": _num(c.get("score")),
            "periods": [_num(ls.get("value")) or 0.0 for ls in c.get("linescores") or []],
        }
    if set(sides) != {"home", "away"} or sides["home"]["code"] == sides["away"]["code"]:
        return None
    try:
        start = datetime.fromisoformat(event["date"].replace("Z", "+00:00")).timestamp()
    except (KeyError, ValueError):
        start = None
    h, a = sides["home"], sides["away"]
    return {
        "espn_id": str(event.get("id")),
        "sport": sport,
        "match_key": f"{sport}|" + "|".join(sorted((h["code"], a["code"]))),
        "start_ts": start,
        "status": _status(event),
        "home": h["code"], "away": a["code"],
        "home_name": h["name"], "away_name": a["name"],
        "home_score": h["score"], "away_score": a["score"],
        "periods": {h["code"]: h["periods"], a["code"]: a["periods"]},
        "players": None,
    }


def _split_pair(v: str, sep: str) -> tuple[float | None, float | None]:
    a, _, b = str(v).partition(sep)
    return _num(a), _num(b)


def _basketball_stats(keys: list[str], vals: list[str]) -> dict:
    raw = dict(zip(keys, vals))
    out = {k: _num(raw.get(k)) for k in ("points", "rebounds", "assists", "steals", "blocks")}
    out["threes"] = _split_pair(raw.get("threePointFieldGoalsMade-threePointFieldGoalsAttempted", ""), "-")[0]
    return {k: v for k, v in out.items() if v is not None}


# (ESPN category, ESPN key) -> our stat; "a/b" keys are split.
_FOOTBALL_KEYS = {
    ("passing", "passingYards"): "pass_yards",
    ("passing", "passingTouchdowns"): "pass_tds",
    ("passing", "interceptions"): "interceptions",
    ("rushing", "rushingAttempts"): "rush_attempts",
    ("rushing", "rushingYards"): "rush_yards",
    ("rushing", "rushingTouchdowns"): "_rush_td",
    ("rushing", "longRushing"): "longest_rush",
    ("receiving", "receptions"): "receptions",
    ("receiving", "receivingYards"): "rec_yards",
    ("receiving", "receivingTouchdowns"): "_rec_td",
    ("receiving", "longReception"): "longest_reception",
    ("interceptions", "interceptionTouchdowns"): "_int_td",
    ("kickReturns", "kickReturnTouchdowns"): "_kr_td",
    ("puntReturns", "puntReturnTouchdowns"): "_pr_td",
    ("defensive", "defensiveTouchdowns"): "_def_td",
}


def parse_box(sport: str, summary: dict) -> dict:
    """ESPN summary -> {athlete id: {name, team, played, stats}}."""
    football = sport in ("nfl", "ncaaf")
    players: dict[str, dict] = {}
    for team_box in (summary.get("boxscore") or {}).get("players") or []:
        team = team_box.get("team") or {}
        code = us_teams.resolve(sport, team.get("displayName") or "") or team.get("abbreviation")
        for cat in team_box.get("statistics") or []:
            keys = cat.get("keys") or []
            for a in cat.get("athletes") or []:
                ath = a.get("athlete") or {}
                pid = str(ath.get("id") or ath.get("displayName"))
                p = players.setdefault(pid, {"name": ath.get("displayName") or "", "team": code, "played": False, "stats": {}})
                vals = a.get("stats") or []
                if football:
                    p["played"] = True
                    for k, v in zip(keys, vals):
                        if k == "completions/passingAttempts":
                            p["stats"]["pass_completions"], p["stats"]["pass_attempts"] = _split_pair(v, "/")
                        elif (stat := _FOOTBALL_KEYS.get((cat.get("name"), k))) and (n := _num(v)) is not None:
                            p["stats"][stat] = n
                else:
                    minutes = _num(dict(zip(keys, vals)).get("minutes"))
                    p["played"] = bool(vals) and not a.get("didNotPlay") and (minutes is None or minutes > 0)
                    if vals:
                        p["stats"].update(_basketball_stats(keys, vals))
    # Inactive players aren't in the box at all; ESPN's injury report names
    # the ones ruled out, which is what makes a missing player a void rather
    # than an unknown.
    in_box = {_norm_player(p["name"]) for p in players.values()}
    for team_inj in summary.get("injuries") or []:
        team = team_inj.get("team") or {}
        code = us_teams.resolve(sport, team.get("displayName") or "") or team.get("abbreviation")
        for inj in team_inj.get("injuries") or []:
            ath = inj.get("athlete") or {}
            name = ath.get("displayName") or ""
            if not name or _norm_player(name) in in_box:
                continue
            players[f"inj:{ath.get('id') or name}"] = {
                "name": name, "team": code, "played": False, "stats": {},
                "inactive": inj.get("status") or "injury report",
            }
    for p in players.values():
        s = p["stats"]
        if "inactive" in p:
            continue
        if football:
            s["touchdowns"] = (
                s.pop("_rush_td", 0) + s.pop("_rec_td", 0) + s.pop("_kr_td", 0) + s.pop("_pr_td", 0)
                + max(s.pop("_def_td", 0), s.pop("_int_td", 0))
            )
            if "rush_yards" in s or "rec_yards" in s:
                s["rush_rec_yards"] = s.get("rush_yards", 0) + s.get("rec_yards", 0)
            if "pass_yards" in s or "rush_yards" in s:
                s["pass_rush_yards"] = s.get("pass_yards", 0) + s.get("rush_yards", 0)
            for k in ("pass_completions", "pass_attempts"):
                if s.get(k) is None:
                    s.pop(k, None)
        elif {"points", "rebounds", "assists"} <= s.keys():
            pts, reb, ast = s["points"], s["rebounds"], s["assists"]
            s.update(pra=pts + reb + ast, pts_reb=pts + reb, pts_ast=pts + ast, reb_ast=reb + ast)
            tens = sum(1 for k in ("points", "rebounds", "assists", "steals", "blocks") if s.get(k, 0) >= 10)
            s["double_double"] = float(tens >= 2)
            s["triple_double"] = float(tens >= 3)
    return players


# ---------------------------------------------------------------------------
# Settlement (pure)
# ---------------------------------------------------------------------------

_OU_RE = re.compile(r"^(?P<subject>.*?)\s*\b(?P<side>Over|Under)\s+(?P<line>\d+(?:\.\d+)?)\s*$", re.IGNORECASE)
_HANDICAP_RE = re.compile(r"^(?P<subject>.+?)\s+\(?(?P<line>[+-]?\d+(?:\.\d+)?)\)?\s*$")
_SUFFIX_TOKENS = {"jr", "sr", "ii", "iii", "iv", "v"}

PLAYER_STATS = {
    "points", "rebounds", "assists", "threes", "pra", "pts_reb", "pts_ast", "reb_ast", "steals", "blocks",
    "double_double", "triple_double",
    "touchdowns", "pass_yards", "pass_tds", "pass_completions", "pass_attempts", "interceptions",
    "rush_yards", "rush_attempts", "rec_yards", "receptions", "rush_rec_yards", "pass_rush_yards",
    "longest_reception", "longest_rush",
}
_STAT_LABEL = {
    "points": "pts", "rebounds": "reb", "assists": "ast", "threes": "3PM", "pra": "PRA", "pts_reb": "P+R",
    "pts_ast": "P+A", "reb_ast": "R+A", "steals": "stl", "blocks": "blk", "touchdowns": "TD",
    "pass_yards": "pass yds", "pass_tds": "pass TD", "pass_completions": "comp", "pass_attempts": "att",
    "interceptions": "INT", "rush_yards": "rush yds", "rush_attempts": "rush att", "rec_yards": "rec yds",
    "receptions": "rec", "rush_rec_yards": "rush+rec yds", "pass_rush_yards": "pass+rush yds",
    "longest_reception": "long rec", "longest_rush": "long rush",
}


def _suffix(sport: str, align_key: str) -> str:
    return align_key[len(sport) + 1:] if align_key.startswith(sport + "_") else align_key


def _cmp(actual: float, side: str, line: float) -> str:
    if actual == line:
        return "push"
    return "won" if (actual > line) == (side.lower() == "over") else "lost"


def _period_points(sport: str, result: dict, code: str, period: str) -> float | None:
    """Points `code` scored in `period` ('' = full game incl. OT, 'h1', 'h2'
    incl. OT, 'q1'..'q4' regulation quarters)."""
    pts = (result.get("periods") or {}).get(code) or []
    reg = REGULATION_PERIODS[sport]
    if period == "":
        if code == result.get("home") and result.get("home_score") is not None:
            return result["home_score"]
        if code == result.get("away") and result.get("away_score") is not None:
            return result["away_score"]
        return sum(pts) if len(pts) >= reg else None
    if len(pts) < reg:
        return None
    if period == "h1":
        return sum(pts[: reg // 2])
    if period == "h2":
        return sum(pts[reg // 2:])
    if period.startswith("q") and reg == 4:
        return pts[int(period[1]) - 1]
    return None


def _team(sport: str, result: dict, label: str) -> str | None:
    code = us_teams.resolve(sport, label.strip())
    return code if code in (result.get("home"), result.get("away")) else None


def _other(result: dict, code: str) -> str:
    return result["away"] if code == result["home"] else result["home"]


_GAME_PERIOD_RE = re.compile(r"^(?:(?P<p>h1|h2|q[1-4])_)?(?P<m>line|total_points|team_total_points|moneyline)$")


@lru_cache(maxsize=65536)
def _norm_player(name: str) -> str:
    return " ".join(t for t in normalize_text(name).split() if t not in _SUFFIX_TOKENS)


def _player_index(players: dict) -> dict[str, list[dict]]:
    # Built once per parsed box (the archive keeps parsed results cached), so
    # a game's hundred props don't each re-normalise every name in the box.
    idx = players.get("__idx__") if isinstance(players.get("__idx__"), dict) else None
    if idx is None:
        idx = {}
        for k, p in players.items():
            if k != "__idx__":
                idx.setdefault(_norm_player(p["name"]), []).append(p)
        players["__idx__"] = idx
    return idx


def find_player(players: dict, name: str) -> dict | None:
    exact = _player_index(players).get(_norm_player(name), [])
    if len(exact) == 1:
        return exact[0]
    if exact:
        return None
    loose = [p for k, p in players.items() if k != "__idx__" and names_match(p["name"], name)]
    return loose[0] if len(loose) == 1 else None


def settle(sport: str, align_key: str, outcome: str, result: dict | None) -> dict:
    """{'status': won|lost|push|void|pending|unsettled, 'actual': text, 'why': text}."""
    if result is None:
        return {"status": "pending", "actual": "", "why": "no result yet"}
    status = result.get("status")
    if status in VOID_STATUSES:
        return {"status": "void", "actual": status, "why": f"game {status}"}
    if status != FINAL:
        return {"status": "pending", "actual": "", "why": f"game {status}"}
    suffix = _suffix(sport, align_key)

    if suffix.startswith("player_"):
        stat = suffix[len("player_"):]
        if stat not in PLAYER_STATS:
            return {"status": "unsettled", "actual": "", "why": "no box-score source for this market"}
        m = _OU_RE.match(outcome)
        if not m or not m["subject"]:
            return {"status": "unsettled", "actual": "", "why": "outcome not read"}
        players = result.get("players")
        if players is None:
            return {"status": "pending", "actual": "", "why": "box score not fetched yet"}
        p = find_player(players, m["subject"])
        if p is None:
            return {"status": "unsettled", "actual": "", "why": f"{m['subject']} not in the box score"}
        if not p["played"]:
            if "inactive" in p:
                return {"status": "void", "actual": "inactive", "why": f"not in the box score; injury report: {p['inactive']}"}
            return {"status": "void", "actual": "DNP", "why": "did not play"}
        actual = p["stats"].get(stat)
        if actual is None:
            if sport in ("nfl", "ncaaf") and stat != "longest_reception" and stat != "longest_rush":
                actual = 0.0  # in the box (so active) but no line for this stat
            else:
                return {"status": "unsettled", "actual": "", "why": "stat missing"}
        if stat in ("double_double", "triple_double"):
            shown = "yes" if actual else "no"
        else:
            shown = f"{actual:g} {_STAT_LABEL.get(stat, stat)}"
        return {"status": _cmp(actual, m["side"], float(m["line"])), "actual": shown, "why": ""}

    def score_text(period: str) -> str:
        h = _period_points(sport, result, result["home"], period)
        a = _period_points(sport, result, result["away"], period)
        return f"{result['away']} {a:g}-{h:g} {result['home']}" if h is not None and a is not None else ""

    if suffix == "match_winner" or align_key == "match_winner":
        suffix = "moneyline"
    if suffix == "total_odd_even":
        h, a = (_period_points(sport, result, c, "") for c in (result["home"], result["away"]))
        side = outcome.strip().lower()
        if h is None or a is None or side not in ("odd", "even"):
            return {"status": "unsettled", "actual": "", "why": "outcome not read"}
        total = h + a
        return {"status": "won" if (total % 2 == 1) == (side == "odd") else "lost", "actual": f"total {total:g}", "why": ""}
    if suffix == "overtime":
        pts = (result.get("periods") or {}).get(result["home"]) or []
        ot = len(pts) > REGULATION_PERIODS[sport]
        side = outcome.strip().lower()
        if side not in ("yes", "no"):
            return {"status": "unsettled", "actual": "", "why": "outcome not read"}
        return {"status": "won" if ot == (side == "yes") else "lost", "actual": "OT" if ot else "no OT", "why": ""}

    m = _GAME_PERIOD_RE.match(suffix)
    if not m:
        return {"status": "unsettled", "actual": "", "why": "market not settled by the archive"}
    period, kind = m["p"] or "", m["m"]
    shown = score_text(period)
    if not shown:
        return {"status": "unsettled", "actual": "", "why": "period scores missing"}
    if kind == "moneyline":
        code = _team(sport, result, outcome)
        if code is None:
            return {"status": "unsettled", "actual": shown, "why": "team not read"}
        mine = _period_points(sport, result, code, period)
        theirs = _period_points(sport, result, _other(result, code), period)
        st = "push" if mine == theirs else "won" if mine > theirs else "lost"
        return {"status": st, "actual": shown, "why": ""}
    if kind == "total_points":
        ou = _OU_RE.match(outcome)
        if not ou or ou["subject"]:
            return {"status": "unsettled", "actual": shown, "why": "outcome not read"}
        total = _period_points(sport, result, result["home"], period) + _period_points(sport, result, result["away"], period)
        return {"status": _cmp(total, ou["side"], float(ou["line"])), "actual": f"{shown} (total {total:g})", "why": ""}
    if kind == "team_total_points":
        ou = _OU_RE.match(outcome)
        code = _team(sport, result, ou["subject"]) if ou and ou["subject"] else None
        if code is None:
            return {"status": "unsettled", "actual": shown, "why": "team not read"}
        pts = _period_points(sport, result, code, period)
        return {"status": _cmp(pts, ou["side"], float(ou["line"])), "actual": f"{code} {pts:g}", "why": ""}
    # line
    hm = _HANDICAP_RE.match(outcome)
    code = _team(sport, result, hm["subject"]) if hm else None
    if code is None:
        return {"status": "unsettled", "actual": shown, "why": "team not read"}
    margin = _period_points(sport, result, code, period) - _period_points(sport, result, _other(result, code), period)
    adj = margin + float(hm["line"])
    st = "push" if adj == 0 else "won" if adj > 0 else "lost"
    return {"status": st, "actual": f"{shown} ({code} {margin:+g})", "why": ""}


def pnl(status: str, net_price: float | None) -> float | None:
    if status == "won" and net_price:
        return net_price - 1.0
    if status == "lost":
        return -1.0
    if status in ("push", "void"):
        return 0.0
    return None


# ---------------------------------------------------------------------------
# Storage
#
# Everything the archive reads lives in its own small database next to the
# history (ev_archive.sqlite3), never in ev_history.sqlite3 itself. Caught
# live 2026-11-05: reading a week of spells out of the 1.2GB history on the
# HDD is one random seek per row (a game's spells are written over days,
# interleaved with the ticks), so each archive build took minutes, stalled
# every other reader, and pinned the WAL (it grew to 837MB). A game's spells
# never change after kickoff, so each game is MATERIALISED once, a few
# minutes after it starts: its spells collapsed into bets and written
# together (contiguous pages), and the page reads only that.
# ---------------------------------------------------------------------------

_ARCHIVE_SCHEMA = """
CREATE TABLE IF NOT EXISTS results (
    espn_id TEXT PRIMARY KEY,
    sport TEXT NOT NULL,
    match_key TEXT NOT NULL,
    start_ts REAL,
    status TEXT NOT NULL,
    home TEXT, away TEXT,
    home_name TEXT, away_name TEXT,
    home_score INTEGER, away_score INTEGER,
    periods TEXT,
    players TEXT,
    fetched_ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS results_key ON results(sport, match_key);
CREATE TABLE IF NOT EXISTS games (
    id INTEGER PRIMARY KEY,
    sport TEXT NOT NULL,
    match_key TEXT NOT NULL,
    match TEXT NOT NULL,
    start_ts REAL NOT NULL,
    start_lo REAL NOT NULL,
    start_hi REAL NOT NULL,
    built_ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS games_start ON games(start_ts);
CREATE INDEX IF NOT EXISTS games_key ON games(sport, match_key);
CREATE TABLE IF NOT EXISTS bets (
    game_id INTEGER NOT NULL,
    align_key TEXT NOT NULL, market TEXT NOT NULL, outcome TEXT NOT NULL, bookie TEXT NOT NULL, url TEXT,
    first_ts REAL, spells INTEGER, ev_seconds REAL,
    open_price REAL, open_net REAL, open_fair REAL, open_ev REAL,
    peak_ev REAL, peak_price REAL, traced INTEGER,
    close_price REAL, close_fair REAL,
    spell_id INTEGER, trace_id INTEGER, open_depth TEXT, open_opp TEXT, iv TEXT, rises TEXT, path TEXT
);
CREATE INDEX IF NOT EXISTS bets_game ON bets(game_id);
"""
# On the history DB: a COVERING index, so finding which games have started
# reads only index pages, never the scattered spell rows.
_HISTORY_INDEX = "CREATE INDEX IF NOT EXISTS spells_start_key ON spells(start_ts, sport, match_key)"
# The first version of this module (2026-11-05) put these in the history DB.
_HISTORY_CLEANUP = ("DROP INDEX IF EXISTS spells_start", "DROP TABLE IF EXISTS results")
_BET_COLS = (
    "align_key", "market", "outcome", "bookie", "url", "first_ts", "spells", "ev_seconds", "open_price",
    "open_net", "open_fair", "open_ev", "peak_ev", "peak_price", "traced", "close_price", "close_fair",
    "spell_id", "trace_id", "open_depth", "open_opp", "iv", "rises", "path",
)
# Bets columns added after the first archive: their absence means every game
# is materialised again (the archive is derived; results are kept).
_LATER_BET_COLS = {  # all 2026-11-05
    "spell_id": "INTEGER", "trace_id": "INTEGER", "open_depth": "TEXT",
    # open_opp: the first spell's complement prices (exact arb check);
    # iv: [[opened, ended, open_net], ...] per spell: when each stretch was
    # +EV (the page flags an entry inside an untraced one as approximate).
    "open_opp": "TEXT", "iv": "TEXT",
    # rises: the bet's running-max EV series (bet_rises).
    "rises": "TEXT",
    # path: every reading the backtest replays (bet_path; 2026-11-06).
    "path": "TEXT",
}
# A game is materialised once every spell of it has started this long ago
# (closing values freeze at kickoff; the recorder stops touching it then).
SETTLE_MARGIN = 300.0


def archive_db_path(history_path: Path | str) -> Path:
    return Path(history_path).with_name("ev_archive.sqlite3")


def _connect(path: Path, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        conn = sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True, timeout=10, check_same_thread=False)
    else:
        conn = sqlite3.connect(path, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def ensure_archive_schema(path: Path) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = _connect(path)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(_ARCHIVE_SCHEMA)
        have = {r[1] for r in conn.execute("PRAGMA table_info(bets)")}
        missing = [c for c in _LATER_BET_COLS if c not in have]
        if missing:
            with conn:
                for c in missing:
                    conn.execute(f"ALTER TABLE bets ADD COLUMN {c} {_LATER_BET_COLS[c]}")
                # Rebuild from the history so old games get the new columns too.
                conn.execute("DELETE FROM bets")
                conn.execute("DELETE FROM games")
    finally:
        conn.close()


def ensure_history_index(history_path: Path) -> None:
    conn = _connect(history_path)
    try:
        for sql in (*_HISTORY_CLEANUP, _HISTORY_INDEX):
            conn.execute(sql)
        conn.commit()
    finally:
        conn.close()


def store_result(conn: sqlite3.Connection, r: dict, now: float) -> None:
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO results (espn_id, sport, match_key, start_ts, status, home, away, home_name,"
            " away_name, home_score, away_score, periods, players, fetched_ts)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                r["espn_id"], r["sport"], r["match_key"], r["start_ts"], r["status"], r["home"], r["away"],
                r["home_name"], r["away_name"], r["home_score"], r["away_score"], json.dumps(r["periods"]),
                json.dumps(r["players"]) if r.get("players") is not None else None, now,
            ),
        )


def _row_to_result(row: sqlite3.Row) -> dict:
    d = dict(row)
    d["periods"] = json.loads(d["periods"] or "{}")
    d["players"] = json.loads(d["players"]) if d.get("players") else None
    return d


def _tol(sport: str) -> float:
    return START_TOLERANCE.get(sport, DEFAULT_START_TOLERANCE)


def nearest_result(results: list[dict], sport: str, start_ts: float | None) -> dict | None:
    tol = _tol(sport)
    best = None
    for r in results:
        if start_ts is None or r["start_ts"] is None:
            continue
        gap = abs(r["start_ts"] - start_ts)
        if gap <= tol and (best is None or gap < best[0]):
            best = (gap, r)
    return best[1] if best else None


# -- materialising games -----------------------------------------------------

_SPELL_COLS = (
    "id, open_depth, open_opp, match, start_ts, align_key, market, outcome, bookie, url, opened_ts, last_ts, closed_ts,"
    " open_price, open_net, open_fair, open_ev, peak_ev, peak_price, peak_fair, peak_ts, trace_ts, close_price,"
    " close_fair, rises"
)


_SPELL_JSON = ", ".join(f"'{c.strip()}', {c.strip()}" for c in _SPELL_COLS.split(","))


# A rise that is only an approximation for every threshold (x, see bet_rises).
APPROX_ALWAYS = 9.0


def bet_rises(spells: list, ticks: dict | None = None) -> list[list]:
    """One bet's spells (by opened_ts) -> its running maximum EV over time:
    [[ts, price, net, fair, ev, x], ...], each entry's EV above every earlier
    one. Under "bet at the first moment EV >= T" the bet is placed at the
    first entry with ev >= T: that reading was necessarily a new maximum.

    `x` says how far that is exact: None = exact for any T; a number = exact
    only for T >= x (below it the real crossing came earlier, unrecorded, at
    a price we don't have; the entry is the earliest reading we do have).
    Spells since 2026-11-05 record every rise (`spells.rises`): exact. Older
    ones are rebuilt from what they kept: each spell's open (exact -- EV was
    <= 0 before it), the ticks of the first traced spell (`ticks`: spell id
    -> its own running max as [ts, price, net, fair, ev]), which follow
    every change from the moment it first hit TRACE_EV (so exact from
    TRACE_EV up), and every spell's peak (APPROX_ALWAYS: somewhere between
    open and peak it crossed, we don't know where; for a traced spell the
    ticks normally hold the peak already, but a fair move under FAIR_EPS
    doesn't tick, so its peak can sit between two ticks)."""
    pts: list[tuple] = []
    trace0 = next((s for s in spells if s.get("trace_ts") is not None), None)
    legacy_trace = trace0 is not None and not trace0.get("rises")
    for s in spells:
        if s.get("rises"):
            pts.extend((*e[:5], None) for e in json.loads(s["rises"]))
            continue
        if s["open_ev"] is not None and s["open_net"]:
            pts.append((s["opened_ts"], s["open_price"], s["open_net"], s["open_fair"], s["open_ev"], None))
        if (s["peak_ev"] is not None and s.get("peak_fair")
                and s["open_ev"] is not None and s["peak_ev"] > s["open_ev"]):
            pts.append((s.get("peak_ts") or s["opened_ts"], s["peak_price"], (1.0 + s["peak_ev"]) / s["peak_fair"],
                        s["peak_fair"], s["peak_ev"], APPROX_ALWAYS))
    if legacy_trace:
        gap = trace0["open_ev"] is None or trace0["open_ev"] < TRACE_EV
        for i, t in enumerate((ticks or {}).get(trace0["id"], ())):
            pts.append((*t[:5], TRACE_EV if i == 0 and gap else None))
    # A tie in time: the most exact reading first. A stored peak is the same
    # reading as the tick taken that cycle, so it only counts above the
    # running max by more than float noise.
    pts.sort(key=lambda p: (p[0], p[5] or 0.0))
    out: list[tuple] = []
    for p in pts:
        if p[4] is None or p[2] is None or p[3] is None:
            continue
        if not out or p[4] > out[-1][4] + (1e-9 if p[5] == APPROX_ALWAYS else 0.0):
            out.append(p)
    return [[round(p[0]), *(round(v, 5) for v in p[1:5]), p[5]] for p in out]


# A path reading's kind (its last element): STATE = a traced tick, the
# book's price/fair as they stood from this moment until the next reading
# (exact). Otherwise a POINT reading, true at that instant only (a spell's
# open, a new running max before the bet was traced): 0 = exact for any
# threshold, x > 0 = only for thresholds >= x (bet_rises' x).
PATH_STATE = -1


def _liq(d: dict | None, price: float | None) -> float | None:
    """Dollars stakeable at `price` from one book's recorded depth ({"l":
    [[odds, $], ...] best first, "max": declared max stake}, see
    ev.row_depth): the ladder's levels at that price or better (its top
    normally IS the price), else its top level; a declared max (Pinnacle)
    where there's no ladder. None = the book reports no liquidity."""
    if not d or not price:
        return None
    lv = d.get("l")
    if lv:
        at = sum(st for o, st in lv if o >= price * 0.995)
        v = at if at > 0 else lv[0][1]
    elif d.get("max"):
        v = d["max"]
    else:
        return None
    return round(v) if v >= 10 else round(v, 1)


def bet_path(spells: list, bookie: str, rises: list, trace: list | None) -> list[list]:
    """One bet's readings in time order: [[ts, price, fair, ev, liq, kind],
    ...] (net odds = (1 + ev) / fair; liq = _liq, dollars; kind see
    PATH_STATE). Before the bet was first traced (its EV first reached
    TRACE_EV) only point readings exist -- each spell's open (with its
    recorded depth) and every new running max (`rises`) -- since nothing
    else of an untraced spell is kept. From then on the trace's ticks give
    the full state until kickoff (`trace`: [[ts, price, net, fair, ev,
    depth JSON | None = unchanged], ...] of the first traced spell, which
    follows the (match, market, outcome, book) across later spells too).
    A tick that isn't +EV (or the book pulled it) is kept only as the end
    marker of a +EV stretch ([ts, None, None, None, None, STATE]); one
    that changes nothing a rule reads is dropped.

    So "the first moment within N hours of kickoff with EV >= T and depth
    >= $D" is exact for T >= TRACE_EV (a bet can't reach TRACE_EV before
    it's traced), and for lower T wherever the moment is a recorded point."""
    trace0 = next((s for s in spells if s.get("trace_ts") is not None), None)
    cut = trace0["trace_ts"] if trace0 is not None and trace else float("inf")
    pts: list[list] = []
    seen: set[tuple] = set()
    for s in spells:
        if s["opened_ts"] >= cut or s["open_ev"] is None or not s["open_fair"] or not s["open_price"]:
            continue
        d = s.get("open_depth")
        d = json.loads(d) if isinstance(d, str) else d
        pts.append([s["opened_ts"], s["open_price"], s["open_fair"], s["open_ev"],
                    _liq((d or {}).get(bookie), s["open_price"]), 0])
        seen.add((round(s["opened_ts"]), round(s["open_ev"], 5)))
    for ts, price, _net, fair, ev, x in rises:
        if ts >= cut or (round(ts), round(ev, 5)) in seen:
            continue
        pts.append([ts, price, fair, ev, None, x or 0])
    depth = None
    prev_pos = False
    last = None
    for ts, price, _net, fair, ev, dj in sorted(trace or (), key=lambda t: t[0]):
        if dj:
            depth = json.loads(dj)
        pos = bool(price) and bool(fair) and ev is not None and ev > 0
        if not pos and not prev_pos:
            continue
        if pos:
            rec = [ts, round(price, 4), round(fair, 5), round(ev, 5),
                   _liq((depth or {}).get(bookie), price), PATH_STATE]
        else:
            rec = [ts, None, None, None, None, PATH_STATE]
        if rec[1:5] == last:
            continue
        last = rec[1:5]
        pts.append(rec)
        prev_pos = pos
    pts.sort(key=lambda p: p[0])
    return [[round(p[0]), *(None if v is None else round(v, 5) for v in p[1:4]), p[4], p[5]] for p in pts]


def _running_max(trace: list) -> list:
    """A trace's ticks -> its running-max ones [[ts, price, net, fair, ev]]
    (bet_rises' input for a spell from before spells.rises)."""
    out, best = [], None
    for ts, price, net, fair, ev, _d in sorted(trace, key=lambda t: t[0]):
        if ev is None or price is None or net is None or fair is None:
            continue
        if best is None or ev > best:
            best = ev
            out.append([ts, price, net, fair, ev])
    return out


def trace_ticks(hist: sqlite3.Connection, spells: list) -> dict[int, list]:
    """Every tick of each bet's FIRST traced spell (the one bet_path reads),
    {spell id: [[ts, price, net, fair, ev, depth], ...]}. One statement
    (json_group_array), per the GIL note in materialize."""
    first: dict[tuple, int] = {}
    for s in spells:
        if s.get("trace_ts") is not None:
            first.setdefault((s["align_key"], s["outcome"], s["bookie"]), s["id"])
    ids = list(first.values())
    if not ids:
        return {}
    (blob,) = hist.execute(
        "SELECT json_group_array(json_array(spell_id, ts, price, net, fair, ev, depth)) FROM ticks"
        f" WHERE spell_id IN ({','.join('?' * len(ids))})", ids,
    ).fetchone()
    out: dict[int, list] = {}
    for sid, *t in json.loads(blob or "[]"):
        out.setdefault(sid, []).append(t)
    return out


def aggregate_bets(spells: Iterable, ticks: dict | None = None, trace: dict | None = None) -> list[dict]:
    """One game's spells (ordered by opened_ts) -> one bet per (market,
    outcome, book): open price/fair/EV from the first spell, peak the best of
    any, closing values from the traced one(s) (all spells of one bet trace
    the same closing line), `rises` from bet_rises (`ticks` as there; when
    None, derived from `trace`), `path` from bet_path (`trace` = trace_ticks)."""
    trace = trace or {}
    if ticks is None:
        ticks = {sid: _running_max(t) for sid, t in trace.items()}
    bets: dict[tuple, dict] = {}
    of_bet: dict[tuple, list] = {}
    for s in spells:
        ident = (s["align_key"], s["outcome"], s["bookie"])
        of_bet.setdefault(ident, []).append(s)
        b = bets.get(ident)
        if b is None:
            b = bets[ident] = {
                "align_key": s["align_key"], "market": s["market"], "outcome": s["outcome"], "bookie": s["bookie"],
                "url": s["url"], "first_ts": s["opened_ts"], "spells": 0, "ev_seconds": 0.0,
                "open_price": s["open_price"], "open_net": s["open_net"], "open_fair": s["open_fair"],
                "open_ev": s["open_ev"], "peak_ev": s["peak_ev"], "peak_price": s["peak_price"],
                "traced": 0, "close_price": None, "close_fair": None,
                # The first spell (the bet as first seen) and the first traced
                # one (its ticks): the archive click-through reads both.
                "spell_id": s["id"], "trace_id": None, "open_depth": s["open_depth"],
                "open_opp": s["open_opp"], "iv": [],
            }
        b["spells"] += 1
        b["iv"].append([s["opened_ts"], s["closed_ts"] or s["last_ts"], s["open_net"]])
        b["ev_seconds"] += max(0.0, (s["closed_ts"] or s["last_ts"]) - s["opened_ts"])
        if s["peak_ev"] is not None and (b["peak_ev"] is None or s["peak_ev"] > b["peak_ev"]):
            b["peak_ev"], b["peak_price"] = s["peak_ev"], s["peak_price"]
        if s["trace_ts"] is not None:
            b["traced"] = 1
            if b["trace_id"] is None:
                b["trace_id"] = s["id"]
        if s["close_price"] is not None:
            b["close_price"] = s["close_price"]
        if s["close_fair"] is not None:
            b["close_fair"] = s["close_fair"]
    for ident, b in bets.items():
        b["iv"] = json.dumps(b["iv"], separators=(",", ":"))
        rises = bet_rises(of_bet[ident], ticks)
        b["rises"] = json.dumps(rises, separators=(",", ":"))
        b["path"] = json.dumps(bet_path(of_bet[ident], b["bookie"], rises, trace.get(b["trace_id"])),
                               separators=(",", ":"))
    return list(bets.values())


def _clusters(starts: list[float], tol: float) -> list[tuple[float, float]]:
    """Start stamps of one fixture key -> (lo, hi) per real game: books'
    stamps for one game sit within `tol`; the same teams again are days
    apart."""
    out: list[list[float]] = []
    for t in sorted(starts):
        if out and t - out[-1][1] <= tol:
            out[-1][1] = t
        else:
            out.append([t, t])
    return [(lo, hi) for lo, hi in out]


def materialize(hist: sqlite3.Connection, arch: sqlite3.Connection, now: float,
                stop: threading.Event | None = None) -> int:
    """Materialise every started game not yet in the archive. Returns how
    many games were written."""
    cutoff = now - SETTLE_MARGIN
    have: dict[tuple, list[tuple[float, float]]] = {}
    for r in arch.execute("SELECT sport, match_key, start_lo, start_hi FROM games"):
        have.setdefault((r["sport"], r["match_key"]), []).append((r["start_lo"], r["start_hi"]))
    # Everything on the first run (backfill), then only the last few days.
    since = now - 4 * 86400 if have else 0.0
    cands: dict[tuple, list[float]] = {}
    for r in hist.execute(
        "SELECT DISTINCT sport, match_key, start_ts FROM spells INDEXED BY spells_start_key"
        " WHERE start_ts > ? AND start_ts <= ?", (since, cutoff),
    ):
        cands.setdefault((r["sport"], r["match_key"]), []).append(r["start_ts"])
    # A history the recorder hasn't upgraded yet has no `rises` (added
    # 2026-11-05): read it as NULL, i.e. every spell legacy.
    spell_cols = _SPELL_COLS
    if "rises" not in {r[1] for r in hist.execute("PRAGMA table_info(spells)")}:
        spell_cols = spell_cols.replace(" rises", " NULL AS rises")
    built = 0
    for (sport, key), starts in cands.items():
        tol = _tol(sport)
        for lo, hi in _clusters(starts, tol):
            if any(lo <= h + tol and hi >= l - tol for l, h in have.get((sport, key), [])):
                continue
            if stop is not None and stop.is_set():
                return built
            # Every spell of this game, by its fixture key (spells_match index).
            # One JSON row back, not one row per spell: sqlite3 releases the
            # GIL on every row step and in the server each step waits to win
            # it back (a 357-row read took 64s there vs 3ms standalone, caught
            # live 2026-11-05) -- the rebuild crawled at ~1 game a minute.
            (blob,) = hist.execute(
                f"SELECT json_group_array(json_object({_SPELL_JSON})) FROM (SELECT {spell_cols} FROM spells"
                " WHERE match_key = ? AND sport = ? AND start_ts >= ? AND start_ts <= ? ORDER BY opened_ts)",
                (key, sport, lo - tol, hi + tol),
            ).fetchone()
            spells = json.loads(blob or "[]")
            if not spells or any(s["start_ts"] > cutoff for s in spells):
                continue  # a book still has it in the future: not started for everyone yet
            g_lo = min(s["start_ts"] for s in spells)
            g_hi = max(s["start_ts"] for s in spells)
            bets = aggregate_bets(spells, trace=trace_ticks(hist, spells))
            with arch:
                gid = arch.execute(
                    "INSERT INTO games (sport, match_key, match, start_ts, start_lo, start_hi, built_ts)"
                    " VALUES (?,?,?,?,?,?,?)",
                    (sport, key, spells[-1]["match"], g_hi, g_lo, g_hi, now),
                ).lastrowid
                # One statement for the game's bets (json_each), not one step
                # per row: see the GIL note on the spells read above.
                arch.execute(
                    f"INSERT INTO bets (game_id, {', '.join(_BET_COLS)}) SELECT "
                    + ", ".join(f"json_extract(value, '$[{i}]')" for i in range(len(_BET_COLS) + 1))
                    + " FROM json_each(?)",
                    (json.dumps([[gid, *(b[c] for c in _BET_COLS)] for b in bets]),),
                )
            have.setdefault((sport, key), []).append((g_lo, g_hi))
            built += 1
    return built


def _et_date(ts: float) -> datetime:
    # ESPN's `dates` is the US (Eastern) calendar day; -5h is close enough
    # for picking which day(s) to ask for.
    return datetime.fromtimestamp(ts, tz=timezone.utc) - timedelta(hours=5)


class ResultsFetcher(threading.Thread):
    """Each pass: materialise newly started games out of the history, then
    fetch ESPN results for archived games without a final yet (one
    scoreboard request per (sport, ET day), one summary per final game)."""

    def __init__(self, history_path: Path, archive_path: Path | None = None,
                 session: requests.Session | None = None,
                 on_stored: Callable[[], None] | None = None) -> None:
        super().__init__(name="ev-results", daemon=True)
        self.history_path = Path(history_path)
        self.path = Path(archive_path) if archive_path else archive_db_path(history_path)
        self.on_stored = on_stored
        self.session = session or requests.Session()
        self.session.headers.setdefault("User-Agent", "Mozilla/5.0 (bookviewer results)")
        self._stop = threading.Event()
        self._tried: dict[tuple, float] = {}
        self.stats = {"games_built": 0, "stored": 0, "pending": 0, "last_pass": None, "unmatched": 0}

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        ensure_archive_schema(self.path)
        self._conn = _connect(self.path)
        try:
            ensure_history_index(self.history_path)
        except sqlite3.Error:
            _log.warning("ev results: couldn't index the history db", exc_info=True)
        _log.info("ev results: archive at %s", self.path)
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception:  # noqa: BLE001 -- keep going through one bad pass
                _log.warning("ev results: pass failed", exc_info=True)
            self._stop.wait(LOOP_SECONDS)

    def _get(self, url: str, params: dict) -> dict | None:
        try:
            resp = self.session.get(url, params=params, timeout=20)
            if resp.status_code != 200:
                _log.info("ev results: %s %s -> %s", url, params, resp.status_code)
                return None
            return resp.json()
        except (requests.RequestException, ValueError) as exc:
            _log.info("ev results: %s %s failed: %s", url, params, exc)
            return None

    def pending_games(self, now: float) -> list[tuple[str, str, float]]:
        """(sport, match_key, start_ts) of archived games with no settled
        result yet (and old enough to be over)."""
        conn = self._conn
        rows = conn.execute(
            "SELECT sport, match_key, start_ts FROM games WHERE start_ts < ? AND start_ts > ?",
            (now - min(MIN_GAME_SECONDS.values()), now - GIVE_UP_SECONDS),
        ).fetchall()
        done: dict[tuple, list[dict]] = {}
        for r in conn.execute(
            "SELECT espn_id, sport, match_key, start_ts, status, players IS NOT NULL AS has_box FROM results"
            " WHERE start_ts > ?", (now - GIVE_UP_SECONDS - 2 * 86400,),
        ):
            if r["status"] in VOID_STATUSES or (r["status"] == FINAL and r["has_box"]):
                done.setdefault((r["sport"], r["match_key"]), []).append(dict(r))
        return [
            (sport, key, start) for sport, key, start in rows
            if sport in LEAGUE_PATH and now - start >= MIN_GAME_SECONDS[sport]
            and not nearest_result(done.get((sport, key), []), sport, start)
        ]

    def run_once(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        hist = _connect(self.history_path, readonly=True)
        try:
            t0 = time.monotonic()
            built = materialize(hist, self._conn, now, self._stop)
            if built:
                self.stats["games_built"] += built
                _log.info("ev results: archived %d game(s) in %.1fs", built, time.monotonic() - t0)
        finally:
            hist.close()
        stored_any = self._fetch_results(now)
        first = not getattr(self, "_warmed", False)
        if (built or stored_any or first) and self.on_stored is not None:
            self._warmed = True
            self.on_stored()  # also once at startup, so the first page load is already cached

    def _fetch_results(self, now: float) -> bool:
        pending = [g for g in self.pending_games(now) if now - self._tried.get(g, 0) >= RETRY_SECONDS]
        self.stats.update(pending=len(pending), last_pass=now)
        if not pending:
            return False
        days: set[tuple[str, str]] = set()
        for sport, _, start in pending:
            base = _et_date(start)
            for d in ((-1, 0, 1) if sport == "ncaaf" else (0,)):
                days.add((sport, (base + timedelta(days=d)).strftime("%Y%m%d")))
        events: dict[str, dict] = {}
        for sport, day in sorted(days):
            for q in SCOREBOARD_QUERIES[sport]:
                data = self._get(f"{ESPN}/{LEAGUE_PATH[sport]}/scoreboard", {"dates": day, **q})
                for ev in (data or {}).get("events") or []:
                    r = parse_scoreboard_event(sport, ev)
                    if r is not None:
                        events.setdefault(r["espn_id"], r)
            if self._stop.is_set():
                return False
        by_key: dict[tuple, list[dict]] = {}
        for r in events.values():
            by_key.setdefault((r["sport"], r["match_key"]), []).append(r)
        stored_any = False
        for g in pending:
            sport, key, start = g
            self._tried[g] = now
            r = nearest_result(by_key.get((sport, key), []), sport, start)
            if r is None:
                self.stats["unmatched"] += 1
                continue
            if r["status"] == FINAL:
                summary = self._get(f"{ESPN}/{LEAGUE_PATH[sport]}/summary", {"event": r["espn_id"]})
                if summary is None:
                    continue
                r["players"] = parse_box(sport, summary)
            elif r["status"] not in VOID_STATUSES:
                continue  # not over yet
            store_result(self._conn, r, now)
            self.stats["stored"] += 1
            stored_any = True
        for g in [g for g in self._tried if now - self._tried[g] > GIVE_UP_SECONDS]:
            del self._tried[g]
        return stored_any


# ---------------------------------------------------------------------------
# Archive read
# ---------------------------------------------------------------------------

# Parsed results (box scores are the bulk of the work) and settlements are
# kept between archive() calls: a result row only changes when the fetcher
# rewrites it (fetched_ts), and a settlement is a pure function of it.
_RESULTS_LOCK = threading.Lock()
_RESULTS: dict[str, tuple[float, dict]] = {}
_SETTLED: OrderedDict = OrderedDict()
_SETTLED_MAX = 300_000


def _load_results(conn: sqlite3.Connection) -> dict[tuple, list[dict]]:
    stamps = conn.execute("SELECT espn_id, fetched_ts FROM results").fetchall()
    with _RESULTS_LOCK:
        stale = [r["espn_id"] for r in stamps if _RESULTS.get(r["espn_id"], (None,))[0] != r["fetched_ts"]]
        for i in range(0, len(stale), 500):
            chunk = stale[i:i + 500]
            for row in conn.execute(f"SELECT * FROM results WHERE espn_id IN ({','.join('?' * len(chunk))})", chunk):
                d = _row_to_result(row)
                _RESULTS[d["espn_id"]] = (d["fetched_ts"], d)
        out: dict[tuple, list[dict]] = {}
        for _, d in _RESULTS.values():
            out.setdefault((d["sport"], d["match_key"]), []).append(d)
    return out


def _settle_cached(sport: str, align_key: str, outcome: str, res: dict | None) -> dict:
    if res is None or (res.get("status") != FINAL and res.get("status") not in VOID_STATUSES):
        return settle(sport, align_key, outcome, res)
    key = (res["espn_id"], res["fetched_ts"], align_key, outcome)
    with _RESULTS_LOCK:
        hit = _SETTLED.get(key)
    if hit is None:
        hit = settle(sport, align_key, outcome, res)
        with _RESULTS_LOCK:
            _SETTLED[key] = hit
            while len(_SETTLED) > _SETTLED_MAX:
                _SETTLED.popitem(last=False)
    return hit


_RESULT_FIELDS = ("espn_id", "status", "home", "away", "home_name", "away_name", "home_score", "away_score", "periods")


def archive(archive_path: Path, since: float | None, now: float | None = None) -> dict:
    """Archived games (kickoff >= since) with their bets, settled. Every
    filter but the window is the browser's (ev_archive.js), which replays
    each bet's `path` (bet_path) under its backtest rules; `iv` (each
    spell's [opened, ended, open_net]) says when an untraced stretch was
    +EV, so the page can flag an entry it can only approximate."""
    now = time.time() if now is None else now
    conn = _connect(archive_path, readonly=True)
    try:
        games = conn.execute(
            "SELECT id, sport, match_key, match, start_ts FROM games WHERE start_ts >= ? ORDER BY start_ts DESC",
            (since or 0.0,),
        ).fetchall()
        bets_by_game: dict[int, list[dict]] = {}
        # One JSON row back, not one step per bet (the GIL note in materialize).
        cols = ", ".join(f"'{c}', {c}" for c in ("game_id", *_BET_COLS))
        (blob,) = conn.execute(
            f"SELECT json_group_array(json_object({cols})) FROM bets WHERE game_id IN"
            " (SELECT id FROM games WHERE start_ts >= ?)", (since or 0.0,),
        ).fetchone()
        for r in json.loads(blob or "[]"):
            bets_by_game.setdefault(r["game_id"], []).append(r)
        results = _load_results(conn)
    finally:
        conn.close()
    out = []
    for g in games:
        sport = g["sport"]
        res = nearest_result(results.get((sport, g["match_key"]), []), sport, g["start_ts"])
        m = {
            "sport": sport, "match_key": g["match_key"], "match": g["match"],
            "start_ts": (res or {}).get("start_ts") or g["start_ts"],
            "result": {k: res[k] for k in _RESULT_FIELDS} if res else None,
            "urls": {}, "bets": [],
        }
        for b in bets_by_game.get(g["id"], ()):
            b.pop("game_id")
            for k in ("open_depth", "open_opp", "rises"):
                b.pop(k, None)
            iv, path = b.pop("iv", None), b.pop("path", None)
            b["iv"] = [[round(o), round(e)] for o, e, _n in json.loads(iv)] if iv else []
            b["path"] = json.loads(path) if path else []
            url = b.pop("url")
            if url:
                m["urls"].setdefault(b["bookie"], url)
            b["clv"] = b["open_net"] * b["close_fair"] - 1.0 if b["close_fair"] and b["open_net"] else None
            b["beat_close"] = (b["open_price"] > b["close_price"]) if b["close_price"] else None
            b.update(_settle_cached(sport, b["align_key"], b["outcome"], res))
            # Payload: floats to 5 dp, times to the second.
            for k, v in b.items():
                if isinstance(v, float):
                    b[k] = round(v) if k in ("first_ts", "ev_seconds") else round(v, 5)
            m["bets"].append(b)
        m["bets"].sort(key=lambda b: (b["market"], b["outcome"], -(b["peak_ev"] or 0)))
        out.append(m)
    return {"matches": out, "now": now}


class ArchiveCache:
    """archive() per window (days), serialised and gzipped once, served from
    memory. The archive only changes when the fetcher adds games or results,
    so it calls warm() then; TTL is only a safety net. A stale copy is served
    while one background thread rebuilds; concurrent cold requests for one
    window wait on a single build. (A build is ~0.2s alone but competes for
    the GIL with every store's workers -- ~20s right after startup -- so
    nothing should ever wait on one but the very first request.)"""

    TTL = 900.0

    def __init__(self, archive_path: Path) -> None:
        self.path = Path(archive_path)
        self._lock = threading.Lock()
        self._cache: dict[float, tuple[float, bytes, bytes]] = {}
        self._building: dict[float, threading.Event] = {}

    def _build(self, days: float, done: threading.Event) -> None:
        try:
            now = time.time()
            data = archive(self.path, now - days * 86400 if days > 0 else None, now=now)
            data["kelly_bankroll"] = KELLY_BANKROLL
            body = json.dumps(data, separators=(",", ":"), default=str).encode()
            gz = gzip.compress(body, compresslevel=5)
            with self._lock:
                self._cache[days] = (time.time(), body, gz)
        except Exception:  # noqa: BLE001
            _log.warning("ev archive: build failed", exc_info=True)
        finally:
            with self._lock:
                self._building.pop(days, None)
            done.set()

    def _start(self, days: float) -> threading.Event:
        """Caller holds the lock."""
        ev = self._building.get(days)
        if ev is None:
            ev = self._building[days] = threading.Event()
            threading.Thread(target=self._build, args=(days, ev), name="ev-archive", daemon=True).start()
        return ev

    def get(self, days: float, gzipped: bool = False) -> bytes:
        """JSON bytes for the window (gzip-compressed if `gzipped`)."""
        with self._lock:
            hit = self._cache.get(days)
            ev = self._start(days) if hit is None or time.time() - hit[0] > self.TTL else None
        if hit is None:
            ev.wait(120)
            with self._lock:
                hit = self._cache.get(days)
            if hit is None:
                body = b'{"matches":[],"error":"archive not built yet"}'
                return gzip.compress(body) if gzipped else body
        return hit[2] if gzipped else hit[1]

    def warm(self, days: float = 7.0) -> None:
        """Rebuild the windows already served (the fetcher calls this after a
        pass that added games or results)."""
        with self._lock:
            for d in {days, *self._cache}:
                self._start(d)


# -- one archived bet's click-through ----------------------------------------

def _depth_view(d: dict | None) -> dict | None:
    if not d:
        return None
    lv = d.get("l") or []
    return {"levels": lv, "top": lv[0][1] if lv else None, "max": d.get("max")}


# An approximate other side is shown however far its snapshot is from the
# bet (the sheet prints the age, and flags anything past this) -- the user
# wants the other side always shown (2026-11-05).
OPP_SNAPSHOT_STALE = 1800.0


# The other side of an outcome within one market (rebuild_opp). Moved here
# from ev_backtest.py when the /ev/backtest page was retired (2026-11-06).
_OU = re.compile(r"^(?P<subj>.*?)\s*\b(?P<side>Over|Under)\s+(?P<line>\d+(?:\.\d+)?)\s*$", re.IGNORECASE)
_HC = re.compile(r"^(?P<subj>.+?)\s+\(?(?P<line>[+-]\d+(?:\.\d+)?)\)?\s*$")


def _parse(outcome: str) -> tuple:
    m = _OU.match(outcome)
    if m:
        return ("ou", m["subj"].strip().lower(), m["side"].lower(), float(m["line"]))
    m = _HC.match(outcome)
    if m:
        return ("hc", m["subj"].strip().lower(), None, float(m["line"]))
    return ("plain", outcome.strip().lower(), None, None)


def complements(outcome: str, labels: list[str]) -> list[str]:
    """The labels in one market (same align_key, same game) that are the
    other side of `outcome`: Over<->Under at the same line and subject; a
    handicap <-> the other subject at the negated line; otherwise (moneyline,
    Odd/Even, Yes/No) the one other plain label -- none when it's ambiguous."""
    kind, subj, side, line = _parse(outcome)
    out, plain = [], []
    for lab in labels:
        if lab == outcome:
            continue
        k, s2, side2, line2 = _parse(lab)
        if kind == "ou" and k == "ou" and s2 == subj and line2 == line and side2 != side:
            out.append(lab)
        elif kind == "hc" and k == "hc" and s2 != subj and line2 is not None and abs(line2 + line) < 1e-9:
            out.append(lab)
        elif kind == "plain" and k == "plain":
            plain.append(lab)
    if kind == "plain" and len(plain) == 1:
        out = plain
    return out


def rebuild_opp(hist, sp: dict) -> dict | None:
    """For a spell from before `open_opp` was recorded (2026-11-05): every
    book's price on the complementary outcome when it opened, rebuilt from
    that outcome's own spells on the same game. Exact when a traced
    complement spell was being traced at that moment -- its ticks fire on
    every change of any book's price on that outcome, so the last tick at or
    before is the board then. Otherwise the nearest complement spell's
    opening snapshot, however far away, flagged approximate with its age.
    None only when the complement was never +EV at all on that game."""

    t = sp["opened_ts"]
    spells = hist.market_spells(sp["match_key"], sp["align_key"])
    labels = sorted({s["outcome"] for s in spells} | {sp["outcome"]})
    comp = complements(sp["outcome"], labels)
    if len(comp) != 1:
        return None
    cs = [s for s in spells if s["outcome"] == comp[0]]
    # Exact: a traced complement spell whose trace was live at t.
    best = None
    for s in cs:
        if not s.get("trace_ts") or s["trace_ts"] > t:
            continue
        state, own, ts = s["open_others"], s["open_price"], None
        for k in hist.ticks(s["id"]):
            if k["ts"] > t:
                break
            if k["others"] is not None:
                state = k["others"]
            own, ts = k["price"], k["ts"]
        if ts is None or (best is not None and ts <= best["ts"]):
            continue
        prices = {**(state or {}), s["bookie"]: own}
        best = {"ts": ts, "prices": prices, "how": "exact"}
    if best is None:
        near = min(cs, key=lambda s: abs(s["opened_ts"] - t), default=None)
        if near is None:
            return None
        best = {"ts": near["opened_ts"], "how": "approx",
                "prices": {**near["open_others"], near["bookie"]: near["open_price"]}}
    best["prices"] = {b: p for b, p in best["prices"].items() if p}  # None = pulled
    best["outcome"] = comp[0]
    best["age"] = t - best["ts"]  # > 0: snapshot before the bet opened
    return best if best["prices"] else None


def bet_detail(hist, spell_id: int, trace_id: int | None) -> dict:
    """What /api/ev/archive/bet returns: the bet's first spell (as first
    seen) and, if traced, its traced spell's close + ticks. Each book's EV
    is against the fair the bet was measured on then, after its own fee
    (a fair-source book's own fair excluded itself; not reconstructable
    here, so it's flagged `source`)."""
    from .arb import after_fee_price

    sp = hist.spell(spell_id)
    if sp is None:
        return {"gone": True}
    tr = hist.spell(trace_id) if trace_id and trace_id != spell_id else (sp if trace_id else None)
    sport, own = sp["sport"], sp["bookie"]
    fair = sp["open_fair"]
    sources = [x for x in (sp.get("open_sources") or "").split(",") if x]
    open_prices = {**(sp.get("open_others") or {}), own: sp["open_price"]}
    close_prices = {}
    if tr is not None:
        close_prices = dict(tr.get("close_others") or {})
        if tr.get("close_price") is not None:
            close_prices[own] = tr["close_price"]
    depth = sp.get("open_depth") or {}
    opp = sp.get("open_opp") or {}  # complement prices at open (recorded since 2026-11-05)
    opp_src = {"how": "recorded", "age": 0.0} if opp else None
    if not opp:
        rebuilt = rebuild_opp(hist, sp)
        if rebuilt:
            opp = rebuilt["prices"]
            opp_src = {"how": rebuilt["how"], "age": rebuilt["age"], "outcome": rebuilt["outcome"],
                       "stale": rebuilt["how"] == "approx" and abs(rebuilt["age"]) > OPP_SNAPSHOT_STALE}
    best_opp = max(((after_fee_price(b, p, sport), b) for b, p in opp.items() if p and p > 1.0), default=None)
    books = []
    for b in dict.fromkeys([own, *open_prices, *opp, *close_prices]):
        p = open_prices.get(b)
        net = after_fee_price(b, p, sport) if p else None
        cp = close_prices.get(b)
        cnet = after_fee_price(b, cp, sport) if cp else None
        books.append({
            "bookie": b,
            "price": p,
            "net": net if net is not None and p is not None and abs(net - p) > 1e-9 else None,
            "ev": net * fair - 1.0 if net and fair else None,
            "close_price": cp,
            "close_ev": cnet * tr["close_fair"] - 1.0 if cnet and tr is not None and tr.get("close_fair") else None,
            "clv": net * tr["close_fair"] - 1.0 if net and tr is not None and tr.get("close_fair") else None,
            "depth": _depth_view(depth.get(b)),
            "opp_price": opp.get(b),
            "hold": 1.0 / p + 1.0 / opp[b] - 1.0 if p and opp.get(b) else None,
            # This book's price against the best complement anywhere, after fees.
            "arb": 1.0 / (1.0 / net + 1.0 / best_opp[0]) - 1.0 if net and best_opp else None,
            "source": b in sources,
            "own": b == own,
        })
    books.sort(key=lambda x: -(x["price"] or 0.0))
    ticks = hist.ticks(tr["id"]) if tr is not None else []
    # Ticks store `others` / `depth` / `opp` only when they moved: carry them forward.
    last_o, last_d, last_opp = None, None, None
    for t in ticks:
        if t["others"] is not None:
            last_o = t["others"]
        if t.get("depth") is not None:
            last_d = t["depth"]
        if t.get("opp") is not None:
            last_opp = t["opp"]
        t["others"], t["depth"] = last_o, last_d
    open_calc, close_calc = _fair_calcs(sp, tr, own, fair, open_prices, opp, ticks, last_opp)
    return {
        "bookie": own, "sport": sport, "match": sp["match"], "market": sp["market"], "outcome": sp["outcome"],
        "start_ts": sp["start_ts"], "opened_ts": sp["opened_ts"], "closed_ts": sp["closed_ts"],
        "open_price": sp["open_price"], "open_net": sp["open_net"], "open_fair": fair, "open_ev": sp["open_ev"],
        "open_sources": sources, "peak_ev": sp["peak_ev"], "peak_price": sp["peak_price"],
        "close_fair": tr.get("close_fair") if tr else None,
        "close_sources": [x for x in ((tr or {}).get("close_sources") or "").split(",") if x],
        "close_price": tr.get("close_price") if tr else None,
        "own_depth": _depth_view(depth.get(own)),
        "has_opp": bool(opp),
        "opp_src": opp_src,
        "best_opp": {"bookie": best_opp[1], "net": best_opp[0]} if best_opp else None,
        "books": books,
        "ticks": ticks,
        "open_calc": open_calc,
        "close_calc": close_calc,
    }


def _fair_calcs(sp, tr, own, fair, open_prices, opp, ticks, last_opp) -> tuple[dict | None, dict | None]:
    """How the opening and closing fairs were reached (ev.fair_calc): as
    recorded (spells.open_calc / close_calc, since 2026-11-05), else rebuilt
    from the recorded prices (ev.reconstruct_fair_calc) -- the opening one
    off the bet's own outcome + the other side at open (`opp`, recorded or
    rebuilt), the closing one off the last tick's prices (`close_others` only
    moves with the traced book's own price, so it can be stale). A rebuilt
    one carries the recorded fair beside it (`recorded`) so any gap shows. A
    fair-source book's fair excluded its own quote, as it did live."""
    from .ev import FAIR_SOURCES, reconstruct_fair_calc

    exclude = own if own in FAIR_SOURCES else None

    def rebuilt(prices_a, prices_b, recorded, why_none):
        if not prices_b:
            return {"none": why_none}
        calc = reconstruct_fair_calc(prices_a, prices_b, exclude=exclude)
        if calc is None:
            return {"none": "no fair source's price was recorded"}
        calc["recorded"] = recorded
        return calc

    open_calc = sp.get("open_calc") or rebuilt(
        open_prices, opp, fair,
        "the other side's prices at open weren't recorded (only since 5 Nov 2026), so the blend can't be rebuilt")
    close_calc = None
    if tr is not None and tr.get("close_fair") is not None:
        close_calc = tr.get("close_calc")
        if not close_calc:
            last = ticks[-1] if ticks else None
            prices = dict((last or {}).get("others") or tr.get("close_others") or {})
            own_close = last["price"] if last is not None else tr.get("close_price")
            if own_close:
                prices[own] = own_close
            close_calc = rebuilt(
                prices, last_opp, tr["close_fair"],
                "the other side's closing prices weren't recorded (only since 5 Nov 2026), so the blend can't be rebuilt")
    return open_calc, close_calc

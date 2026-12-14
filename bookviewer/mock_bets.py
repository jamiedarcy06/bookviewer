"""Mock bets: trades the user flagged by hand as "I think this is a good bet",
from the +EV dropdown's "Mock bet" button (static/ev_detail.js ->
POST /api/ev/mock_bet). No stake yet -- just the call, the price taken, and
everything the dropdown showed at that moment (the whole ev.explain dict:
fair, its sources and weights, every book's price/hold/EV/depth), so the
picks can be graded and set against the model later.

Its own small SQLite file next to the +EV history (G:\\bookviewer by default;
BOOKVIEWER_MOCK_BETS_DB overrides), not a table in ev_history.sqlite3: that
file's writer is the recorder's buffered, checkpointer-managed connection,
and a click must never wait behind a 5-minute trace flush. One row per click,
one statement per write (see CLAUDE.md on sqlite inside the server).
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS mock_bets (
    id INTEGER PRIMARY KEY,
    ts REAL NOT NULL,              -- when the button was pressed (unix)
    sport TEXT NOT NULL,
    match_key TEXT NOT NULL,
    match TEXT,
    start_ts REAL,
    align_key TEXT NOT NULL,
    market TEXT,
    outcome TEXT NOT NULL,
    opposite TEXT,
    bookie TEXT NOT NULL,
    price REAL,                    -- the book's displayed executable price
    net_price REAL,                -- after fee/commission (NULL = same as price)
    fair_prob REAL,                -- the fair this book was measured against
    ev REAL,
    kelly_stake REAL,
    depth REAL,                    -- $ stakeable at the price, if known
    source TEXT NOT NULL,          -- 'board' (/ev) or 'sheet' (match detail)
    detail_live INTEGER NOT NULL,  -- 1 = detail re-read server-side at click time
    detail TEXT NOT NULL           -- the ev.explain dict, JSON
);
CREATE INDEX IF NOT EXISTS mock_bets_ts ON mock_bets (ts);
"""


def default_path(history_path: Path | None = None) -> Path:
    override = os.environ.get("BOOKVIEWER_MOCK_BETS_DB")
    if override:
        return Path(override)
    if history_path is not None:
        return Path(history_path).with_name("mock_bets.sqlite3")
    from .ev_history import default_db_path

    return default_db_path().with_name("mock_bets.sqlite3")


def _start_ts(start) -> float | None:
    if isinstance(start, (int, float)):
        return float(start)
    if isinstance(start, str) and start:
        try:
            return datetime.fromisoformat(start.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def _num(x) -> float | None:
    try:
        return float(x) if x is not None else None
    except (TypeError, ValueError):
        return None


class MockBets:
    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path is not None else default_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(self.path), check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(_SCHEMA)
        self._db.commit()

    def add(self, *, sport: str, match_key: str, align_key: str, outcome: str, bookie: str,
            detail: dict, match: str | None = None, start=None, source: str = "board",
            detail_live: bool = False) -> dict:
        """Log one pick. The book's numbers are read off `detail`'s own row for
        `bookie` (what the dropdown showed), never trusted from elsewhere."""
        book = next((b for b in detail.get("books") or [] if b.get("bookie") == bookie), None)
        if book is None or not book.get("price"):
            raise ValueError(f"{bookie} has no price on this outcome")
        row = (
            time.time(), sport, match_key, match, _start_ts(start), align_key,
            detail.get("market"), outcome, detail.get("opposite"), bookie,
            _num(book.get("price")), _num(book.get("net_price")), _num(book.get("fair_prob")),
            _num(book.get("ev")), _num(book.get("kelly_stake")), _num(book.get("depth")),
            source, int(bool(detail_live)), json.dumps(detail, separators=(",", ":")),
        )
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO mock_bets (ts, sport, match_key, match, start_ts, align_key, market, outcome,"
                " opposite, bookie, price, net_price, fair_prob, ev, kelly_stake, depth, source,"
                " detail_live, detail) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", row)
            self._db.commit()
            bet_id = cur.lastrowid
        return {"id": bet_id, "ts": row[0], "bookie": bookie, "price": row[10], "ev": row[13]}

    def delete(self, bet_id: int) -> bool:
        with self._lock:
            cur = self._db.execute("DELETE FROM mock_bets WHERE id = ?", (bet_id,))
            self._db.commit()
            return cur.rowcount > 0

    def recent(self, since: float | None = None, limit: int = 500, with_detail: bool = False) -> list[dict]:
        """Newest first, in one statement step (json_group_array)."""
        cols = ("id", "ts", "sport", "match_key", "match", "start_ts", "align_key", "market", "outcome",
                "opposite", "bookie", "price", "net_price", "fair_prob", "ev", "kelly_stake", "depth",
                "source", "detail_live")
        obj = ", ".join(f"'{c}', {c}" for c in cols)
        if with_detail:
            obj += ", 'detail', json(detail)"
        sql = (f"SELECT json_group_array(json_object({obj})) FROM "
               f"(SELECT * FROM mock_bets WHERE ts >= ? ORDER BY ts DESC LIMIT ?)")
        with self._lock:
            (out,) = self._db.execute(sql, (since or 0.0, limit)).fetchone()
        return json.loads(out or "[]")

    def close(self) -> None:
        with self._lock:
            self._db.close()

"""Personal record of real-money activity against sportsbook accounts: every
bet placed (entered by hand, or auto-logged when the arb modal's "Mark
placed" is clicked -- see web/app.py::api_bet_log_add_bet and arb_modal.js),
every deposit/withdrawal, and every bonus/free bet the user has been given.
Resolution (won/lost) is always a manual step done here -- nothing upstream
has a settlement feed to trust.

Closing prices (for judging CLV -- how much value a bet had vs. where the
market closed) can be entered by hand at any time, but for a bet logged from
an arb leg (which carries enough live-board context to be re-located --
match_key/arb_market_id/align_key) web/app.py runs a background job that
fetches the real closing price itself, ~2 minutes before kickoff -- see
web/app.py::_closing_line_worker. A manually-typed entry (source="manual"
bets, or any bet the user fills in by hand before the job gets to it) is
never overwritten by that job.

Persisted as three CSV files under logs/ (already gitignored, same directory
as web.log) rather than a database or JSON blob -- CSV so the user can open
these directly in a spreadsheet. One user's private financial record, not
state contended by multiple processes, so a lock-guarded read-modify-write
of small CSV files is simpler than standing up sqlite for it. A prior version
stored one JSON file (bet_log.json); _migrate_legacy_json folds that into the
three CSVs the first time this module is used after upgrading, then renames
the old file out of the way rather than deleting it.
"""
from __future__ import annotations

import csv
import json
import logging
import os
import threading
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Literal

from .arb import BETFAIR, BETFAIR_COMMISSION_BY_SPORT

_log = logging.getLogger(__name__)

LOG_DIR = Path(__file__).resolve().parent.parent / "logs"
BETS_CSV = LOG_DIR / "bets.csv"
LEDGER_CSV = LOG_DIR / "ledger.csv"
BONUS_CSV = LOG_DIR / "bonus_bets.csv"
# Line-movement history: a periodic snapshot of every book's price for each
# open arb-leg bet's outcome, appended every ~10 min from placement to
# kickoff (see web/app.py::_line_history_tick). Long format -- one row per
# bookie per snapshot -- so it pivots cleanly in a spreadsheet. Append-only;
# never rewritten. Two uses: (1) seeing whether a stake moved the market, and
# (2) a closing-line fallback when the precise ~2-min-before capture is missed.
LINE_HISTORY_CSV = LOG_DIR / "line_history.csv"
_LEGACY_JSON = LOG_DIR / "bet_log.json"

BetStatus = Literal["open", "won", "lost"]
BetSource = Literal["manual", "arb_leg"]
LedgerKind = Literal["deposit", "withdrawal"]
# "history" = the precise close was missed, so the last periodic line-history
# snapshot before kickoff was used instead (coarser than "auto", but real).
ClosingSource = Literal["manual", "auto", "missed", "history"]

_lock = threading.Lock()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class BetEntry:
    id: int
    created_at: str
    bookie: str
    sport: str
    match: str
    market: str
    selection: str
    price: float
    stake: float
    source: BetSource = "manual"
    align_key: str | None = None
    notes: str = ""
    # Expected value at the moment this bet was placed, judged against fair
    # (devigged) win probabilities -- not "guaranteed profit" (that's what
    # price/stake/payout already show). For an arb_leg bet this is the leg's
    # own slice of the plan's total EV (see arb_modal.js::logPlacedBet /
    # computeEv's per-leg variant); a manual bet has no live board to price
    # fair value off, so it's whatever the user typed in by hand, or None.
    # None (not 0) means "not judged", so it renders as "—" rather than a
    # misleading $0.
    ev: float | None = None
    status: BetStatus = "open"
    resolved_at: str | None = None
    # Closing price for this same selection, and when it was captured --
    # either hand-entered or filled in by the background closing-line job.
    # None until filled in.
    closing_price: float | None = None
    closing_captured_at: str | None = None
    closing_source: ClosingSource | None = None
    # The WHOLE market's close, not just this bet's book: a JSON object
    # mapping every bookie that priced this exact outcome at closing time ->
    # its price, captured alongside closing_price by the background job (see
    # web/app.py::_closing_line_tick). closing_price above is this leg's own
    # book; this is the field to judge CLV against (best available line,
    # sharp-book consensus, etc.). Deliberately NOT surfaced on the /logs
    # page -- it lives here purely so it lands in the CSV export. "" until
    # the closing-line job fills it in (arb_leg bets only).
    closing_prices_all: str = ""
    # True when this stake was a bonus/free ("stake not returned") bet, not
    # real cash -- see BonusBetEntry. Changes realized P/L: a losing SNR bet
    # costs nothing real, so _summary treats it as a $0 loss rather than
    # -stake (a win still nets stake*(price-1) either way, since the
    # returned-or-not stake washes out of "profit" regardless).
    snr_bonus: bool = False
    # For an arb_leg bet only: "{bookie} {price}" for every OTHER leg of the
    # arb at the moment this leg was marked placed -- the cross-bookie
    # context that makes it an arb in the first place, which a single leg's
    # own fields don't capture. Empty for a manual entry.
    other_legs: str = ""
    # arb_leg only -- the live DataStore's key for this match, and (for a
    # prop market) the arb_market_id that identified this specific outcome
    # cluster, both captured at the moment "Mark placed" was clicked. Lets
    # the closing-line job re-locate this exact leg on the live board later;
    # None for a manual bet, which has no live match to re-locate.
    match_key: str | None = None
    arb_market_id: int | None = None
    # arb_leg only -- the match's kickoff time (ISO, UTC), looked up
    # server-side from the live group when the bet was logged. Drives when
    # the closing-line job is due to fetch this bet's closing price.
    kickoff_at: str | None = None


@dataclass
class LedgerEntry:
    id: int
    created_at: str
    bookie: str
    kind: LedgerKind
    amount: float
    notes: str = ""


@dataclass
class BonusBetEntry:
    id: int
    created_at: str
    bookie: str
    amount: float
    expires_at: str | None = None  # ISO date (yyyy-mm-dd), user-entered
    notes: str = ""
    redeemed: bool = False


# -- tiny CSV (de)serialization helpers --------------------------------------
# Hand-rolled rather than a generic dataclass<->CSV mapper: three small,
# fixed shapes, not worth the indirection of introspecting field types from
# `__future__`-stringified annotations.


def _opt_str(v: str | None) -> str | None:
    return v if v not in (None, "") else None


def _opt_float(v: str | None) -> float | None:
    return float(v) if v not in (None, "") else None


def _opt_int(v: str | None) -> int | None:
    return int(v) if v not in (None, "") else None


def _bool_str(v: str | None) -> bool:
    return v in ("True", "true", "1")


def _row_of(d: dict) -> dict:
    """asdict() output -> CSV-safe strings (None -> "")."""
    return {k: ("" if v is None else v) for k, v in d.items()}


_BET_FIELDS = [f.name for f in BetEntry.__dataclass_fields__.values()]
_LEDGER_FIELDS = [f.name for f in LedgerEntry.__dataclass_fields__.values()]
_BONUS_FIELDS = [f.name for f in BonusBetEntry.__dataclass_fields__.values()]


def _row_to_bet(row: dict) -> BetEntry:
    return BetEntry(
        id=int(row["id"]),
        created_at=row["created_at"],
        bookie=row["bookie"],
        sport=row["sport"],
        match=row["match"],
        market=row["market"],
        selection=row["selection"],
        price=float(row["price"]),
        stake=float(row["stake"]),
        source=row.get("source") or "manual",
        align_key=_opt_str(row.get("align_key")),
        notes=row.get("notes", ""),
        ev=_opt_float(row.get("ev")),
        status=row.get("status") or "open",
        resolved_at=_opt_str(row.get("resolved_at")),
        closing_price=_opt_float(row.get("closing_price")),
        closing_captured_at=_opt_str(row.get("closing_captured_at")),
        closing_source=_opt_str(row.get("closing_source")),
        closing_prices_all=row.get("closing_prices_all") or "",
        snr_bonus=_bool_str(row.get("snr_bonus")),
        other_legs=row.get("other_legs", ""),
        match_key=_opt_str(row.get("match_key")),
        arb_market_id=_opt_int(row.get("arb_market_id")),
        kickoff_at=_opt_str(row.get("kickoff_at")),
    )


def _row_to_ledger(row: dict) -> LedgerEntry:
    return LedgerEntry(
        id=int(row["id"]),
        created_at=row["created_at"],
        bookie=row["bookie"],
        kind=row["kind"],
        amount=float(row["amount"]),
        notes=row.get("notes", ""),
    )


def _row_to_bonus(row: dict) -> BonusBetEntry:
    return BonusBetEntry(
        id=int(row["id"]),
        created_at=row["created_at"],
        bookie=row["bookie"],
        amount=float(row["amount"]),
        expires_at=_opt_str(row.get("expires_at")),
        notes=row.get("notes", ""),
        redeemed=_bool_str(row.get("redeemed")),
    )


def _read_csv(path: Path, row_fn) -> list:
    if not path.exists():
        return []
    with open(path, "r", newline="", encoding="utf-8") as f:
        return [row_fn(row) for row in csv.DictReader(f)]


def _write_csv(path: Path, fieldnames: list[str], rows: list) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with open(tmp_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow(_row_of(asdict(row)))
    # Write-then-replace so a crash mid-write can't leave a truncated/corrupt
    # file behind -- os.replace is atomic on both POSIX and Windows.
    os.replace(tmp_path, path)


_migrated = False


def _migrate_legacy_json() -> None:
    """One-time upgrade from the original single-JSON-file format. Runs
    lazily (on first real load, not at import time) so merely importing this
    module -- e.g. pytest collecting web/app.py -- never touches the user's
    real log files."""
    global _migrated
    if _migrated:
        return
    _migrated = True
    if BETS_CSV.exists() or LEDGER_CSV.exists() or BONUS_CSV.exists():
        return
    if not _LEGACY_JSON.exists():
        return
    try:
        with open(_LEGACY_JSON, "r", encoding="utf-8") as f:
            raw = json.load(f)
        bets = [BetEntry(**b) for b in raw.get("bets", [])]
        ledger = [LedgerEntry(**e) for e in raw.get("ledger", [])]
        bonus = [BonusBetEntry(**e) for e in raw.get("bonus_bets", [])]
        _write_csv(BETS_CSV, _BET_FIELDS, bets)
        _write_csv(LEDGER_CSV, _LEDGER_FIELDS, ledger)
        _write_csv(BONUS_CSV, _BONUS_FIELDS, bonus)
        _LEGACY_JSON.rename(_LEGACY_JSON.with_suffix(".json.migrated"))
        _log.info("bet_log: migrated %s to CSV", _LEGACY_JSON)
    except Exception:
        _log.warning("bet_log: legacy JSON migration failed -- leaving %s as-is", _LEGACY_JSON, exc_info=True)


def _load_bets() -> list[BetEntry]:
    _migrate_legacy_json()
    return _read_csv(BETS_CSV, _row_to_bet)


def _save_bets(rows: list[BetEntry]) -> None:
    _write_csv(BETS_CSV, _BET_FIELDS, rows)


def _load_ledger() -> list[LedgerEntry]:
    _migrate_legacy_json()
    return _read_csv(LEDGER_CSV, _row_to_ledger)


def _save_ledger(rows: list[LedgerEntry]) -> None:
    _write_csv(LEDGER_CSV, _LEDGER_FIELDS, rows)


def _load_bonus() -> list[BonusBetEntry]:
    _migrate_legacy_json()
    return _read_csv(BONUS_CSV, _row_to_bonus)


def _save_bonus(rows: list[BonusBetEntry]) -> None:
    _write_csv(BONUS_CSV, _BONUS_FIELDS, rows)


def _next_id(rows: list) -> int:
    return max((r.id for r in rows), default=0) + 1


def add_bet(
    *,
    bookie: str,
    sport: str,
    match: str,
    market: str,
    selection: str,
    price: float,
    stake: float,
    source: BetSource = "manual",
    align_key: str | None = None,
    notes: str = "",
    ev: float | None = None,
    snr_bonus: bool = False,
    other_legs: str = "",
    match_key: str | None = None,
    arb_market_id: int | None = None,
    kickoff_at: str | None = None,
) -> dict:
    with _lock:
        rows = _load_bets()
        entry = BetEntry(
            id=_next_id(rows),
            created_at=_now_iso(),
            bookie=bookie,
            sport=sport,
            match=match,
            market=market,
            selection=selection,
            price=price,
            stake=stake,
            source=source,
            align_key=align_key,
            notes=notes,
            ev=ev,
            snr_bonus=snr_bonus,
            other_legs=other_legs,
            match_key=match_key,
            arb_market_id=arb_market_id,
            kickoff_at=kickoff_at,
        )
        rows.append(entry)
        _save_bets(rows)
        return asdict(entry)


def resolve_bet(bet_id: int, status: BetStatus) -> dict | None:
    """Set a bet's outcome (or send it back to "open" to undo a mis-click).
    Returns the updated entry, or None if bet_id doesn't exist."""
    with _lock:
        rows = _load_bets()
        for entry in rows:
            if entry.id == bet_id:
                entry.status = status
                entry.resolved_at = _now_iso() if status != "open" else None
                _save_bets(rows)
                return asdict(entry)
        return None


# Fields a caller may correct after the fact -- e.g. fixing a stake mangled
# by a since-fixed form bug, filling in a closing price/time, correcting a
# hand-entered kickoff, or flagging a bet as an SNR bonus bet. Deliberately
# excludes id/created_at/status/resolved_at/source/match_key/arb_market_id:
# those change through their own dedicated, narrower operations (resolve_bet,
# add_bet's live-board lookup) rather than a free-form field edit. kickoff_at
# IS editable -- a manual bet's kickoff is user-supplied and may need fixing,
# and it only drives the closing-line time display, nothing safety-critical.
_EDITABLE_BET_FIELDS = {
    "bookie", "sport", "match", "market", "selection",
    "price", "stake", "notes", "ev", "snr_bonus", "other_legs",
    "closing_price", "closing_captured_at", "closing_source",
    "closing_prices_all", "kickoff_at",
}


def update_bet(bet_id: int, **fields: Any) -> dict | None:
    """Correct one or more fields on an existing bet (see
    _EDITABLE_BET_FIELDS). Returns the updated entry, or None if bet_id
    doesn't exist. Raises ValueError for an unrecognised field name."""
    unknown = set(fields) - _EDITABLE_BET_FIELDS
    if unknown:
        raise ValueError(f"not editable: {', '.join(sorted(unknown))}")
    with _lock:
        rows = _load_bets()
        for entry in rows:
            if entry.id == bet_id:
                for k, v in fields.items():
                    setattr(entry, k, v)
                _save_bets(rows)
                return asdict(entry)
        return None


def delete_bet(bet_id: int) -> bool:
    with _lock:
        rows = _load_bets()
        before = len(rows)
        rows = [b for b in rows if b.id != bet_id]
        if len(rows) == before:
            return False
        _save_bets(rows)
        return True


def add_ledger_entry(
    *, bookie: str, kind: LedgerKind, amount: float, notes: str = "", created_at: str | None = None
) -> dict:
    with _lock:
        rows = _load_ledger()
        entry = LedgerEntry(
            id=_next_id(rows),
            created_at=created_at or _now_iso(),
            bookie=bookie,
            kind=kind,
            amount=amount,
            notes=notes,
        )
        rows.append(entry)
        _save_ledger(rows)
        return asdict(entry)


def update_ledger_time(entry_id: int, created_at: str) -> dict | None:
    """Backdate/correct when a deposit or withdrawal actually happened --
    the form defaults to "now", which is often not when the transfer really
    went through."""
    with _lock:
        rows = _load_ledger()
        for entry in rows:
            if entry.id == entry_id:
                entry.created_at = created_at
                _save_ledger(rows)
                return asdict(entry)
        return None


def delete_ledger_entry(entry_id: int) -> bool:
    with _lock:
        rows = _load_ledger()
        before = len(rows)
        rows = [e for e in rows if e.id != entry_id]
        if len(rows) == before:
            return False
        _save_ledger(rows)
        return True


def add_bonus_bet(*, bookie: str, amount: float, expires_at: str | None = None, notes: str = "") -> dict:
    with _lock:
        rows = _load_bonus()
        entry = BonusBetEntry(
            id=_next_id(rows),
            created_at=_now_iso(),
            bookie=bookie,
            amount=amount,
            expires_at=expires_at,
            notes=notes,
        )
        rows.append(entry)
        _save_bonus(rows)
        return asdict(entry)


def set_bonus_bet_redeemed(bonus_id: int, redeemed: bool) -> dict | None:
    with _lock:
        rows = _load_bonus()
        for entry in rows:
            if entry.id == bonus_id:
                entry.redeemed = redeemed
                _save_bonus(rows)
                return asdict(entry)
        return None


def delete_bonus_bet(bonus_id: int) -> bool:
    with _lock:
        rows = _load_bonus()
        before = len(rows)
        rows = [e for e in rows if e.id != bonus_id]
        if len(rows) == before:
            return False
        _save_bonus(rows)
        return True


def _bonus_status(entry: BonusBetEntry, today: date) -> str:
    if entry.redeemed:
        return "redeemed"
    if entry.expires_at:
        try:
            if date.fromisoformat(entry.expires_at) < today:
                return "expired"
        except ValueError:
            pass
    return "active"


def _win_profit(b: BetEntry) -> float:
    """Net profit if this leg's own selection wins: stake*(price-1), netted
    for Betfair's per-sport commission on the winnings if this leg was bet
    there (see arb.py::after_fee_price/BETFAIR_COMMISSION_BY_SPORT) --
    Betfair pays out gross then takes its cut, so the wallet never actually
    holds the gross win. Gross for every other bookie (only Betfair charges
    one here -- bonus legs never land on Betfair, see SNR_BONUS_BOOKIES).
    An unrecognised sport (rate is None) leaves the win gross rather than
    guess a rate."""
    profit = b.price * b.stake - b.stake
    if b.bookie == BETFAIR:
        rate = BETFAIR_COMMISSION_BY_SPORT.get(b.sport)
        if rate is not None:
            profit *= 1.0 - rate
    return profit


def _bet_profit(b: BetEntry) -> float:
    """Real cash P/L from one resolved bet. A losing SNR ("stake not
    returned") bonus bet forfeits bonus credit, not real money -- it costs $0
    here, unlike a losing cash bet which costs its full stake. A win pays
    _win_profit (net of Betfair's commission where it applies)."""
    if b.status != "won":
        return 0.0 if b.snr_bonus else -b.stake
    return _win_profit(b)


def _bet_payout(b: BetEntry) -> float:
    """Total cash this leg pays out if/when its own selection wins (stake
    returned + net profit, see _win_profit) -- what the /logs Payout column
    shows for every bet regardless of settlement status, so an open bet's
    figure doesn't silently overstate a Betfair leg's real payout the moment
    it resolves."""
    return b.stake + _win_profit(b)


def _summary(bets: list[BetEntry], ledger: list[LedgerEntry], bonus_bets: list[BonusBetEntry]) -> dict:
    open_stake = sum(b.stake for b in bets if b.status == "open")
    realized_profit = sum(_bet_profit(b) for b in bets if b.status in ("won", "lost"))
    deposits = sum(e.amount for e in ledger if e.kind == "deposit")
    withdrawals = sum(e.amount for e in ledger if e.kind == "withdrawal")
    today = datetime.now(timezone.utc).astimezone().date()
    active_bonus = sum(e.amount for e in bonus_bets if _bonus_status(e, today) == "active")
    return {
        "bets_open": sum(1 for b in bets if b.status == "open"),
        "bets_won": sum(1 for b in bets if b.status == "won"),
        "bets_lost": sum(1 for b in bets if b.status == "lost"),
        "open_stake": open_stake,
        "realized_profit": realized_profit,
        "total_deposited": deposits,
        "total_withdrawn": withdrawals,
        "net_deposited": deposits - withdrawals,
        "active_bonus_value": active_bonus,
    }


def _bookie_balances(bets: list[BetEntry], ledger: list[LedgerEntry]) -> list[dict]:
    """Per-bookie account balance -- cash actually sitting in that bookie's
    account right now, plus how much of it is tied up in still-open bets.
    net_deposited + realized_profit (same maths as _summary's global
    realized_profit, just partitioned by bookie) is the account's total
    worth including money currently at stake; subtracting open_stake gets to
    *cash available* -- an open bet's stake has already left withdrawable
    cash even though it isn't won or lost yet."""
    bookies = sorted({b.bookie for b in bets} | {e.bookie for e in ledger})
    out = []
    for bk in bookies:
        deposits = sum(e.amount for e in ledger if e.bookie == bk and e.kind == "deposit")
        withdrawals = sum(e.amount for e in ledger if e.bookie == bk and e.kind == "withdrawal")
        realized_profit = sum(
            _bet_profit(b) for b in bets if b.bookie == bk and b.status in ("won", "lost")
        )
        open_stake = sum(b.stake for b in bets if b.bookie == bk and b.status == "open")
        net_deposited = deposits - withdrawals
        out.append(
            {
                "bookie": bk,
                "deposited": deposits,
                "withdrawn": withdrawals,
                "net_deposited": net_deposited,
                "realized_profit": realized_profit,
                "open_stake": open_stake,
                "cash_available": net_deposited + realized_profit - open_stake,
            }
        )
    return out


def bookie_cash_available() -> dict[str, float]:
    """{bookie -> cash_available} straight off _bookie_balances (see its
    docstring for the maths), for a caller that just wants to check one
    leg's stake against real funds on hand -- the arb-plan modal flags a leg
    red when its suggested stake exceeds this, see web/app.py::api_arb_plan.
    A bookie absent from the dict has no ledger/bet history at all (never
    logged a deposit or a bet there), not a known $0 balance -- callers
    should treat that as "unknown", not "insufficient"."""
    with _lock:
        bets = _load_bets()
        ledger = _load_ledger()
    return {b["bookie"]: b["cash_available"] for b in _bookie_balances(bets, ledger)}


def active_bonus_by_bookie() -> dict[str, dict]:
    """{bookie -> {"amount", "count", "expires_at"}} for the bonus bets the user
    currently HOLDS -- neither redeemed nor past their expiry (_bonus_status ==
    "active"). `amount` is their combined face value on that book, `count` how
    many, and `expires_at` the soonest expiry among them (None when none carry
    one), so a caller can lead with the bonus about to lapse.

    Read by the race sheet's Bonus menu, which marks the books that actually have
    a bonus sitting on them and prefills the conversion with its face value --
    the retention maths is the same for every book, so which ones you can
    actually use is the part worth surfacing. A bookie absent from the dict holds
    no active bonus."""
    with _lock:
        bonus_bets = _load_bonus()
    today = datetime.now(timezone.utc).astimezone().date()
    out: dict[str, dict] = {}
    for entry in bonus_bets:
        if _bonus_status(entry, today) != "active":
            continue
        cur = out.setdefault(entry.bookie, {"amount": 0.0, "count": 0, "expires_at": None})
        cur["amount"] += entry.amount
        cur["count"] += 1
        if entry.expires_at and (cur["expires_at"] is None or entry.expires_at < cur["expires_at"]):
            cur["expires_at"] = entry.expires_at
    return out


def snapshot() -> dict:
    """Everything the /logs page needs: every bet, ledger entry and bonus
    bet (newest first) plus the rolled-up summary tiles."""
    with _lock:
        bets = _load_bets()
        ledger = _load_ledger()
        bonus_bets = _load_bonus()
    today = datetime.now(timezone.utc).astimezone().date()
    bonus_out = [
        {**asdict(e), "status": _bonus_status(e, today)}
        for e in sorted(bonus_bets, key=lambda e: e.id, reverse=True)
    ]
    return {
        "bets": [
            {**asdict(b), "payout": _bet_payout(b)} for b in sorted(bets, key=lambda b: b.id, reverse=True)
        ],
        "ledger": [asdict(e) for e in sorted(ledger, key=lambda e: e.id, reverse=True)],
        "bonus_bets": bonus_out,
        "summary": _summary(bets, ledger, bonus_bets),
        "bookie_balances": _bookie_balances(bets, ledger),
    }


# -- line-movement history ---------------------------------------------------
# A growing, append-only long-format table (bet_id, captured_at, bookie,
# price). Kept separate from the read-modify-write bet CSV on purpose: it only
# ever grows and only ever by append, so appending one snapshot doesn't
# rewrite the whole file, and a stray write here can never corrupt the bet
# record. See LINE_HISTORY_CSV above and web/app.py::_line_history_tick.

_LINE_HISTORY_FIELDS = ["bet_id", "captured_at", "bookie", "price"]


def append_line_snapshot(bet_id: int, captured_at: str, prices: dict[str, float]) -> None:
    """Append one line-movement snapshot for a bet: one row per bookie that
    priced this outcome at `captured_at` (ISO UTC). No-op if `prices` is
    empty. All rows of one snapshot share the exact same captured_at string,
    which latest_line_snapshot relies on to group them."""
    rows = [
        {"bet_id": bet_id, "captured_at": captured_at, "bookie": bk, "price": pr}
        for bk, pr in sorted(prices.items())
    ]
    if not rows:
        return
    with _lock:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        new_file = not LINE_HISTORY_CSV.exists()
        with open(LINE_HISTORY_CSV, "a", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=_LINE_HISTORY_FIELDS)
            if new_file:
                writer.writeheader()
            writer.writerows(rows)


def latest_line_snapshot(bet_id: int) -> tuple[str, dict[str, float]] | None:
    """The most recent snapshot recorded for a bet: (captured_at, {bookie ->
    price}). Used as the closing-line fallback when the precise ~2-min-before
    capture was missed -- a 10-minute-granularity close beats no close at all.
    Returns None if this bet has no history rows yet. captured_at is ISO UTC,
    so string ordering is chronological."""
    with _lock:
        if not LINE_HISTORY_CSV.exists():
            return None
        latest_at: str | None = None
        prices: dict[str, float] = {}
        with open(LINE_HISTORY_CSV, "r", newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                if int(row["bet_id"]) != bet_id:
                    continue
                at = row["captured_at"]
                if latest_at is None or at > latest_at:
                    latest_at, prices = at, {}
                if at == latest_at:
                    prices[row["bookie"]] = float(row["price"])
    if latest_at is None:
        return None
    return latest_at, prices


def line_history_rows() -> list[dict]:
    """Every line-history row as-is, for the CSV export. Empty if none yet."""
    with _lock:
        if not LINE_HISTORY_CSV.exists():
            return []
        with open(LINE_HISTORY_CSV, "r", newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))

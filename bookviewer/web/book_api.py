"""Serialize a Polymarket match's live order book + trade tape for the web
book viewer.

Trade direction, per-wallet net positions and the depth ladder are computed in
the browser (book.js) so switching the viewed side re-orients the tape without
a refetch. This module just fetches (Gamma + CLOB + Data API via
bookviewer.polymarket_orderbook) and hands the raw books/fills to the client.

The event's market list (which markets exist, their labels) is cached briefly:
the viewer refreshes every 3s, but that list doesn't change over a match, so
re-hitting Gamma each tick would be pure waste.
"""
from __future__ import annotations

import threading
import time

import requests

from ..polymarket_orderbook import (
    PROFILE_URL,
    EventMarkets,
    Fill,
    MarketRef,
    OrderBook,
    fetch_back_sizes,
    fetch_book,
    fetch_event_markets,
    fetch_tape,
)
from ..request_log import instrument_session

_CACHE_TTL = 60.0
_cache: dict[str, tuple[EventMarkets, float]] = {}
_cache_lock = threading.Lock()


class NoTradeableMarkets(Exception):
    """The requested match simply isn't on Polymarket (or has no tradeable
    market for the given condition). Expected and unremarkable -- the viewer
    shows it as a message, so callers should report it without the noise of a
    stack trace, unlike a genuine network/parse failure."""


def _event_markets(session: requests.Session, event_id: str) -> EventMarkets:
    now = time.time()
    with _cache_lock:
        hit = _cache.get(event_id)
        if hit is not None and now - hit[1] < _CACHE_TTL:
            return hit[0]
    markets = fetch_event_markets(session, event_id)
    with _cache_lock:
        _cache[event_id] = (markets, now)
    return markets


def _book_json(book: OrderBook) -> dict:
    return {
        "bids": [[lvl.price, lvl.size] for lvl in book.bids],
        "asks": [[lvl.price, lvl.size] for lvl in book.asks],
        "mid": book.mid,
        "spread": book.spread,
        "last": book.last_trade_price,
    }


def _fill_json(fill: Fill) -> dict:
    return {
        "condition_id": fill.condition_id,
        "timestamp": fill.timestamp,
        "side": fill.side,
        "outcome_index": fill.outcome_index,
        "outcome": fill.outcome,
        "price": fill.price,
        "size": fill.size,
        "taker": fill.taker,
        "taker_wallet": fill.taker_wallet,
        "maker": fill.maker,
        "maker_wallet": fill.maker_wallet,
    }


def back_sizes(token_ids: list[str]) -> dict[str, float]:
    """Live CLOB top-of-book back depth (USDC) for each Polymarket outcome
    token, so the arb planner can cap a Polymarket leg at what its order book
    can actually fill -- the liquidity ceiling Betfair reports at fetch time,
    but pulled on demand here because Polymarket's board feed carries no depth
    (see polymarket_orderbook.fetch_back_sizes). Routed through a record-only
    session (cooldown_statuses=frozenset()) so this rare, user-triggered fetch
    never parks the sustained polymarket odds poll, exactly as load_book does."""
    if not token_ids:
        return {}
    return fetch_back_sizes(_venue_session("polymarket"), token_ids)


_ASK_TTL = 2.0
_ask_cache: dict[str, tuple[list[tuple[float, float]], float]] = {}


# One kept-alive session per venue for the click-through's live books: a fresh
# requests.Session per call opened a new TLS connection every time (cert
# bundle load + handshake under the GIL), and a modal re-polls every 3s per
# book -- the depth handler was 95% of request-thread CPU (2026-11-06).
_sessions: dict[str, requests.Session] = {}
_sessions_lock = threading.Lock()


def _venue_session(bookie: str) -> requests.Session:
    with _sessions_lock:
        s = _sessions.get(bookie)
        if s is None:
            s = _sessions[bookie] = requests.Session()
            instrument_session(s, bookie, cooldown_statuses=frozenset())
        return s


def ask_ladder(token_id: str) -> list[tuple[float, float]] | None:
    """One Polymarket outcome token's live ask side [(price, shares)], best
    first -- for the +EV click-through's depth column. Cached _ASK_TTL so a
    modal re-polling every 3s (or two open at once) costs at most one CLOB
    call per token per poll; record-only session, as back_sizes. None when the
    book can't be fetched."""
    now = time.time()
    with _cache_lock:
        hit = _ask_cache.get(token_id)
        if hit is not None and now - hit[1] < _ASK_TTL:
            return hit[0]
    session = _venue_session("polymarket")
    try:
        book = fetch_book(session, token_id)
    except (requests.RequestException, ValueError):
        return None
    asks = [(lvl.price, lvl.size) for lvl in book.asks]
    with _cache_lock:
        _ask_cache[token_id] = (asks, now)
        for t in [t for t, (_a, ts) in _ask_cache.items() if now - ts > 60]:
            del _ask_cache[t]
    return asks



POLYUS_GATEWAY = "https://gateway.polymarket.us"
_polyus_cache: dict[str, tuple[dict, float]] = {}


def polyus_ask_ladder(slug: str, side: str) -> list[tuple[float, float]] | None:
    """One Poly US market side's live ask ladder [(price, shares)], best first.
    `/v1/markets/{slug}/book` is the long instrument's book (Cloudflare-cached
    max-age=30, so this can be up to 30s old): the long side buys from its
    `offers`; the short side buys by hitting the long `bids`, at 1 - px for the
    same quantity (bookies/polymarket_us.py). Record-only session, as
    ask_ladder. None when the book can't be fetched."""
    if side not in ("long", "short"):
        return None
    now = time.time()
    with _cache_lock:
        hit = _polyus_cache.get(slug)
    if hit is not None and now - hit[1] < _ASK_TTL:
        book = hit[0]
    else:
        session = _venue_session("polymarket_us")
        try:
            resp = session.get(f"{POLYUS_GATEWAY}/v1/markets/{requests.utils.quote(slug, safe='')}/book", timeout=10)
            resp.raise_for_status()
            book = resp.json().get("marketData") or {}
        except (requests.RequestException, ValueError):
            return None
        with _cache_lock:
            _polyus_cache[slug] = (book, now)
            for k in [k for k, (_b, ts) in _polyus_cache.items() if now - ts > 60]:
                del _polyus_cache[k]

    def levels(key: str) -> list[tuple[float, float]]:
        out = []
        for lvl in book.get(key) or []:
            try:
                out.append((float((lvl.get("px") or {}).get("value")), float(lvl.get("qty"))))
            except (TypeError, ValueError):
                continue
        return out

    if side == "long":
        return sorted(levels("offers"))
    return sorted((round(1.0 - px, 6), q) for px, q in levels("bids"))


def load_book(event_id: str, condition_id: str | None) -> dict:
    """Everything the viewer needs for one refresh: the chosen market's two
    outcome books, the whole-match tape, and the market labels."""
    # Through the request trace too, so the analytics page sees the order-book
    # viewer's traffic. Record-only (cooldown_statuses=frozenset() in
    # _venue_session): a book-viewer request never parks the polymarket odds
    # client, which shares the "polymarket" name. Kept-alive, see _sessions.
    # The "order book" reason is set by the /api/book route around this call.
    session = _venue_session("polymarket")
    markets = _event_markets(session, event_id)
    active: MarketRef | None = markets.market_for(condition_id)
    if active is None:
        raise NoTradeableMarkets("this match has no tradeable Polymarket markets")
    books = [fetch_book(session, token_id) for token_id in active.token_ids]
    fills = fetch_tape(session, [m.condition_id for m in markets.markets])
    return {
        "title": markets.title,
        "active": {
            "condition_id": active.condition_id,
            "title": active.title,
            "short_label": active.short_label,
            "outcomes": active.outcomes,
            "token_ids": active.token_ids,
        },
        "books": [_book_json(b) for b in books],
        "labels": {m.condition_id: m.short_label for m in markets.markets},
        "fills": [_fill_json(f) for f in fills],
        "profile_url": PROFILE_URL,
    }

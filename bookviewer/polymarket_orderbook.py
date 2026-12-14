"""Live order book + trade tape for one Polymarket market.

This is a Polymarket-only side feature (the order-book viewer, see
web/book_api.py), deliberately outside the bookie-agnostic
NormalizedEvent/PropCategory vocabulary the rest of the app speaks -- it
shows the raw exchange microstructure the normalized model throws away
(individual resting orders and the trade-by-trade tape), so it talks to
Polymarket's trading APIs directly rather than through a BookieClient.

The viewer is scoped to one match (a Gamma event), fetched via three paths:

  - Gamma event (https://gamma-api.polymarket.com/events/<id>) -- every
    market of the match at once (moneyline, set handicaps, totals...), each
    with its conditionId, outcome token ids and question. fetch_event_markets
    turns that into the list the window needs: which market's book to show,
    and the full set of conditionIds whose trades make up the match tape.

  - CLOB book (https://clob.polymarket.com/book?token_id=...) -- the live
    order book for ONE outcome token: resting bids and asks as (price,
    size). A binary market's two outcomes are separate tokens with their own
    books; they're near-complements but quoted independently, so each is
    fetched on its own rather than derived from the other.

  - Data API (https://data-api.polymarket.com/trades?market=<ids>) -- the
    public trade tape. `market` takes a comma-separated list of conditionIds
    (verified live), so the WHOLE match's activity across every market comes
    back at once, each trade tagged with its own conditionId (labelled per
    market in the tape) plus side/price/size/timestamp, the outcome it hit
    (outcomeIndex), and each party's proxy wallet (its profile link). The
    feed has no maker/taker flag, so both its modes are used: takerOnly=false
    returns both parties of every fill, takerOnly=true identifies which is
    the taker -- fetch_tape pairs them into one Fill each (see parse_fills).

All are public read paths (no auth), same as Gamma.

Parsing is split from fetching so it stays unit-testable without network:
fetch_* do the I/O, parse_book/parse_fills are pure. CLOB returns bids and
asks worst-price-first (bids ascending, asks descending -- best at the end
of each array); parse_book re-sorts both best-first, the order a book is
read in.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

import requests

from .bookies.polymarket import (  # reuse the moneyline finder + settlement-market skip
    GAMMA_BASE,
    _SKIPPED_MARKET_TYPES,
    _find_market,
)
from .props import label_for, polymarket_align_key

CLOB_BASE = "https://clob.polymarket.com"
DATA_BASE = "https://data-api.polymarket.com"
PROFILE_URL = "https://polymarket.com/profile/{wallet}"


@dataclass(frozen=True)
class BookLevel:
    price: float  # 0-1 implied probability, Polymarket's native unit
    size: float   # shares resting at this price


@dataclass(frozen=True)
class OrderBook:
    """One outcome token's resting orders, both sides sorted best-first
    (bids highest-first, asks lowest-first)."""

    bids: list[BookLevel]
    asks: list[BookLevel]
    last_trade_price: float | None
    tick_size: float | None

    @property
    def best_bid(self) -> float | None:
        return self.bids[0].price if self.bids else None

    @property
    def best_ask(self) -> float | None:
        return self.asks[0].price if self.asks else None

    @property
    def mid(self) -> float | None:
        if self.best_bid is None or self.best_ask is None:
            return None
        return (self.best_bid + self.best_ask) / 2

    @property
    def spread(self) -> float | None:
        if self.best_bid is None or self.best_ask is None:
            return None
        return self.best_ask - self.best_bid


@dataclass(frozen=True)
class Fill:
    """One matched trade, described from the taker's (aggressor's) side, with
    the maker (resting counterparty) named alongside.

    The public feed carries no maker/taker flag: each fill comes back as two
    rows (both quoted as buys of their own outcome), and the taker is the one
    whose (transaction, wallet) also appears in the taker-only feed -- that's
    how fetch_tape splits them. `side`/`outcome`/`price` are the taker's, so
    the tape reads as the aggressor's action; maker/taker are just the two
    parties' identities."""

    condition_id: str  # which market of the match this fill hit (tape label)
    timestamp: int     # unix seconds
    side: str          # taker's "BUY" / "SELL"
    outcome_index: int  # which outcome (token) the taker traded
    outcome: str        # that outcome's name, e.g. "Paris/Pieczonka", "Over 2.5"
    price: float        # taker's traded price, 0-1, in that outcome's own terms
    size: float         # shares
    taker: str          # aggressor display name
    taker_wallet: str   # aggressor proxy wallet -> profile link
    maker: str          # resting counterparty display name ("" if unknown)
    maker_wallet: str   # counterparty proxy wallet -> profile link ("" if unknown)


@dataclass(frozen=True)
class MarketRef:
    """The stable identifiers one market needs: its conditionId (keys the
    tape), its outcome token ids (each keys a book), the outcome names, a
    display title (the market question), and a short label for the tape's
    Market column ("Match Winner", "Total Sets O/U 2.5"). These don't change
    over a market's life, so the window fetches them once and caches."""

    condition_id: str
    token_ids: list[str]
    outcomes: list[str]
    title: str
    short_label: str


@dataclass(frozen=True)
class EventMarkets:
    """Every tradeable market of one match, plus which is the moneyline.
    What the viewer window is built from: the moneyline (or a specific
    market) supplies the book shown, and every market's conditionId together
    makes up the match-wide trade tape."""

    title: str
    markets: list[MarketRef]
    moneyline_condition_id: str | None

    def market_for(self, condition_id: str | None) -> MarketRef | None:
        """The market whose book to show: the requested conditionId, else the
        moneyline, else the first market (None only if the match has none)."""
        for wanted in (condition_id, self.moneyline_condition_id):
            if wanted is not None:
                for market in self.markets:
                    if market.condition_id == wanted:
                        return market
        return self.markets[0] if self.markets else None


def parse_book(raw: dict) -> OrderBook:
    """CLOB /book JSON -> OrderBook, both sides re-sorted best-first.

    CLOB lists each side worst-price-first (verified live: bids ascending
    from ~0.001, asks descending from ~0.999), so best bid/ask sit at the
    end of their arrays. A book is read from the mid outward, so both are
    reversed here into best-first order -- bids highest-first, asks
    lowest-first -- and the rest of the code can trust index 0 == best."""
    def levels(rows: list[dict]) -> list[BookLevel]:
        out = []
        for r in rows:
            price, size = _opt_float(r.get("price")), _opt_float(r.get("size"))
            if price is not None and size is not None:
                out.append(BookLevel(price=price, size=size))
        return out

    bids = sorted(levels(raw.get("bids", [])), key=lambda level: level.price, reverse=True)
    asks = sorted(levels(raw.get("asks", [])), key=lambda level: level.price)
    return OrderBook(
        bids=bids,
        asks=asks,
        # last_trade_price / tick_size come back as "" on a never-traded
        # market, not just absent -- treat empty the same as missing.
        last_trade_price=_opt_float(raw.get("last_trade_price")),
        tick_size=_opt_float(raw.get("tick_size")),
    )


def _opt_float(value) -> float | None:
    """Float, or None for a missing/empty value (Polymarket quotes "" for a
    numeric field it has no value for yet)."""
    if value is None or value == "":
        return None
    return float(value)


def parse_fills(both: list[dict], takers: list[dict]) -> list[Fill]:
    """Pair the two rows of each fill into one Fill, taker's side leading.

    `both` (the takerOnly=false feed) lists two rows per transaction -- taker
    and maker -- with no flag saying which is which. `takers` (takerOnly=true)
    is the taker rows alone, so a row whose (transaction, wallet) is in that
    set is the taker and the other is the maker. Newest-first order is
    preserved from `both`. (Verified live: the taker is in fact always `both`'s
    first row of a transaction, but the cross-reference is authoritative and
    the first row is only the fallback when a taker falls outside the taker
    window.)"""
    taker_ids = {(t.get("transactionHash"), t.get("proxyWallet")) for t in takers}
    by_tx: dict[str, list[dict]] = {}
    for row in both:
        by_tx.setdefault(row.get("transactionHash"), []).append(row)

    fills: list[Fill] = []
    for tx, rows in by_tx.items():
        taker_row = next((r for r in rows if (tx, r.get("proxyWallet")) in taker_ids), rows[0])
        makers = [r for r in rows if r is not taker_row]
        maker_name, maker_wallet = _party(makers[0]) if makers else ("", "")
        if len(makers) > 1:  # one aggressor order can sweep several resting orders
            maker_name = f"{maker_name} +{len(makers) - 1}"
        taker_name, taker_wallet = _party(taker_row)
        fills.append(
            Fill(
                condition_id=taker_row.get("conditionId", ""),
                timestamp=int(taker_row["timestamp"]),
                side=str(taker_row.get("side", "")).upper(),
                outcome_index=int(taker_row.get("outcomeIndex", 0)),
                outcome=taker_row.get("outcome", ""),
                price=float(taker_row["price"]),
                size=float(taker_row["size"]),
                taker=taker_name,
                taker_wallet=taker_wallet,
                maker=maker_name,
                maker_wallet=maker_wallet,
            )
        )
    return fills


def _party(row: dict) -> tuple[str, str]:
    """(display name, wallet) for one side of a fill. Name falls back to the
    wallet-derived name, then a short address stub, so it's never blank."""
    wallet = row.get("proxyWallet", "")
    name = row.get("pseudonym") or row.get("name") or _short_wallet(wallet)
    return name, wallet


def _short_wallet(wallet: str) -> str:
    return f"{wallet[:6]}...{wallet[-4:]}" if len(wallet) >= 10 else (wallet or "anon")


def _market_short_label(market: dict) -> str:
    """A compact, unambiguous market name for the tape's Market column.

    Not parsed out of the question text: Polymarket's question format is
    inconsistent about where the market name sits ("Set Handicap: A vs B",
    "A vs. B: Total Sets O/U 2.5", "Set 1 Winner: A vs B"), so splitting on
    the colon mislabels half of them. Instead the market is classified with
    the app's own align_key vocabulary (label_for gives "Match Winner",
    "Set Handicap", "1st Set Winner", "Total Games"...), and the market's
    `line` is appended where it has one, so the several rungs of a totals or
    handicap ladder ("Total Games 21.5" vs "23.5") stay distinct rather than
    collapsing to one label."""
    align_key = polymarket_align_key(market.get("sportsMarketType", "") or "", market.get("question", ""))
    base = label_for(align_key, fallback=market.get("question", ""))
    # Append the line only for totals/handicap ladders, where it's the
    # betting line that tells the rungs apart. Winner/moneyline markets carry
    # a spurious `line` (set 2's winner reports line 2 -- the set number), so
    # suffixing those would read "2nd Set Winner 2".
    line = market.get("line")
    show_line = ("total" in align_key or "handicap" in align_key) and isinstance(line, (int, float))
    return f"{base} {line:g}" if show_line else base


def fetch_event_markets(session: requests.Session, event_id: str) -> EventMarkets:
    """Every tradeable market of one match, from Gamma's per-event object.
    Skips markets with no order book (no clobTokenIds/conditionId) or that
    are closed/archived. Raises nothing special -- an event with no such
    markets comes back with an empty list, which the window reports."""
    response = session.get(f"{GAMMA_BASE}/events/{event_id}", timeout=20)
    response.raise_for_status()
    event = response.json()
    markets: list[MarketRef] = []
    for market in event.get("markets", []):
        if market.get("sportsMarketType") in _SKIPPED_MARKET_TYPES:
            continue  # "did the match finish" settlement market, not a wager (same skip as the client)
        if not market.get("clobTokenIds") or not market.get("conditionId"):
            continue
        if not market.get("active") or market.get("closed") or market.get("archived"):
            continue
        token_ids = json.loads(market["clobTokenIds"])
        if not token_ids:
            continue
        markets.append(
            MarketRef(
                condition_id=market["conditionId"],
                token_ids=token_ids,
                outcomes=json.loads(market["outcomes"]),
                title=market.get("question", ""),
                short_label=_market_short_label(market),
            )
        )
    moneyline = _find_market(event, "moneyline")
    return EventMarkets(
        title=event.get("title", ""),
        markets=markets,
        moneyline_condition_id=moneyline.get("conditionId") if moneyline else None,
    )


def fetch_book(session: requests.Session, token_id: str) -> OrderBook:
    response = session.get(f"{CLOB_BASE}/book", params={"token_id": token_id}, timeout=20)
    response.raise_for_status()
    raw = response.json()
    return parse_book(raw)


def back_size_usdc(book: OrderBook) -> float | None:
    """USDC available to back (buy into) this outcome at its current best ask
    -- top-of-book depth only, the same shape Betfair's available_size takes
    (bookies/betfair._best_back_size). Backing an outcome means hitting the ask
    side: the best ask rests `size` shares at `price` USDC each, so the most
    you can stake at that price is size * price (each share pays $1 on a win,
    which is why arb_plan's dollar stake and this dollar ceiling line up). None
    when the ask side is empty -- nothing is on offer to buy."""
    if not book.asks:
        return None
    top = book.asks[0]
    return top.size * top.price


def fetch_back_sizes(session: requests.Session, token_ids: list[str]) -> dict[str, float]:
    """{token_id: back_size_usdc} for each token, via one CLOB /book call each
    -- fine for the handful of tokens of a single opened market, the only
    caller (an arb plan sizing its Polymarket legs; see web/book_api.back_sizes).
    A token whose book can't be fetched or has an empty ask side is omitted, so
    the caller reads it as "no known ceiling" rather than zero."""
    sizes: dict[str, float] = {}
    for token_id in token_ids:
        try:
            book = fetch_book(session, token_id)
        except (requests.RequestException, ValueError):
            continue
        size = back_size_usdc(book)
        if size is not None:
            sizes[token_id] = size
    return sizes


def fetch_tape(session: requests.Session, condition_ids: list[str], limit: int = 150) -> list[Fill]:
    """The match's trade tape, newest first, one Fill per matched trade with
    both parties named. `market` takes every market's conditionId at once
    (comma-separated), so one pair of calls covers the whole match across all
    its markets, each fill carrying the conditionId that labels it.

    Two calls because the feed has no maker/taker flag: the takerOnly=false
    call gives both parties of every fill, the takerOnly=true call identifies
    which party is the taker (see parse_fills). `limit` is a row count; the
    two-rows-per-fill feed yields about half that many fills."""
    if not condition_ids:
        return []
    both = _get_trades(session, condition_ids, limit, taker_only=False)
    takers = _get_trades(session, condition_ids, limit, taker_only=True)
    return parse_fills(both, takers)


def _get_trades(
    session: requests.Session, condition_ids: list[str], limit: int, taker_only: bool
) -> list[dict]:
    response = session.get(
        f"{DATA_BASE}/trades",
        params={
            "market": ",".join(condition_ids),
            "limit": limit,
            "takerOnly": "true" if taker_only else "false",
        },
        timeout=20,
    )
    response.raise_for_status()
    raw = response.json()
    return raw if isinstance(raw, list) else []

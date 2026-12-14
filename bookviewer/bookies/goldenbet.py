"""GoldenBet888 (BetCloud white-label) tennis client -- browser-extension transport.

Reference: docs/goldenbet.txt. Unlike every other bookie here, GoldenBet's API
(api.goldenbet888.com.au) is unreachable by any HTTP client: Cloudflare Bot
Management 406s even a real, fully-clearanced browser that makes the calls
itself (docs/goldenbet.txt section 2). So this client does NOT fetch anything.

Instead a companion Firefox extension (extension/goldenbet-firefox/) rides
inside the user's OWN already-authenticated, past-Cloudflare browser session,
reads the board/prop JSON the site's own page fetches, and POSTs it to the
app's local /ingest/goldenbet endpoint. That endpoint drops the raw payloads
into the module `inbox` below; this client only PARSES what the inbox holds.
No network, no token forging, no evasion -- the browser does the fetching as a
real user, we read the result.

Consequences of the design, all deliberate:
  * If no browser is open on goldenbet888.com.au, the inbox goes stale and this
    client returns nothing -- the column shows the book as absent, same as any
    bookie that's down. See FRESH_SECONDS.
  * It's a "bulk" client (overrides fetch_all_props/fetch_board) purely so the
    web DataStore reads its whole board from the inbox each tick instead of
    running the pointless one-request-per-match default against a local cache.
  * The moneyline board fills from the single upcoming-matches-by-time payload
    the page fetches on load. Props need the page to have opened each match (or
    the extension's optional active sweep) -- passive coverage is only ever as
    wide as what's been browsed.

ALL PARSING HERE IS HAR-DERIVED, NOT LIVE-VERIFIED (docs/goldenbet.txt section
3): shapes were read off one captured board, never confirmed against a live
feed the way the repo's usual standard demands. Treat prices as provisional
until they're actually seen flowing through the extension.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

from ..models import NormalizedEvent
from ..props import (
    PropCategory,
    PropLine,
    PropOutcome,
    goldenbet_align_key,
    label_for,
)
from .base import BookieClient

# Tennis sport id (docs/goldenbet.txt) -- used to keep the inbox from latching
# onto a non-tennis upcoming-matches board the page might also fetch.
TENNIS_SPORT_ID = "1d6ba163-09f8-4fca-837a-88d1d81fdedc"

# How long an inbox payload counts as current. The page refetches the board
# every few seconds while open; once the browser navigates away or closes,
# nothing new arrives and we must stop presenting minutes-old prices as live --
# the column empties instead. Generous enough to bridge a tab reload.
FRESH_SECONDS = 90.0


def _now() -> float:
    return time.monotonic()


def _parse_odds(raw: object) -> float | None:
    """A backable decimal price, or None for a suspended/absent leg."""
    try:
        value = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return value if value > 1.0 else None


class GoldenBetInbox:
    """Thread-safe holding pen the /ingest/goldenbet route writes and the
    client reads. Keyed the way the browser fetches the data:

      * board            -- the latest tennis upcoming-matches-by-time payload
      * markets_by_match -- match_id -> {market_id: market metadata dict}
      * props_by_market  -- market_id -> [proposition dict]  (the only place
                            prices live; call 2 always returns propositions=null)

    market metadata carries no match_id in its body (it's a query param), so the
    route passes the request URL and we recover it here. Everything is stamped
    on arrival so the client can age it out (FRESH_SECONDS)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._board: dict | None = None
        self._board_ts = 0.0
        self._markets_by_match: dict[str, dict[str, dict]] = {}
        self._market_match: dict[str, str] = {}
        self._props_by_market: dict[str, list[dict]] = {}
        self._ts_by_market: dict[str, float] = {}

    def ingest(self, url: str, body: object) -> None:
        """Route one captured (url, parsed-json-body) pair into the right bin.
        Silently ignores anything unrecognised -- the extension forwards every
        /punter/sports response and only some are ours to parse."""
        if body is None:
            return
        path = urlparse(url).path
        query = parse_qs(urlparse(url).query)
        now = _now()

        if "upcoming-matches-by-time" in path:
            # Only latch the tennis board; the page may fetch other sports'.
            sport_ids = query.get("sport_id", [])
            if sport_ids and sport_ids[0] != TENNIS_SPORT_ID:
                return
            if isinstance(body, dict) and isinstance(body.get("items"), list):
                with self._lock:
                    self._board = body
                    self._board_ts = now
            return

        if "sport-details/markets" in path:
            match_ids = query.get("match_id", [])
            if not match_ids or not isinstance(body, list):
                return
            match_id = match_ids[0]
            with self._lock:
                bucket = self._markets_by_match.setdefault(match_id, {})
                for market in body:
                    market_id = str(market.get("market_id") or "")
                    if not market_id:
                        continue
                    bucket[market_id] = market
                    self._market_match[market_id] = match_id
            return

        if "sport-details/props" in path:
            # Body is a list of sub-arrays, one per requested market_id; each
            # proposition carries its own market_id, so bin by that (not order).
            if not isinstance(body, list):
                return
            grouped: dict[str, list[dict]] = {}
            for sub in body:
                for prop in sub or []:
                    market_id = str(prop.get("market_id") or "")
                    if market_id:
                        grouped.setdefault(market_id, []).append(prop)
            with self._lock:
                # Latest props response for a market_id wins outright (replace,
                # don't append) so a re-fetch can't stack stale legs.
                for market_id, props in grouped.items():
                    self._props_by_market[market_id] = props
                    self._ts_by_market[market_id] = now
            return

    def board_if_fresh(self) -> dict | None:
        with self._lock:
            if self._board is None or (_now() - self._board_ts) > FRESH_SECONDS:
                return None
            return self._board

    def markets_and_props(self, match_id: str) -> list[tuple[dict, list[dict]]]:
        """Fresh (market metadata, its propositions) pairs for one match."""
        with self._lock:
            markets = dict(self._markets_by_match.get(match_id, {}))
            out: list[tuple[dict, list[dict]]] = []
            for market_id, market in markets.items():
                if (_now() - self._ts_by_market.get(market_id, 0.0)) > FRESH_SECONDS:
                    continue
                props = list(self._props_by_market.get(market_id, []))
                if props:
                    out.append((market, props))
            return out


# Module singleton -- the ingest route and the client share this one instance.
inbox = GoldenBetInbox()


def _to_normalized(item: dict) -> NormalizedEvent | None:
    match_id = str(item.get("match_id") or "")
    name = item.get("match_name") or ""
    start = item.get("match_start_time")
    if not match_id or " v " not in name or not start:
        return None
    side_a, side_b = (part.strip() for part in name.split(" v ", 1))

    # Head-to-Head lives in main_markets; map propositions by team_role
    # (Home == side A, Away == side B), preferring the FULL participant name
    # over the short proposition_name (docs/goldenbet.txt section 3).
    odds_a = odds_b = None
    full_a = full_b = None
    for market in item.get("main_markets") or []:
        if market.get("market_type") != "BC_Head_to_Head":
            continue
        for prop in market.get("propositions") or []:
            info = prop.get("proposition_info") or {}
            role = (info.get("team_role") or "").lower()
            price = _parse_odds(prop.get("odds"))
            full = info.get("participant") or prop.get("proposition_name")
            if role == "home":
                odds_a, full_a = price, full
            elif role == "away":
                odds_b, full_b = price, full
        break

    return NormalizedEvent(
        bookie="goldenbet",
        event_id=match_id,
        sport="tennis",
        competition=item.get("competition_name") or "",
        start_time=datetime.fromisoformat(start.replace("Z", "+00:00")).astimezone(timezone.utc),
        side_a=full_a or side_a,
        side_b=full_b or side_b,
        odds_a=odds_a,
        odds_b=odds_b,
    )


def _outcome_label(market: dict, prop: dict) -> str:
    """Best self-describing label we can build from the captured shape. Prefers
    the full participant name; appends a line value for O/U and handicap markets
    so rows bucket the way props.build_outcome_rows expects. PROVISIONAL -- the
    exact value1/value2 semantics are HAR-guessed (docs/goldenbet.txt)."""
    info = prop.get("proposition_info") or {}
    base = info.get("participant") or prop.get("proposition_name") or ""
    line = info.get("value1")
    if line in (None, ""):
        line = (market.get("market_info") or {}).get("value1")
    mtype = market.get("market_type") or ""
    if line not in (None, "") and ("OverUnder" in mtype or "Handicap" in mtype):
        try:
            return f"{base} {float(line):+g}".strip() if "Handicap" in mtype else f"{base} {float(line):g}".strip()
        except (TypeError, ValueError):
            return base
    return base


def _build_categories(pairs: list[tuple[dict, list[dict]]]) -> list[PropCategory]:
    lines_by_key: dict[str, list[PropLine]] = {}
    fallback_labels: dict[str, str] = {}
    for market, props in pairs:
        market_type = market.get("market_type") or ""
        event_part = (market.get("market_info") or {}).get("event_part") or ""
        align_key = goldenbet_align_key(market_type, event_part)
        fallback_labels.setdefault(align_key, market.get("market_name") or market_type)
        outcomes = [
            PropOutcome(label=_outcome_label(market, prop), price=price)
            for prop in props
            if not prop.get("is_suspended")
            and (prop.get("status") or "Open") == "Open"
            and (price := _parse_odds(prop.get("odds"))) is not None
        ]
        if outcomes:
            lines_by_key.setdefault(align_key, []).append(PropLine(outcomes=outcomes))

    return [
        PropCategory(
            align_key=align_key,
            label=label_for(align_key, fallback=fallback_labels[align_key]),
            lines=lines,
        )
        for align_key, lines in lines_by_key.items()
    ]


class GoldenBetClient(BookieClient):
    name = "goldenbet"
    # Nominal only -- there is no network poll; the web DataStore drives this as
    # a bulk client (fetch_board) reading the inbox each tick. Matches TICK.
    poll_interval_seconds = 15.0

    def fetch_tennis_events(self) -> list[NormalizedEvent]:
        board = inbox.board_if_fresh()
        if board is None:
            return []
        events = [_to_normalized(item) for item in board.get("items") or []]
        return [e for e in events if e is not None]

    def fetch_match_props(self, event_id: str) -> list[PropCategory]:
        return _build_categories(inbox.markets_and_props(event_id))

    def fetch_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        # Overriding this is what marks the client "bulk" (see datastore
        # _is_bulk_client). Every match is served from the same in-memory inbox,
        # so there is no per-match request cost to amortise -- just build each.
        out: dict[str, list[PropCategory]] = {}
        for event_id in event_ids:
            categories = _build_categories(inbox.markets_and_props(event_id))
            if categories:
                out[event_id] = categories
        return out

    def fetch_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        events = self.fetch_tennis_events()
        props = self.fetch_all_props([e.event_id for e in events])
        return events, props

    def match_url(self, event: NormalizedEvent) -> str | None:
        # A GoldenBet match page URL pattern hasn't been verified against a live
        # page, and a wrong deep link is worse than none -- leave it absent.
        return None

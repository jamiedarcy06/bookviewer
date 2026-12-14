"""bet365 tennis client -- browser-extension transport.

Reference: docs/bet365.txt, especially sections 4-8 (response format) and
14 (why this is now an inbox client, not a browser-automation one). Like
goldenbet.py, this client does NOT make any network calls of its own.
bet365's /contentdata/* odds endpoints require a per-request token minted
by an obfuscated in-page bundle (docs/bet365.txt section 2) that no HTTP
client can reproduce -- and a whole day spent driving a real, stealth-
patched browser to mint that token via automated clicks (docs/bet365.txt
sections 11-13) turned out to be genuinely unreliable under sustained real
use, for reasons never fully pinned down (GIL contention was the leading
theory, never proven; bet365-side anti-automation heuristics are just as
plausible given the site is exactly the kind of target that would have
them). So instead: a companion Firefox extension
(extension/bet365-firefox/) rides inside the user's OWN real, logged-out-
but-past-Cloudflare browsing session, reads the response bodies the site's
own page fetches as the user browses normally, and POSTs them to this
app's /ingest/bet365 endpoint, which drops them into the `inbox` below.
This client only PARSES what the inbox holds -- no network, no token
forging, no automation, no evasion arms race, and (unlike the browser
approach) no click timing games or GIL-contention symptoms possible, since
there's nothing left running that competes with the app's other threads
for CPU.

RESPONSE FORMAT. Every /contentdata/matchmarketscontentapi/upcomingmatches
call returns one flat text blob (NOT JSON -- the extension forwards it as a
raw string): records separated by '|', fields within a record by ';', each
field 'KEY=value'. Every record opens with a bare type token (no '='): CL
(envelope), EV (page context), MG (a market group -- a competition header,
in the fixture-defining pass, or one match's own group, in the per-match
ladder passes), MA (a column, or a row-label header, within the current
MG) and PA (a priced selection, or a row label). See _parse_records.

THREE market shapes were found live (docs/bet365.txt section 12), and this
client has one parser per shape:

  * "twin" -- one MG per COMPETITION; inside it, one MA/PA block defines the
    fixtures (PA carries NA/N2 side names, FI, BC start time, PD), followed
    by exactly two more MA/PA blocks in encounter order -- side A's odds,
    then side B's -- joined back to a fixture by FI. This is the moneyline
    itself (G83, "To Win Match"), 1st Set Winner (G130066) and Handicap -
    Games Won (G130104, whose PA rows additionally carry HD -- the handicap
    line -- alongside OD).
  * "ladder" -- one MG per MATCH (SY=fe, its own NA is "Player A v Player
    B"); inside it, a HEADER MA (blank NA) whose PA children are row labels
    (a numeric line for a totals ladder, a scoreline like "2-0" for Set
    Betting), followed by one MA per COLUMN (NA = the column label -- Over/
    Under for a ladder, or the player's own name for Set Betting) whose PA
    children are prices positioned to match the header rows one-for-one.
    Outcome labels are built COLUMN + ROW ("Over" + "6.5" -> "Over 6.5",
    "Hugo Gaston" + "2-0" -> "Hugo Gaston 2-0"), the same order docs/bet365.txt
    section 6 documents for a match's own detail sheet. Set Betting (G358),
    1st Set Total Games (G130108) and Total Games (G130107) all use this.
  * "total_sets" -- one MG per match again, but its market is a single MA
    whose PA children carry BOTH a label ("2 Sets"/"3 Sets") and a price
    directly -- no separate header/column split needed for a plain two-way
    market. Total Sets (G130364).

Total Games (G130107) was not independently re-captured live in the
2026-07-22 session (see docs/bet365.txt section 12.3) -- it's included on
the strength of its tab existing in the discoverable market list (section
5) plus the identical ladder shape verified for its per-set sibling, 1st Set
Total Games.

SCOPE, DELIBERATE: only ATP/WTA/Challenger tours (TOURS) and only the 7
tabs in PROP_MARKET_TABS are parsed. World Tennis Tour Men/Women and UTR
Pro Tour (hundreds of daily ITF/exhibition-level fixtures) and the
remaining tabs bet365 offers per match (Player To Win A Set, Match Result
& Total Games, Double Result, the First Service Game variants, Ace/Double
Fault Totals -- see docs/bet365.txt section 6) are either combo markets
whose outcome space was never confirmed clean, or just weren't verified
this session. Add them once verified live, not by extrapolation from a
tab's name -- unlike the old browser-automation version, widening TOURS
costs nothing at runtime now (it only changes what the inbox recognises;
whether it's ever populated still depends on what the user actually
browses).

PASSIVE COVERAGE, PHASE 1: only the tour-wide "upcomingmatches" boards
(one call per (market group, tour) pair, covering every match in that
tour for that one market -- see docs/bet365.txt section 12) are ingested.
The per-match "coupon" endpoint (opening one match's own detail page on
bet365, which bundles several markets in one call) is NOT parsed yet --
same deliberate phase-1 scope goldenbet.py's README documents for its own
per-match props. Practical effect: a match's moneyline and 6 extra markets
populate once the user has browsed that tour's corresponding market tabs
at some point (within FRESH_SECONDS) -- not automatically, not on
first sight of the match.
"""
from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

from ..models import NormalizedEvent
from ..props import (
    PropCategory,
    PropLine,
    PropOutcome,
    bet365_align_key,
    label_for,
    sets_count_threshold_labels,
)
from .base import BookieClient

MONEYLINE_TAB = "To Win Match"
MONEYLINE_G = "83"

# Tour cards as bet365 labels them, keyed on bet365's own J-tour code (see
# docs/bet365.txt section 5) -- verified live 2026-07-22. Bare digits, not
# "J10"-shaped: _parse_pd_coords extracts the coordinate value without its
# letter prefix (coords["J"] == "10", not "J10"), and these values are
# looked up directly against that -- a "J10"-shaped value here would never
# match anything Bet365Inbox actually bins (caught while writing this
# module's own tests, before it ever shipped: the exact double-letter-
# prefix bug docs/bet365.txt section 13.10 already hit once in the old
# browser-automation version).
TOURS: dict[str, str] = {
    "ATP Tour": "10",
    "WTA Tour": "11",
    "Challenger Tour": "12",
}

# How long an ingested board stays "fresh" before this client stops
# presenting it -- once the user navigates away from a tour/market tab (or
# closes the browser), nothing new arrives for that (G, J) pair and stale
# prices must stop masquerading as live. Generous enough to bridge normal
# browsing gaps between tabs (unlike goldenbet's single unified board,
# bet365's 21 (market, tour) combinations are each only as fresh as the
# last time the user happened to be looking at that specific tab).
FRESH_SECONDS = 120.0

_UPCOMING_MATCHES_PATH = "matchmarketscontentapi/upcomingmatches"
_PD_TOKEN_RE = re.compile(r"^([A-Z]+)(.*)$")


@dataclass(frozen=True)
class _MarketTab:
    tab_name: str
    group_g: str
    shape: str  # "twin" | "ladder" | "total_sets"


# Verified live 2026-07-22 against the ATP Tour board -- see docs/bet365.txt
# section 12.3 for what's still missing (Total Games's shape specifically).
#
# "To Win Match" is included here too, even though it's also the source of
# fetch_tennis_events' NormalizedEvent.odds_a/odds_b -- without it here,
# fetch_match_props would never contribute a match_winner PropCategory to
# the detail sheet (every other bookie's fetch_match_props does -- see e.g.
# betright_align_key's "Match Result" -> "match_winner"). Caught live
# against the old browser-automation version (docs/bet365.txt section
# 13.12): a bet365-matched row showed "Y" in the Overview grid, but opening
# the match's detail tab showed nothing for bet365.
PROP_MARKET_TABS: list[_MarketTab] = [
    _MarketTab(MONEYLINE_TAB, MONEYLINE_G, "twin"),
    _MarketTab("Set Betting", "358", "ladder"),
    _MarketTab("1st Set Winner", "130066", "twin"),
    _MarketTab("1st Set Total Games", "130108", "ladder"),
    _MarketTab("Total Sets", "130364", "total_sets"),
    _MarketTab("Handicap - Games Won", "130104", "twin"),
    _MarketTab("Total Games", "130107", "ladder"),
]


def _parse_pd_coords(url: str) -> dict[str, str]:
    """Parse bet365's pd coordinate string out of a captured request URL
    into {letter-prefix: value} -- e.g. for
    "...upcomingmatches?...pd=%23AC%23B13%23C1%23D1002%23G83%23J10%23Q1%23F%5E24%23..."
    -> {"AC": "", "B": "13", "C": "1", "D": "1002", "G": "83", "J": "10",
    "Q": "1", "F": "^24"}. See docs/bet365.txt section 1 for the pd
    grammar -- the first token is always a bare route-type code (here
    "AC"), every token after it is a single-letter coordinate + value."""
    values = parse_qs(urlparse(url).query).get("pd")
    if not values:
        return {}
    coords: dict[str, str] = {}
    for token in values[0].split("#"):
        if not token:
            continue
        if m := _PD_TOKEN_RE.match(token):
            coords[m.group(1)] = m.group(2)
    return coords


class Bet365Inbox:
    """Thread-safe holding pen /ingest/bet365 writes and Bet365Client reads
    -- the bet365 equivalent of goldenbet.py's GoldenBetInbox. Keyed by the
    exact (market group G, tour J) pair a tour-wide "To Win Match"/"Set
    Betting"/etc. board covers (see docs/bet365.txt sections 5 and 12 for
    why one such call covers every match in a tour for one market)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._boards: dict[tuple[str, str], tuple[float, str]] = {}

    def ingest(self, url: str, body: object) -> None:
        """Route one captured (url, raw-text-body) pair into the right bin.
        Silently ignores anything unrecognised -- the extension forwards
        every /contentdata/* response and only the tour-wide upcomingmatches
        ones are parsed here (see this module's "PASSIVE COVERAGE" note)."""
        if not isinstance(body, str) or not body:
            return
        if _UPCOMING_MATCHES_PATH not in urlparse(url).path:
            return
        coords = _parse_pd_coords(url)
        market_g, tour_j = coords.get("G"), coords.get("J")
        if not market_g or not tour_j:
            return
        with self._lock:
            self._boards[(market_g, tour_j)] = (time.monotonic(), body)

    def board_if_fresh(self, market_g: str, tour_j: str) -> str | None:
        with self._lock:
            entry = self._boards.get((market_g, tour_j))
        if entry is None:
            return None
        stamped_at, body = entry
        if time.monotonic() - stamped_at > FRESH_SECONDS:
            return None
        return body


# Module singleton -- the ingest route and the client share this one instance.
inbox = Bet365Inbox()


def _decimal_odds(fraction: str) -> float:
    """bet365 quotes odds as "numerator/denominator" (e.g. "11/8") -- decimal
    = 1 + numerator/denominator, the same conversion ladbrokes.py's
    _decimal_odds uses for its own fractional feed. Verified across every OD
    value captured live: always \\d+/\\d+, never "EVENS" or a decimal form
    (docs/bet365.txt section 7)."""
    num, _, den = fraction.partition("/")
    return 1 + int(num) / int(den)


def _parse_records(body: str) -> list[dict[str, str]]:
    """See this module's docstring. The leading bare 'F' record and any
    trailing empty chunk have no '=' fields and are dropped."""
    records: list[dict[str, str]] = []
    for chunk in body.split("|"):
        if not chunk:
            continue
        parts = chunk.split(";")
        rtype = parts[0]
        if not rtype:
            continue
        fields: dict[str, str] = {"_type": rtype}
        for part in parts[1:]:
            if not part:
                continue
            key, _, value = part.partition("=")
            fields[key] = value
        records.append(fields)
    return records


def _parse_twin_column_market(body: str) -> dict[str, dict]:
    """See module docstring's "twin" shape. Returns FI -> {side_a, side_b,
    competition, start_time, pd, suspended, prices: [odA, odB], lines:
    [lineA, lineB]} (lines entries are None for a plain winner market, the
    HD handicap value string for a spread market)."""
    out: dict[str, dict] = {}
    current_competition: str | None = None
    for rec in _parse_records(body):
        t = rec["_type"]
        if t == "MG" and rec.get("SY") == "fk" and "NA" in rec:
            current_competition = rec["NA"].strip()
        elif t == "PA":
            fi = rec.get("FI")
            if fi is None:
                continue
            if "NA" in rec and "N2" in rec:
                out[fi] = {
                    "side_a": rec["NA"],
                    "side_b": rec["N2"],
                    "competition": current_competition,
                    "start_time": rec.get("BC"),
                    "pd": rec.get("PD"),
                    "suspended": rec.get("SU") == "1",
                    "prices": [],
                    "lines": [],
                }
            elif "OD" in rec and fi in out:
                out[fi]["prices"].append(rec["OD"])
                out[fi]["lines"].append(rec.get("HD"))
    return out


def _parse_ladder_market(body: str) -> dict[str, dict]:
    """See module docstring's "ladder" shape. Returns FI -> {match_name,
    rows: [(row_label, [(column_label, od), ...]), ...]} -- each row's
    column list is in column-encounter order (so callers needing a
    per-threshold PropLine can take a row as-is, and Set Betting -- which
    wants every row flattened into one line -- can just chain them)."""
    out: dict[str, dict] = {}
    current_fi: str | None = None
    row_labels: list[str] = []
    # column label -> list of prices, one appended per PA under that column,
    # in row order -- a dict (not a list of tuples) so a stray extra/missing
    # PA under one column can't silently shift every later row's pairing for
    # every OTHER column the way a flat positional zip would.
    columns: dict[str, list[str]] = {}
    column_order: list[str] = []
    mode: str | None = None
    current_column: str | None = None

    def flush() -> None:
        if current_fi is None:
            return
        rows = []
        for i, row_label in enumerate(row_labels):
            cells = []
            for label in column_order:
                prices = columns[label]
                if i < len(prices):
                    cells.append((label, prices[i]))
            rows.append((row_label, cells))
        out[current_fi]["rows"] = rows

    for rec in _parse_records(body):
        t = rec["_type"]
        if t == "MG" and rec.get("SY") == "fe" and "FI" in rec:
            flush()
            current_fi = rec["FI"]
            out[current_fi] = {"match_name": rec.get("NA"), "rows": []}
            row_labels = []
            columns = {}
            column_order = []
            mode = None
            current_column = None
        elif t == "MA":
            na = rec.get("NA", "").strip()
            if na == "":
                mode = "header"
            else:
                mode = "column"
                current_column = na
                if current_column not in columns:
                    columns[current_column] = []
                    column_order.append(current_column)
        elif t == "PA":
            if mode == "header":
                row_labels.append(rec.get("NA", ""))
            elif mode == "column" and current_column is not None and "OD" in rec:
                columns[current_column].append(rec["OD"])
    flush()
    return out


def _parse_total_sets_market(body: str) -> dict[str, dict]:
    """See module docstring's "total_sets" shape. Returns FI -> {match_name,
    outcomes: [(label, od), ...]} -- labels are bet365's raw "2 Sets"/"3
    Sets" wording; sets_count_threshold_labels translates them at the call
    site, same split as sportsbet.py/betfair.py."""
    out: dict[str, dict] = {}
    current_fi: str | None = None
    for rec in _parse_records(body):
        t = rec["_type"]
        if t == "MG" and rec.get("SY") == "fe" and "FI" in rec:
            current_fi = rec["FI"]
            out[current_fi] = {"match_name": rec.get("NA"), "outcomes": []}
        elif t == "PA" and "NA" in rec and "OD" in rec and current_fi is not None:
            out[current_fi]["outcomes"].append((rec["NA"], rec["OD"]))
    return out


def _to_normalized_event(fi: str, data: dict, tour_name: str) -> NormalizedEvent | None:
    start_time_raw = data.get("start_time")
    if not start_time_raw:
        return None
    try:
        # Confirmed UTC live, 2026-07-22 (docs/bet365.txt section 13.9): the
        # site's own rendered start times for four different WTA Hamburg
        # fixtures, on a browser whose system timezone is Sydney (UTC+10,
        # no July DST), matched BC+10h exactly in every case.
        start_time = datetime.strptime(start_time_raw, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    prices = data["prices"]
    if data["suspended"] or len(prices) != 2:
        # NormalizedEvent's odds_a/odds_b: "None if suspended/unavailable".
        # A stale price sometimes rides along on a fixture bet365 has
        # itself flagged suspended (SU=1) -- verified live, docs/bet365.txt
        # section 12 -- so suspended is trusted over whatever price shows.
        odds_a = odds_b = None
    else:
        odds_a = _decimal_odds(prices[0])
        odds_b = _decimal_odds(prices[1])
    return NormalizedEvent(
        bookie="bet365",
        event_id=fi,
        sport="tennis",
        competition=data.get("competition") or tour_name,
        start_time=start_time,
        side_a=data["side_a"],
        side_b=data["side_b"],
        odds_a=odds_a,
        odds_b=odds_b,
        is_live=False,
        region=tour_name,
    )


def _twin_market_categories(parsed: dict[str, dict], tab: _MarketTab) -> dict[str, PropCategory]:
    align_key = bet365_align_key(tab.tab_name)
    out: dict[str, PropCategory] = {}
    for fi, data in parsed.items():
        prices, lines = data["prices"], data["lines"]
        if len(prices) != 2:
            continue
        outcomes = []
        for side, price, line in zip((data["side_a"], data["side_b"]), prices, lines):
            label = f"{side} {line}" if line else side
            outcomes.append(PropOutcome(label=label, price=_decimal_odds(price)))
        out[fi] = PropCategory(
            align_key=align_key, label=label_for(align_key, fallback=tab.tab_name), lines=[PropLine(outcomes=outcomes)]
        )
    return out


def _ladder_market_categories(parsed: dict[str, dict], tab: _MarketTab) -> dict[str, PropCategory]:
    """Set Betting flattens every row into one line (it's a single 4-way
    market, matching how betr.py/every other bookie's own Set Betting
    market is represented -- see props.bet365_align_key). Every other
    ladder market gets one PropLine per row/threshold, matching how
    sportsbet.py/ladbrokes.py chunk their own totals ladders."""
    align_key = bet365_align_key(tab.tab_name)
    flatten = align_key == "match_set_betting"
    out: dict[str, PropCategory] = {}
    for fi, data in parsed.items():
        rows = data["rows"]
        if not rows:
            continue
        if flatten:
            outcomes = [
                PropOutcome(label=f"{col} {row_label}".strip(), price=_decimal_odds(od))
                for row_label, cells in rows
                for col, od in cells
            ]
            lines = [PropLine(outcomes=outcomes)] if outcomes else []
        else:
            lines = []
            for row_label, cells in rows:
                if len(cells) < 2:
                    continue
                outcomes = [
                    PropOutcome(label=f"{col} {row_label}".strip(), price=_decimal_odds(od)) for col, od in cells
                ]
                lines.append(PropLine(outcomes=outcomes))
        if lines:
            out[fi] = PropCategory(align_key=align_key, label=label_for(align_key, fallback=tab.tab_name), lines=lines)
    return out


def _total_sets_categories(parsed: dict[str, dict], tab: _MarketTab) -> dict[str, PropCategory]:
    align_key = bet365_align_key(tab.tab_name)
    out: dict[str, PropCategory] = {}
    for fi, data in parsed.items():
        raw_outcomes = data["outcomes"]
        if len(raw_outcomes) != 2:
            continue
        counts = []
        for label, _od in raw_outcomes:
            digits = label.strip().split(" ", 1)[0]
            if not digits.isdigit():
                counts = None
                break
            counts.append(int(digits))
        translated = sets_count_threshold_labels(counts) if counts else None
        if translated is None:
            continue  # untranslatable shape -- leave unmapped rather than force a lossy fit
        outcomes = [
            PropOutcome(label=new_label, price=_decimal_odds(od))
            for new_label, (_old_label, od) in zip(translated, raw_outcomes)
        ]
        out[fi] = PropCategory(align_key=align_key, label=label_for(align_key, fallback=tab.tab_name), lines=[PropLine(outcomes=outcomes)])
    return out


def _categories_for_tab(body: str, tab: _MarketTab) -> dict[str, PropCategory]:
    if tab.shape == "twin":
        return _twin_market_categories(_parse_twin_column_market(body), tab)
    if tab.shape == "ladder":
        return _ladder_market_categories(_parse_ladder_market(body), tab)
    return _total_sets_categories(_parse_total_sets_market(body), tab)


class Bet365Client(BookieClient):
    name = "bet365"
    # Nominal only -- there is no network poll; the web DataStore drives this
    # as a bulk client (fetch_board), reading the inbox each tick, the same
    # as goldenbet.py. Matches web/datastore.py's TICK_SECONDS.
    poll_interval_seconds = 15.0

    def fetch_tennis_events(self) -> list[NormalizedEvent]:
        events: list[NormalizedEvent] = []
        seen: set[str] = set()
        for tour_name, tour_j in TOURS.items():
            body = inbox.board_if_fresh(MONEYLINE_G, tour_j)
            if body is None:
                continue
            for fi, data in _parse_twin_column_market(body).items():
                if fi in seen:
                    continue
                event = _to_normalized_event(fi, data, tour_name)
                if event is not None:
                    events.append(event)
                    seen.add(fi)
        return events

    def fetch_match_props(self, event_id: str) -> list[PropCategory]:
        """One event_id's categories from whichever of PROP_MARKET_TABS x
        TOURS boards are currently fresh and happen to include it -- all
        in-memory dict lookups, no network cost to amortise, so (unlike the
        old browser-automation version) there's no reason to remember which
        tour an event belongs to or cache/de-duplicate concurrent calls."""
        categories: list[PropCategory] = []
        for tab in PROP_MARKET_TABS:
            for tour_j in TOURS.values():
                body = inbox.board_if_fresh(tab.group_g, tour_j)
                if body is None:
                    continue
                category = _categories_for_tab(body, tab).get(event_id)
                if category is not None:
                    categories.append(category)
                    break  # found this market for this event -- other tours can't also have it
        return categories

    def fetch_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        # Overriding this is what marks the client "bulk" (see datastore
        # _is_bulk_client). Every match is served from the same in-memory
        # inbox, so there is no per-match request cost to amortise -- just
        # build each, same shape as goldenbet.py's version.
        out: dict[str, list[PropCategory]] = {}
        for event_id in event_ids:
            categories = self.fetch_match_props(event_id)
            if categories:
                out[event_id] = categories
        return out

    def fetch_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        events = self.fetch_tennis_events()
        props = self.fetch_all_props([e.event_id for e in events])
        return events, props

    def match_url(self, event: NormalizedEvent) -> str | None:
        # UNVERIFIED -- docs/bet365.txt section 8: the hash-router mapping
        # from a fixture's own PD coordinate is plausible but no captured
        # Referer/document URL confirms it. A wrong link is worse than none.
        return None

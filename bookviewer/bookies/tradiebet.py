"""Tradiebet (api.public.tradie.bet) tennis client.

Reference: docs/tradiebet.txt. Nothing is gated -- like Ladbrokes and
Unibet, a plain `requests.Session` with no cookies, no TLS impersonation
and no headers beyond the defaults gets a normal 200 with full odds data
(verified live). Origin/Referer are still sent so the traffic looks like
the real web app's.

The overview costs two requests, both of them whole-board:

  GET  /api-events/public/master-events/tennis   -- every tennis fixture
       (the site itself only ever asks per tournament, /tennis/{subtype};
       dropping the subtype segment returns the lot, verified live: 187
       events across 15 tournaments in one ~240 KB response).
  POST /api-events/public/quick-markets          -- the Match Result (and
       primary line) market for a whole LIST of event keys at once. This
       is the only place prices live: master-events carries fixtures and
       competitor names but no odds at all.

Per-match markets are one request each (`/api-events/public/markets/{key}`),
so this stays in the arb scanner's per-match tier -- see BookieClient.
fetch_all_props for why that's the honest classification.

THE ONE REAL TRAP: every response mixes two kinds of market together, and
they are told apart only by the market's own `MarketTypes` array.
"straight" markets are the ordinary singly-backable bets. "same-game-multi"
markets are SGM *legs* -- priced propositions you can only combine into a
multi, not back on their own -- and they arrive under a completely
different market vocabulary ("Match Winner", "Set 1 Games Over Under",
"Playera Games Won Over Under") that looks far richer than the straight
board. Treating those as prices would fabricate arbs out of bets nobody
can place, so only "straight" markets are read here. Note the API's own
`MarketType: "straight"` request parameter does NOT do this filtering --
verified live, the response comes back with both kinds regardless.
"""
from __future__ import annotations

import re
import time
from collections import defaultdict
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import requests

from ..models import NormalizedEvent, RaceEvent, RaceRunner
from ..racing import (
    GREYHOUND,
    HARNESS,
    RACING_BOARD_HORIZON,
    RACING_JUMP_GRACE,
    RACING_MAX_RACES,
    THOROUGHBRED,
    TOTE_PLACE,
    TOTE_WIN,
    put_extra,
    put_tote,
)
from ..props import (
    rekey_categories,
    PropCategory,
    PropLine,
    PropOutcome,
    label_for,
    n_plus_over_label,
    tradiebet_afl_align_key,
    tradiebet_afl_goals_threshold,
    tradiebet_align_key,
    tradiebet_mlb_align_key,
    tradiebet_nba_align_key,
    tradiebet_nfl_align_key,
    tradiebet_nrl_align_key,
    tradiebet_nrl_team_side,
    tradiebet_nrl_tries_threshold,
)
from ..request_log import instrument_session
from ._exchange import horizon as ex_horizon
from .base import AttemptTally, BookieClient

BASE_URL = "https://api.public.tradie.bet"
MASTER_EVENTS_URL = f"{BASE_URL}/api-events/public/master-events/tennis"
QUICK_MARKETS_URL = f"{BASE_URL}/api-events/public/quick-markets"
MARKETS_URL = f"{BASE_URL}/api-events/public/markets/{{event_key}}"
# Verified live: same master-events shape, "baseball" sport. Covers every
# baseball league Tradiebet carries (MLB, NPB, KBO, Taiwan Baseball League)
# under separate master events -- filtered to MLB_MASTER_NAME_SUBSTR.
MLB_MASTER_EVENTS_URL = f"{BASE_URL}/api-events/public/master-events/baseball"
MLB_MASTER_NAME_SUBSTR = "Major League Baseball"
# AFL/NRL master-events, verified live 2026-07-24. Each sport slug carries
# several leagues under separate master events -- filtered to the Australian
# one by name substring (same as MLB). NRL's slug also lists NRLW and the
# England leagues, so the women's competition is excluded by substring too
# (its team names carry a "Women"/"W" suffix, but excluding it up front keeps
# the men's slate clean the way MLB excludes its sibling baseball leagues).
AFL_MASTER_EVENTS_URL = f"{BASE_URL}/api-events/public/master-events/australian-rules"
AFL_MASTER_NAME_SUBSTR = "Australia Football League"
NRL_MASTER_EVENTS_URL = f"{BASE_URL}/api-events/public/master-events/rugby-league"
NRL_MASTER_NAME_SUBSTR = "Australia National Rugby League"
NRL_MASTER_NAME_EXCLUDE = "Women"
# NFL master-events. Verified structurally 2026-07-26 against the live CFL
# board (same "american-football" sport slug, same market vocabulary); the NFL
# slate itself is offseason and NOT yet listed, so fetch_nfl_events returns 0
# games until the book opens the season (~Aug/Sept). The "american-football"
# slug also carries CFL, whose master is named "2026 CFL - Week N" -- excluded
# by requiring the "NFL" substring (NFL masters are "2026 NFL - Week N").
# CAVEAT: quick-markets (POST /quick-markets, the moneyline source for MLB/footy
# here) returns EMPTY for american-football -- verified, it's AF-specific and
# works for other sports -- so board moneyline may be blank until the book
# populates it; the reliable moneyline lives on the per-match /markets/{key}
# "Money Line (Including Overtime)" market. See docs/tradiebet_nfl.txt.
NFL_MASTER_EVENTS_URL = f"{BASE_URL}/api-events/public/master-events/american-football"
NFL_MASTER_NAME_SUBSTR = "NFL"
NBA_MASTER_EVENTS_URL = f"{BASE_URL}/api-events/public/master-events/basketball"
NBA_MASTER_NAME_SUBSTR = " NBA - "
# College (verified live 2026-11-03): basketball masters "2026/2027 NCAA
# Division I - Division I" and "... NCAA Division I Pac-12 Conference -
# Regular Season"; football "2026 NCAA Division I FBS" and "2026 NCAA Division
# 1 MAC - Week 10" -- every master whose name contains "NCAA Division" (no
# women's). Same /markets shapes as the NBA/NFL, so those paths run, re-keyed.
#
# A master lists its WHOLE season (107 NBA fixtures, 134 college basketball,
# 514 FBS), and each fixture costs one /markets call, so only fixtures inside
# the sport's event window are fetched (the store drops the rest at the door
# anyway -- web/datastore.EVENT_HORIZON_BY_SPORT).
_FIXTURE_LIVE_KEEP = timedelta(hours=4)


def _is_college_master(name: str) -> bool:
    return "NCAA Division" in name and "women" not in name.lower()

HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Origin": "https://www.tradie.bet",
    "Referer": "https://www.tradie.bet/",
}

# -- Horse racing ------------------------------------------------------------
# Racing rides the same api.public.tradie.bet backend; verified live 2026-07-27,
# see docs/tradiebet_racing.txt. Two calls:
#   * POST /api-events/public/next-to-go/batch -- the soonest N races per racing
#     code, each carrying its full meta (Venue, Number, StartTime, Country,
#     State, EventType) and its Competitors (saddlecloth Number, Name, Barrier,
#     Scratched) -- but NO odds. This is the board index.
#   * GET  /api-events/public/markets/{EventKey} -- one race's priced field. The
#     single market's Outcomes each carry Number (saddlecloth), Name, Scratched
#     and a Prices array; the "fixed" MarketType entry is the fixed WIN/PLACE
#     decimal price (the "midtote"/"sp"/... entries are pool/tote and NOT
#     comparable fixed odds, so only "fixed" is read -- matching every other AU
#     racing book here).
# Each code is its own EventType (never mixed in), and AU is the event's own
# Country == "AU" (the aus-nz subtype also carries NZ, excluded by country). The
# batch caps its return at ~20 races per code regardless of ResultLimit (verified
# live) -- an honest "next to go" board, horizon-filtered and capped at
# RACING_MAX_RACES like the other books. All three AU codes are carried (they
# never cross-match; racing.py) -- verified live 2026-07-27: EventType
# "horse-racing" (thoroughbred), "harness", "greyhounds", each under the "aus-nz"
# EventSubType.
RACING_NEXT_TO_GO_URL = f"{BASE_URL}/api-events/public/next-to-go/batch"
_RACING_TYPE_BY_EVENT_TYPE = {
    "horse-racing": THOROUGHBRED,
    "harness": HARNESS,
    "greyhounds": GREYHOUND,
}
RACING_AU_COUNTRY = "AU"
# The Prices MarketType that is a backable fixed price (not a tote/pool price).
_RACING_FIXED = "fixed"
# Asked for; the server caps at ~20/code anyway. Kept >= RACING_MAX_RACES so this
# request never limits below what the board would show.
_RACING_RESULT_LIMIT = 50

# See the module docstring: the only thing separating a backable price from
# an SGM leg.
_STRAIGHT = "straight"

# Packs the event's EventType/EventSubType/MasterEventKey (what match_url
# needs) and the two competitors' abbreviated names plus the full names they
# stand for (what _full_name_label needs) onto the event id -- same trick
# ladbrokes.py uses to carry an event's own URL path through to match_url.
# fetch_match_props and match_url are each handed nothing but an event id;
# without this they'd have to re-fetch the whole master-events listing per
# match, or keep a cache that a freshly-opened detail tab could miss.
# "|" appears in no name, competition or event key observed live (doubles
# pairs join on "/").
_ID_SEP = "|"

# Master events are named "{year} {Tournament} - Round {n}" ("2026 ATP
# Kitzbuhel - Round 1") across all 15 tournaments observed live. Only those
# two decorations are stripped, leaving the "ATP Kitzbuhel" form the rest of
# this app's bookies quote; any other shape is left exactly as-is rather
# than guessed at.
_YEAR_PREFIX_RE = re.compile(r"^\d{4}\s+")
_ROUND_SUFFIX_RE = re.compile(r"\s+-\s+Round\s+\d+$")


def _competition(master_name: str) -> str:
    return _ROUND_SUFFIX_RE.sub("", _YEAR_PREFIX_RE.sub("", master_name)).strip() or master_name


def _start_time(millis: str) -> datetime:
    """Tradiebet quotes every timestamp as epoch milliseconds in a *string*
    ("1784556000000"), not a number and not an ISO string."""
    return datetime.fromtimestamp(int(millis) / 1000, tz=timezone.utc)


def _racing_fixed_prices(outcome: dict) -> tuple[float | None, float | None]:
    """`(win, place)` decimal FIXED prices for one racing outcome. Only the
    "fixed" MarketType entry is read -- the sibling "midtote"/"sp"/... entries
    are tote/pool prices, not comparable fixed odds, and reading them would
    fabricate arbs against the other books' fixed prices. A price of 0/None/<=1
    (unpriced/suspended -- e.g. before the book opens fixed odds) is left None."""
    for price in outcome.get("Prices", []):
        if price.get("MarketType") != _RACING_FIXED:
            continue
        win = price.get("WinPrice")
        place = price.get("PlacePrice")
        return (
            float(win) if isinstance(win, (int, float)) and win > 1 else None,
            float(place) if isinstance(place, (int, float)) and place > 1 else None,
        )
    return None, None


# Tote MarketType codes on a racing outcome's Prices[] -> the product name shown
# beside the tote price. Only codes seen live are mapped: "victote" (verified
# 2026-10-15 to equal TAB's own pool approximate, win AND place, for the same
# race) and "midtote" (docs/tradiebet_racing.txt). "sp" is starting price, not a
# tote, and is not carried.
_RACING_TOTE_TYPES = {"victote": "VIC tote", "midtote": "Mid Tote"}


def _racing_tote(outcome: dict) -> tuple[dict[str, float], str | None, dict]:
    """(headline tote extras, its product, every tote product) from the outcome's
    Prices[]: the headline is the FIRST known tote entry (the book's own order),
    and every known tote entry gets a column."""
    extras: dict[str, float] = {}
    headline = None
    totes: dict = {}
    for price in outcome.get("Prices", []):
        label = _RACING_TOTE_TYPES.get(price.get("MarketType"))
        if label is None:
            continue
        put_tote(totes, label, price.get("WinPrice"), price.get("PlacePrice"))
        if headline is None:
            put_extra(extras, TOTE_WIN, price.get("WinPrice"))
            put_extra(extras, TOTE_PLACE, price.get("PlacePrice"))
            headline = label if extras else None
            if headline is None:
                extras = {}
    return extras, headline, totes


def _straight_price(outcome: dict) -> float | None:
    """The decimal price for backing this outcome as a single bet. An
    outcome carries one entry per market type it's offered under, so the
    "straight" one is read explicitly rather than by position -- and a 0.0
    WinPrice (seen live on legs the book has pulled) means "not priced",
    not "even money"."""
    for price in outcome.get("Prices", []):
        if price.get("MarketType") == _STRAIGHT and price.get("WinPrice"):
            return price["WinPrice"]
    return None


def _nfl_money_line_market(payload: dict, align_fn=None) -> dict | None:
    """The fixture's moneyline market out of a per-match /markets payload,
    reshaped into the quick-markets market dict `_to_normalized` expects.

    NFL has no quick-markets board feed (see fetch_nfl_board), so the grid's
    moneyline is read from the same per-match payload the props come from.
    The market is identified by routing its Description through
    tradiebet_nfl_align_key rather than by matching "Money Line" here, so the
    grid's moneyline and the detail sheet's `match_winner` category can never
    disagree about which market that is. The _STRAIGHT guard keeps an
    SGM-only market -- NFL's "Match Winner" is exactly that -- from being read
    as a backable price.
    """
    for market in payload.get("Markets", []):
        if _STRAIGHT not in market.get("MarketTypes", []):
            continue
        if (align_fn or tradiebet_nfl_align_key)(market.get("Description", "")) != "match_winner":
            continue
        return {
            "Status": market.get("Status"),
            "IsLive": market.get("IsLive", False),
            "Outcomes": market.get("Outcomes", []),
        }
    return None


def _encode_event_id(
    event_key: str, event_type: str, event_subtype: str, master_event_key: str, names: list[tuple[str, str]]
) -> str:
    parts = [event_key, event_type, event_subtype, master_event_key]
    for short, full in names:
        parts += [short, full]
    return _ID_SEP.join(parts)


def _decode_event_id(event_id: str) -> tuple[str, str, str, str, list[tuple[str, str]]]:
    event_key, event_type, event_subtype, master_event_key, *names = event_id.split(_ID_SEP)
    return event_key, event_type, event_subtype, master_event_key, list(zip(names[0::2], names[1::2]))


def _full_name_label(label: str, names: list[tuple[str, str]]) -> str:
    """Swap the abbreviated competitor name an outcome is labelled with for
    the player's full name.

    Tradiebet labels every player-bearing outcome with the exact
    `Competitors[].Name` string, which is "Surname, Initials" ("Rocha, H",
    "Cerundolo, JM", "Gonzalez, S/Reyes-Varela, MA") -- verified across a
    full sweep of the live board: every straight-market outcome name either
    starts with one of the event's two competitor names or is a bare
    "Over"/"Under"/"Odd"/"Even". Only the name is replaced; whatever the
    market appended to it (" +1.5", " 2-0") is kept, so the result is the
    self-describing label props.build_outcome_rows clusters on ("Henrique
    Rocha +1.5").

    Leaving the abbreviation in place would *mostly* work -- props' token
    overlap treats a bare initial as a prefix of a first name -- but that is
    exactly the lossy shape tab_align_key refuses to align its correct-score
    market on: a lone initial prefix-matches any name starting with that
    letter, so it can spuriously pair with the *opponent*, merging two
    players' rows and overwriting a price. The full name is right there in
    the fixture's own `Name` field, so there's no reason to rely on it.

    Longest abbreviation first, so one competitor's name being a prefix of
    the other's ("Faria, J" / "Faria, Jo") can't shadow it.
    """
    for short, full in sorted(names, key=lambda pair: len(pair[0]), reverse=True):
        if label.startswith(short):
            return full + label[len(short) :]
    return label


def _to_normalized(
    event: dict, competition: str, head_to_head: dict | None, sport: str = "tennis"
) -> NormalizedEvent | None:
    """One fixture, priced off its Match Result market (absent whenever the
    book hasn't opened or has already settled that market -- the fixture
    still shows, with blank odds, same as every other bookie here)."""
    competitors = event.get("Competitors", [])
    if len(competitors) != 2:
        return None
    # The fixture `Name` is the only place full player names appear; the
    # Competitors list is the only place the abbreviated forms the markets
    # use appear. Both are needed -- see _full_name_label. Every one of the
    # 187 events observed live had exactly one " v " separator.
    sides = event.get("Name", "").split(" v ")
    if len(sides) != 2:
        return None

    odds_by_competitor: dict[str, float] = {}
    is_live = False
    if head_to_head is not None and head_to_head.get("Status") == "Open":
        is_live = head_to_head.get("IsLive", False)
        for outcome in head_to_head.get("Outcomes", []):
            if outcome.get("Scratched"):
                continue
            price = _straight_price(outcome)
            if price is not None:
                odds_by_competitor[outcome["Name"]] = price

    names = [(competitor["Name"], side.strip()) for competitor, side in zip(competitors, sides)]
    return NormalizedEvent(
        bookie="tradiebet",
        event_id=_encode_event_id(
            event["EventKey"], event["EventType"], event["EventSubType"], event["MasterEventKey"], names
        ),
        sport=sport,
        competition=competition,
        start_time=_start_time(event["StartTime"]),
        side_a=names[0][1],
        side_b=names[1][1],
        # Keyed on the outcome's own name rather than its position: the
        # Match Result outcomes are numbered from a per-event counter that
        # keeps climbing across markets (5/6 on one event, 19/20 on
        # another), so there is no fixed "outcome 1 is the home side".
        odds_a=odds_by_competitor.get(names[0][0]),
        odds_b=odds_by_competitor.get(names[1][0]),
        is_live=is_live,
    )


_HOME_AWAY_TEAM_TOTAL_RE = re.compile(
    r"^(?:(?:1st|2nd) Half |1st Quarter )?(Home|Away) Team Total Points (?:Over/Under|Odd/Even)"
)


class TradiebetClient(BookieClient):
    name = "tradiebet"
    poll_interval_seconds = 15.0

    def __init__(self) -> None:
        self._session = requests.Session()
        instrument_session(self._session, self.name)

    def fetch_tennis_events(self) -> list[NormalizedEvent]:
        master = self._get(MASTER_EVENTS_URL)

        events: dict[str, tuple[dict, str]] = {}
        for master_event in master.get("MasterEvents", []):
            competition = _competition(master_event.get("Master", {}).get("Name", ""))
            for event in master_event.get("Events", []):
                # `Open` is the book's own "still taking bets on this
                # fixture" flag, and it's the only thing separating a live
                # board from a listing that also carries every already-
                # finished fixture of the tournament (71 of 187 live).
                if not event.get("Open") or not event.get("Visible", True):
                    continue
                events[event["EventKey"]] = (event, competition)

        head_to_head = self._head_to_head_markets(list(events))
        normalized = []
        for event_key, (event, competition) in events.items():
            event_normalized = _to_normalized(event, competition, head_to_head.get(event_key))
            if event_normalized is not None:
                normalized.append(event_normalized)
        return normalized

    # -- MLB ---------------------------------------------------------------

    def fetch_mlb_events(self) -> list[NormalizedEvent]:
        master = self._get(MLB_MASTER_EVENTS_URL)

        events: dict[str, tuple[dict, str]] = {}
        for master_event in master.get("MasterEvents", []):
            master_name = master_event.get("Master", {}).get("Name", "")
            if MLB_MASTER_NAME_SUBSTR not in master_name:
                continue
            competition = _competition(master_name)
            for event in master_event.get("Events", []):
                if not event.get("Open") or not event.get("Visible", True):
                    continue
                events[event["EventKey"]] = (event, competition)

        head_to_head = self._head_to_head_markets(list(events))
        normalized = []
        for event_key, (event, competition) in events.items():
            event_normalized = _to_normalized(event, competition, head_to_head.get(event_key), sport="mlb")
            if event_normalized is not None:
                normalized.append(event_normalized)
        return normalized

    def fetch_mlb_match_props(self, event_id: str) -> list[PropCategory]:
        return self._build_categories(event_id, tradiebet_mlb_align_key)

    # -- AFL / NRL ---------------------------------------------------------
    # Same whole-board master-events + quick-markets moneyline path as MLB
    # (per-match tier for props, no bulk sweep). AFL's props are just
    # H2H/line/total, so it reuses the plain _build_categories; NRL adds
    # per-team totals (bare "Over N.5" -> reattach team) and win-only
    # tryscorer ladders (split per player), handled by _build_footy_categories.

    def fetch_afl_events(self) -> list[NormalizedEvent]:
        return self._fetch_footy_events(
            AFL_MASTER_EVENTS_URL, (AFL_MASTER_NAME_SUBSTR,), (), sport="afl"
        )

    def fetch_afl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._build_footy_categories(
            event_id, tradiebet_afl_align_key, tradiebet_afl_goals_threshold, "afl_player_goals"
        )

    def fetch_nrl_events(self) -> list[NormalizedEvent]:
        return self._fetch_footy_events(
            NRL_MASTER_EVENTS_URL, (NRL_MASTER_NAME_SUBSTR,), (NRL_MASTER_NAME_EXCLUDE,), sport="nrl"
        )

    def fetch_nrl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._build_footy_categories(
            event_id, tradiebet_nrl_align_key, tradiebet_nrl_tries_threshold, "nrl_player_tries"
        )

    # -- NFL ---------------------------------------------------------------
    # Same whole-board master-events path as AFL, and NFL's props are likewise
    # plain H2H/line/total, so it reuses the plain _build_categories -- no
    # team-total/tryscorer reshaping. It differs from AFL/NRL/MLB in ONE way,
    # and that difference makes it a bulk (board) bookie rather than a
    # per-match one:
    #
    # NFL does NOT use the quick-markets board moneyline the other sports do.
    # The rollout's caveat turned out to be the permanent state, confirmed live
    # 2026-08-07 with a full 16-fixture Week 1 slate listed: POST /quick-markets
    # returns zero EventQuickMarkets for every american-football event key (all
    # 16 at once, not just a short probe), so _fetch_footy_events would price
    # the whole NFL grid at None. The prices are there -- just only in the
    # per-match GET /markets "Money Line (Including Overtime)" market.
    #
    # So NFL is served as a BOARD instead: one /markets download per fixture
    # yields that match's moneyline AND its props together. That costs nothing
    # extra over the per-match tier it replaces -- with a 16-game slate under
    # datastore.CHUNK (20), the market _Scanner was already fetching every
    # fixture's /markets each tick, plus a quick-markets call that returned
    # nothing -- and it lands the grid odds and the arb counts from the same
    # snapshot rather than two overlapping ones.
    #
    # The SGM-vs-straight split matters here and is handled: NFL's headline
    # markets ("Match Winner", "Match Points Handicap", ...) are priced
    # same-game-multi ONLY -- not backable standalone -- and the four straight
    # markets are the OT-inclusive ones. _categories_from_payload's _STRAIGHT
    # filter drops the SGM legs, and the moneyline below reads a straight price
    # via the same _to_normalized path, so no SGM price ever reaches the grid or
    # the arb math.

    def fetch_nfl_events(self) -> list[NormalizedEvent]:
        return self.fetch_nfl_board()[0]

    def fetch_nfl_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        return self._us_board(NFL_MASTER_EVENTS_URL, NFL_MASTER_NAME_SUBSTR, "nfl", tradiebet_nfl_align_key)

    # NBA: the same per-fixture /markets board as NFL (verified live
    # 2026-11-03 on the "2026/2027 NBA - Regular Season" master).
    def fetch_nba_events(self) -> list[NormalizedEvent]:
        return self.fetch_nba_board()[0]

    def fetch_nba_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        return self._us_board(NBA_MASTER_EVENTS_URL, NBA_MASTER_NAME_SUBSTR, "nba", tradiebet_nba_align_key)

    def fetch_nba_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        wanted = set(event_ids)
        return {eid: cats for eid, cats in self.fetch_nba_board()[1].items() if eid in wanted}

    def fetch_nba_match_props(self, event_id: str) -> list[PropCategory]:
        return self._build_categories(event_id, tradiebet_nba_align_key)

    # -- College -----------------------------------------------------------

    def _college_board(self, sport: str) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        url, align = (
            (NBA_MASTER_EVENTS_URL, tradiebet_nba_align_key) if sport == "ncaab"
            else (NFL_MASTER_EVENTS_URL, tradiebet_nfl_align_key)
        )
        events, props = self._us_board(url, _is_college_master, sport, align)
        return events, {eid: rekey_categories(cats, sport) for eid, cats in props.items()}

    def fetch_ncaab_events(self) -> list[NormalizedEvent]:
        return self._college_board("ncaab")[0]

    def fetch_ncaab_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        return self._college_board("ncaab")

    def fetch_ncaab_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        wanted = set(event_ids)
        return {eid: cats for eid, cats in self._college_board("ncaab")[1].items() if eid in wanted}

    def fetch_ncaab_match_props(self, event_id: str) -> list[PropCategory]:
        return rekey_categories(self._build_categories(event_id, tradiebet_nba_align_key), "ncaab")

    def fetch_ncaaf_events(self) -> list[NormalizedEvent]:
        return self._college_board("ncaaf")[0]

    def fetch_ncaaf_board(self) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        return self._college_board("ncaaf")

    def fetch_ncaaf_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        wanted = set(event_ids)
        return {eid: cats for eid, cats in self._college_board("ncaaf")[1].items() if eid in wanted}

    def fetch_ncaaf_match_props(self, event_id: str) -> list[PropCategory]:
        return rekey_categories(self._build_categories(event_id, tradiebet_nfl_align_key), "ncaaf")

    def _us_board(self, master_url: str, name_substr, sport: str, align_fn) -> tuple[list[NormalizedEvent], dict[str, list[PropCategory]]]:
        master = self._get(master_url)
        fixtures: list[tuple[dict, str]] = []
        now = datetime.now(timezone.utc)
        horizon = ex_horizon(sport)
        for master_event in master.get("MasterEvents", []):
            master_name = master_event.get("Master", {}).get("Name", "")
            if not (name_substr(master_name) if callable(name_substr) else name_substr in master_name):
                continue
            competition = _competition(master_name)
            for event in master_event.get("Events", []):
                if not event.get("Open") or not event.get("Visible", True):
                    continue
                try:
                    start = datetime.fromtimestamp(int(event["StartTime"]) / 1000.0, tz=timezone.utc)
                except (KeyError, TypeError, ValueError, OSError):
                    start = None
                if start is not None and not (-_FIXTURE_LIVE_KEEP <= start - now <= horizon):
                    continue  # outside the event window: never shown, so never fetched
                fixtures.append((event, competition))

        events: list[NormalizedEvent] = []
        props: dict[str, list[PropCategory]] = {}
        tally = AttemptTally()
        for event, competition in fixtures:
            tally.attempt()
            try:
                payload = self._get(MARKETS_URL.format(event_key=event["EventKey"]))
            except Exception as exc:  # noqa: BLE001 -- one bad fixture must not lose the slate
                tally.fail(exc)
                continue
            normalized = _to_normalized(
                event, competition, _nfl_money_line_market(payload, align_fn), sport=sport
            )
            if normalized is None:
                continue
            events.append(normalized)
            names = [
                (competitor["Name"], side.strip())
                for competitor, side in zip(event.get("Competitors", []), event.get("Name", "").split(" v "))
            ]
            props[normalized.event_id] = self._categories_from_payload(
                payload, names, align_fn
            )
        tally.raise_if_all_failed("fixture")
        return events, props

    def fetch_nfl_all_props(self, event_ids: list[str]) -> dict[str, list[PropCategory]]:
        wanted = set(event_ids)
        return {
            event_id: categories
            for event_id, categories in self.fetch_nfl_board()[1].items()
            if event_id in wanted
        }

    def fetch_nfl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._build_categories(event_id, tradiebet_nfl_align_key)

    # -- Horse racing ------------------------------------------------------

    def race_url(self, race: RaceEvent) -> str | None:
        """https://www.tradie.bet/markets/racing/{horse-racing|harness|greyhounds}/aus-nz/{meetingKey}/{n},
        the meeting key being the event id without its trailing race number
        (it can hold spaces: "2026-10-16-t-gloucester park-au"). Verified live 2026-10-16 for all three codes."""
        code = {THOROUGHBRED: "horse-racing", HARNESS: "harness", GREYHOUND: "greyhounds"}.get(race.race_type)
        meeting, _, number = race.event_id.rpartition("-")
        if code is None or not meeting:
            return None
        return f"https://www.tradie.bet/markets/racing/{code}/aus-nz/{quote(meeting)}/{number}"

    def fetch_racing_board(self) -> list[RaceEvent]:
        """The soonest AU races across all three codes (thoroughbred, harness, greyhound) (up to RACING_MAX_RACES, within
        RACING_BOARD_HORIZON) with their full fields and decimal fixed win/place
        odds.

        One POST to next-to-go/batch lists the soonest thoroughbred races (the
        aus-nz code group; a rolling "next to go" feed, so it's horizon-filtered
        directly rather than by date), filtered to AU by the event's own Country
        and not-yet-jumped within the horizon. Each surviving race then costs one
        markets/{EventKey} call for its priced field. A single race whose markets
        fetch fails is skipped rather than aborting the sweep -- one bad race
        drops to the same safe "no price from this book" state as a race
        Tradiebet simply isn't pricing. See docs/tradiebet_racing.txt."""
        now = datetime.now(timezone.utc)
        frm = now - RACING_JUMP_GRACE
        to = now + RACING_BOARD_HORIZON
        body = {
            "EventList": [
                {"EventType": event_type, "EventSubType": ["aus-nz"], "Group": "racing"}
                for event_type in _RACING_TYPE_BY_EVENT_TYPE
            ],
            "ResultLimit": _RACING_RESULT_LIMIT,
        }
        try:
            payload = self._post(RACING_NEXT_TO_GO_URL, body)
        except Exception:  # noqa: BLE001 -- reported by the engine's poll wrapper as a failed tick
            return []
        listed_at = time.time()  # each event's Open flag below is as of this call

        candidates: list[tuple[datetime, dict, str]] = []  # (start, event, race_type)
        for event in payload.get("Events", []):
            race_type = _RACING_TYPE_BY_EVENT_TYPE.get(event.get("EventType"))
            if race_type is None:
                continue  # not one of the three AU codes we carry
            if event.get("Country") != RACING_AU_COUNTRY:
                continue
            # A shut race (Open false) is kept -- no markets call, see below --
            # so the board can mark it closed rather than drop it.
            start = _start_time(event["StartTime"]) if event.get("StartTime") else None
            if start is None or not (frm <= start <= to):
                continue
            candidates.append((start, event, race_type))

        candidates.sort(key=lambda se: se[0])
        shut = [c for c in candidates if not c[1].get("Open", True)]
        candidates = [c for c in candidates if c[1].get("Open", True)][:RACING_MAX_RACES]
        # A shut race costs no markets call: its last open card stands, marked
        # closed (book_open False) -- what history's close-lag record reads.
        # Never seen open this run -> nothing to show.
        last = self.__dict__.setdefault("_racing_last_open", {})
        events: list[RaceEvent] = []
        for _start, event, _race_type in shut:
            prev = last.get(event.get("EventKey"))
            if prev is not None:
                events.append(replace(prev, book_open=False, book_status="Open=False", book_status_at=listed_at))
        keep = {c[1].get("EventKey") for c in candidates + shut}
        for k in [k for k in last if k not in keep]:
            del last[k]
        tally = AttemptTally()
        for start, event, race_type in candidates:
            tally.attempt()
            try:
                race_event = self._build_race_event(event, start, race_type)
            except Exception as exc:  # noqa: BLE001 -- one race must not sink the sweep
                tally.fail(exc)
                continue
            if race_event is not None:
                if race_event.book_open:
                    last[event.get("EventKey")] = race_event
                events.append(race_event)
        tally.raise_if_all_failed("racing race card")
        return events

    def _build_race_event(self, event: dict, start: datetime, race_type: str) -> RaceEvent | None:
        """Assemble one race's RaceEvent: runners (number/name/scratched + fixed
        win/place) from its markets call, barrier joined from the board event's
        own Competitors by saddlecloth number. None when the race carries no
        usable field."""
        event_key = event["EventKey"]
        payload = self._get(MARKETS_URL.format(event_key=quote(event_key)))
        markets = payload.get("Markets") or []
        if not markets:
            return None

        barrier_by_number = {
            c.get("Number"): c.get("Barrier")
            for c in event.get("Competitors", [])
            if c.get("Number") is not None
        }

        runners: list[RaceRunner] = []
        tote_product = None
        for outcome in markets[0].get("Outcomes", []):
            number = outcome.get("Number")
            if number is None:
                continue  # no saddlecloth number => no cross-bookie key; never invent one
            win, place = _racing_fixed_prices(outcome)
            barrier = barrier_by_number.get(number)
            extras, product, totes = ({}, None, {}) if outcome.get("Scratched") else _racing_tote(outcome)
            tote_product = tote_product or product
            runners.append(
                RaceRunner(
                    number=int(number),
                    name=outcome.get("Name") or "",
                    win_odds=win,
                    place_odds=place,
                    scratched=bool(outcome.get("Scratched")),
                    barrier=int(barrier) if isinstance(barrier, int) and barrier > 0 else None,
                    extras=extras,
                    totes=totes,
                )
            )
        if not runners:
            return None

        venue = event.get("Venue") or ""
        return RaceEvent(
            bookie="tradiebet",
            event_id=event_key,
            race_type=race_type,
            venue=venue,
            race_number=int(event["Number"]),
            start_time=start,
            runners=tuple(runners),
            country=event.get("Country"),
            meeting_name=venue,
            tote_product=tote_product,
            # The race market's own Status from this poll's markets call
            # ("Open" while taking bets, live 2026-10-16); the next-to-go
            # event's Open flag covers it once shut (see fetch_racing_board).
            book_open=(markets[0].get("Status") == "Open") if markets[0].get("Status") else None,
            book_status=markets[0].get("Status") or None,
            book_status_at=time.time() if markets[0].get("Status") else None,  # just after the markets call
        )

    def _fetch_footy_events(
        self,
        master_url: str,
        include_substrs: tuple[str, ...],
        exclude_substrs: tuple[str, ...],
        sport: str,
    ) -> list[NormalizedEvent]:
        """One sport's whole board, priced off quick-markets like fetch_mlb_events
        -- restricted to master events whose Name contains every `include_substrs`
        token and none of `exclude_substrs` (the latter drops the co-listed
        women's / overseas leagues that share a sport slug)."""
        master = self._get(master_url)
        events: dict[str, tuple[dict, str]] = {}
        for master_event in master.get("MasterEvents", []):
            master_name = master_event.get("Master", {}).get("Name", "")
            if not all(sub in master_name for sub in include_substrs):
                continue
            if any(sub in master_name for sub in exclude_substrs):
                continue
            competition = _competition(master_name)
            for event in master_event.get("Events", []):
                if not event.get("Open") or not event.get("Visible", True):
                    continue
                events[event["EventKey"]] = (event, competition)

        head_to_head = self._head_to_head_markets(list(events))
        normalized = []
        for event_key, (event, competition) in events.items():
            event_normalized = _to_normalized(event, competition, head_to_head.get(event_key), sport=sport)
            if event_normalized is not None:
                normalized.append(event_normalized)
        return normalized

    def _build_footy_categories(
        self, event_id: str, align_key_fn, ladder_threshold_fn, ladder_align_key
    ) -> list[PropCategory]:
        """Like _build_categories, but with two shapes shared by AFL and NRL:
        a per-team total's bare "Over N.5" outcomes get the team name
        reattached (from the market Description's Home/Away -- NRL only so
        far), and a win-only player ladder's outcomes (`ladder_threshold_fn`
        returns its threshold, e.g. NRL's Anytime Tryscorer -> 1, AFL's
        Anytime Goalscorer -> 1) are each split into their own single-outcome
        PropLine keyed to (player, threshold) -- gated to `ladder_align_key`
        so unrelated players never form a false market."""
        event_key, _event_type, _event_subtype, _master_event_key, names = _decode_event_id(event_id)
        home_full = names[0][1] if len(names) > 0 else ""
        away_full = names[1][1] if len(names) > 1 else ""
        payload = self._get(MARKETS_URL.format(event_key=event_key))

        lines_by_key: dict[str, list[PropLine]] = defaultdict(list)
        fallback_labels: dict[str, str] = {}
        for market in payload.get("Markets", []):
            if _STRAIGHT not in market.get("MarketTypes", []):
                continue
            if market.get("Status") != "Open":
                continue
            description = market["Description"]
            priced = [
                (outcome, price)
                for outcome in market.get("Outcomes", [])
                if not outcome.get("Scratched") and (price := _straight_price(outcome)) is not None
            ]
            if not priced:
                continue
            align_key = align_key_fn(description)
            fallback_labels.setdefault(align_key, description)

            threshold = ladder_threshold_fn(description)
            if align_key == ladder_align_key and threshold is not None:
                # Win-only tryscorer ladder: one single-outcome PropLine per
                # player, never a shared PropLine (see props docstring).
                for outcome, price in priced:
                    player = _full_name_label(outcome["Name"], names)
                    lines_by_key[align_key].append(
                        PropLine(outcomes=[PropOutcome(label=n_plus_over_label(player, threshold), price=price)])
                    )
                continue

            side = tradiebet_nrl_team_side(description) if align_key.startswith("nrl_team_total") else None
            team_prefix = home_full if side == "home" else away_full if side == "away" else None
            outcomes = []
            for outcome, price in priced:
                label = _full_name_label(outcome["Name"], names)
                if team_prefix:  # bare "Over 17.5" -> "Newcastle Knights Over 17.5"
                    label = f"{team_prefix} {label}"
                outcomes.append(PropOutcome(label=label, price=price))
            lines_by_key[align_key].append(PropLine(outcomes=outcomes))

        return [
            PropCategory(
                align_key=align_key,
                label=label_for(align_key, fallback=fallback_labels[align_key]),
                lines=lines,
            )
            for align_key, lines in lines_by_key.items()
        ]

    def _head_to_head_markets(self, event_keys: list[str]) -> dict[str, dict]:
        """Every fixture's Match Result market in ONE request. `quick-markets`
        takes a list of event keys and returns each one's headline markets
        (Type "HeadToHead" plus the primary "Line"); a key with nothing
        priced is simply absent from the response."""
        if not event_keys:
            return {}
        payload = self._post(QUICK_MARKETS_URL, {"EventKeys": event_keys})
        markets = {}
        for entry in payload.get("EventQuickMarkets", []):
            for market in entry.get("Markets", []):
                if market.get("Type") == "HeadToHead":
                    markets[entry["EventKey"]] = market["Market"]
                    break
        return markets

    def fetch_match_props(self, event_id: str) -> list[PropCategory]:
        """All markets for one match in a single response. The site itself
        asks per market group (`POST /markets` with a `Group`, after a
        `/groups` call to find out which groups this match has); the
        by-event-key GET returns every group at once, verified live to be
        exactly the union of the per-group responses."""
        return self._build_categories(event_id, tradiebet_align_key)

    def match_url(self, event: NormalizedEvent) -> str | None:
        """https://www.tradie.bet/markets/sport/{EventType}/{EventSubType}/{MasterEventKey}/{EventKey}
        Confirmed live (2026-07-23) against a real address-bar URL copied off
        a WTA Prague doubles match page -- every segment matched the
        fixture's own EventType/EventSubType/MasterEventKey/EventKey
        byte-for-byte (docs/tradiebet.txt section 8 previously left this
        unknown for lack of a captured match page). Reused as-is for
        baseball: same host, same routing scheme, same field names
        (EventType "baseball", EventSubType "major-league-baseball") on
        every MLB fixture observed live -- not independently re-confirmed in
        a browser, but there's no per-sport branch to get wrong since every
        segment is read straight off the fixture rather than guessed."""
        event_key, event_type, event_subtype, master_event_key, _names = _decode_event_id(event.event_id)
        if not event_type or not event_subtype or not master_event_key:
            return None
        return f"https://www.tradie.bet/markets/sport/{event_type}/{event_subtype}/{master_event_key}/{event_key}"

    def _build_categories(self, event_id: str, align_key_fn) -> list[PropCategory]:
        event_key, _event_type, _event_subtype, _master_event_key, names = _decode_event_id(event_id)
        payload = self._get(MARKETS_URL.format(event_key=event_key))
        return self._categories_from_payload(payload, names, align_key_fn)

    def _categories_from_payload(self, payload: dict, names, align_key_fn) -> list[PropCategory]:
        """_build_categories' body, split out so a caller that already holds the
        /markets payload (fetch_nfl_board) can build the categories from it
        without paying for the same download twice."""
        lines_by_key: dict[str, list[PropLine]] = defaultdict(list)
        fallback_labels: dict[str, str] = {}
        for market in payload.get("Markets", []):
            if _STRAIGHT not in market.get("MarketTypes", []):
                continue  # an SGM leg, not a backable price -- see the module docstring
            if market.get("Status") != "Open":  # also Suspended / Closed / Settled
                continue
            description = market["Description"]
            # A per-team total named only "Home Team"/"Away Team" ("1st Half
            # Home Team Total Points Over/Under +12.5") gets its team
            # re-attached: the event id's first name is the home side,
            # checked on every NFL game 2026-11-04 (and NRL before it).
            side = _HOME_AWAY_TEAM_TOTAL_RE.match(description)
            team_prefix = None
            if side and len(names) >= 2:
                team_prefix = names[0][1] if side.group(1) == "Home" else names[1][1]

            outcomes = [
                PropOutcome(
                    label=(f"{team_prefix} " if team_prefix else "") + _full_name_label(outcome["Name"], names),
                    price=price,
                )
                for outcome in market.get("Outcomes", [])
                if not outcome.get("Scratched") and (price := _straight_price(outcome)) is not None
            ]
            if not outcomes:
                continue
            # Every tradiebet market is already one betting line -- each rung
            # of a ladder is its own market, named with its own line ("Handicap
            # Games -2.5", "Total Games Over/Under +21.5") -- so there's nothing
            # to split, unlike pointsbet.py. A market that lost a leg above (an
            # unpriced or scratched outcome) is left short rather than dropped:
            # every arb-eligible market here is two-legged, so a one-legged
            # remnant forms no candidate market in build_outcome_rows and can't
            # be mistaken for an exhaustive one.
            align_key = align_key_fn(description)
            fallback_labels.setdefault(align_key, description)
            lines_by_key[align_key].append(PropLine(outcomes=outcomes))

        return [
            PropCategory(
                align_key=align_key,
                label=label_for(align_key, fallback=fallback_labels[align_key]),
                lines=lines,
            )
            for align_key, lines in lines_by_key.items()
        ]

    def _get(self, url: str) -> dict:
        response = self._session.get(url, headers=HEADERS, timeout=20)
        response.raise_for_status()
        return response.json()

    def _post(self, url: str, payload: dict) -> dict:
        response = self._session.post(url, json=payload, headers=HEADERS, timeout=30)
        response.raise_for_status()
        return response.json()

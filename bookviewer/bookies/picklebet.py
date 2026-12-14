"""Picklebet (picklebet.com) tennis client.

Reference: docs/picklebet.txt. Picklebet is a skin of Skrilla, whose entire
odds board lives in a **public, read-only Google Firestore** database
(project `skrilla-c517f`, database `skrilla-sydney`) -- the web app streams
it over Firestore's Listen channel, but the same documents are served by
the plain Firestore REST API with no key, cookie or auth of any kind
(confirmed live). So there is no bespoke odds endpoint to reverse-engineer:
this client just reads Firestore documents.

  runQuery on `bettingEvents`  -- every current tennis event in ONE request,
      filtered to sport==TENNIS AND mainMarket.status==ACTIVE. The event doc
      embeds its own moneyline (`mainMarket`, a WINNER market) with both
      players' names and decimal odds, so the whole overview is that single
      call. (Two equality filters are served by Firestore's zigzag merge over
      the default single-field indexes -- no composite index needed.)
  GET  bettingEvents/{id}/markets  -- one match's full market breakdown, the
      `markets` subcollection. One request per match, so this stays in the
      arb scanner's per-match tier (see BookieClient.fetch_all_props), same
      as ladbrokes/sportsbet.

THE ONE REAL TRAP -- exactly tradiebet's: every market ships TWICE. The
singly-backable copy carries `allowedSelectionTypes` containing
"SingleOutcome" (or "Exotic"); the same market also appears as a
same-event-multi *leg* (`allowedSelectionTypes` == ["SameEventMulti"]) under
a *different, richer-looking* marketType vocabulary -- "GAMESOVERUNDERMATCH",
"HANDICAPGAMESMATCH", "SET_WINNER", "PLAYER_GAMES_OVER_UNDER_MATCH", and so
on. Those are priced to be combined into a multi, not backed on their own;
treating them as prices would fabricate arbs on bets nobody can place. Only
the SingleOutcome/Exotic markets are read here -- the same filter the web
app's own Firestore query uses (ARRAY_CONTAINS_ANY [SingleOutcome, Exotic]).
Right at the tape (a match about to start), the singly-backable copies get
pulled and only the SGM legs remain, so a near-live match legitimately shows
few or no props -- that is correct, not a parse failure.

The moneyline single is the event doc's `mainMarket`; the subcollection's
own MATCH_WINNER market is SGM-only, so match props re-reads mainMarket for
the Match Winner category rather than the subcollection.

Odds are already decimal doubles in the source (`odds`), so nothing is
converted. Prices/lines carry no separate structured field on the outcome:
handicap and over/under lines are on the *market* (`attributes.handicap` /
`attributes.threshold`) and spelled into each outcome's own name, which is
already self-describing ("Van Assche, Luca (-4.5)", "Over 22.5") -- so the
outcome name is used as the cluster label as-is wherever it already carries
the player and line, and rebuilt only where it doesn't. Three cases need a
rebuild before they line up with other bookies:

  * per-player games total (HOME_/AWAY_TOTAL_GAMES): outcomes are a bare
    "Over 8.5", the player named only in the market -- re-attached.
  * set-betting / set correct-score (CORRECT_SCORE, SETN_CORRECT_SCORE):
    outcomes are a bare home:away scoreline "2:1"/"6:4" tagged with the
    WINNING competitor's id -- rebuilt to the winner-named "<player> 2-1"
    form (see _scoreline_label), the same shape ladbrokes/tab/unibet use.
  * total sets ships twice as two singly-backable markets (TOTAL_SETS and
    the "Match sets - Over 2.5"-labelled SETS_OVER_UNDER_MATCH) -- deduped
    per threshold, preferring TOTAL_SETS, so neither the sheet nor the arb
    scanner sees the same line twice.
"""
from __future__ import annotations

import re
import time
from collections import defaultdict
from dataclasses import replace
from datetime import datetime, timezone

import requests

from ..models import NormalizedEvent, RaceEvent, RaceRunner
from ..racing import (
    GREYHOUND,
    HARNESS,
    RACING_BOARD_HORIZON,
    RACING_JUMP_GRACE,
    RACING_MAX_RACES,
    THOROUGHBRED,
    TOP2,
    TOP3,
    TOP4,
    put_extra,
)
from ..props import (
    MLB_PLAYER_PROP_ALIGN_KEYS,
    PICKLEBET_FOOTY_PLAYER_KEYS,
    PropCategory,
    PropLine,
    PropOutcome,
    label_for,
    mlb_player_over_label,
    n_plus_over_label,
    picklebet_afl_align_key,
    picklebet_align_key,
    picklebet_nba_align_key,
    picklebet_nfl_align_key,
    picklebet_nrl_align_key,
)
from ..request_log import instrument_session
from .base import AttemptTally, BookieClient

_PROJECT = "skrilla-c517f"
_DATABASE = "skrilla-sydney"
_DOCUMENTS = (
    f"https://firestore.googleapis.com/v1/projects/{_PROJECT}/databases/{_DATABASE}/documents"
)
_RUN_QUERY_URL = f"{_DOCUMENTS}:runQuery"

# Comfortably above any realistic count of concurrently-active tennis events
# (61 observed live on a busy board). runQuery has no pagination here, so this
# is the hard ceiling; bumped well past the real number the same way
# ladbrokes.py/sportsbet.py bump their own list sizes.
_EVENT_LIMIT = 1000

# A singly-backable market is one you can place on its own. Every other
# market is a same-event-multi leg under a parallel marketType vocabulary --
# see the module docstring. This is the whole ballgame: read only these.
_SINGLE_SELECTION_TYPES = {"SingleOutcome", "Exotic"}

# Per-player whole-match games total ("Ferreira Silva, Frederico total games")
# names the player only in the market name; its outcomes are a bare
# "Over 8.5"/"Under 8.5". Re-attach the name so the outcomes carry the player
# the way props.build_outcome_rows clusters on -- same fix sportsbet.py and
# ladbrokes.py apply to their equivalents.
_PLAYER_TOTAL_GAMES_NAME_RE = re.compile(r"^(.+?)\s+total games$", re.IGNORECASE)

# Set-scoped markets tag the set on `attributes`, but the field naming is
# inconsistent across Skrilla's own market families: the singly-backable
# "SETN_*" markets store the set number in `periodType` (an int) and the
# literal "SET" in `period`, the reverse of the intuitive reading. Rather
# than trust one key, the number is whichever of the two is an int; the
# market name ("1st set - winner") is the fallback.
_ORDINAL_SET_RE = re.compile(r"(\d+)(?:st|nd|rd|th)\s+set", re.IGNORECASE)

# The scoreline markets (CORRECT_SCORE, SETN_CORRECT_SCORE) whose outcomes
# need winner-naming -- match_set_betting and any set{n}_correct_score.
_SET_CORRECT_SCORE_KEY_RE = re.compile(r"^set\d+_correct_score$")

# A scoreline outcome name: a bare "a:b" in home:away order ("2:1", "6:4",
# "7:6"). Just used to split the two numbers; the sign of who won is read
# off the outcome's competitorId, not this string -- see _scoreline_label.
_SCORELINE_RE = re.compile(r"^(\d+)\s*:\s*(\d+)$")

# The redundant total-sets copy (SETS_OVER_UNDER_MATCH) prefixes its
# outcomes "Match sets - Over 2.5"; stripped so its line clusters (and
# dedupes) with TOTAL_SETS's bare "Over 2.5".
_TOTAL_SETS_PREFIX_RE = re.compile(r"^Match sets - ")

# "Detroit Tigers total (incl. extra innings)" -- team_total_runs' bare
# Over/Under outcomes need this reattached, same shape as
# _PLAYER_TOTAL_GAMES_NAME_RE's tennis equivalent.
_MLB_TEAM_TOTAL_NAME_RE = re.compile(r"^(.+?)\s+total\s+\(incl\. extra innings\)$", re.IGNORECASE)

# MLB player/pitcher prop outcome: "Jim Jarvis 1+", "Chris Sale 7+" -- read off
# the outcome's own `abbreviation` field (present on every PLAYER_NUMBEROFEVENTS_*
# outcome verified live), not the market's shared `name` ("Player Hits"), since
# one market bundles every player's every threshold as separate outcomes. See
# _PICKLEBET_MATCH_MAP's MLB player-prop entries in props.py for why this needs
# splitting into one PropLine per (player, threshold) rather than the generic
# one-PropLine-per-market path every other market here uses.
_MLB_PLAYER_PROP_RE = re.compile(r"^(.+?)\s+(\d+)\+$")

MLB_TOURNAMENT_NAME = "MLB"
# AFL/NRL sport enums (the `sport` field on bettingEvents) + the tournament
# name each is filtered to. NRL's sport also carries NRLW and Super League, so
# it's restricted to the "NRL" tournament the way MLB is (women's teams carry a
# "Women"/"W" suffix and wouldn't cross-match anyway, but excluding up front
# keeps the men's slate clean). Verified live 2026-07-24.
AFL_SPORT_ENUM = "AUSSIE_RULES"
AFL_TOURNAMENT_NAME = "AFL"
NRL_SPORT_ENUM = "RUGBY_LEAGUE"
NRL_TOURNAMENT_NAME = "NRL"
# NFL shares the sport==AMERICAN_FOOTBALL slate (like MLB shares BASEBALL),
# filtered to the "NFL" tournament. Its spread/total ship one-doc-per-line with
# self-labelled outcomes -- the MLB HANDICAP_INC_EI/TOTAL_INC_EI shape, not the
# AFL/NRL ladder -- so it rides the MLB _build_props path, not the footy one.
# Verified live 2026-07-26.
NFL_SPORT_ENUM = "AMERICAN_FOOTBALL"
NFL_TOURNAMENT_NAME = "NFL"
NBA_SPORT_ENUM = "BASKETBALL"
NBA_TOURNAMENT_NAME = "NBA"

# -- Horse racing ----------------------------------------------------------
# Racing is NOT in the `bettingEvents` collection the sports paths query -- it
# lives in a PARALLEL Firestore collection, `racingEvents`, with its runners in
# a `competitors` subcollection and its prices in a `markets` subcollection (the
# same public no-auth Firestore this whole client reads). Discovered live
# 2026-07-26 from picklebet.com's racing JS bundle; see docs/picklebet_racing.txt.
# The event doc carries sport/venue/number/scheduledStartTimeTs; the win/place
# FIXED odds come off the markets subcollection.
_RACING_EVENTS = f"{_DOCUMENTS}/racingEvents"
# racingEvents.sport enum -> our canonical race_type. All three AU codes are
# carried (they never cross-match; racing.py) -- the query filters sport IN these
# keys and each event's own sport is mapped back. (The JS's own enum set.)
_RACING_TYPE_BY_SPORT = {
    "HORSE_RACING": THOROUGHBRED,
    "HARNESS_RACING": HARNESS,
    "GREYHOUNDS": GREYHOUND,
}
# racingEvents.status "OPEN" is bettable (pre/in-play); "FINAL" is resulted.
RACING_STATUS_OPEN = "OPEN"
# racingEvents.venueCountry -- restrict to the AU domestic card.
RACING_AU_COUNTRY = "AU"
# The FIXED win/place markets. Picklebet ships each race's win market TWICE:
# marketType "RACING_WINNER" carries real decimal FIXED odds, while
# "RACING_WINNER_SP" is the Starting-Price/tote market whose every outcome is a
# flat odds==1 placeholder (no real price until the race is run) -- verified
# live. Only the fixed markets are read here (SP would fabricate a dutch on
# unpriceable legs). The fixed markets open as a race nears its jump; a race too
# far out has only the SP market, so its runners get win_odds None (correct: no
# fixed price from this book yet), exactly the tote/fixed timing every AU racing
# book has.
RACING_WIN_MARKET = "RACING_WINNER"
RACING_PLACE_MARKET = "RACING_PLACE"
# Fixed Top-N markets (verified live 2026-10-15: real decimal prices, singly
# backable -- allowedSelectionTypes carries "SingleOutcome"). Their "_SP" twins
# are flat-1 Starting-Price placeholders, exactly like RACING_WINNER_SP, and are
# never read.
RACING_TOP_N_MARKETS = {"RACING_TOP_2": TOP2, "RACING_TOP_3": TOP3, "RACING_TOP_4": TOP4}

# Picklebet's AFL/NRL Line and Total Match Points markets are each a SINGLE
# market carrying a whole ladder, the line living only in each outcome's
# `abbreviation` ("+32.5"/"-40.5", "Over 186.5"/"Under 189.5"), with no
# per-line attributes. Split into MECE pairs so build_outcome_rows never reads
# a 46-outcome PropLine as one market and fabricates a false arb.
_FOOTY_SIGNED_RE = re.compile(r"[+-]\d+(?:\.\d+)?")
_FOOTY_HANDICAP_PREFIX_RE = re.compile(r"^Handicap\s*-\s*", re.IGNORECASE)
_FOOTY_PERIOD_SUFFIX_RE = re.compile(r"\s*\([^)]*\)\s*$")
_FOOTY_OU_RE = re.compile(r"\b(Over|Under)\b\s+(\d+(?:\.\d+)?)", re.IGNORECASE)
# Win-only player-prop outcome, off `abbreviation`: "Michael Sellwood 20+
# Disposals", "Jaxon Purdue 2+", "Toby Nankervis score anytime". Anytime => 1.
_FOOTY_PLAYER_NPLUS_RE = re.compile(r"^(.*?)\s+(\d+)\+(?:\s+\w+)?$")
_FOOTY_PLAYER_ANYTIME_RE = re.compile(r"^(.*?)\s+(?:to\s+)?(?:score\s+)?anytime$", re.IGNORECASE)


def _footy_player_split(text: str) -> tuple[str, int] | None:
    """(player, threshold) off a Picklebet footy player-prop `abbreviation`, or
    None when it doesn't parse (dropped rather than guessed). "N+" -> N,
    "score anytime" -> 1."""
    text = text.strip()
    if match := _FOOTY_PLAYER_NPLUS_RE.match(text):
        player = match.group(1).strip()
        if player:
            return player, int(match.group(2))
    if match := _FOOTY_PLAYER_ANYTIME_RE.match(text):
        player = match.group(1).strip()
        if player:
            return player, 1
    return None


def _footy_line_ladder(outcomes: dict, home_name: str, away_name: str) -> list[PropLine]:
    """The AFL/NRL Line ladder (HANDICAP_TOTALPOINTS) split into per-line MECE
    pairs: each home outcome at line h is paired with the away outcome at -h
    (a spread's two complementary sides), keyed off the FRANCHISE_HOME/_AWAY
    type suffix. Labels are rebuilt as "{full team} {signed line}" from the
    moneyline's full team names (the ladder's own runner names abbreviate the
    team and tack on a " (Match)" period suffix -- "North Qld +0.5 (Match)" --
    which wouldn't cluster with the other bookies' full-name lines); the cleaned
    runner name is the fallback when a full name isn't available. A side with no
    complement still renders alone."""
    homes: dict[float, PropOutcome] = {}
    aways: dict[float, PropOutcome] = {}
    for outcome in outcomes.values():
        price = _outcome_price(outcome)
        if price is None:
            continue
        name = outcome.get("name") or outcome.get("abbreviation") or ""
        match = _FOOTY_SIGNED_RE.search(outcome.get("abbreviation") or name)
        if match is None:
            continue
        line = round(float(match.group()), 1)
        is_home = outcome.get("type", "").endswith("_HOME")
        is_away = outcome.get("type", "").endswith("_AWAY")
        team = home_name if is_home else away_name if is_away else ""
        if team:
            label = f"{team} {line:+g}"
        else:  # no full name -- strip the "Handicap - " prefix and " (Match)" suffix
            label = _FOOTY_PERIOD_SUFFIX_RE.sub("", _FOOTY_HANDICAP_PREFIX_RE.sub("", name)).strip()
        target = homes if is_home else aways if is_away else None
        if target is not None:
            target[line] = PropOutcome(label=label, price=price)

    lines: list[PropLine] = []
    used_away: set[float] = set()
    for line, home_outcome in homes.items():
        partner = aways.get(round(-line, 1))
        if partner is not None:
            lines.append(PropLine(outcomes=[home_outcome, partner]))
            used_away.add(round(-line, 1))
        else:
            lines.append(PropLine(outcomes=[home_outcome]))
    lines.extend(PropLine(outcomes=[oc]) for line, oc in aways.items() if line not in used_away)
    return lines


def _footy_total_ladder(outcomes: dict) -> list[PropLine]:
    """The AFL/NRL Total Match Points ladder (MATCH_OVERUNDER_TOTALPOINTS)
    grouped into Over/Under pairs by shared magnitude (a genuine complementary
    pair at each line). Labels rebuilt to the canonical "Over 186.5" form."""
    by_magnitude: dict[float, list[PropOutcome]] = defaultdict(list)
    for outcome in outcomes.values():
        price = _outcome_price(outcome)
        if price is None:
            continue
        match = _FOOTY_OU_RE.search(outcome.get("abbreviation") or outcome.get("name") or "")
        if match is None:
            continue
        magnitude = float(match.group(2))
        by_magnitude[magnitude].append(
            PropOutcome(label=f"{match.group(1).title()} {match.group(2)}", price=price)
        )
    return [PropLine(outcomes=outcomes) for outcomes in by_magnitude.values()]


def _footy_first_half_total(outcomes: dict, threshold) -> list[PropLine]:
    """One PropLine for an NRL 1st-half total market (FIRST_HALF_TOTAL, a clean
    2-outcome Over/Under; ships once per threshold). The line comes off the
    outcome's own text where present, else the market's `attributes.threshold`
    reattached to the Over/Under side."""
    result: list[PropOutcome] = []
    for outcome in outcomes.values():
        price = _outcome_price(outcome)
        if price is None:
            continue
        text = outcome.get("abbreviation") or outcome.get("name") or ""
        match = _FOOTY_OU_RE.search(text)
        if match is not None:
            label = f"{match.group(1).title()} {match.group(2)}"
        else:
            lowered = text.strip().lower()
            type_upper = outcome.get("type", "").upper()
            if "OVER" in type_upper or lowered.startswith("over"):
                side = "Over"
            elif "UNDER" in type_upper or lowered.startswith("under"):
                side = "Under"
            else:
                continue
            if not isinstance(threshold, (int, float)):
                continue
            label = f"{side} {threshold:g}"
        result.append(PropOutcome(label=label, price=price))
    return [PropLine(outcomes=result)] if result else []


def _firestore_value(value: dict):
    """One Firestore REST `Value` -> a plain Python value. Firestore wraps
    every scalar in a one-key type tag (`stringValue`, `doubleValue`, ...)
    and nests maps/arrays the same way; this unwraps the whole tree."""
    if "stringValue" in value:
        return value["stringValue"]
    if "doubleValue" in value:
        return value["doubleValue"]
    if "integerValue" in value:
        return int(value["integerValue"])
    if "booleanValue" in value:
        return value["booleanValue"]
    if "mapValue" in value:
        return {k: _firestore_value(v) for k, v in value["mapValue"].get("fields", {}).items()}
    if "arrayValue" in value:
        return [_firestore_value(v) for v in value["arrayValue"].get("values", [])]
    if "timestampValue" in value:
        return value["timestampValue"]
    return None  # nullValue and any type not seen live


def _fields(document: dict) -> dict:
    return {k: _firestore_value(v) for k, v in document.get("fields", {}).items()}


def _set_number(attributes: dict | None, market_name: str) -> int | None:
    """The set a "SETN_*" market is scoped to. Reads the int-valued one of
    the two swappable period keys (see _ORDINAL_SET_RE's note), falling back
    to the ordinal spelled into the market name."""
    attributes = attributes or {}
    for key in ("periodType", "period"):
        candidate = attributes.get(key)
        if isinstance(candidate, int):
            return candidate
    if match := _ORDINAL_SET_RE.search(market_name):
        return int(match.group(1))
    return None


def _moneyline_sides(main_market: dict | None) -> tuple[dict, dict] | None:
    """The (home, away) outcome dicts of an event's `mainMarket` (a WINNER
    market), or None if it isn't a clean two-sided winner market. Orientation
    is fixed on the outcome `type` suffix (_HOME/_AWAY) so side_a/side_b stay
    consistent between the overview and the detail tab's Match Winner --
    tennis's type is PLAYER_HOME/PLAYER_AWAY, MLB's is FRANCHISE_HOME/
    FRANCHISE_AWAY (verified live), so the suffix is what's actually
    load-bearing, not the sport-specific prefix."""
    outcomes = (main_market or {}).get("outcomes")
    if not isinstance(outcomes, dict):
        return None
    home = next((o for o in outcomes.values() if o.get("type", "").endswith("_HOME")), None)
    away = next((o for o in outcomes.values() if o.get("type", "").endswith("_AWAY")), None)
    if home is None or away is None:
        return None
    return home, away


def _outcome_price(outcome: dict) -> float | None:
    """Decimal odds for backing this outcome, or None if it isn't currently
    active (a suspended/pulled selection isn't tradeable)."""
    if not outcome.get("active", False):
        return None
    odds = outcome.get("odds")
    return odds if isinstance(odds, (int, float)) and odds > 0 else None


_NAME_YEAR_SUFFIX_RE = re.compile(r"\s*\(\d{4}\)")


def _drop_year_suffix(name: str) -> str:
    """Strip a birth-year disambiguator Picklebet appends to an outcome's own
    `name` field when two competitors in its system share a name --
    "Miyoshi, Kenta (2004)" -- verified live on a Samsun Challenger qualifier.
    props.extract_point reads the trailing number off a label to bucket
    outcomes for cross-bookie clustering, so an unstripped year was read as a
    -2.5-style handicap point and split that player's Match Winner / Set
    Winner / N-way markets onto their own never-clustering row instead of
    lining up with every other bookie's plain "Kenta Miyoshi". Not anchored to
    the end of the string -- a doubles-style joined label ("A (2004)/B") can
    carry the suffix mid-string, before the '/' rather than at the end. The
    event's own `competitors` map (used by _scoreline_label) never carries
    this suffix -- only the per-outcome `name` does -- so this is a no-op
    there and only bites where it's actually needed."""
    return _NAME_YEAR_SUFFIX_RE.sub("", name)


def _scoreline_label(outcome: dict, competitor_names: dict[str, str]) -> str | None:
    """The winner-named form of a scoreline outcome, e.g. "Rocha, Henrique
    2-1" / "Ferreira Silva, Frederico 6-4" -- the shape ladbrokes/tab/unibet
    already cluster their set-betting and set correct-score on, and the only
    thing that lets picklebet's rows line up beside them (same job unibet.py's
    own _scoreline_label does for Kambi's bare scorelines).

    Picklebet prices these as a bare home:away scoreline ("2:1", "0:2", "6:4")
    with no player named, but tags each outcome with the *winning* competitor's
    id -- verified across a live sweep (274/274 scoreline outcomes, and
    cross-checked against the same-event-multi sibling market that spells the
    winner's name out, "Sets correct score - Wawrinka 2-1"). So the winner is
    that competitor and the winner-perspective score is just max-min; home:away
    order never has to be resolved. Returns None if the winner can't be named
    or the score won't parse, so the caller drops that outcome rather than
    showing a guessed one."""
    match = _SCORELINE_RE.match(outcome.get("name", "").strip())
    winner = competitor_names.get(outcome.get("competitorId"))
    if match is None or not winner:
        return None
    a, b = int(match.group(1)), int(match.group(2))
    return f"{winner} {max(a, b)}-{min(a, b)}"


def _parse_racing_start(value: str | None):
    """Parse a racingEvents timestamp ("2026-07-27T03:00:00Z" or the
    minute-precision "2026-07-27T03:00Z") to an aware UTC datetime, or None when
    absent/unparseable."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def _to_int(value) -> int | None:
    """A Firestore int-or-numeric-string ("8" / 8) to int, or None. Used for the
    barrier (competitor.startingPosition arrives as a string)."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class PicklebetClient(BookieClient):
    name = "picklebet"
    poll_interval_seconds = 15.0

    def __init__(self) -> None:
        self._session = requests.Session()
        instrument_session(self._session, self.name)

    def fetch_tennis_events(self) -> list[NormalizedEvent]:
        query = {
            "structuredQuery": {
                "from": [{"collectionId": "bettingEvents"}],
                "where": {
                    "compositeFilter": {
                        "op": "AND",
                        "filters": [
                            {
                                "fieldFilter": {
                                    "field": {"fieldPath": "sport"},
                                    "op": "EQUAL",
                                    "value": {"stringValue": "TENNIS"},
                                }
                            },
                            {
                                "fieldFilter": {
                                    "field": {"fieldPath": "mainMarket.status"},
                                    "op": "EQUAL",
                                    "value": {"stringValue": "ACTIVE"},
                                }
                            },
                        ],
                    }
                },
                "limit": _EVENT_LIMIT,
            }
        }
        response = self._session.post(_RUN_QUERY_URL, json=query, timeout=30)
        response.raise_for_status()

        tournament_names = self._tournament_names()
        events: list[NormalizedEvent] = []
        for row in response.json():
            document = row.get("document")
            if document is None:  # runQuery interleaves readTime-only rows
                continue
            normalized = self._to_normalized(document, tournament_names)
            if normalized is not None:
                events.append(normalized)
        return events

    # -- Horse racing ------------------------------------------------------

    def fetch_racing_board(self) -> list[RaceEvent]:
        """The soonest AU races across all three codes (thoroughbred, harness, greyhound) (up to RACING_MAX_RACES, within
        RACING_BOARD_HORIZON) with their full fields and decimal FIXED win/place
        odds.

        One runQuery on `racingEvents` (sport==HORSE_RACING AND status==OPEN AND
        venueCountry==AU -- three equality filters served by Firestore's zigzag
        merge, no composite index, same as the tennis query) lists every open AU
        thoroughbred race across today and tomorrow in one call; that's filtered
        to the soonest not-yet-jumped races within the horizon. Each surviving
        race then costs two subcollection calls -- its `competitors` (the field:
        saddlecloth number, name, scratched, barrier) and its `markets` (the
        FIXED win/place prices) -- joined on the saddlecloth number.

        A single race whose detail fetch fails is skipped rather than allowed to
        abort the sweep -- one bad race drops to the same safe "no price from
        this book" state as a race Picklebet simply isn't pricing fixed. Only
        real AU racing books override this. See docs/picklebet_racing.txt."""
        query = {
            "structuredQuery": {
                "from": [{"collectionId": "racingEvents"}],
                "where": {
                    "compositeFilter": {
                        "op": "AND",
                        "filters": [
                            {
                                "fieldFilter": {
                                    "field": {"fieldPath": "sport"},
                                    "op": "IN",
                                    "value": {
                                        "arrayValue": {
                                            "values": [
                                                {"stringValue": s}
                                                for s in _RACING_TYPE_BY_SPORT
                                            ]
                                        }
                                    },
                                }
                            },
                            {
                                "fieldFilter": {
                                    "field": {"fieldPath": "status"},
                                    "op": "EQUAL",
                                    "value": {"stringValue": RACING_STATUS_OPEN},
                                }
                            },
                            {
                                "fieldFilter": {
                                    "field": {"fieldPath": "venueCountry"},
                                    "op": "EQUAL",
                                    "value": {"stringValue": RACING_AU_COUNTRY},
                                }
                            },
                        ],
                    }
                },
                "limit": _EVENT_LIMIT,
            }
        }
        response = self._session.post(_RUN_QUERY_URL, json=query, timeout=30)
        response.raise_for_status()

        now = datetime.now(timezone.utc)
        candidates: list[tuple[dict, dict, datetime, str]] = []  # (doc, fields, start, race_type)
        for row in response.json():
            document = row.get("document")
            if document is None:
                continue
            fields = _fields(document)
            race_type = _RACING_TYPE_BY_SPORT.get(fields.get("sport"))
            if race_type is None:
                continue  # not one of the three AU codes we carry
            start = _parse_racing_start(
                fields.get("scheduledStartTimeTs") or fields.get("scheduledStartTime")
            )
            if start is None:
                continue
            if not (now - RACING_JUMP_GRACE <= start <= now + RACING_BOARD_HORIZON):
                continue
            candidates.append((document, fields, start, race_type))

        candidates.sort(key=lambda c: c[2])
        events: list[RaceEvent] = []
        tally = AttemptTally()
        for document, fields, start, race_type in candidates[:RACING_MAX_RACES]:
            tally.attempt()
            try:
                event = self._build_race_event(document, fields, start, race_type)
            except Exception as exc:  # noqa: BLE001 -- one race must not sink the sweep
                tally.fail(exc)
                continue
            if event is not None:
                events.append(event)
        tally.raise_if_all_failed("racing race card")
        return events

    def _build_race_event(
        self, document: dict, fields: dict, start: datetime, race_type: str
    ) -> RaceEvent | None:
        """Assemble one race's RaceEvent from its `competitors` (the field) and
        `markets` (the FIXED win/place prices) subcollections, joined on the
        saddlecloth number. None when the race has no field or no race number.

        The field is the authority for which runners exist and their number/
        name/scratched/barrier; the FIXED win price is read only from the
        marketType=="RACING_WINNER" market (and place from "RACING_PLACE"), never
        the "..._SP" Starting-Price copy whose odds are a flat 1 placeholder.
        Each outcome names its runner by attributes.runnerNumber, which equals
        the competitor's `number` -- the strong cross-book key -- so odds attach
        to the field by number. A runner absent from the fixed market (not yet
        priced, or scratched) gets None for that price."""
        race_number = _to_int(fields.get("number"))
        if race_number is None:
            return None
        event_id = document["name"].rsplit("/", 1)[-1]

        competitors = self._session.get(
            f"{_RACING_EVENTS}/{event_id}/competitors", params={"pageSize": 300}, timeout=20
        )
        competitors.raise_for_status()
        field_by_number: dict[int, dict] = {}
        for cdoc in competitors.json().get("documents", []):
            cfields = _fields(cdoc)
            number = _to_int(cfields.get("number"))
            if number is None:  # no saddlecloth number -> no usable key; drop
                continue
            field_by_number[number] = {
                "name": cfields.get("name") or "",
                "scratched": bool(cfields.get("scratched")),
                "barrier": _to_int(cfields.get("startingPosition")),
            }
        if not field_by_number:
            return None

        markets = self._session.get(
            f"{_RACING_EVENTS}/{event_id}/markets", params={"pageSize": 300}, timeout=20
        )
        markets.raise_for_status()
        win_by_number: dict[int, float] = {}
        place_by_number: dict[int, float] = {}
        extras_by_number: dict[int, dict[str, float]] = {}
        win_status: str | None = None
        for mdoc in markets.json().get("documents", []):
            mfields = _fields(mdoc)
            market_type = mfields.get("marketType")
            if market_type in RACING_TOP_N_MARKETS:
                if "SingleOutcome" not in set(mfields.get("allowedSelectionTypes") or []):
                    continue
                for outcome in (mfields.get("outcomes") or {}).values():
                    number = _to_int((outcome.get("attributes") or {}).get("runnerNumber"))
                    if number is not None:
                        put_extra(
                            extras_by_number.setdefault(number, {}),
                            RACING_TOP_N_MARKETS[market_type],
                            _outcome_price(outcome),
                        )
                continue
            if market_type not in (RACING_WIN_MARKET, RACING_PLACE_MARKET):
                continue
            if "SingleOutcome" not in set(mfields.get("allowedSelectionTypes") or []):
                continue  # must be singly-backable, not an SGM-only leg
            target = win_by_number if market_type == RACING_WIN_MARKET else place_by_number
            if market_type == RACING_WIN_MARKET:
                win_status = mfields.get("status") or win_status
            for outcome in (mfields.get("outcomes") or {}).values():
                number = _to_int((outcome.get("attributes") or {}).get("runnerNumber"))
                price = _outcome_price(outcome)
                if number is None or price is None:
                    continue
                target[number] = price

        runners: list[RaceRunner] = []
        for number in sorted(field_by_number):
            info = field_by_number[number]
            runners.append(
                RaceRunner(
                    number=number,
                    name=info["name"],
                    win_odds=win_by_number.get(number),
                    place_odds=place_by_number.get(number),
                    scratched=info["scratched"],
                    barrier=info["barrier"],
                    extras={} if info["scratched"] else extras_by_number.get(number, {}),
                )
            )
        if not runners:
            return None

        venue = (fields.get("venue") or "").strip()
        return RaceEvent(
            bookie="picklebet",
            event_id=event_id,
            race_type=race_type,
            venue=venue,
            race_number=race_number,
            start_time=start,
            runners=tuple(runners),
            country=fields.get("venueCountry"),
            meeting_name=venue,
            top_n_product="Fixed" if any(TOP2 in r.extras for r in runners) else None,
            # https://picklebet.com/en-au/racing/betting/race/{meetingId}/{raceId}/win-place/
            # -- verified live 2026-10-16 for all three codes. The tab must be
            # named: anything else (even "/win/") redirects to the Top 4 tab.
            page_url=(
                f"https://picklebet.com/en-au/racing/betting/race/{fields['meetingId']}/{event_id}/win-place/"
                if fields.get("meetingId")
                else None
            ),
            # The fixed Win market's own status, refetched every poll: "ACTIVE"
            # while it takes bets (live 2026-10-16); anything else is closed.
            # The race itself only lists while status==OPEN (the board query),
            # so if Picklebet flips the RACE first the race just drops off and
            # the last poll that saw it open is all history keeps.
            book_open=(win_status == "ACTIVE") if win_status else None,
            book_status=win_status,
            book_status_at=time.time() if win_status else None,  # just after the markets call
        )

    # -- MLB ---------------------------------------------------------------

    def fetch_mlb_events(self) -> list[NormalizedEvent]:
        """sport==BASEBALL covers every baseball league Picklebet carries
        (MLB, KBO League, NPB, CPBL, ...) in one query -- filtered to the
        MLB_TOURNAMENT_NAME tournament, resolved via the same
        _tournament_names() lookup (sport-agnostic already)."""
        query = {
            "structuredQuery": {
                "from": [{"collectionId": "bettingEvents"}],
                "where": {
                    "compositeFilter": {
                        "op": "AND",
                        "filters": [
                            {
                                "fieldFilter": {
                                    "field": {"fieldPath": "sport"},
                                    "op": "EQUAL",
                                    "value": {"stringValue": "BASEBALL"},
                                }
                            },
                            {
                                "fieldFilter": {
                                    "field": {"fieldPath": "mainMarket.status"},
                                    "op": "EQUAL",
                                    "value": {"stringValue": "ACTIVE"},
                                }
                            },
                        ],
                    }
                },
                "limit": _EVENT_LIMIT,
            }
        }
        response = self._session.post(_RUN_QUERY_URL, json=query, timeout=30)
        response.raise_for_status()

        tournament_names = self._tournament_names()
        mlb_tournament_ids = {tid for tid, name in tournament_names.items() if name == MLB_TOURNAMENT_NAME}
        events: list[NormalizedEvent] = []
        for row in response.json():
            document = row.get("document")
            if document is None:
                continue
            if _fields(document).get("tournamentId") not in mlb_tournament_ids:
                continue
            normalized = self._to_normalized(document, tournament_names, sport="mlb")
            if normalized is not None:
                events.append(normalized)
        return events

    def fetch_mlb_match_props(self, event_id: str) -> list[PropCategory]:
        return self._build_props(event_id, mlb=True)

    # -- NFL ---------------------------------------------------------------
    # sport==AMERICAN_FOOTBALL is the same runQuery board as MLB's BASEBALL,
    # filtered to the "NFL" tournament by name. The moneyline is the event doc's
    # mainMarket (WINNER_INC_OT, FRANCHISE_HOME/_AWAY -- read via _moneyline_sides'
    # suffix logic, hardcoded to match_winner exactly as MLB/tennis do). The
    # spread/total props ship one-doc-per-line with self-labelled outcomes (the
    # MLB _INC_EI shape), so they ride _build_props' generic else-branch with the
    # NFL align fn -- NOT the AFL/NRL ladder splitters. Verified live 2026-07-26.

    def fetch_nfl_events(self) -> list[NormalizedEvent]:
        return self._us_events(NFL_SPORT_ENUM, NFL_TOURNAMENT_NAME, "nfl")

    def fetch_nba_events(self) -> list[NormalizedEvent]:
        return self._us_events(NBA_SPORT_ENUM, NBA_TOURNAMENT_NAME, "nba")

    def fetch_nba_match_props(self, event_id: str) -> list[PropCategory]:
        return self._build_props(event_id, mlb=False, align_fn=picklebet_nba_align_key)

    def _us_events(self, sport_enum: str, tournament_name: str, sport: str) -> list[NormalizedEvent]:
        query = {
            "structuredQuery": {
                "from": [{"collectionId": "bettingEvents"}],
                "where": {
                    "compositeFilter": {
                        "op": "AND",
                        "filters": [
                            {
                                "fieldFilter": {
                                    "field": {"fieldPath": "sport"},
                                    "op": "EQUAL",
                                    "value": {"stringValue": sport_enum},
                                }
                            },
                            {
                                "fieldFilter": {
                                    "field": {"fieldPath": "mainMarket.status"},
                                    "op": "EQUAL",
                                    "value": {"stringValue": "ACTIVE"},
                                }
                            },
                        ],
                    }
                },
                "limit": _EVENT_LIMIT,
            }
        }
        response = self._session.post(_RUN_QUERY_URL, json=query, timeout=30)
        response.raise_for_status()

        tournament_names = self._tournament_names()
        nfl_tournament_ids = {tid for tid, name in tournament_names.items() if name == tournament_name}
        events: list[NormalizedEvent] = []
        for row in response.json():
            document = row.get("document")
            if document is None:
                continue
            if _fields(document).get("tournamentId") not in nfl_tournament_ids:
                continue
            normalized = self._to_normalized(document, tournament_names, sport=sport)
            if normalized is not None:
                events.append(normalized)
        return events

    def fetch_nfl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._build_props(event_id, mlb=False, align_fn=picklebet_nfl_align_key)

    def match_url(self, event: NormalizedEvent) -> str | None:
        """https://picklebet.com/en-au/sports/betting/match/{eventId}/all/
        The event_id here is the Firestore document id (see _to_normalized),
        which is the match uuid the site routes on -- no slug or sport segment.
        Confirmed against the Melbourne v Geelong AFL page URL the user
        supplied. Restricted to AFL for now: only that sport's page URL has
        been verified (a wrong link is worse than none -- base.py), even
        though the URL shape itself carries no sport."""
        if event.sport != "afl":
            return None
        return f"https://picklebet.com/en-au/sports/betting/match/{event.event_id}/all/"

    # -- AFL / NRL ---------------------------------------------------------
    # Same one-runQuery board + per-match subcollection shape as MLB. The
    # moneyline is the event doc's mainMarket (a clean 2-way WINNER/DRAW_NO_BET*,
    # read via _moneyline_sides' _HOME/_AWAY suffix, unchanged). Footy props go
    # through _build_footy_props (its own align fn, ladder splitters and
    # per-player split) rather than _build_props, whose tennis/MLB scoreline and
    # set logic doesn't apply.

    def fetch_afl_events(self) -> list[NormalizedEvent]:
        return self._fetch_footy_events(AFL_SPORT_ENUM, AFL_TOURNAMENT_NAME, "afl")

    def fetch_afl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._build_footy_props(event_id, picklebet_afl_align_key)

    def fetch_nrl_events(self) -> list[NormalizedEvent]:
        return self._fetch_footy_events(NRL_SPORT_ENUM, NRL_TOURNAMENT_NAME, "nrl")

    def fetch_nrl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._build_footy_props(event_id, picklebet_nrl_align_key)

    def _fetch_footy_events(
        self, sport_enum: str, tournament_name: str, sport: str
    ) -> list[NormalizedEvent]:
        """One sport's board in a single runQuery (sport==enum AND
        mainMarket.status==ACTIVE), filtered to the one tournament by name --
        the same shape as fetch_mlb_events."""
        query = {
            "structuredQuery": {
                "from": [{"collectionId": "bettingEvents"}],
                "where": {
                    "compositeFilter": {
                        "op": "AND",
                        "filters": [
                            {
                                "fieldFilter": {
                                    "field": {"fieldPath": "sport"},
                                    "op": "EQUAL",
                                    "value": {"stringValue": sport_enum},
                                }
                            },
                            {
                                "fieldFilter": {
                                    "field": {"fieldPath": "mainMarket.status"},
                                    "op": "EQUAL",
                                    "value": {"stringValue": "ACTIVE"},
                                }
                            },
                        ],
                    }
                },
                "limit": _EVENT_LIMIT,
            }
        }
        response = self._session.post(_RUN_QUERY_URL, json=query, timeout=30)
        response.raise_for_status()

        tournament_names = self._tournament_names()
        wanted_ids = {tid for tid, name in tournament_names.items() if name == tournament_name}
        events: list[NormalizedEvent] = []
        for row in response.json():
            document = row.get("document")
            if document is None:
                continue
            if _fields(document).get("tournamentId") not in wanted_ids:
                continue
            normalized = self._to_normalized(document, tournament_names, sport=sport)
            if normalized is not None:
                events.append(normalized)
        return events

    def _build_footy_props(self, event_id: str, align_fn) -> list[PropCategory]:
        """Every singly-backable AFL/NRL market for one match: the mainMarket
        moneyline plus the SingleOutcome/Exotic subcollection markets, with the
        Line/Total ladders split into MECE pairs and the win-only player
        ladders split per player. SGM-leg copies are dropped as always."""
        lines_by_key: dict[str, list[PropLine]] = defaultdict(list)
        fallback_labels: dict[str, str] = {}

        event = self._session.get(f"{_DOCUMENTS}/bettingEvents/{event_id}", timeout=20)
        event.raise_for_status()
        event_fields = _fields(event.json())
        sides = _moneyline_sides(event_fields.get("mainMarket"))
        home_name = away_name = ""
        if sides is not None:
            home_name, away_name = sides[0].get("name", ""), sides[1].get("name", "")
            money = [
                PropOutcome(label=side["name"], price=price)
                for side in sides
                if (price := _outcome_price(side)) is not None
            ]
            if money:
                fallback_labels.setdefault("match_winner", "Match Winner")
                lines_by_key["match_winner"].append(PropLine(outcomes=money))

        markets = self._session.get(
            f"{_DOCUMENTS}/bettingEvents/{event_id}/markets", params={"pageSize": 300}, timeout=20
        )
        markets.raise_for_status()
        for document in markets.json().get("documents", []):
            fields = _fields(document)
            selection_types = set(fields.get("allowedSelectionTypes") or [])
            if not selection_types & _SINGLE_SELECTION_TYPES:
                continue  # an SGM leg, not a backable price
            if fields.get("status") != "ACTIVE":
                continue

            market_type = fields.get("marketType", "")
            market_name = fields.get("name", market_type)
            align_key = align_fn(market_type)
            outcomes_map = fields.get("outcomes") or {}

            if market_type == "HANDICAP_TOTALPOINTS":
                lines = _footy_line_ladder(outcomes_map, home_name, away_name)
            elif market_type == "MATCH_OVERUNDER_TOTALPOINTS":
                lines = _footy_total_ladder(outcomes_map)
            elif market_type == "FIRST_HALF_TOTAL":
                lines = _footy_first_half_total(outcomes_map, (fields.get("attributes") or {}).get("threshold"))
            elif market_type in ("HOME_TOTAL", "AWAY_TOTAL", "FIRST_HALF_HOME_TOTAL", "FIRST_HALF_AWAY_TOTAL"):
                # Per-(team[, half]) total -- one market per side, bare Over/Under
                # ("Over 32.5"); reattach the moneyline's full team name so it
                # clusters with the other books' team totals.
                team = home_name if "HOME" in market_type else away_name
                outcomes = [
                    PropOutcome(label=f"{team} {outcome.get('name', '')}".strip(), price=price)
                    for outcome in outcomes_map.values()
                    if (price := _outcome_price(outcome)) is not None
                ]
                lines = [PropLine(outcomes=outcomes)] if outcomes else []
            elif align_key in PICKLEBET_FOOTY_PLAYER_KEYS:
                # win-only ladder: one single-outcome PropLine per (player,
                # threshold), never a shared PropLine.
                for outcome in outcomes_map.values():
                    price = _outcome_price(outcome)
                    if price is None:
                        continue
                    parsed = _footy_player_split(outcome.get("abbreviation") or outcome.get("name") or "")
                    if parsed is None:
                        continue  # can't identify the player/threshold -- drop rather than guess
                    player, threshold = parsed
                    fallback_labels.setdefault(align_key, market_name)
                    lines_by_key[align_key].append(
                        PropLine(outcomes=[PropOutcome(label=n_plus_over_label(player, threshold), price=price)])
                    )
                continue
            else:
                outcomes = [
                    PropOutcome(label=outcome.get("name", ""), price=price)
                    for outcome in outcomes_map.values()
                    if (price := _outcome_price(outcome)) is not None
                ]
                lines = [PropLine(outcomes=outcomes)] if outcomes else []

            if not lines:
                continue
            fallback_labels.setdefault(align_key, market_name)
            lines_by_key[align_key].extend(lines)

        return [
            PropCategory(
                align_key=align_key,
                label=label_for(align_key, fallback=fallback_labels[align_key]),
                lines=lines,
            )
            for align_key, lines in lines_by_key.items()
        ]

    def _tournament_names(self) -> dict[str, str]:
        """tournamentId -> display name, the whole `tournaments` collection in
        one request (the event docs carry only the id). A failure here is
        non-fatal: the events still fetch, just labelled the generic "Tennis"
        -- competition is a display column the matcher never keys on."""
        try:
            response = self._session.get(f"{_DOCUMENTS}/tournaments", params={"pageSize": 1000}, timeout=20)
            response.raise_for_status()
            documents = response.json().get("documents", [])
        except requests.RequestException:
            return {}
        return {
            document["name"].rsplit("/", 1)[-1]: name
            for document in documents
            if (name := _fields(document).get("name"))
        }

    @staticmethod
    def _to_normalized(
        document: dict, tournament_names: dict[str, str], sport: str = "tennis"
    ) -> NormalizedEvent | None:
        fields = _fields(document)
        sides = _moneyline_sides(fields.get("mainMarket"))
        if sides is None:
            return None
        home, away = sides
        start = fields.get("scheduledStartTimeTs") or fields.get("scheduledStartTime")
        if not start:
            return None
        return NormalizedEvent(
            bookie="picklebet",
            event_id=document["name"].rsplit("/", 1)[-1],
            sport=sport,
            competition=tournament_names.get(
                fields.get("tournamentId"),
                {"tennis": "Tennis", "mlb": "Baseball", "nfl": "NFL"}.get(sport, sport.upper()),
            ),
            start_time=datetime.fromisoformat(start.replace("Z", "+00:00")).astimezone(timezone.utc),
            side_a=_drop_year_suffix(home.get("name", "")),
            side_b=_drop_year_suffix(away.get("name", "")),
            odds_a=_outcome_price(home),
            odds_b=_outcome_price(away),
        )

    def fetch_match_props(self, event_id: str) -> list[PropCategory]:
        """Every singly-backable market for one match: the event doc's
        `mainMarket` (Match Winner) plus the SingleOutcome/Exotic markets in
        its `markets` subcollection. The SGM-leg copies are dropped -- see
        the module docstring."""
        return self._build_props(event_id, mlb=False)

    def _build_props(self, event_id: str, mlb: bool, align_fn=None) -> list[PropCategory]:
        """Shared tennis/MLB/NFL props path. `align_fn`, when given (NFL), maps a
        marketType straight to an align_key -- its spread/total (nfl_line/
        nfl_total_points) never hit the tennis scoreline/set-number or MLB
        player-prop/team-total branches, so they fall through to the generic
        else-branch (label = outcome name, one PropLine per market doc), exactly
        the MLB HANDICAP_INC_EI/TOTAL_INC_EI shape. With no align_fn the default
        tennis/MLB picklebet_align_key(+set number) is used, unchanged."""
        lines_by_key: dict[str, list[PropLine]] = defaultdict(list)
        fallback_labels: dict[str, str] = {}
        # match_total_sets ships twice (TOTAL_SETS + SETS_OVER_UNDER_MATCH),
        # both singly-backable; keep one line per threshold, preferring the
        # canonical TOTAL_SETS, so the sheet never shows two identical rows or
        # double-counts the arb. Keyed by the line's outcome signature (its
        # "Over 2.5"/"Under 2.5" set), value is (source_priority, PropLine).
        total_sets: dict[frozenset[str], tuple[int, PropLine]] = {}

        def add(align_key: str, fallback: str, outcomes: list[PropOutcome]) -> None:
            if not outcomes:
                return
            fallback_labels.setdefault(align_key, fallback)
            lines_by_key[align_key].append(PropLine(outcomes=outcomes))

        event = self._session.get(f"{_DOCUMENTS}/bettingEvents/{event_id}", timeout=20)
        event.raise_for_status()
        event_fields = _fields(event.json())
        # competitorId -> full name, for winner-naming the scoreline markets
        # (their outcomes carry only the id and a bare score -- see
        # _scoreline_label). The event doc's own `competitors` map is the
        # authority; mainMarket names alone wouldn't cover a winner never
        # priced on the moneyline.
        competitor_names = {
            competitor_id: competitor["name"]
            for competitor_id, competitor in (event_fields.get("competitors") or {}).items()
            if isinstance(competitor, dict) and competitor.get("name")
        }
        sides = _moneyline_sides(event_fields.get("mainMarket"))
        if sides is not None:
            money = [
                PropOutcome(label=_drop_year_suffix(side["name"]), price=price)
                for side in sides
                if (price := _outcome_price(side)) is not None
            ]
            add("match_winner", "Match Winner", money)

        markets = self._session.get(
            f"{_DOCUMENTS}/bettingEvents/{event_id}/markets", params={"pageSize": 300}, timeout=20
        )
        markets.raise_for_status()
        for document in markets.json().get("documents", []):
            fields = _fields(document)
            selection_types = set(fields.get("allowedSelectionTypes") or [])
            if not selection_types & _SINGLE_SELECTION_TYPES:
                continue  # an SGM leg, not a backable price -- see the module docstring
            if fields.get("status") != "ACTIVE":
                continue

            market_type = fields.get("marketType", "")
            market_name = fields.get("name", market_type)
            if align_fn is not None:
                align_key = align_fn(market_type)
            else:
                align_key = picklebet_align_key(market_type, _set_number(fields.get("attributes"), market_name))

            player_prefix = None
            if align_key == "player_games_won":
                if match := _PLAYER_TOTAL_GAMES_NAME_RE.match(market_name):
                    player_prefix = match.group(1)
            elif mlb and align_key == "team_total_runs":
                if match := _MLB_TEAM_TOTAL_NAME_RE.match(market_name):
                    player_prefix = match.group(1)
            is_scoreline = align_key == "match_set_betting" or bool(_SET_CORRECT_SCORE_KEY_RE.match(align_key))

            if align_key in MLB_PLAYER_PROP_ALIGN_KEYS:
                # One market bundles every player's every "N+" threshold as
                # separate outcomes -- each becomes its OWN single-outcome
                # PropLine (see _MLB_PLAYER_PROP_RE), never a shared PropLine,
                # so build_outcome_rows can't mistake two different players'
                # unrelated bets for complementary legs of one market.
                for outcome in (fields.get("outcomes") or {}).values():
                    price = _outcome_price(outcome)
                    if price is None:
                        continue
                    text = (outcome.get("abbreviation") or outcome.get("name") or "").strip()
                    match = _MLB_PLAYER_PROP_RE.match(text)
                    if match is None:
                        continue  # can't identify the player/threshold -- drop rather than guess
                    player, threshold = match.group(1), int(match.group(2))
                    label = mlb_player_over_label(player, threshold)
                    fallback_labels.setdefault(align_key, market_name)
                    lines_by_key[align_key].append(PropLine(outcomes=[PropOutcome(label=label, price=price)]))
                continue

            outcomes = []
            for outcome in (fields.get("outcomes") or {}).values():
                price = _outcome_price(outcome)
                if price is None:
                    continue
                if is_scoreline:
                    label = _scoreline_label(outcome, competitor_names)
                    if label is None:
                        continue  # can't name the winner -- drop rather than show a bare "2:1"
                elif player_prefix:
                    label = f"{player_prefix} {outcome.get('name', '')}"
                else:
                    label = _drop_year_suffix(outcome.get("name", ""))
                outcomes.append(PropOutcome(label=label, price=price))
            if not outcomes:
                continue

            if align_key == "match_total_sets":
                line = PropLine(
                    outcomes=[replace(o, label=_TOTAL_SETS_PREFIX_RE.sub("", o.label)) for o in outcomes]
                )
                signature = frozenset(o.label for o in line.outcomes)
                priority = 0 if market_type == "TOTAL_SETS" else 1
                if signature not in total_sets or priority < total_sets[signature][0]:
                    total_sets[signature] = (priority, line)
                    fallback_labels.setdefault("match_total_sets", market_name)
                continue

            add(align_key, market_name, outcomes)

        for _priority, line in total_sets.values():
            lines_by_key["match_total_sets"].append(line)

        return [
            PropCategory(
                align_key=align_key,
                label=label_for(align_key, fallback=fallback_labels[align_key]),
                lines=lines,
            )
            for align_key, lines in lines_by_key.items()
        ]

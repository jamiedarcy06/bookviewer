"""Sportsbet (www.sportsbet.com.au) tennis client.

Reference: docs/sportsbet.txt. The API is served same-origin from
www.sportsbet.com.au/apigw/... (a Kong gateway fronted by Akamai) rather
than a separate host the way Betr's is -- no Cloudflare-style bot-
management gate observed, and no session cookie is required for these
read-only endpoints (verified live with a bare request carrying only the
`apptoken`/`channel` headers the web app sends on every call), so a plain
`requests.Session` is enough.
"""
from __future__ import annotations

import logging
import re
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

_log = logging.getLogger(__name__)

from .. import us_teams
from ..models import NormalizedEvent, RaceEvent, RaceRunner
from ..racing import (
    url_slug,
    GREYHOUND,
    HARNESS,
    RACING_BOARD_HORIZON,
    RACING_JUMP_GRACE,
    RACING_MAX_RACES,
    THOROUGHBRED,
    TOP2,
    TOP3,
    TOP4,
    TOTE_WIN,
    board_dates,
    headline_totes,
    put_extra,
)
from ..props import (
    as_sport_key,
    PropCategory,
    PropLine,
    PropOutcome,
    label_for,
    mlb_player_over_label,
    n_plus_over_label,
    sportsbet_afl_align_key,
    sportsbet_afl_nplus,
    sportsbet_mlb_player_prop,
    rekey_categories,
    sportsbet_nba_align_key,
    sportsbet_nfl_align_key,
    sportsbet_nrl_align_key,
    sets_count_threshold_labels,
    sportsbet_align_key,
)
from ..text_normalize import slugify
from ..request_log import instrument_session
from .base import AttemptTally, BookieClient

TENNIS_SPORTS_ID = 13
# Verified live: sportsId=18 returns "Japanese Baseball"/"Korean Baseball"/
# "Chinese Taipei Baseball"/"Major League Baseball" competitions -- one
# shared sportsId for baseball overall, MLB events filtered by
# competitionName (see _to_normalized_mlb).
MLB_SPORTS_ID = 18
MLB_COMPETITION_NAME = "Major League Baseball"

# Verified live: sportsId=50 is Australian Rules, filtered to the "AFL"
# competition (pre-season/other comps could share the sportsId); sportsId=23
# is rugby league overall (also carries "Super League", "NRL Weekly Hub"),
# filtered to the "NRL" competition -- the same competitionName filter the
# MLB path uses for baseball. See docs/sportsbet_afl.txt / _nrl.txt.
AFL_SPORTS_ID = 50
AFL_COMPETITION_NAME = "AFL"
NRL_SPORTS_ID = 23
NRL_COMPETITION_NAME = "NRL"

# Verified live 2026-07-26: sportsId=17 is American Football overall (also
# carries "College Football", "CFL"-style and futures/props-only comps). The
# real NFL games sit under two competitions -- "NFL" (regular season) and "NFL
# Preseason Matches" -- both head-to-head fixtures we want, so the footy events
# filter takes a SET of competition names here rather than the single string
# AFL/NRL use. The futures/awards/season-long-props comps ("NFL Futures", "NFL
# Season Passing Props", ...) are outright/aggregate markets, not fixtures, and
# are excluded. See docs/sportsbet_nfl.txt.
NFL_SPORTS_ID = 17
NFL_COMPETITION_NAMES = frozenset({"NFL", "NFL Preseason Matches"})
# NBA: sportsId 16 ("Basketball - US" class; also carries NCAAB), filtered to
# the "NBA" competition. Verified live 2026-11-03.
NBA_SPORTS_ID = 16
NBA_COMPETITION_NAME = "NBA"
# College (verified live 2026-11-03): NCAAB men's games sit on the same
# basketball sportsId 16 as competition "Featured NCAAB Men Matches"; college
# football on sportsId 17 as "College Football". Both cards use the NBA/NFL
# market names and selection shapes ("Handicap", "Total Points"; "Match
# Betting", "Handicap", "Total Match Points"), so their props run the NBA/NFL
# parsers and are re-keyed onto the college vocabulary.
NCAAB_COMPETITION_NAMES = frozenset({"Featured NCAAB Men Matches"})
# Primary-market names that ARE the two-way moneyline (survey of every sport's
# board 2026-11-03): "Match Betting" (tennis, NFL, NCAAF, NBA) and "Head to
# Head" (AFL, NRL). Anything else (NCAAB's "Handicap", futures) is not.
_MONEYLINE_PRIMARY_NAMES = frozenset({"Match Betting", "Head to Head"})
NCAAF_COMPETITION_NAME = "College Football"

# Horse racing lives on a wholly separate API family from the sportsbook
# Events feed above (a `sportsbook-racing` gateway, not `sportsbook-sports`) --
# verified live 2026-07-26, see docs/sportsbet_racing.txt:
#   AllRacing/{YYYY-MM-DD} -> the day's meetings, grouped by section.raceType
#     ("horse"=thoroughbred, "harness", "greyhound"); carries the race list +
#     start times but NO runner odds (an event has no selections here).
#   Events/{id}/Racecard   -> one race's full field with fixed win/place odds.
# So a whole-board sweep is one Racecard call per race, which is why
# fetch_racing_board bounds itself to the soonest AU races across all three codes
# (RACING_MAX_RACES within RACING_BOARD_HORIZON) rather than every race on the card -- the same
# per-race-call reasoning and shape as tab.py's fetch_racing_board.
RACING_ALL_URL = "https://www.sportsbet.com.au/apigw/sportsbook-racing/Sportsbook/Racing/AllRacing"
RACING_EVENT_URL = "https://www.sportsbet.com.au/apigw/sportsbook-racing/Sportsbook/Racing/Events/{event_id}/Racecard"
# section.raceType -> our canonical race_type. All three AU codes are carried
# (they never cross-match; match_races buckets on race_type first). "horse" is
# thoroughbred (galloping); "harness"/"greyhound" are the other two.
_RACING_TYPE_BY_SECTION = {
    "horse": THOROUGHBRED,
    "harness": HARNESS,
    "greyhound": GREYHOUND,
}
# meeting.regionName for the domestic card. Restrict to AU so the board is the
# same slate the other AU books price, not the full international feed
# (USA/Asia/UK/etc. carry no local book prices to arb against).
RACING_AU_REGION = "Australia"
# A selection's `prices` list carries several priceCodes -- "MDP"/"TMD" are
# tote-style dividends, "L" is the FIXED win/place price the racing UI itself
# displays (verified live: the site's own default priceType is "L", and "L" is
# the only code that also carries a decimal placePrice). Its winPrice/placePrice
# are already DECIMAL, so no odds-format conversion is needed.
RACING_FIXED_PRICE_CODE = "L"
# The tote priceCode on a "Win or Place" selection: "NTS" carries a winPrice only
# (no place), verified live 2026-10-15 to equal TAB's own pool approximate for
# every runner of the same race -- so it's carried as the tote WIN extra.
RACING_TOTE_PRICE_CODE = "NTS"
# srmExoticsMarketList market names -> extras key. These are the same-race-multi
# Top-N legs (fixed priceCode "L"); their selections carry no runnerNumber, so
# they're joined to the field by the selection name, which is the same string as
# on the book's own Win or Place market.
_RACING_TOP_N_MARKETS = {"Top 2": TOP2, "Top 3": TOP3, "Top 4": TOP4}
# The board sweep's soonest-N / horizon bounds are shared in racing.py
# (RACING_BOARD_HORIZON / RACING_JUMP_GRACE / RACING_MAX_RACES) so all the
# racing books stay in step.

# The per-sport path segment for match_url (the "/betting/{sport}/" part).
# Tennis verified against real Referer headers (docs/sportsbet.txt); AFL's
# "australian-rules" segment against the Melbourne v Geelong page URL the user
# supplied (competitionName "AFL" slugifies to "afl", matching that URL). MLB
# stays absent until a real MLB page URL confirms its segment. Module-level so
# match_url stays free of instance state.
_URL_SPORT_SEGMENT = {"tennis": "tennis", "afl": "australian-rules"}

# A rung threshold in a footy win-only ladder selection, e.g. "Sam Walker to
# Score 6+ Points" -> 6, or a bare-player market whose threshold is in the
# market name (parsed separately). Used for NRL "{Player} Points Scored".
_FOOTY_NPLUS_IN_SELECTION_RE = re.compile(r"(\d+)\+")

# Baseball's "Run Line"/"Total Runs" markets (and 1st-half/N-innings
# cousins) don't embed the line in the selection `name` the way tennis's
# handicap selections do (see extract_point's docstring on Sportsbet's
# "(-3.5)" tennis convention) -- instead the line lives in the selection's
# own unformattedHandicap/displayHandicap fields, present only on the
# PRIMARY line's selections (None on "Alternate ..." markets, whose
# selections already spell the line into `name` directly, e.g. "San Diego
# Padres +8.5"). Verified live against a full market-grouping sweep, see
# docs/sportsbet_mlb.txt.
_MLB_TOTAL_MARKETS = {"Total Runs", "Alternate Total Runs", "1st 5 Innings Total Runs", "1st Half Alternate Total Runs"}
_MLB_TEAM_TOTAL_SUFFIX = " Total Runs"

# "Alternate Run Lines"/"1st Half Alternate Run Lines" and "Alternate Total
# Runs"/"1st Half Alternate Total Runs" each return ONE market whose
# `selections` flatten every alt line for BOTH teams (or both Over/Under
# directions) into a single list -- unlike the PRIMARY "Run Line"/"Total
# Runs" markets, which are always exactly the 2 selections of one line.
# Naively building one PropLine per market bundles unrelated propositions
# together (verified live: at magnitude 1.5 alone, "Padres +1.5"/"Braves
# -1.5" are one genuine complementary pair and "Braves +1.5"/"Padres -1.5"
# are a SEPARATE one at the same magnitude -- a flat abs-magnitude grouping
# would wrongly merge all four into one "line"). is_verified_market trusts
# game_run_line/first5_run_line as clean two-way, so a malformed pairing
# here isn't just a display glitch -- it can fabricate a false arb. These
# two sets route to the pairing builders below instead of the generic
# one-PropLine-per-market path every other market uses.
_MLB_ALT_SPREAD_MARKETS = {"Alternate Run Lines", "1st Half Alternate Run Lines"}
_MLB_ALT_TOTAL_MARKETS = {"Alternate Total Runs", "1st Half Alternate Total Runs"}

# "San Diego Padres +8.5" -> ("San Diego Padres", 8.5). Requires a leading
# sign -- distinguishes a spread selection from a bare team/Over/Under name.
_MLB_SIGNED_TRAILING_RE = re.compile(r"^(.*?)\s*([+-]\d+\.?\d*)$")
# "Over 6.5" -> 6.5. Unsigned -- Alternate Total Runs' selections never carry
# a sign (see _mlb_outcome_label's docstring on the primary market's
# decorative "+" via displayHandicap, which doesn't apply here since these
# selections' line is already baked into `name` with no handicap fields).
_MLB_OU_TRAILING_RE = re.compile(r"^(?:Over|Under)\s+(\d+\.?\d*)$")


def _mlb_alt_spread_lines(selections: list[dict]) -> list[PropLine]:
    """Pair each favourite-side selection ("{Team} -N") with the OTHER
    team's underdog selection ("{OtherTeam} +N") at the same magnitude --
    the two are the same real-world bet's two sides, verified live (see
    _MLB_ALT_SPREAD_MARKETS). A side with no listed complement (Sportsbet
    doesn't always quote both ends of an extreme line) still renders, alone,
    rather than being dropped or mismatched."""
    parsed: list[tuple[str, float, PropOutcome]] = []
    for sel in selections:
        if sel.get("statusCode") != "A":
            continue
        label = sel.get("name", "")
        match = _MLB_SIGNED_TRAILING_RE.match(label)
        if not match:
            continue
        team, point = match.group(1).strip(), float(match.group(2))
        parsed.append((team, point, PropOutcome(label=label, price=sel["price"]["winPrice"])))

    negatives = [p for p in parsed if p[1] < 0]
    positives = [p for p in parsed if p[1] > 0]
    used_positive_indices: set[int] = set()
    lines: list[PropLine] = []
    for team, point, outcome in negatives:
        magnitude = -point
        match_idx = next(
            (
                j
                for j, (other_team, other_point, _) in enumerate(positives)
                if other_team != team and other_point == magnitude and j not in used_positive_indices
            ),
            None,
        )
        if match_idx is not None:
            used_positive_indices.add(match_idx)
            lines.append(PropLine(outcomes=[outcome, positives[match_idx][2]]))
        else:
            lines.append(PropLine(outcomes=[outcome]))
    lines.extend(
        PropLine(outcomes=[outcome])
        for j, (_, _, outcome) in enumerate(positives)
        if j not in used_positive_indices
    )
    return lines


def _mlb_alt_total_lines(selections: list[dict]) -> list[PropLine]:
    """Group Over/Under selections by their shared magnitude -- unlike the
    spread ladder, Over and Under at the same line are always a genuine
    complementary pair (only two possible "sides" at all), so a plain
    magnitude grouping is safe here."""
    by_magnitude: dict[float, list[PropOutcome]] = defaultdict(list)
    for sel in selections:
        if sel.get("statusCode") != "A":
            continue
        label = sel.get("name", "")
        match = _MLB_OU_TRAILING_RE.match(label)
        if not match:
            continue
        by_magnitude[float(match.group(1))].append(
            PropOutcome(label=label, price=sel["price"]["winPrice"])
        )
    return [PropLine(outcomes=outcomes) for outcomes in by_magnitude.values()]


def _mlb_player_prop_lines(selections: list[dict], threshold: int) -> list[PropLine]:
    """One single-outcome PropLine per selection, for the MLB player-prop
    markets in SPORTSBET_MLB_PLAYER_PROP_MARKETS -- unlike every other
    market this client parses, `selections` here is every player on BOTH
    teams bundled into one market (confirmed live: "To Record A Hit" lists
    ~18 players), not one player's own line, so treating them as one
    PropLine would make unrelated players look like complementary legs of
    the same bet. Sportsbet never quotes a complementary "under"/"fewer
    than N" side for these -- pure win-only pricing -- so each selection's
    own name becomes its own line, normalised through mlb_player_over_label
    the same way every other bookie's own "N+" notation is."""
    return [
        PropLine(outcomes=[PropOutcome(label=mlb_player_over_label(sel["name"], threshold), price=sel["price"]["winPrice"])])
        for sel in selections
        if sel.get("statusCode") == "A"
    ]


_MLB_ALT_STRIKEOUTS_RE = re.compile(r"^(.+) (\d+)\+ Strikeouts$")


def _mlb_alt_strikeouts_lines(selections: list[dict]) -> list[PropLine]:
    """"Chris Sale - Alt Strikeouts" ladder rungs ("Chris Sale 3+
    Strikeouts", "Chris Sale 4+ Strikeouts", ...) -- unlike the primary
    "Chris Sale - Strikeouts" Over/Under market (already one pitcher's own
    complementary pair, left to the default path), each rung here is its
    own win-only selection and the rungs are NOT mutually exclusive with
    each other (9+ strikeouts also satisfies the 3+/4+/.../8+ legs), so each
    needs its own single-outcome PropLine, same shape and same reasoning as
    _mlb_player_prop_lines. Confirmed live: the market is always scoped to
    one pitcher, so the name only needs parsing to strip the ladder text,
    not to disambiguate between players."""
    lines = []
    for sel in selections:
        if sel.get("statusCode") != "A":
            continue
        match = _MLB_ALT_STRIKEOUTS_RE.match(sel.get("name", ""))
        if not match:
            continue
        pitcher, threshold = match.group(1), int(match.group(2))
        label = mlb_player_over_label(pitcher, threshold)
        lines.append(PropLine(outcomes=[PropOutcome(label=label, price=sel["price"]["winPrice"])]))
    return lines


# fromDate/toDate on the Events endpoint are interpreted as Sydney wall-clock
# time, not UTC -- confirmed live by comparing the boundary of a returned
# event's startTime against the request window (see docs/sportsbet.txt).
_SYDNEY = ZoneInfo("Australia/Sydney")

# -- Resilience against Sportsbet's lossy event-list feed ------------------
# The aggregate Events list (the only place fetch_tennis_events discovers
# matches) is eventually-consistent: it intermittently omits events that are
# live and fully PRICED. Verified live -- an event absent from the sportsId=13
# list while its own per-event card still returned statusCode "A" /
# bettingStatus "PRICED", reappearing a poll or two later; sibling events in
# the same competition came through the whole time, so it's per-event feed lag,
# not a competition- or window-level filter (see docs/sportsbet.txt). Left
# unmitigated, a match silently loses its Sportsbet column for however many
# poll cycles the gap lasts. Two best-effort backstops fill those gaps, and
# crucially neither ever serves a stale price -- every injected event is
# re-fetched fresh this cycle:
#   1. a throttled per-competition sweep (discovery) -- a competitionId-scoped
#      Events query surfaces events the unscoped list dropped, catching matches
#      never yet seen at all (the reported symptom: a match on Sportsbet's site
#      that had never once made our list);
#   2. sticky resurrection (reliability) -- any event seen in a recent poll but
#      missing from this one is re-fetched by id from its own SportsCard, the
#      most reliable endpoint of the three (verified returning an event even
#      when BOTH the unscoped list AND the competition query had dropped it).
# Tennis only for now; the identical shape would help fetch_mlb_events but that
# path is left untouched until the same gap is observed there.
_STICKY_TTL_SECONDS = 180.0          # stop resurrecting an event unseen this long
_COMP_SWEEP_INTERVAL_SECONDS = 60.0  # min gap between full per-competition sweeps
_STICKY_MAX_REFETCH = 20             # cap per-poll id refetches (bounds a mass-drop)
_ENRICH_WORKERS = 8                  # parallel fan-out for the sweep / resurrection

HEADERS = {
    "Accept": "application/json",
    "apptoken": "cxp-desktop-web",
    "channel": "cxp",
    "content-type": "application/json",
    "Referer": "https://www.sportsbet.com.au/betting/tennis",
}

# Sportsbet's per-player "Total Games" market names the player in the
# market itself ("Daniel Merida Total Games 12.5") but its selections are
# just "Over 12.5"/"Under 12.5" -- unlike every other bookie, which embeds
# the player in the *outcome* label. Player-name matching (props.py's
# _subject_tokens) keys off the outcome label, not the market name, so
# without re-attaching it here Sportsbet's rows in this category rendered
# with no player at all and could never align with anyone else's -- or
# worse, two different players' Over/Under rows could silently collide
# into one if they ever landed on the same games line. Verified against a
# live match's full MarketGroupings dump (see docs/sportsbet.txt).
_PLAYER_TOTAL_GAMES_NAME_RE = re.compile(r"^(.+?) Total Games \d")

# Sportsbet prices its whole-match set total under two market names with two
# different selection shapes: "Total Sets 2.5" quotes a plain "Over 2.5"/"Under
# 2.5" that clusters with everyone else as-is, while the bare "Total Sets"
# quotes exhaustive counts ("2 Sets"/"3 Sets") -- the same shape Betfair
# ("Two Sets") and Ladbrokes ("2 Sets") ship, and both of those already
# translate to the Over/Under threshold form. Sportsbet didn't, so on a match
# where it served the bare name its rows sat alone as "2 Sets"/"3 Sets" while
# every other bookie's Over/Under 2.5 lined up without it (seen live on
# Mazzola v Spiteri, where Sportsbet was the only bookie of six not lining up).
_SETS_COUNT_SELECTION_RE = re.compile(r"^(\d+)\s+sets?$", re.IGNORECASE)


def _format_date(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def _racing_start(value) -> datetime | None:
    """Sportsbet's racing startTime is a unix epoch in seconds (same as the
    sportsbook Events feed's startTime) -- to an aware UTC datetime, or None
    when absent/unparseable."""
    if not value:
        return None
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    except (TypeError, ValueError, OSError):
        return None


def _translate_sets_counts(
    outcomes: list[PropOutcome], align_key: str, market_name: str
) -> tuple[list[PropOutcome], str]:
    """Rewrite a set-count market's "2 Sets"/"3 Sets" outcome labels to the
    Over/Under-threshold form (see _SETS_COUNT_SELECTION_RE), returning the
    outcomes and the align_key to file them under.

    Passes the outcomes straight back untouched when they aren't counts at
    all -- that's the "Total Sets 2.5" spelling, which already quotes
    "Over 2.5"/"Under 2.5" and needs no translation. Only when they ARE
    counts but don't fit the translatable shape (props.sets_count_threshold_labels
    trusts exactly two counts differing by one) does the market get pushed to
    its own namespaced key, rather than lining up rows this can't vouch for --
    the same refuse-to-guess fallback betfair.py and ladbrokes.py use."""
    counts = [_SETS_COUNT_SELECTION_RE.match(o.label.strip()) for o in outcomes]
    if not all(counts):
        return outcomes, align_key
    labels = sets_count_threshold_labels([int(m.group(1)) for m in counts])
    if labels is None:
        return outcomes, f"sportsbet_only:{market_name}"
    return [replace(o, label=label) for o, label in zip(outcomes, labels)], align_key


def _footy_line_outcomes(selections: list[dict]) -> list[PropOutcome]:
    """The point-spread "Line" market: each team selection carries its own
    SIGNED handicap in displayHandicap ("Melbourne" -1.5 / "Geelong Cats"
    +1.5), so the two sides are a clean complementary pair. Label appends the
    signed line the same way MLB's run line does, so the two teams cluster
    across bookies on (subject, point) and pair as one verified 2-way."""
    outcomes = []
    for sel in selections:
        if sel.get("statusCode") != "A":
            continue
        display = sel.get("displayHandicap")
        if display is None:
            continue
        outcomes.append(
            PropOutcome(label=f"{sel['name']} {display}", price=sel["price"]["winPrice"])
        )
    return outcomes


def _footy_total_outcomes(selections: list[dict], subject: str | None = None) -> list[PropOutcome]:
    """An Over/Under points/tries total. The selection names are bare
    "Over"/"Under" with the line in unformattedHandicap (magnitude, unsigned),
    so the line is appended -- and, for a per-team total whose market name
    carries the team ("Newcastle Knights Total Points", selections still bare
    "Over"/"Under"), the team is prefixed so the row clusters per team rather
    than collapsing every team's total into one empty-subject row (the same
    re-attach Sportsbet's tennis player_games_won needs)."""
    outcomes = []
    for sel in selections:
        if sel.get("statusCode") != "A":
            continue
        handicap = sel.get("unformattedHandicap")
        if handicap is None:
            continue
        name = f"{subject} {sel['name']}" if subject else sel["name"]
        outcomes.append(
            PropOutcome(label=f"{name} {float(handicap):g}", price=sel["price"]["winPrice"])
        )
    return outcomes


# A Sportsbet per-team total ("BAL Ravens Total Points", "Ohio Alternate
# Total"); the team part must not be a period ("1st Half JAX Jaguars Total
# Points" is a half's team total, a different market).
_SB_TEAM_TOTAL_RE = re.compile(r"^(?P<team>.+?) (?:Total Points|Alternate Total)$")
_SB_PERIOD_RE = re.compile(r"(?i)\b(?:1st|2nd|3rd|4th|first|second|third|fourth|half|quarter|qtr)\b")


def _us_generic_lines(selections: list[dict]) -> list[PropLine]:
    """A namespaced US market, rendered with its line: a bare "Over"/"Under"
    gets the unformattedHandicap magnitude, a team selection its signed
    displayHandicap -- so an unaligned "2nd Quarter Handicap" row still reads
    "Ravens +3.5", not just "Ravens"."""
    outcomes = []
    for sel in selections:
        if sel.get("statusCode") != "A":
            continue
        label = sel["name"]
        if sel["name"].lower() in ("over", "under") and sel.get("unformattedHandicap") is not None:
            label = f"{sel['name']} {float(sel['unformattedHandicap']):g}"
        elif sel.get("displayHandicap"):
            label = f"{sel['name']} {sel['displayHandicap']}"
        outcomes.append(PropOutcome(label=label, price=sel["price"]["winPrice"]))
    return [PropLine(outcomes=outcomes)] if outcomes else []


_FOOTY_ALT_TOTAL_RE = re.compile(r"^(Over|Under)\s*\(?\s*(\d+\.?\d*)\)?$", re.IGNORECASE)


def _footy_alt_total_lines(selections: list[dict]) -> list[PropLine]:
    """An "Alternative Total ..." ladder, whose selections bake the line into
    the name ("Over (28.5)", "Under (30.5)") with no handicap field. Group
    Over/Under of the same magnitude into one PropLine -- Over and Under at a
    given line are the only two sides, so a plain magnitude grouping is safe
    (same as MLB's _mlb_alt_total_lines). A magnitude with only one side
    listed still renders alone; it can still cluster with the primary total's
    complementary side at the same line."""
    by_magnitude: dict[float, list[PropOutcome]] = defaultdict(list)
    for sel in selections:
        if sel.get("statusCode") != "A":
            continue
        match = _FOOTY_ALT_TOTAL_RE.match(sel.get("name", "").strip())
        if not match:
            continue
        side, magnitude = match.group(1).capitalize(), float(match.group(2))
        by_magnitude[magnitude].append(
            PropOutcome(label=f"{side} {magnitude:g}", price=sel["price"]["winPrice"])
        )
    return [PropLine(outcomes=outcomes) for outcomes in by_magnitude.values()]


_FOOTY_PICK_LINE_RE = re.compile(r"^(.*?)\s*\(?\s*([+-]?\d+\.?\d*)\s*\)?$")


def _footy_alt_spread_lines(selections: list[dict]) -> list[PropLine]:
    """A "Pick Your Own Line" ladder: every alternate handicap value for both
    teams, one selection each ("Canberra Raiders (-37.5)", "Wests Tigers
    (+37.5)"), no handicap field. Same proposition as the primary "Line", just
    every value -- so split it per line value into a 2-leg PropLine (favourite
    side + the other team's underdog side at the same magnitude), the same
    pairing _mlb_alt_spread_lines does, and normalise the label to the signed
    "{team} {point}" the primary Line uses so both cluster on (subject, point).
    A magnitude with only one side listed still renders alone (it clusters with
    the primary line's complementary side at that value)."""
    parsed: list[tuple[str, float, PropOutcome]] = []
    for sel in selections:
        if sel.get("statusCode") != "A":
            continue
        match = _FOOTY_PICK_LINE_RE.match(sel.get("name", "").strip())
        if not match:
            continue
        team, point = match.group(1).strip(), float(match.group(2))
        label = f"{team} {point:g}" if point < 0 else f"{team} +{point:g}"
        parsed.append((team, point, PropOutcome(label=label, price=sel["price"]["winPrice"])))
    negatives = [p for p in parsed if p[1] < 0]
    positives = [p for p in parsed if p[1] > 0]
    used: set[int] = set()
    lines: list[PropLine] = []
    for team, point, outcome in negatives:
        idx = next(
            (
                j
                for j, (other_team, other_point, _) in enumerate(positives)
                if other_team != team and other_point == -point and j not in used
            ),
            None,
        )
        if idx is not None:
            used.add(idx)
            lines.append(PropLine(outcomes=[outcome, positives[idx][2]]))
        else:
            lines.append(PropLine(outcomes=[outcome]))
    lines.extend(PropLine(outcomes=[o]) for j, (_, _, o) in enumerate(positives) if j not in used)
    return lines


def _footy_player_ou_outcomes(selections: list[dict]) -> list[PropOutcome]:
    """A per-player Over/Under line ("Tom Sparrow - Disposals"): selections are
    "{Player} Over"/"{Player} Under" with the line in unformattedHandicap. The
    player is already in the selection name, so only the line is appended ->
    "Tom Sparrow Over 25.5". These two are the verified 2-way that lets the
    matching win-only "N+" rungs from either bookie arb against them."""
    outcomes = []
    for sel in selections:
        if sel.get("statusCode") != "A":
            continue
        handicap = sel.get("unformattedHandicap")
        if handicap is None:
            continue
        outcomes.append(
            PropOutcome(label=f"{sel['name']} {float(handicap):g}", price=sel["price"]["winPrice"])
        )
    return outcomes


def _footy_nplus_lines(selections: list[dict], threshold: int) -> list[PropLine]:
    """A win-only "N+ {stat}" market whose selections are the players (AFL
    "20+ Disposals", NRL "3+ Tries"). Each player's rung is its OWN
    single-outcome PropLine converted to "{Player} Over N-0.5" -- the same
    every-selection-is-its-own-line treatment MLB's _mlb_player_prop_lines
    uses, so unrelated players in one market never look like complementary
    legs and no false candidate market forms from this market alone."""
    return [
        PropLine(outcomes=[PropOutcome(label=n_plus_over_label(sel["name"], threshold), price=sel["price"]["winPrice"])])
        for sel in selections
        if sel.get("statusCode") == "A"
    ]


class SportsbetClient(BookieClient):
    name = "sportsbet"
    poll_interval_seconds = 15.0

    def __init__(self) -> None:
        self._session = requests.Session()
        instrument_session(self._session, self.name)
        self._session.headers.update(HEADERS)
        # The enrichment sweep/resurrection fan out over a ThreadPoolExecutor,
        # so raise the per-host pool ceiling above requests' default of 10 to
        # cover _ENRICH_WORKERS concurrent calls plus the scanner thread's own
        # per-match fetches sharing this session.
        adapter = requests.adapters.HTTPAdapter(pool_maxsize=_ENRICH_WORKERS + 8)
        self._session.mount("https://", adapter)
        # Backstop state for Sportsbet's lossy list feed (see module comment on
        # _STICKY_TTL_SECONDS). event_id -> (last_seen_monotonic, start_epoch).
        # This client instance lives for the DataStore's lifetime, so it
        # persists across the 15s polls -- that's what makes "seen last poll,
        # gone this poll" detectable.
        self._recent: dict[str, tuple[float, float]] = {}
        self._last_comp_sweep = 0.0

    def _get_json(self, url: str, **kwargs):
        """GET + raise_for_status() before .json() -- see pinnacle.py's
        identical helper for why: an unchecked .json() on an error response
        can hand a malformed/unexpected body straight to code that assumes
        the normal shape, surfacing as a confusing crash far from the actual
        HTTP failure instead of a clear error at the point it happened.
        _get_events (the one call site with a genuine known non-list body on
        a real, non-error 404) still does its own isinstance check on top of
        this -- that check is for the sub-shape, not standing in for one."""
        response = self._session.get(url, **kwargs)
        response.raise_for_status()
        return response.json()

    def fetch_tennis_events(self) -> list[NormalizedEvent]:
        now = datetime.now(_SYDNEY).replace(microsecond=0)
        now_epoch = now.timestamp()
        now_mono = time.monotonic()

        # Upcoming (priced, pre-match) events over the next week -- mirrors
        # the "Tennis" nav listing call. numEventsPerClass is bumped well
        # past the default 50 the web app sends, which silently truncates
        # (verified live: 500 reliably returns every upcoming tennis event).
        upcoming = self._get_events(
            fromDate=_format_date(now),
            toDate=_format_date(now + timedelta(days=7)),
            primaryMarketOnly="true",
            numEventsPerClass=500,
            detailsLevel="O",
        )

        # Currently in-play events are a *separate* feed, gated by
        # includeLiveEvents/excludeNonLiveEvents -- and, confirmed live,
        # that flag pair only returns anything when the date window ends at
        # "now" rather than a week out (see docs/sportsbet.txt).
        live = self._get_events(
            fromDate=_format_date(now - timedelta(days=1)),
            toDate=_format_date(now),
            primaryMarketOnly="true",
            numEventsPerClass=500,
            detailsLevel="O",
            includeLiveEvents="true",
            excludeNonLiveEvents="true",
        )

        # raw_by_id is the working set the two backstops top up. Keyed by the
        # str event id (same form as NormalizedEvent.event_id). setdefault keeps
        # the first (upcoming) entry if an id somehow appears in both feeds.
        raw_by_id: dict[str, tuple[dict, bool]] = {}
        for event in upcoming:
            raw_by_id.setdefault(str(event["id"]), (event, False))
        for event in live:
            raw_by_id.setdefault(str(event["id"]), (event, True))

        # Best-effort enrichment: the two feeds above already succeeded, so a
        # sweep/resurrection failure must never propagate out of here -- that
        # would mark the whole bookie failed and blank every Sportsbet column,
        # far worse than the gap we're patching. Swallow and carry on.
        try:
            self._enrich(raw_by_id, now, now_epoch, now_mono)
        except Exception:  # noqa: BLE001 -- enrichment is a backstop, not load-bearing
            _log.warning("sportsbet event-list enrichment failed", exc_info=True)

        events = [
            self._to_normalized(event, is_live=is_live)
            for event, is_live in raw_by_id.values()
        ]
        events = [e for e in events if e is not None]
        self._remember(events, now_mono)
        return events

    # -- Lossy-feed backstops (see module comment on _STICKY_TTL_SECONDS) ----

    def _enrich(
        self, raw_by_id: dict[str, tuple[dict, bool]], now: datetime, now_epoch: float, now_mono: float
    ) -> None:
        """Top up raw_by_id in place with events the broad list dropped, via
        the two backstops. Both only ever *add* ids the list lacked -- an event
        the list did return keeps its authoritative (fresher) entry."""
        # 1) Discovery: a throttled per-competition sweep. Runs at most once per
        #    _COMP_SWEEP_INTERVAL_SECONDS regardless of the 15s poll cadence --
        #    it costs one request per active competition, so it's the expensive
        #    backstop and doesn't need to run every poll (the cheaper
        #    resurrection below keeps whatever it finds alive between sweeps).
        if now_mono - self._last_comp_sweep >= _COMP_SWEEP_INTERVAL_SECONDS:
            self._last_comp_sweep = now_mono
            comp_ids = {
                event.get("competitionId")
                for event, _ in raw_by_id.values()
                if event.get("competitionId") is not None
            }
            for event in self._sweep_competitions(comp_ids, now):
                event_id = str(event["id"])
                if event_id not in raw_by_id:
                    raw_by_id[event_id] = (event, self._is_live(event, now_epoch))

        # 2) Reliability: resurrect events seen in a recent poll but absent now,
        #    by re-fetching each from its own card (the endpoint that held the
        #    event even when the list and the competition query had both dropped
        #    it). Capped and soonest-starting-first so a mass list hiccup can't
        #    fan out unboundedly; the rest simply wait for the next poll.
        missing = [
            (event_id, start_epoch)
            for event_id, (last_seen, start_epoch) in self._recent.items()
            if event_id not in raw_by_id and now_mono - last_seen <= _STICKY_TTL_SECONDS
        ]
        missing.sort(key=lambda item: item[1])
        for event in self._refetch_by_ids([event_id for event_id, _ in missing[:_STICKY_MAX_REFETCH]]):
            raw_by_id.setdefault(str(event["id"]), (event, self._is_live(event, now_epoch)))

    @staticmethod
    def _is_live(event: dict, now_epoch: float) -> bool:
        """Whether a swept/resurrected event should be tagged in-play. The two
        primary feeds carry that distinction structurally (separate calls);
        events pulled in by id/competition don't, so derive it: Sportsbet flags
        an in-play match with hasBIRStarted, and anything already past its
        start time is treated as live too."""
        return bool(event.get("hasBIRStarted")) or (event.get("startTime") or 0) <= now_epoch

    def _sweep_competitions(self, comp_ids: set, now: datetime) -> list[dict]:
        """Query each competition's Events in parallel and return the union of
        their events (primaryMarket inline, same shape as the broad list). One
        failing competition is dropped, never the whole sweep."""
        if not comp_ids:
            return []

        def fetch_one(competition_id) -> list[dict]:
            try:
                return self._get_events(
                    competitionId=competition_id,
                    fromDate=_format_date(now),
                    toDate=_format_date(now + timedelta(days=7)),
                    primaryMarketOnly="true",
                    numEventsPerClass=500,
                    detailsLevel="O",
                )
            except Exception:  # noqa: BLE001 -- one bad competition mustn't lose the sweep
                return []

        events: list[dict] = []
        with ThreadPoolExecutor(max_workers=_ENRICH_WORKERS) as pool:
            for result in pool.map(fetch_one, comp_ids):
                events.extend(result)
        return events

    def _refetch_by_ids(self, event_ids: list[str]) -> list[dict]:
        """Re-fetch each id from its own card in parallel, keeping only the ones
        still active. A failed/resulted/suspended event yields nothing and is
        left to age out of _recent."""
        if not event_ids:
            return []

        def fetch_one(event_id: str) -> dict | None:
            try:
                return self._card_to_raw_event(event_id)
            except Exception:  # noqa: BLE001 -- a dead id mustn't lose the others
                return None

        events: list[dict] = []
        with ThreadPoolExecutor(max_workers=_ENRICH_WORKERS) as pool:
            for result in pool.map(fetch_one, event_ids):
                if result is not None:
                    events.append(result)
        return events

    def _card_to_raw_event(self, event_id: str) -> dict | None:
        """Shape one event's SportsCard into the same dict _to_normalized reads
        from the list feeds (id, participant1/2, competitionName, startTime,
        primaryMarket.selections). Returns None when the event isn't a live,
        priced moneyline any more -- a resulted/suspended card (statusCode not
        "A") or one without an active Match Betting market -- so a stale or
        settled event is never resurrected onto the board."""
        card = self._get_json(
            f"https://www.sportsbet.com.au/apigw/sportsbook-sports/Sportsbook/Sports/Events/{event_id}/SportsCardOrResultedEvent",
            params={
                "displayWinnersPriceMkt": "true",
                "includeLiveMarketGroupings": "true",
                "includeFirstMarketGroupingDetails": "true",
                "includeCollection": "true",
                "fallbackToResults": "false",
            },
            timeout=15,
        )
        if card.get("statusCode") != "A":
            return None
        selections = None
        for group in card.get("marketGrouping", []):
            for market in group.get("marketList", []):
                if market.get("name") == "Match Betting" and "selections" in market:
                    selections = market["selections"]
                    break
            if selections is not None:
                break
        if not selections:
            return None
        # _to_normalized indexes competitionName/startTime/id unguarded, and it
        # runs outside _enrich's try/except -- a card missing any of them would
        # crash the whole poll and blank the bookie. A real priced card always
        # carries them; drop anything that doesn't rather than risk that.
        if card.get("competitionName") is None or card.get("startTime") is None:
            return None
        return {
            "id": card["id"],
            "participant1": card.get("participant1"),
            "participant2": card.get("participant2"),
            "competitionName": card["competitionName"],
            "competitionId": card.get("competitionId"),
            "startTime": card["startTime"],
            "hasBIRStarted": card.get("hasBIRStarted"),
            "primaryMarket": {"selections": selections},
        }

    def _remember(self, events: list[NormalizedEvent], now_mono: float) -> None:
        """Record every event on this cycle's board as seen-now, then drop
        entries not seen within the TTL so the map can't grow without bound. An
        event kept alive purely by resurrection stays remembered (it's in
        `events`), so it keeps being resurrected until its card goes inactive --
        at which point it stops appearing here and ages out."""
        for event in events:
            self._recent[event.event_id] = (now_mono, event.start_time.timestamp())
        self._recent = {
            event_id: entry
            for event_id, entry in self._recent.items()
            if now_mono - entry[0] <= _STICKY_TTL_SECONDS
        }

    def _get_events(self, **params) -> list[dict]:
        """The live-events feed (includeLiveEvents=true) 404s with an error
        object -- {"message": "404 ...", "code": "ERR_BAD_REQUEST", ...} --
        rather than an empty list whenever nothing is currently live for
        that sportsId, confirmed live for MLB's mostly-empty live window
        (baseball games run long and Australian daytime often has none in
        progress; tennis rarely hits this since something is nearly always
        live somewhere). Treated as "nothing live" rather than propagating
        the crash a bare `.json()` list-comprehension would hit downstream.

        A genuine server error (5xx) is different from that expected 404,
        though -- its body isn't guaranteed to be JSON at all (see
        pinnacle.py's _get_json), so it's raised explicitly rather than
        falling through to the same isinstance/[] treatment, which would
        otherwise silently swallow a real fetch failure as "nothing live"."""
        response = self._session.get(
            "https://www.sportsbet.com.au/apigw/sportsbook-sports/Sportsbook/Sports/Events",
            params={"sportsId": TENNIS_SPORTS_ID, **params},
            timeout=20,
        )
        if response.status_code >= 500:
            response.raise_for_status()
        payload = response.json()
        return payload if isinstance(payload, list) else []

    @staticmethod
    def _to_normalized(event: dict, is_live: bool, sport: str = "tennis") -> NormalizedEvent | None:
        side_a, side_b = event.get("participant1"), event.get("participant2")
        if not side_a or not side_b:
            return None
        primary_market = event.get("primaryMarket") or {}
        # The primary market is only a moneyline when it's named as one. Caught
        # live 2026-11-03: every NCAAB game's primary market is the
        # "Handicap" (no Match Betting at all), whose selections are the two
        # team names -- read as a moneyline they put spread prices on the
        # overview's moneyline row, where the arb check reads across books.
        if primary_market.get("name") not in _MONEYLINE_PRIMARY_NAMES:
            primary_market = {}
        odds_by_name = {
            sel["name"]: sel["price"]["winPrice"]
            for sel in primary_market.get("selections", [])
            if sel.get("statusCode") == "A"  # "S" (suspended) prices aren't tradeable -- seen live-only
        }
        return NormalizedEvent(
            bookie="sportsbet",
            event_id=str(event["id"]),
            sport=sport,
            competition=event["competitionName"],
            start_time=datetime.fromtimestamp(event["startTime"], tz=timezone.utc),
            side_a=side_a,
            side_b=side_b,
            odds_a=odds_by_name.get(side_a),
            odds_b=odds_by_name.get(side_b),
            is_live=is_live,
        )

    # -- MLB ---------------------------------------------------------------

    def fetch_mlb_events(self) -> list[NormalizedEvent]:
        # Live feed omits excludeNonLiveEvents so imminent (left-pre-match,
        # not-yet-started) games don't fall into the dead zone between the two
        # feeds -- see _footy_events for the full rationale and live evidence.
        now = datetime.now(_SYDNEY).replace(microsecond=0)
        now_epoch = now.timestamp()
        upcoming = self._get_events(
            sportsId=MLB_SPORTS_ID,
            fromDate=_format_date(now),
            toDate=_format_date(now + timedelta(days=7)),
            primaryMarketOnly="true",
            numEventsPerClass=500,
            detailsLevel="O",
        )
        live = self._get_events(
            sportsId=MLB_SPORTS_ID,
            fromDate=_format_date(now - timedelta(days=1)),
            toDate=_format_date(now),
            primaryMarketOnly="true",
            numEventsPerClass=500,
            detailsLevel="O",
            includeLiveEvents="true",
        )
        raw_by_id: dict[str, dict] = {}
        for event in upcoming:
            if event.get("competitionName") == MLB_COMPETITION_NAME:
                raw_by_id.setdefault(str(event["id"]), event)
        for event in live:
            if event.get("competitionName") == MLB_COMPETITION_NAME:
                raw_by_id.setdefault(str(event["id"]), event)
        events = [
            self._to_normalized(e, is_live=e.get("startTime", 0) <= now_epoch, sport="mlb")
            for e in raw_by_id.values()
        ]
        return [e for e in events if e is not None]

    def fetch_mlb_match_props(self, event_id: str) -> list[PropCategory]:
        """MLB twin of fetch_match_props -- same card-walking shape, but
        outcome labels are built from each selection's own handicap fields
        rather than trusted as pre-formatted text (see the module-level
        comment on _MLB_TOTAL_MARKETS for why baseball's API shape differs
        from tennis's here)."""
        card = self._get_json(
            f"https://www.sportsbet.com.au/apigw/sportsbook-sports/Sportsbook/Sports/Events/{event_id}/SportsCardOrResultedEvent",
            params={
                "displayWinnersPriceMkt": "true",
                "includeLiveMarketGroupings": "true",
                "includeFirstMarketGroupingDetails": "true",
                "includeCollection": "true",
                "fallbackToResults": "false",
            },
            timeout=20,
        )

        seen_market_ids: set[int] = set()
        lines_by_key: dict[str, list[PropLine]] = defaultdict(list)
        fallback_labels: dict[str, str] = {}

        def ingest(market: dict) -> None:
            market_id = market["id"]
            if market_id in seen_market_ids:
                return
            seen_market_ids.add(market_id)
            name = market["name"]
            align_key = sportsbet_align_key(name)
            selections = market.get("selections", [])
            if name in _MLB_ALT_SPREAD_MARKETS:
                lines = _mlb_alt_spread_lines(selections)
            elif name in _MLB_ALT_TOTAL_MARKETS:
                lines = _mlb_alt_total_lines(selections)
            elif (player_prop := sportsbet_mlb_player_prop(name)) is not None:
                lines = _mlb_player_prop_lines(selections, player_prop[1])
            elif name.endswith(" - Alt Strikeouts"):
                lines = _mlb_alt_strikeouts_lines(selections)
            else:
                outcomes = [
                    PropOutcome(label=self._mlb_outcome_label(name, sel), price=sel["price"]["winPrice"])
                    for sel in selections
                    if sel.get("statusCode") == "A"
                ]
                lines = [PropLine(outcomes=outcomes)] if outcomes else []
            if not lines:
                return
            fallback_labels.setdefault(align_key, name)
            lines_by_key[align_key].extend(lines)

        groups_to_fetch: list[int] = []
        for group in card.get("marketGrouping", []):
            market_list = group.get("marketList", [])
            if market_list and "selections" in market_list[0]:
                for market in market_list:
                    ingest(market)
            else:
                groups_to_fetch.append(group["id"])

        for group_id in groups_to_fetch:
            for market in self._get_group_markets(event_id, group_id):
                ingest(market)

        return [
            PropCategory(align_key=align_key, label=label_for(align_key, fallback=fallback_labels[align_key]), lines=lines)
            for align_key, lines in lines_by_key.items()
        ]

    @staticmethod
    def _mlb_outcome_label(market_name: str, selection: dict) -> str:
        """Verified live (see docs/sportsbet_mlb.txt): a selection whose
        unformattedHandicap is populated needs the line appended (the
        PRIMARY Run Line/Total Runs/1st-half markets, whose bare `name` is
        just the team or "Over"/"Under") -- Run Line uses displayHandicap
        directly (already correctly signed per side, e.g. "+1.5"/"-1.5");
        Total Runs uses the unsigned unformattedHandicap magnitude, since
        displayHandicap is decorative there (always "+N.5" on BOTH Over and
        Under). A None handicap means the line is already spelled into
        `name` (every "Alternate ..." market) -- used as-is."""
        name = selection.get("name", "")
        handicap = selection.get("unformattedHandicap")
        if handicap is None:
            return name
        if market_name in _MLB_TOTAL_MARKETS or market_name.endswith(_MLB_TEAM_TOTAL_SUFFIX):
            return f"{name} {float(handicap):.1f}"
        display = selection.get("displayHandicap")
        return f"{name} {display}" if display is not None else name

    # -- AFL / NRL ---------------------------------------------------------

    def _footy_events(
        self,
        sports_id: int,
        competition: str | frozenset[str],
        sport: str,
        upcoming_days: int = 8,
    ) -> list[NormalizedEvent]:
        """Moneyline overview for one footy code -- same two-feed (upcoming +
        live) shape as fetch_mlb_events, filtered to the competition(s) that
        share the sportsId (AFL, or NRL among rugby league's other comps; NFL
        passes a frozenset of "NFL"/"NFL Preseason Matches" since its games
        span two competitions under the one American-football sportsId).

        The live feed deliberately omits excludeNonLiveEvents (caught live:
        GWS v Sydney vanished off the AFL board for ~20min before bounce).
        Sportsbet pulls a game out of the pre-match ("upcoming") feed once
        it's imminent, but excludeNonLiveEvents="true" trims the live feed
        to *strictly in-play* games -- so a game that's left pre-match but
        not yet started falls into a dead zone and disappears entirely.
        Without the flag the live feed returns in-play + about-to-start
        games (verified live: even a 3-day back-window returns only
        currently-relevant games, never resulted ones), closing the gap.
        is_live is then derived per-event from its own start time rather
        than assumed from which feed it arrived in."""
        now = datetime.now(_SYDNEY).replace(microsecond=0)
        now_epoch = now.timestamp()
        upcoming = self._get_events(
            sportsId=sports_id,
            fromDate=_format_date(now),
            toDate=_format_date(now + timedelta(days=upcoming_days)),
            primaryMarketOnly="true",
            numEventsPerClass=500,
            detailsLevel="O",
        )
        live = self._get_events(
            sportsId=sports_id,
            fromDate=_format_date(now - timedelta(days=1)),
            toDate=_format_date(now),
            primaryMarketOnly="true",
            numEventsPerClass=500,
            detailsLevel="O",
            includeLiveEvents="true",
        )
        # Dedupe by id (upcoming wins) -- with excludeNonLiveEvents gone the two
        # feeds can now overlap at the pre-match/live boundary, where they
        # previously could not (docs/sportsbet.txt: "zero id overlap observed").
        competitions = {competition} if isinstance(competition, str) else competition
        raw_by_id: dict[str, dict] = {}
        for event in upcoming:
            if event.get("competitionName") in competitions:
                raw_by_id.setdefault(str(event["id"]), event)
        for event in live:
            if event.get("competitionName") in competitions:
                raw_by_id.setdefault(str(event["id"]), event)
        events = [
            self._to_normalized(e, is_live=e.get("startTime", 0) <= now_epoch, sport=sport)
            for e in raw_by_id.values()
        ]
        return [e for e in events if e is not None]

    def _footy_card_markets(self, event_id: str) -> list[dict]:
        """Walk one footy event's SportsCard the same way fetch_match_props
        does -- expand any grouping whose markets aren't inline, dedupe by
        stable market id -- and return the flat, deduped market list. The
        per-sport fetch methods then classify each market."""
        card = self._get_json(
            f"https://www.sportsbet.com.au/apigw/sportsbook-sports/Sportsbook/Sports/Events/{event_id}/SportsCardOrResultedEvent",
            params={
                "displayWinnersPriceMkt": "true",
                "includeLiveMarketGroupings": "true",
                "includeFirstMarketGroupingDetails": "true",
                "includeCollection": "true",
                "fallbackToResults": "false",
            },
            timeout=20,
        )
        seen: dict[int, dict] = {}
        groups_to_fetch: list[int] = []
        for group in card.get("marketGrouping", []):
            market_list = group.get("marketList", [])
            if market_list and "selections" in market_list[0]:
                for market in market_list:
                    seen.setdefault(market["id"], market)
            else:
                groups_to_fetch.append(group["id"])
        # Expand the non-inline groupings concurrently. An AFL/NRL card carries
        # ~25 of them (goal-scorer, every player-stat ladder, quarter/margin
        # markets, ...), each its own /MarketGroupings/{id}/Markets call, and
        # walked serially they cost ~4s -- Sportsbet's own detail-sheet fetch
        # now runs detached from the rest of the sheet (see
        # web/app.py::_trigger_detail_fetch), so a slow walk here no longer
        # holds up any OTHER bookie's column, but it still delays this one's
        # own. Fanning them out over the same pooled session the enrichment
        # sweep already uses
        # (pool_maxsize was sized for exactly this) drops it to ~1s. pool.map
        # preserves input order, so the setdefault dedupe -- first grouping to
        # carry a market id wins -- is byte-for-byte identical to the serial
        # walk; and any one group's failure still propagates (fail-hard, same
        # as before), it's just raised on iteration instead of mid-loop.
        if groups_to_fetch:
            with ThreadPoolExecutor(max_workers=_ENRICH_WORKERS) as pool:
                for markets in pool.map(
                    lambda gid: self._get_group_markets(event_id, gid), groups_to_fetch
                ):
                    for market in markets:
                        seen.setdefault(market["id"], market)
        return list(seen.values())

    @staticmethod
    def _footy_generic_lines(selections: list[dict]) -> list[PropLine]:
        """Fallback for a namespaced market: one PropLine of every active
        selection at its own name/price. Never arb-checked (its key is a
        {bookie}_only: fallback), just rendered so the market is visible."""
        outcomes = [
            PropOutcome(label=sel["name"], price=sel["price"]["winPrice"])
            for sel in selections
            if sel.get("statusCode") == "A"
        ]
        return [PropLine(outcomes=outcomes)] if outcomes else []

    def fetch_afl_events(self) -> list[NormalizedEvent]:
        return self._footy_events(AFL_SPORTS_ID, AFL_COMPETITION_NAME, "afl")

    def fetch_afl_match_props(self, event_id: str) -> list[PropCategory]:
        lines_by_key: dict[str, list[PropLine]] = defaultdict(list)
        fallback_labels: dict[str, str] = {}
        for market in self._footy_card_markets(event_id):
            name = market["name"]
            align_key = sportsbet_afl_align_key(name)
            sels = market.get("selections", [])
            if align_key == "afl_line":
                lines = [PropLine(outcomes=_footy_line_outcomes(sels))]
            elif align_key == "afl_total_points":
                lines = [PropLine(outcomes=_footy_total_outcomes(sels))]
            elif align_key == "afl_total_goals":
                lines = [PropLine(outcomes=_footy_total_outcomes(sels))]
            elif align_key == "afl_team_total_goals":
                team = name[: -len(" - Total Goals O/U")]
                lines = [PropLine(outcomes=_footy_total_outcomes(sels, subject=team))]
            elif align_key.startswith("afl_player_"):
                threshold = sportsbet_afl_nplus(name)
                if threshold is not None:  # win-only "N+ Stat" ladder
                    lines = _footy_nplus_lines(sels, threshold)
                else:  # "{Player} - Stat" Over/Under
                    lines = [PropLine(outcomes=_footy_player_ou_outcomes(sels))]
            elif align_key == "match_winner":
                lines = self._footy_generic_lines(sels)
            else:
                lines = self._footy_generic_lines(sels)
            lines = [ln for ln in lines if ln.outcomes]
            if not lines:
                continue
            fallback_labels.setdefault(align_key, name)
            lines_by_key[align_key].extend(lines)
        return [
            PropCategory(align_key=k, label=label_for(k, fallback=fallback_labels[k]), lines=lines)
            for k, lines in lines_by_key.items()
        ]

    def fetch_nrl_events(self) -> list[NormalizedEvent]:
        return self._footy_events(NRL_SPORTS_ID, NRL_COMPETITION_NAME, "nrl")

    def fetch_nrl_match_props(self, event_id: str) -> list[PropCategory]:
        lines_by_key: dict[str, list[PropLine]] = defaultdict(list)
        fallback_labels: dict[str, str] = {}
        for market in self._footy_card_markets(event_id):
            name = market["name"]
            align_key = sportsbet_nrl_align_key(name)
            sels = market.get("selections", [])
            if align_key == "nrl_line":
                if name == "Pick Your Own Line":
                    lines = _footy_alt_spread_lines(sels)
                else:
                    lines = [PropLine(outcomes=_footy_line_outcomes(sels))]
            elif align_key in ("nrl_first_half_line", "nrl_second_half_line"):
                # Same signed-displayHandicap shape as the main Line (verified
                # live: selections carry displayHandicap "-7.5"/"+7.5"); route
                # through the line builder so the value shows instead of a bare
                # team name (the generic-lines fallthrough dropped it).
                lines = [PropLine(outcomes=_footy_line_outcomes(sels))]
            elif align_key in ("nrl_team_total_points", "nrl_team_total_tries"):
                # Re-attach the team the market name carries so each team's
                # total clusters separately (selections are bare Over/Under).
                suffix = " Total Points" if align_key.endswith("points") else " Total Tries"
                team = name[: -len(suffix)] if name.endswith(suffix) else None
                lines = [PropLine(outcomes=_footy_total_outcomes(sels, subject=team))]
            elif align_key in ("nrl_team_first_half_total_points", "nrl_team_second_half_total_points"):
                # "{Team} 1st Half Total Points" -- team prefix, bare Over/Under.
                suffix = " 1st Half Total Points" if "first" in align_key else " 2nd Half Total Points"
                team = name[: -len(suffix)] if name.endswith(suffix) else None
                lines = [PropLine(outcomes=_footy_total_outcomes(sels, subject=team))]
            elif align_key in ("nrl_first_half_total_tries", "nrl_second_half_total_tries"):
                # Whole-match half tries ("1st Half Tries") -- bare Over/Under.
                lines = [PropLine(outcomes=_footy_total_outcomes(sels))]
            elif align_key in (
                "nrl_total_points",
                "nrl_total_tries",
                "nrl_first_half_total_points",
                "nrl_second_half_total_points",
            ):
                if "Alternative" in name:
                    lines = _footy_alt_total_lines(sels)
                else:
                    lines = [PropLine(outcomes=_footy_total_outcomes(sels))]
            elif align_key == "nrl_player_points":
                # "{Player} Points Scored", rungs "{Player} to Score N+ Points".
                player = name[: -len(" Points Scored")]
                lines = []
                for sel in sels:
                    if sel.get("statusCode") != "A":
                        continue
                    m = _FOOTY_NPLUS_IN_SELECTION_RE.search(sel.get("name", ""))
                    if not m:
                        continue
                    label = n_plus_over_label(player, int(m.group(1)))
                    lines.append(PropLine(outcomes=[PropOutcome(label=label, price=sel["price"]["winPrice"])]))
            elif align_key == "nrl_player_tries":
                # "N+ Tries" / "1+ Try" -- threshold in the market name, players
                # in the selections (same win-only split as AFL's "N+" ladders).
                m = re.match(r"^(\d+)\+", name)
                threshold = int(m.group(1)) if m else 1
                lines = _footy_nplus_lines(sels, threshold)
            else:
                lines = self._footy_generic_lines(sels)
            lines = [ln for ln in lines if ln.outcomes]
            if not lines:
                continue
            fallback_labels.setdefault(align_key, name)
            lines_by_key[align_key].extend(lines)
        return [
            PropCategory(align_key=k, label=label_for(k, fallback=fallback_labels[k]), lines=lines)
            for k, lines in lines_by_key.items()
        ]

    # -- College -----------------------------------------------------------

    def fetch_ncaab_events(self) -> list[NormalizedEvent]:
        return self._footy_events(NBA_SPORTS_ID, NCAAB_COMPETITION_NAMES, "ncaab", upcoming_days=3)

    def fetch_ncaab_match_props(self, event_id: str) -> list[PropCategory]:
        return self._us_card_props(event_id, "ncaab")

    def fetch_ncaaf_events(self) -> list[NormalizedEvent]:
        return self._footy_events(NFL_SPORTS_ID, NCAAF_COMPETITION_NAME, "ncaaf", upcoming_days=8)

    def fetch_ncaaf_match_props(self, event_id: str) -> list[PropCategory]:
        return self._us_card_props(event_id, "ncaaf")

    # -- US card (NBA / NFL / NCAAB / NCAAF) ---------------------------------

    def _us_card_props(self, event_id: str, sport: str) -> list[PropCategory]:
        """Every market on one US card, keyed in `sport`'s vocabulary. The
        mapping is sportsbet_nfl_align_key's (the NBA's and the colleges' cards
        use the same names), and each verified key goes through the builder
        that writes its line into the labels -- a spread through the signed
        displayHandicap (or the alternate-ladder splitter), a total through
        the unformattedHandicap magnitude (or the alt-total splitter). A team
        total ("BAL Ravens Total Points" / "Ohio Alternate Total") is prefixed
        with its team so each team's rungs are their own rows. Namespaced
        markets keep their handicap in the label too, so a "2nd Quarter
        Handicap" row still says which line it is."""
        lines_by_key: dict[str, list[PropLine]] = defaultdict(list)
        fallback_labels: dict[str, str] = {}
        for market in self._footy_card_markets(event_id):
            name = market["name"]
            sels = market.get("selections", [])
            key = sportsbet_nfl_align_key(name)
            if key.startswith("nfl_"):  # the shared names, in this sport's vocabulary
                key = f"{sport}_{key[4:]}"
            team = None
            if key.startswith("sportsbet_only:") and (hit := _SB_TEAM_TOTAL_RE.match(name)):
                candidate = hit.group("team")
                if not _SB_PERIOD_RE.search(candidate) and us_teams.resolve(sport, candidate):
                    key, team = f"{sport}_team_total_points", candidate
            alternate = name.startswith("Alternate") or name.endswith("Alternate Total")
            suffix = key[len(sport) + 1:] if key.startswith(f"{sport}_") else None
            if team is not None:
                if alternate:
                    lines = [
                        PropLine(outcomes=[PropOutcome(label=f"{team} {o.label}", price=o.price) for o in ln.outcomes])
                        for ln in _footy_alt_total_lines(sels)
                    ]
                else:
                    lines = [PropLine(outcomes=_footy_total_outcomes(sels, subject=team))]
            elif suffix in ("line", "h1_line", "q1_line"):
                lines = _footy_alt_spread_lines(sels) if alternate else [PropLine(outcomes=_footy_line_outcomes(sels))]
            elif suffix in ("total_points", "h1_total_points", "q1_total_points"):
                lines = _footy_alt_total_lines(sels) if alternate else [PropLine(outcomes=_footy_total_outcomes(sels))]
            elif key.startswith("sportsbet_only:"):
                lines = _us_generic_lines(sels)
            else:  # match_winner, overtime, total_odd_even: bare-named two-ways
                lines = self._footy_generic_lines(sels)
            lines = [ln for ln in lines if ln.outcomes]
            if not lines:
                continue
            fallback_labels.setdefault(key, name)
            lines_by_key[key].extend(lines)
        return [
            PropCategory(align_key=k, label=label_for(k, fallback=fallback_labels[k]), lines=lines)
            for k, lines in lines_by_key.items()
        ]

    # -- NBA ---------------------------------------------------------------

    def fetch_nba_events(self) -> list[NormalizedEvent]:
        return self._footy_events(NBA_SPORTS_ID, NBA_COMPETITION_NAME, "nba", upcoming_days=4)

    def fetch_nba_match_props(self, event_id: str) -> list[PropCategory]:
        """Every NBA market -- see _us_card_props (same names as the NFL)."""
        return self._us_card_props(event_id, "nba")

    # -- NFL ---------------------------------------------------------------

    def fetch_nfl_events(self) -> list[NormalizedEvent]:
        # NFL runs Sept-Feb, so early in the build the opening week sits ~6-7
        # weeks out -- far past the 8-day upcoming window AFL/NRL (in-season,
        # dense fixtures) use. A wide horizon is safe: the feed only returns
        # fixtures that actually carry a primary market (priced games), so a
        # far window doesn't manufacture blank rows -- it just surfaces each
        # week's games as Sportsbet opens them for betting.
        return self._footy_events(
            NFL_SPORTS_ID, NFL_COMPETITION_NAMES, "nfl", upcoming_days=200
        )

    def fetch_nfl_match_props(self, event_id: str) -> list[PropCategory]:
        """Every NFL market -- see _us_card_props. The whole-game moneyline /
        spread / total and the verified sub-markets get shared keys; the
        point spread and total reuse the signed-displayHandicap /
        magnitude-unformattedHandicap builders the AFL/NRL Line and Total
        markets use (identical selection shape, verified live)."""
        return self._us_card_props(event_id, "nfl")

    # -- Horse racing ------------------------------------------------------

    def race_url(self, race: RaceEvent) -> str | None:
        """https://www.sportsbet.com.au/{code}/australia-nz/{venue-slug}/race-{n}-{eventId}
        (code: horse-racing / harness-racing / greyhound-racing). Verified live 2026-10-16 for all three codes."""
        code = {THOROUGHBRED: "horse-racing", HARNESS: "harness-racing", GREYHOUND: "greyhound-racing"}.get(race.race_type)
        if code is None:
            return None
        return (
            f"https://www.sportsbet.com.au/{code}/australia-nz/{url_slug(race.venue)}"
            f"/race-{race.race_number}-{race.event_id}"
        )

    def fetch_racing_board(self) -> list[RaceEvent]:
        """The soonest AU races across all three codes (thoroughbred, harness, greyhound) (up to RACING_MAX_RACES, within
        RACING_BOARD_HORIZON) with their full fields and decimal fixed win/place
        odds. One AllRacing/{date} call per date lists the card (today and
        tomorrow, so late at night tomorrow's early races fill the board instead
        of it going empty); each surviving AU thoroughbred race then costs one
        Racecard call for its field and prices (the listing carries none). A
        single race whose Racecard fetch fails is skipped -- one bad race must
        not sink the sweep, the same safe "no price from this book" state as a
        race Sportsbet simply isn't pricing. Verified live 2026-07-26; see
        docs/sportsbet_racing.txt."""
        now = datetime.now(timezone.utc)
        # AllRacing is keyed by the AU (Sydney) calendar date -- verified live
        # returning the domestic card for that day. The Racecard detail is by
        # event id (date-independent), so today's + tomorrow's cards just merge.
        candidates: list[tuple[dict, dict, str]] = []  # (meeting, event, race_type)
        tally = AttemptTally()
        for date in board_dates(datetime.now(_SYDNEY).date()):
            tally.attempt()
            try:
                data = self._get_json(f"{RACING_ALL_URL}/{date}", timeout=20)
            except Exception as exc:  # noqa: BLE001 -- a bad date must not lose the other
                tally.fail(exc)
                continue
            listed_at = time.time()  # each event's status below is as of this listing
            for day in data.get("dates", []):
                for section in day.get("sections", []):
                    race_type = _RACING_TYPE_BY_SECTION.get(section.get("raceType"))
                    if race_type is None:
                        continue  # not one of the three AU codes we carry
                    for meeting in section.get("meetings", []):
                        if meeting.get("regionName") != RACING_AU_REGION:
                            continue
                        for event in meeting.get("events", []):
                            # "A" = open for betting; "S" (bettingStatus "OFF")
                            # = shut at the jump, kept so the board can mark it
                            # closed; "R" (resulted) and others are dropped (the
                            # listing keeps the whole day's card, resulted races
                            # included). Live 2026-10-16: a race reads A/PRICED
                            # until it goes, then S/OFF, then R.
                            if event.get("statusCode") not in ("A", "S"):
                                continue
                            start = _racing_start(event.get("startTime"))
                            if start is None:
                                continue
                            if not (now - RACING_JUMP_GRACE <= start <= now + RACING_BOARD_HORIZON):
                                continue
                            candidates.append((meeting, {**event, "_listed_at": listed_at}, race_type))
        tally.raise_if_all_failed("racing date")

        candidates.sort(key=lambda me: me[1].get("startTime") or 0)
        shut = [c for c in candidates if c[1].get("statusCode") != "A"]
        candidates = [c for c in candidates if c[1].get("statusCode") == "A"][:RACING_MAX_RACES]
        # A shut race costs no Racecard call: its last open card stands, marked
        # closed (book_open False) -- what history's close-lag record reads.
        # Never seen open this run -> nothing to show.
        last = self.__dict__.setdefault("_racing_last_open", {})
        events: list[RaceEvent] = []
        for _meeting, event, _race_type in shut:
            prev = last.get(str(event.get("id")))
            if prev is not None:
                status = f"{event.get('statusCode')}/{event.get('bettingStatus')}"
                events.append(
                    replace(prev, book_open=False, book_status=status, book_status_at=event["_listed_at"])
                )
        keep = {str(c[1].get("id")) for c in candidates + shut}
        for event_id in [k for k in last if k not in keep]:
            del last[event_id]
        tally = AttemptTally()
        for meeting, event, race_type in candidates:
            tally.attempt()
            try:
                detail = self._get_json(RACING_EVENT_URL.format(event_id=event["id"]), timeout=20)
            except Exception as exc:  # noqa: BLE001 -- one race must not sink the sweep
                tally.fail(exc)
                continue
            race_event = self._to_race_event(detail, meeting, race_type)
            if race_event is not None:
                # Open per the listing (fetched this same poll).
                race_event = replace(
                    race_event,
                    book_open=True,
                    book_status=f"A/{event.get('bettingStatus')}",
                    book_status_at=event["_listed_at"],
                )
                last[str(event.get("id"))] = race_event
                events.append(race_event)
        tally.raise_if_all_failed("racing race card")
        return events

    @staticmethod
    def _to_race_event(detail: dict, meeting: dict, race_type: str) -> RaceEvent | None:
        """Build a RaceEvent from a single-race Racecard payload. None when the
        race carries no usable field.

        The "Win or Place" market holds the field; each selection carries the
        saddlecloth number in `runnerNumber`, the barrier draw in `drawNumber`,
        and Sportsbet's own scratched flag in `isOut`. The fixed win/place price
        is the priceCode "L" entry of the selection's `prices` list (the tote
        "MDP"/"TMD" codes are ignored) -- its winPrice/placePrice are already
        DECIMAL, so no odds conversion is done. A missing "L" price leaves the
        respective odds None (mirrors tab.py: report the price when present,
        carry scratched separately for the dutch to exclude)."""
        start = _racing_start(detail.get("startTime"))
        if start is None:
            return None
        market = next(
            (m for m in detail.get("markets", []) if m.get("name") == "Win or Place"),
            None,
        )
        if market is None:  # be robust to a renamed win market rather than assume markets[0]
            market = next((m for m in detail.get("markets", []) if m.get("selections")), None)
        if market is None:
            return None

        top_n_by_name: dict[str, dict[str, float]] = {}
        for srm in detail.get("srmExoticsMarketList") or []:
            key = _RACING_TOP_N_MARKETS.get(srm.get("name"))
            if key is None:
                continue
            for s in srm.get("selections") or []:
                if s.get("isOut"):
                    continue
                price = next(
                    (p.get("winPrice") for p in s.get("prices", []) if p.get("priceCode") == RACING_FIXED_PRICE_CODE),
                    None,
                )
                put_extra(top_n_by_name.setdefault(s.get("name") or "", {}), key, price)

        runners: list[RaceRunner] = []
        for sel in market.get("selections", []):
            number = sel.get("runnerNumber")
            if number is None:
                continue
            fixed = next(
                (p for p in sel.get("prices", []) if p.get("priceCode") == RACING_FIXED_PRICE_CODE),
                {},
            )
            win = fixed.get("winPrice")
            place = fixed.get("placePrice")
            extras: dict[str, float] = dict(top_n_by_name.get(sel.get("name") or "", {}))
            if not sel.get("isOut"):
                tote = next(
                    (p for p in sel.get("prices", []) if p.get("priceCode") == RACING_TOTE_PRICE_CODE), {}
                )
                put_extra(extras, TOTE_WIN, tote.get("winPrice"))
            runners.append(
                RaceRunner(
                    number=int(number),
                    name=sel.get("name") or "",
                    win_odds=float(win) if win else None,
                    place_odds=float(place) if place else None,
                    scratched=bool(sel.get("isOut")),
                    barrier=sel.get("drawNumber"),
                    extras=extras,
                    totes=headline_totes(extras, "NTS tote"),
                )
            )
        if not runners:
            return None

        venue = detail.get("competitionName") or meeting.get("name") or ""
        return RaceEvent(
            bookie="sportsbet",
            event_id=str(detail.get("id")),
            race_type=race_type,
            venue=venue,
            race_number=int(detail["raceNumber"]),
            start_time=start,
            runners=tuple(runners),
            country=detail.get("country") or meeting.get("regionName"),
            meeting_name=meeting.get("name") or venue,
            tote_product="NTS tote" if any(TOTE_WIN in r.extras for r in runners) else None,
            top_n_product="SRM leg" if any(TOP2 in r.extras for r in runners) else None,
        )

    def match_url(self, event: NormalizedEvent) -> str | None:
        """https://www.sportsbet.com.au/betting/{sport}/{competition-slug}/{sideA}-v-{sideB}-{eventId}
        Verified against real page URLs (tennis via Referer headers captured
        live for two matches; AFL against the Melbourne v Geelong page URL
        the user supplied) -- not guessed. See docs/sportsbet.txt.

        Applying an unconfirmed sport's segment wouldn't crash, it would
        silently build a page for the wrong sport -- exactly the "a wrong
        link is worse than none" case base.py's docstring warns about --
        so only sports whose URL has been confirmed are in _URL_SPORT_SEGMENT."""
        sport_segment = _URL_SPORT_SEGMENT.get(event.sport)
        if sport_segment is None:
            return None
        competition_slug = slugify(event.competition)
        side_a_slug = slugify(event.side_a)
        side_b_slug = slugify(event.side_b)
        return (
            f"https://www.sportsbet.com.au/betting/{sport_segment}/{competition_slug}/"
            f"{side_a_slug}-v-{side_b_slug}-{event.event_id}"
        )

    def fetch_match_props(self, event_id: str) -> list[PropCategory]:
        """All markets for one event. SportsCardOrResultedEvent returns
        every market-grouping for the match, but only one grouping (usually
        the curated "Top Markets") comes back with its selections/prices
        inline -- every other grouping lists markets by id/name only and
        needs its own /MarketGroupings/{id}/Markets call to get prices.
        Which grouping is "the expanded one" isn't assumed by position;
        each group is checked for whether its markets already carry
        selections. The same underlying market can appear in more than one
        grouping (e.g. "Set 1 Winner" shows up in both "Top Markets" and
        "1st Set Markets") -- dedupe by market id, which is stable across
        groupings, not by name. See docs/sportsbet.txt for the live dump
        this was verified against."""
        card = self._get_json(
            f"https://www.sportsbet.com.au/apigw/sportsbook-sports/Sportsbook/Sports/Events/{event_id}/SportsCardOrResultedEvent",
            params={
                "displayWinnersPriceMkt": "true",
                "includeLiveMarketGroupings": "true",
                "includeFirstMarketGroupingDetails": "true",
                "includeCollection": "true",
                "fallbackToResults": "false",
            },
            timeout=20,
        )

        seen_market_ids: set[int] = set()
        lines_by_key: dict[str, list[PropLine]] = defaultdict(list)
        fallback_labels: dict[str, str] = {}

        def ingest(market: dict) -> None:
            market_id = market["id"]
            if market_id in seen_market_ids:
                return
            seen_market_ids.add(market_id)
            align_key = sportsbet_align_key(market["name"])
            player_prefix = None
            if align_key == "player_games_won":
                if name_match := _PLAYER_TOTAL_GAMES_NAME_RE.match(market["name"]):
                    player_prefix = name_match.group(1)
            outcomes = [
                PropOutcome(
                    label=f"{player_prefix} {sel['name']}" if player_prefix else sel["name"],
                    price=sel["price"]["winPrice"],
                )
                for sel in market.get("selections", [])
                if sel.get("statusCode") == "A"
            ]
            if not outcomes:
                return
            if align_key == "match_total_sets":
                outcomes, align_key = _translate_sets_counts(outcomes, align_key, market["name"])
            fallback_labels.setdefault(align_key, market["name"])
            lines_by_key[align_key].append(PropLine(outcomes=outcomes))

        groups_to_fetch: list[int] = []
        for group in card.get("marketGrouping", []):
            market_list = group.get("marketList", [])
            if market_list and "selections" in market_list[0]:
                for market in market_list:
                    ingest(market)
            else:
                groups_to_fetch.append(group["id"])

        for group_id in groups_to_fetch:
            for market in self._get_group_markets(event_id, group_id):
                ingest(market)

        return [
            PropCategory(align_key=align_key, label=label_for(align_key, fallback=fallback_labels[align_key]), lines=lines)
            for align_key, lines in lines_by_key.items()
        ]

    def _get_group_markets(self, event_id: str, group_id: int) -> list[dict]:
        return self._get_json(
            f"https://www.sportsbet.com.au/apigw/sportsbook-sports/Sportsbook/Sports/Events/{event_id}/MarketGroupings/{group_id}/Markets",
            timeout=20,
        )

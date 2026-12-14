"""BetRight (next-api.betright.com.au) tennis client.

Reference: docs/betright.txt. The read-only Sports API needs no bot-mitigation
dance at all -- confirmed live, a plain `requests.Session` sending nothing but
an Origin/Referer gets a normal 200 with full odds data (no Cloudflare gate on
these endpoints, unlike TAB/Betr/Sportsbet).

Three endpoints, all under next-api.betright.com.au/Sports:

  MasterCategory?eventTypeId=104  -- the whole tennis tree (country -> tournament
      -> match), but with no prices (`markets` is always []). Used only to
      discover which tournament `categoryId`s currently hold real head-to-head
      matches ("Match"-class master events); a `WithLevelledMarkets`-style param
      does nothing here (checked live), so prices come from Category.
  Category?categoryId=N           -- every match in one tournament, each with its
      "Match Result" moneyline inlined as a flat list of outcomes (outcomeId 1 =
      side A, 2 = side B). One call per tournament is how the overview is built.
  MasterEventEvents?masterEventId=N -- one match's full market breakdown (all the
      set/handicap/total markets), used by the detail tab.

The match's stable id everywhere in this app is its `masterEventId`; a single
"Match Result" market also has its own `eventId`, but detail is keyed on the
master id, so that's what NormalizedEvent.event_id carries.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone

import requests

from ..models import NormalizedEvent, RaceEvent, RaceRunner
from .betr import _open_flag, bluebet_extras
from ..racing import (
    url_slug,
    GREYHOUND,
    HARNESS,
    RACING_BOARD_HORIZON,
    RACING_JUMP_GRACE,
    RACING_MAX_RACES,
    THOROUGHBRED,
    board_dates,
)
from ..props import (
    rekey_categories,
    BETRIGHT_AFL_PLAYER_KEYS,
    BETRIGHT_FOOTY_MONEYLINE_CLASSES,
    BETRIGHT_NRL_PLAYER_KEYS,
    BETRIGHT_NRL_TEAM_TOTAL_KEYS,
    MLB_PLAYER_PROP_ALIGN_KEYS,
    PropCategory,
    PropLine,
    PropOutcome,
    betright_afl_align_key,
    betright_align_key,
    betright_mlb_align_key,
    betright_nba_align_key,
    betright_nfl_align_key,
    betright_nrl_align_key,
    betright_nrl_tries_threshold,
    label_for,
    mlb_player_over_label,
)
from ..request_log import instrument_session
from .base import AttemptTally, BookieClient

_log = logging.getLogger(__name__)

BASE = "https://next-api.betright.com.au/Sports"
SITE = "https://www.betright.com.au"
TENNIS_EVENT_TYPE_ID = 104
# Verified live by probing small eventTypeIds against MasterCategory and
# reading back real event names -- 103 returns baseball fixtures ("San
# Diego Padres @ Atlanta Braves"). MasterCategory groups every baseball
# league Betright carries (NPB/KBO/TBL/MLB) under this one id.
BASEBALL_EVENT_TYPE_ID = 103
MLB_CATEGORY_NAME = "MLB"
# MLB's moneyline market is named "Money Line" (tennis's is "Match Result").
# masterEventClassName for a real fixture is "Match" at the MasterCategory
# TREE level -- same as tennis -- but "Matches" (plural) on the Category
# DETAIL response for the same event; a genuine API inconsistency between
# the two endpoints, not a typo. _mlb_category_ids walks the tree, so it
# uses "Match", matching tennis's own filter exactly.
MLB_MONEYLINE_EVENT_NAME = "Money Line"
MLB_MASTER_EVENT_CLASS = "Match"
# MLB's masterEventName uses "Away @ Home" ("San Diego Padres @ Atlanta
# Braves"), same convention (and, tellingly, the same live-verified
# OutcomeId-1-is-the-HOME-team quirk) as betr.py's MLB client -- plausibly
# the same underlying odds feed provider. _to_normalized_mlb sidesteps it
# the same way the existing tennis _to_normalized already does: side_a/
# odds_a always come from the SAME outcome object (outcomeId 1's own
# outcomeName + price together), never a name split cross-referenced
# against a separately-read price, so there's no risk of the two
# disagreeing regardless of which team Betright calls "1".

# "Atlanta Braves Total Runs Over/Under 3.5" -> "Atlanta Braves" -- the team
# name Home/Away Team Total Runs Over/Under's bare "Over 3.5"/"Under 3.5"
# outcomes need reattached (the ONE MLB market whose outcomes aren't already
# self-labelled -- every other mapped MLB market's outcomes already carry
# their own team/line, same as tennis's).
_MLB_TEAM_PREFIX_RE = re.compile(r"^(.+) Total Runs Over/Under [\d.]+$")

# MLB player/pitcher prop outcome, e.g. "Ozzie Albies 1+", "Chris Sale 5+" --
# each of these events is already scoped to one player (its own eventName is
# "Player Hits - Ozzie Albies (ATL)"), but its `outcomes` bundles that ONE
# player's whole "N+" ladder together, and those rungs are NOT mutually
# exclusive with each other (3+ hits also satisfies the 1+ and 2+ legs) --
# same shape and same fix as betr.py's identical market family.
_MLB_PLAYER_PROP_OUTCOME_RE = re.compile(r"^(.+?)\s+(\d+)\+$")

# AFL Fantasy Points is the one win-only player ladder (verified live
# 2026-07-30) whose OUTCOME carries no player at all -- "80+ Fantasy Points",
# "90+ Fantasy Points", etc -- so _MLB_PLAYER_PROP_OUTCOME_RE never matches it.
# The player lives only in the event's own name, "Fantasy Points - {Player}"
# (one event per player, same as the MLB shape above, just without the
# outcome-side redundancy), hence the separate event-name-side extraction.
_BETRIGHT_FANTASY_EVENT_RE = re.compile(r"^Fantasy Points - (.+)$")
_BETRIGHT_NPLUS_ONLY_RE = re.compile(r"^(\d+)\+")

# AFL = eventTypeId 101 (category "AFL"), NRL = 102 ("NRL"). Same
# MasterCategory -> Category -> MasterEventEvents shape as baseball; the
# moneyline is the 2-way "Draw No Bet" event, embedded on the Category
# response under eventName "Match Result" (same name tennis uses). Verified
# live 2026-07-24. See docs/betright_afl.txt / _nrl.txt.
AFL_EVENT_TYPE_ID = 101
AFL_CATEGORY_NAME = "AFL"
NRL_EVENT_TYPE_ID = 102
NRL_CATEGORY_NAME = "NRL"
FOOTY_MONEYLINE_EVENT_NAME = "Match Result"

# NFL = eventTypeId 108 (category "AMERICAN FOOTBALL" tree; MasterCategory
# groups NFL alongside CFL under it, so results are filtered to categoryName
# == "NFL", categoryId 1751/region USA on the 2026-07-26 sweep). Crucially NFL
# follows baseball's path, NOT the AFL/NRL footy Draw-No-Bet path: its moneyline
# on the Category feed is the MLB-shaped clean 2-way named "Money Line" (not
# footy's bundled "Match Result"), outcomeId 1=home/2=away, so _to_normalized_nfl
# is a copy of _to_normalized_mlb (reading the same "Money Line" event name) and
# fetch_nfl_events mirrors fetch_mlb_events -- only the tree-discovery filter uses
# _footy_category_ids (tree class is "Match" singular, same as everything else).
# The moneyline props class "Win Match Including Overtime" is a clean 2-way here
# too, so it is NOT added to BETRIGHT_FOOTY_MONEYLINE_CLASSES -- betright_nfl_align_key
# maps it straight to match_winner. Verified live 2026-07-26 (see docs/betright_nfl.txt).
AMERICAN_FOOTBALL_EVENT_TYPE_ID = 108
NFL_CATEGORY_NAME = "NFL"
BASKETBALL_EVENT_TYPE_ID = 107
NBA_CATEGORY_NAME = "NBA"
# College (verified live 2026-11-03): category "NCAA" (id 52) under
# Basketball -- the men's slate, same 18 games every other book lists -- and
# "NCAA Football" (12260) under American Football. Same Category-feed "Money
# Line" and prop eventClasses as the NBA/NFL, so those paths run, re-keyed.
NCAAB_CATEGORY_NAME = "NCAA"
NCAAF_CATEGORY_NAME = "NCAA Football"

# The per-sport (URL path-slug, eventTypeId) pair for match_url, each confirmed
# against a real page (see match_url docstring). NRL stays absent until a real
# NRL page URL confirms its segment. Module-level so match_url stays free of
# instance state.
_URL_SPORT = {
    "tennis": ("tennis", TENNIS_EVENT_TYPE_ID),
    "afl": ("australian-rules", AFL_EVENT_TYPE_ID),
}

# "Newcastle Knights Total Points Over/Under 18.5" -> "Newcastle Knights" --
# the team an NRL per-team total's bare "Over 18.5"/"Under 18.5" outcomes need
# reattached (same shape as MLB's _MLB_TEAM_PREFIX_RE).
_FOOTY_TEAM_TOTAL_NAME_RE = re.compile(r"^(.+) Total (?:Points|Tries) Over/Under [\d.]+$")

# event_id packs the three numeric ids match_url needs -- the masterEventId
# (fetch_match_props' key) plus the masterCategoryId and categoryId the
# tournament-page URL is built from -- joined by a separator that appears in
# none of them. Same event_id-as-carrier trick ladbrokes.py uses.
_ID_SEP = "|"

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slug(text: str) -> str:
    """BetRight's URL path slugs are the display name lowercased with every run
    of non-alphanumerics collapsed to a single hyphen: "ATP Estoril" ->
    "atp-estoril", "Portugal" -> "portugal". Verified by reproducing a real
    category URL the user supplied exactly (see match_url)."""
    return _SLUG_RE.sub("-", text.lower()).strip("-")

HEADERS = {
    "Accept": "application/json",
    "Accept-Language": "en-US,en;q=0.9",
    "Origin": "https://www.betright.com.au",
    "Referer": "https://www.betright.com.au/",
}

# -- Horse racing (BlueBet racing API) --------------------------------------
# Racing lives on its OWN host-relative family, NOT under the /Sports base the
# rest of this client uses -- next-api.betright.com.au/Racing/... -- verified
# live 2026-07-26 (see docs/betright_racing.txt). Same BlueBet backend shape as
# betr.py's, just camelCased:
#   Racing/GroupedRaceCard?raceDate=YYYY-MM-DD  -- one date's whole board. Races
#     grouped by code ("thoroughbred"/"greyhounds"/"trots"); the "thoroughbred"
#     value is a list of MEETINGS, each an object carrying the meeting's venue /
#     countryCode plus a races[] list (eventId, raceNumber, advertisedStartTimeUtc,
#     hasFixedMarkets, isOpenForBetting). No runner odds here. Unlike betr's, the
#     raceDate param IS honoured (verified live: today vs tomorrow return
#     different EventId sets), so the board is swept per date via board_dates
#     (today AND tomorrow) and deduped by eventId.
#   Racing/Event?eventId=N  -- one race's full field. outcomes[] each carries the
#     saddlecloth number in outcomeId (verified live to equal TAB's authoritative
#     runnerNumber across a whole 14-runner field, scratched runner included),
#     outcomeName, a fixedPrices[] list of WIN and PLC prices (already DECIMAL --
#     no conversion), barrierBox (display-only), and scratched.
# next-api.betright.com.au (BASE is that host's /Sports path; racing is a
# sibling /Racing path on the same host).
_RACING_HOST = BASE.rsplit("/Sports", 1)[0]
RACING_GROUPED_URL = f"{_RACING_HOST}/Racing/GroupedRaceCard"
RACING_EVENT_URL = f"{_RACING_HOST}/Racing/Event"
# GroupedRaceCard's top-level group key -> our canonical race_type. All three AU
# codes are carried (they never cross-match; racing.py). Verified live
# 2026-07-27: the board splits into "thoroughbred", "trots" and "greyhounds".
_RACING_TYPE_BY_GROUP = {
    "thoroughbred": THOROUGHBRED,
    "trots": HARNESS,
    "greyhounds": GREYHOUND,
}
# A meeting's countryCode -- restrict to the domestic (AU) card the other AU
# books here also price, not the full international feed (GBR/DEU/NZL/...).
RACING_AU_COUNTRY = "AUS"


def _parse_racing_time(value: str | None) -> datetime | None:
    """Parse BlueBet's ISO racing timestamp ("2026-07-27T02:00:00Z") to an
    aware UTC datetime, or None when absent/unparseable."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _racing_win_place(outcome: dict) -> tuple[float | None, float | None]:
    """Pull the (win, place) DECIMAL prices out of an outcome's fixedPrices[]
    by marketTypeCode ("WIN"/"PLC"). A missing/<=1 price (the feed's
    suspended/absent sentinel -- a real runner is never priced under 1.01, and a
    scratched runner carries no WIN price at all) is left None."""
    win = place = None
    for fp in outcome.get("fixedPrices", []) or []:
        code = fp.get("marketTypeCode")
        price = fp.get("price")
        if not (isinstance(price, (int, float)) and price > 1.0):
            continue
        if code == "WIN":
            win = float(price)
        elif code == "PLC":
            place = float(price)
    return win, place


def _iter_master_events(payload: dict):
    """Walk MasterCategory/Category's shared country -> tournament -> match
    tree, yielding (category, master_event) pairs. Both endpoints return the
    same nested `masterCategories[].categories[].masterEvents[]` shape."""
    for region in payload.get("masterCategories") or []:
        for category in region.get("categories") or []:
            for master_event in category.get("masterEvents") or []:
                yield category, master_event


class BetrightClient(BookieClient):
    name = "betright"
    poll_interval_seconds = 15.0

    def __init__(self) -> None:
        self._session = requests.Session()
        instrument_session(self._session, self.name)
        self._session.headers.update(HEADERS)

    def _get(self, path: str, params: dict) -> dict:
        response = self._session.get(f"{BASE}/{path}", params=params, timeout=20)
        response.raise_for_status()
        return response.json()

    def _tennis_category_ids(self) -> list[int]:
        """Tournament categoryIds that currently hold at least one real
        head-to-head match. The tree also lists Futures/outright master events
        (masterEventClassName "Futures"); only "Match" ones are fixtures we can
        price, so a tournament of pure outrights is skipped rather than fetched
        for a moneyline it doesn't have."""
        tree = self._get("MasterCategory", {"eventTypeId": TENNIS_EVENT_TYPE_ID})
        ids: list[int] = []
        for category, master_event in _iter_master_events(tree):
            if master_event.get("masterEventClassName") == "Match":
                ids.append(category["categoryId"])
        return sorted(set(ids))

    def fetch_tennis_events(self) -> list[NormalizedEvent]:
        events: list[NormalizedEvent] = []
        seen: set[str] = set()
        tally = AttemptTally()
        for category_id in self._tennis_category_ids():
            tally.attempt()
            try:
                payload = self._get("Category", {"categoryId": category_id})
            except Exception as exc:  # noqa: BLE001 -- one dead tournament must not lose the whole board
                tally.fail(exc)
                # Caught live: a categoryId MasterCategory just listed as
                # holding a real Match can 400 on Category moments later
                # (the tournament closed/moved between the two calls -- an
                # inherent race against a live board, not a client bug).
                # Skipping just this tournament instead of letting the
                # HTTPError propagate keeps every other tournament's
                # fixtures on the board.
                _log.warning(
                    "betright: category %s failed, skipping (%s: %s)",
                    category_id, type(exc).__name__, exc,
                )
                continue
            for category, master_event in _iter_master_events(payload):
                normalized = _to_normalized(master_event, category["categoryName"])
                if normalized is not None and normalized.event_id not in seen:
                    seen.add(normalized.event_id)
                    events.append(normalized)
        tally.raise_if_all_failed("tournament category")
        return events

    def fetch_match_props(self, event_id: str) -> list[PropCategory]:
        """All markets for one match, via MasterEventEvents. Each `events`
        entry is one market; its two identifying fields (eventClass/eventName)
        go straight to betright_align_key, and its outcome labels are already
        self-describing ("Hugo Gaston +4.5", "Over 20.5"), so they're passed
        through untouched -- there's no line to re-attach or handicap sign to
        reconstruct the way ladbrokes/pointsbet need."""
        return self._build_categories(event_id, lambda ec, en: betright_align_key(ec, en))

    # -- Horse racing ------------------------------------------------------

    def race_url(self, race: RaceEvent) -> str | None:
        """https://www.betright.com.au/racing/{venue-slug}/{n}/{eventId}/win. Verified live 2026-10-16 for all three codes."""
        return (
            f"https://www.betright.com.au/racing/{url_slug(race.venue)}"
            f"/{race.race_number}/{race.event_id}/win"
        )

    def fetch_racing_board(self) -> list[RaceEvent]:
        """The soonest AU races across all three codes (thoroughbred, harness, greyhound) (up to RACING_MAX_RACES, within
        RACING_BOARD_HORIZON) with their full fields and decimal win/place odds.

        One GroupedRaceCard call per date (today AND tomorrow via board_dates,
        so late at night tomorrow's early races fill the board instead of it
        going empty -- unlike betr's, BetRight's raceDate param is honoured, so
        the two dates return distinct cards and are deduped by eventId) lists the
        board; it's filtered to AU (by a meeting's countryCode), thoroughbred
        (the "thoroughbred" group), fixed-odds (hasFixedMarkets), and
        not-yet-jumped within the horizon. Each surviving race then costs one
        Racing/Event?eventId= detail call for its field+prices (the board carries
        no odds). A bad date or a single race whose detail fetch fails is skipped
        rather than allowed to abort the sweep -- one bad race drops to the same
        safe "no price from this book" state as a race BetRight simply isn't
        pricing. Only real AU racing books override this."""
        now = datetime.now(timezone.utc)
        candidates: list[dict] = []
        seen_ids: set = set()
        tally = AttemptTally()
        for date in board_dates(now.astimezone().date()):
            tally.attempt()
            try:
                response = self._session.get(RACING_GROUPED_URL, params={"raceDate": date}, timeout=20)
                response.raise_for_status()
                board = response.json()
            except Exception as exc:  # noqa: BLE001 -- a bad date must not lose the other
                tally.fail(exc)
                _log.warning("betright: racing date %s failed, skipping (%s: %s)", date, type(exc).__name__, exc)
                continue
            for group, race_type in _RACING_TYPE_BY_GROUP.items():
                for meeting in board.get(group, []) or []:
                    if meeting.get("countryCode") != RACING_AU_COUNTRY:
                        continue
                    venue = meeting.get("venue") or ""
                    country = meeting.get("countryCode")
                    for race in meeting.get("races", []) or []:
                        event_id = race.get("eventId")
                        if event_id is None or event_id in seen_ids:
                            continue
                        if not race.get("hasFixedMarkets"):
                            continue
                        start = _parse_racing_time(race.get("advertisedStartTimeUtc"))
                        if start is None:
                            continue
                        if not (now - RACING_JUMP_GRACE <= start <= now + RACING_BOARD_HORIZON):
                            continue
                        seen_ids.add(event_id)
                        candidates.append(
                            {
                                "event_id": event_id,
                                "venue": venue,
                                "country": country,
                                "race_number": race.get("raceNumber"),
                                "start": start,
                                "race_type": race_type,
                            }
                        )
        tally.raise_if_all_failed("racing date")

        candidates.sort(key=lambda c: c["start"])
        events: list[RaceEvent] = []
        tally = AttemptTally()
        for c in candidates[:RACING_MAX_RACES]:
            tally.attempt()
            try:
                response = self._session.get(RACING_EVENT_URL, params={"eventId": c["event_id"]}, timeout=20)
                response.raise_for_status()
                detail = response.json()
            except Exception as exc:  # noqa: BLE001 -- one race must not sink the sweep
                tally.fail(exc)
                continue
            event = _build_race_event(c, detail)
            if event is not None:
                events.append(event)
        tally.raise_if_all_failed("racing race card")
        return events

    # -- MLB ---------------------------------------------------------------

    def _mlb_category_ids(self) -> list[int]:
        """MLB twin of _tennis_category_ids -- masterEventClassName is
        "Matches" (plural) for baseball, not tennis's singular "Match", and
        MasterCategory groups every baseball league (NPB/KBO/TBL/MLB) under
        one eventTypeId, so results are also filtered to categoryName ==
        MLB_CATEGORY_NAME."""
        tree = self._get("MasterCategory", {"eventTypeId": BASEBALL_EVENT_TYPE_ID})
        ids: list[int] = []
        for category, master_event in _iter_master_events(tree):
            if category["categoryName"] != MLB_CATEGORY_NAME:
                continue
            if master_event.get("masterEventClassName") == MLB_MASTER_EVENT_CLASS:
                ids.append(category["categoryId"])
        return sorted(set(ids))

    def fetch_mlb_events(self) -> list[NormalizedEvent]:
        events: list[NormalizedEvent] = []
        seen: set[str] = set()
        tally = AttemptTally()
        for category_id in self._mlb_category_ids():
            tally.attempt()
            try:
                payload = self._get("Category", {"categoryId": category_id})
            except Exception as exc:  # noqa: BLE001 -- one dead tournament must not lose the whole board
                tally.fail(exc)
                _log.warning(
                    "betright: MLB category %s failed, skipping (%s: %s)",
                    category_id, type(exc).__name__, exc,
                )
                continue
            for category, master_event in _iter_master_events(payload):
                normalized = _to_normalized_mlb(master_event, category["categoryName"])
                if normalized is not None and normalized.event_id not in seen:
                    seen.add(normalized.event_id)
                    events.append(normalized)
        tally.raise_if_all_failed("tournament category")
        return events

    def fetch_mlb_match_props(self, event_id: str) -> list[PropCategory]:
        return self._build_categories(
            event_id,
            betright_mlb_align_key,
            player_keys=MLB_PLAYER_PROP_ALIGN_KEYS,
            team_prefixes={"team_total_runs": _MLB_TEAM_PREFIX_RE},
        )

    # -- AFL / NRL ---------------------------------------------------------

    def _footy_category_ids(self, event_type_id: int, category_name: str) -> list[int]:
        tree = self._get("MasterCategory", {"eventTypeId": event_type_id})
        ids: list[int] = []
        for category, master_event in _iter_master_events(tree):
            if category["categoryName"] != category_name:
                continue
            if master_event.get("masterEventClassName") == "Match":
                ids.append(category["categoryId"])
        return sorted(set(ids))

    def _footy_events(self, event_type_id: int, category_name: str, sport: str) -> list[NormalizedEvent]:
        events: list[NormalizedEvent] = []
        seen: set[str] = set()
        tally = AttemptTally()
        for category_id in self._footy_category_ids(event_type_id, category_name):
            tally.attempt()
            try:
                payload = self._get("Category", {"categoryId": category_id})
            except Exception as exc:  # noqa: BLE001 -- one dead tournament must not lose the whole board
                tally.fail(exc)
                _log.warning("betright: %s category %s failed, skipping (%s: %s)", sport, category_id, type(exc).__name__, exc)
                continue
            for category, master_event in _iter_master_events(payload):
                normalized = _to_normalized_footy(master_event, category["categoryName"], sport)
                if normalized is not None and normalized.event_id not in seen:
                    seen.add(normalized.event_id)
                    events.append(normalized)
        tally.raise_if_all_failed("tournament category")
        return events

    def fetch_afl_events(self) -> list[NormalizedEvent]:
        return self._footy_events(AFL_EVENT_TYPE_ID, AFL_CATEGORY_NAME, "afl")

    def fetch_nrl_events(self) -> list[NormalizedEvent]:
        return self._footy_events(NRL_EVENT_TYPE_ID, NRL_CATEGORY_NAME, "nrl")

    def fetch_afl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._build_categories(
            event_id,
            lambda ec, en: betright_afl_align_key(ec),
            player_keys=BETRIGHT_AFL_PLAYER_KEYS,
            player_from_event_name={"afl_player_fantasy": _BETRIGHT_FANTASY_EVENT_RE},
        )

    def fetch_nrl_match_props(self, event_id: str) -> list[PropCategory]:
        return self._build_categories(
            event_id,
            lambda ec, en: betright_nrl_align_key(ec),
            player_keys=BETRIGHT_NRL_PLAYER_KEYS,
            threshold_fn=betright_nrl_tries_threshold,
            team_prefixes={k: _FOOTY_TEAM_TOTAL_NAME_RE for k in BETRIGHT_NRL_TEAM_TOTAL_KEYS},
        )

    # -- NFL ---------------------------------------------------------------

    def fetch_nfl_events(self) -> list[NormalizedEvent]:
        return self._us_events(AMERICAN_FOOTBALL_EVENT_TYPE_ID, NFL_CATEGORY_NAME, "nfl")

    def fetch_nba_events(self) -> list[NormalizedEvent]:
        """NBA: eventTypeId 107, category "NBA" (id 54), MLB-shaped clean 2-way
        "Money Line" on the Category feed like NFL. Verified live 2026-11-03."""
        return self._us_events(BASKETBALL_EVENT_TYPE_ID, NBA_CATEGORY_NAME, "nba")

    def fetch_nba_match_props(self, event_id: str) -> list[PropCategory]:
        # Team totals: bare "Over 109.5" outcomes, team from the event name.
        return self._build_categories(
            event_id, lambda ec, en: betright_nba_align_key(ec),
            team_prefixes={"nba_team_total_points": _FOOTY_TEAM_TOTAL_NAME_RE},
        )

    def fetch_ncaab_events(self) -> list[NormalizedEvent]:
        return self._us_events(BASKETBALL_EVENT_TYPE_ID, NCAAB_CATEGORY_NAME, "ncaab")

    def fetch_ncaab_match_props(self, event_id: str) -> list[PropCategory]:
        return rekey_categories(self.fetch_nba_match_props(event_id), "ncaab")

    def fetch_ncaaf_events(self) -> list[NormalizedEvent]:
        return self._us_events(AMERICAN_FOOTBALL_EVENT_TYPE_ID, NCAAF_CATEGORY_NAME, "ncaaf")

    def fetch_ncaaf_match_props(self, event_id: str) -> list[PropCategory]:
        return rekey_categories(self.fetch_nfl_match_props(event_id), "ncaaf")

    def _us_events(self, event_type_id: int, category_name: str, sport: str) -> list[NormalizedEvent]:
        """NFL twin of fetch_mlb_events. Discovery goes through
        _footy_category_ids (108, "NFL") -- the tree-level masterEventClassName
        is "Match" (singular), same as every other sport -- but the moneyline
        is read the MLB way (_to_normalized_nfl, eventName "Money Line"), NOT
        the footy Draw-No-Bet way: NFL's Category-feed moneyline is a clean
        2-way, no bundled handicap/margin ladder."""
        events: list[NormalizedEvent] = []
        seen: set[str] = set()
        tally = AttemptTally()
        for category_id in self._footy_category_ids(
            event_type_id, category_name
        ):
            tally.attempt()
            try:
                payload = self._get("Category", {"categoryId": category_id})
            except Exception as exc:  # noqa: BLE001 -- one dead tournament must not lose the whole board
                tally.fail(exc)
                _log.warning(
                    "betright: US category %s failed, skipping (%s: %s)",
                    category_id, type(exc).__name__, exc,
                )
                continue
            for category, master_event in _iter_master_events(payload):
                normalized = _to_normalized_nfl(master_event, category["categoryName"], sport)
                if normalized is not None and normalized.event_id not in seen:
                    seen.add(normalized.event_id)
                    events.append(normalized)
        tally.raise_if_all_failed("tournament category")
        return events

    def fetch_nfl_match_props(self, event_id: str) -> list[PropCategory]:
        """NFL markets for one match. betright_nfl_align_key keys purely on
        eventClass -- "Win Match Including Overtime" -> match_winner (a clean
        header-less 2-way, so NOT routed through the footy moneyline-class
        extraction), "Point Spread" -> nfl_line (outcomes self-labelled
        "Seattle Seahawks -4.5", no team reattach). The total isn't open this
        far out, so it stays namespaced betright_only:. No player or team-total
        reattach markets mapped yet."""
        return self._build_categories(
            event_id, lambda ec, en: betright_nfl_align_key(ec),
            team_prefixes={"nfl_team_total_points": _FOOTY_TEAM_TOTAL_NAME_RE},
        )

    def _build_categories(
        self,
        event_id: str,
        align_fn,
        player_keys=frozenset(),
        threshold_fn=None,
        team_prefixes=None,
        player_from_event_name=None,
    ) -> list[PropCategory]:
        """`align_fn(event_class, event_name) -> align_key`. `player_keys` are
        the align_keys whose outcomes are a win-only player "N+" ladder to
        split one line per rung; for a market whose outcome names are bare
        players (NRL try scorers), `threshold_fn(event_class)` supplies the
        threshold. `team_prefixes` maps an align_key to the regex that
        recovers the team from the market's event_name for reattachment.
        `player_from_event_name` maps an align_key to the regex that recovers
        the player from event_name instead, for the rarer shape where the
        outcome itself is a bare "N+ ..." with no player in it at all."""
        team_prefixes = team_prefixes or {}
        player_from_event_name = player_from_event_name or {}
        master_event_id = event_id.split(_ID_SEP, 1)[0]
        data = self._get("MasterEventEvents", {"masterEventId": master_event_id})

        lines_by_key: dict[str, list[PropLine]] = {}
        fallback_labels: dict[str, str] = {}
        seen_event_ids: set = set()
        for market in data.get("events") or []:
            # MasterEventEvents lists one market once per tab group it appears
            # on (caught live 2026-11-03: every NFL "Total Points Over/Under"
            # event twice, under G56 "popular" and G59, same eventId) -- each
            # market is ingested once.
            if (market_pk := market.get("eventId")) is not None:
                if market_pk in seen_event_ids:
                    continue
                seen_event_ids.add(market_pk)
            event_class, event_name = market["eventClass"], market["eventName"]
            # The footy moneyline arrives as ONE event that bundles the clean
            # 2-way win market together with the entire handicap / margin /
            # pick-your-own-line ladder -- 200+ outcomes. The two straight-win
            # outcomes are the only ones carrying NO `groupByHeader`; every
            # ladder side has one ("Handicap" / "Margin" / "Pick Your Own
            # Line"). So the header-less pair IS the moneyline -- lift it out as
            # match_winner and drop the rest (BetRight offers no clean
            # whole-match point line, only period handicaps, which stay
            # namespaced under their own classes). Require exactly two priced
            # header-less outcomes so a malformed/odd blob falls back to "no
            # moneyline on this endpoint" rather than a wrong 2-way. Verified
            # live 2026-07-24 against a real AFL card (see the
            # BETRIGHT_FOOTY_MONEYLINE_CLASSES note in props.py). Harmless for
            # tennis/MLB, whose moneyline never reaches this endpoint at all.
            if event_class in BETRIGHT_FOOTY_MONEYLINE_CLASSES:
                straight = [
                    o
                    for o in market.get("outcomes") or []
                    if "groupByHeader" not in o and _is_priced(o.get("price"))
                ]
                if len(straight) == 2:
                    fallback_labels.setdefault("match_winner", event_name)
                    lines_by_key.setdefault("match_winner", []).append(
                        PropLine(
                            outcomes=[
                                PropOutcome(label=o["outcomeName"], price=o["price"])
                                for o in straight
                            ]
                        )
                    )
                continue
            align_key = align_fn(event_class, event_name)
            priced_outcomes = [o for o in market.get("outcomes") or [] if _is_priced(o.get("price"))]
            if not priced_outcomes:
                continue
            if align_key in player_keys:
                # A win-only player ladder: each outcome is its own bet (NOT
                # mutually exclusive with the others), so each becomes its own
                # single-outcome PropLine. "{Player} N+" carries the threshold
                # in the name; a bare-player market (NRL try scorers) takes it
                # from the event class via threshold_fn.
                threshold_from_ec = threshold_fn(event_class) if threshold_fn else None
                event_name_player_re = player_from_event_name.get(align_key)
                for outcome in priced_outcomes:
                    name = outcome["outcomeName"]
                    if event_name_player_re is not None:
                        # Bare "N+ ..." outcome, no player in it -- the event
                        # is scoped to one player via event_name instead.
                        if not (name_match := event_name_player_re.match(event_name)):
                            continue
                        if not (n_match := _BETRIGHT_NPLUS_ONLY_RE.match(name)):
                            continue
                        player, threshold = name_match.group(1), int(n_match.group(1))
                    elif match := _MLB_PLAYER_PROP_OUTCOME_RE.match(name):
                        player, threshold = match.group(1), int(match.group(2))
                    elif threshold_from_ec is not None:
                        player, threshold = name, threshold_from_ec
                    else:
                        continue
                    label = mlb_player_over_label(player, threshold)
                    fallback_labels.setdefault(align_key, event_name)
                    lines_by_key.setdefault(align_key, []).append(
                        PropLine(outcomes=[PropOutcome(label=label, price=outcome["price"])])
                    )
                continue
            team_prefix = None
            if (prefix_re := team_prefixes.get(align_key)) is not None:
                if match := prefix_re.match(event_name):
                    team_prefix = match.group(1)
            outcomes = [
                PropOutcome(
                    label=f"{team_prefix} {outcome['outcomeName']}" if team_prefix else outcome["outcomeName"],
                    price=outcome["price"],
                )
                for outcome in priced_outcomes
            ]
            fallback_labels.setdefault(align_key, event_name)
            lines_by_key.setdefault(align_key, []).append(PropLine(outcomes=outcomes))

        return [
            PropCategory(
                align_key=align_key,
                label=label_for(align_key, fallback=fallback_labels[align_key]),
                lines=lines,
            )
            for align_key, lines in lines_by_key.items()
        ]

    def match_url(self, event: NormalizedEvent) -> str | None:
        """Deep link to the match page, e.g. (real URLs the user supplied,
        reproduced exactly):
        https://www.betright.com.au/sport/tennis/104/serbia/409/itf-w15-kursumlijska-banja/102620/andrea-obradovic-v-maria-golovina/2031470

        Schema: /sport/tennis/{eventTypeId}/{country}/{masterCategoryId}/
        {tournament}/{categoryId}/{sideA-v-sideB}/{masterEventId} -- the
        tournament path (all four ids/slugs) with the match's own slug and
        masterEventId appended. The trailing masterEventId is what actually
        resolves the match (the site is a client-side-routed SPA that returns
        the same shell for every path, so the human-readable slug is cosmetic);
        it's built as the two names joined by " v " and slugified, matching the
        confirmed example. Needs the ids stashed on event_id plus the
        country/tournament names (region/competition); any missing piece means
        no link rather than a malformed one.

        Only sports whose "/sport/{sport}/{eventTypeId}/" segment has been
        confirmed against a real page are in _URL_SPORT: tennis from the
        user-supplied ITF example, AFL from the Melbourne v Geelong page URL
        the user supplied (region "Australia" / competition "AFL" reproduce
        that URL's /australia/43/afl/79/ tournament path exactly). An
        unconfirmed sport gets no link rather than a wrong-sport one."""
        sport_url = _URL_SPORT.get(event.sport)
        parts = event.event_id.split(_ID_SEP)
        if sport_url is None or len(parts) != 3 or event.region is None:
            return None
        sport_slug, event_type_id = sport_url
        master_event_id, master_category_id, category_id = parts
        match_slug = _slug(f"{event.side_a} v {event.side_b}")
        return (
            f"{SITE}/sport/{sport_slug}/{event_type_id}"
            f"/{_slug(event.region)}/{master_category_id}"
            f"/{_slug(event.competition)}/{category_id}"
            f"/{match_slug}/{master_event_id}"
        )


def _is_priced(price) -> bool:
    """A suspended outcome comes through with no usable decimal price; a real
    back price is always > 1.0. Guards against a 0/None slipping in as odds."""
    return isinstance(price, (int, float)) and price > 1.0


def _build_race_event(candidate: dict, detail: dict) -> RaceEvent | None:
    """Build a RaceEvent from a race board stub (venue/number/start/country --
    the reliable source, kept off the board rather than the detail, whose own
    advertisedStartTimeUtc comes back null) plus its Racing/Event detail payload
    (the runner field). None when the race has no usable field. outcomeId is the
    saddlecloth number (verified live to equal TAB's authoritative runnerNumber)."""
    runners: list[RaceRunner] = []
    tote_product = None
    for o in detail.get("outcomes", []) or []:
        number = o.get("outcomeId")
        if number is None:
            continue  # no saddlecloth number => no cross-bookie key; drop it
        win, place = _racing_win_place(o)
        # Same BlueBet platform as betr (camelCase keys): tote is "MIDDIV".
        extras, product, totes = bluebet_extras(o, camel=True)
        tote_product = tote_product or product
        barrier = o.get("barrierBox")
        barrier = int(barrier) if isinstance(barrier, (int, float)) and barrier else None
        runners.append(
            RaceRunner(
                number=int(number),
                name=o.get("outcomeName") or "",
                win_odds=win,
                place_odds=place,
                scratched=bool(o.get("scratched")),
                barrier=barrier,
                extras=extras,
                totes=totes,
            )
        )
    if not runners:
        return None
    venue = candidate["venue"]
    return RaceEvent(
        bookie="betright",
        event_id=str(candidate["event_id"]),
        race_type=candidate["race_type"],
        venue=venue,
        race_number=int(candidate["race_number"]),
        start_time=candidate["start"],
        runners=tuple(runners),
        country=candidate["country"],
        meeting_name=venue,
        tote_product=tote_product,
        top_n_product="SRM leg" if any("top2" in r.extras for r in runners) else None,
        # Same BlueBet platform as betr: the Racing/Event detail's own flag,
        # fetched fresh every poll.
        **_open_flag(detail.get("isOpenForBetting")),
    )


def _to_normalized(master_event: dict, category_name: str) -> NormalizedEvent | None:
    """One tournament's master event -> a NormalizedEvent, or None if it has no
    priceable "Match Result" market (Futures/outrights, and the odd fixture
    whose moneyline is absent). Player names come from the Match Result
    outcomes themselves (outcomeId 1 = side A, 2 = side B) rather than splitting
    masterEventName on " v ", so a name that itself contains " v " can't break
    the split."""
    by_outcome: dict[int, dict] = {}
    for outcome in master_event.get("markets") or []:
        if outcome.get("eventName") == "Match Result":
            by_outcome[outcome["outcomeId"]] = outcome
    side_a, side_b = by_outcome.get(1), by_outcome.get(2)
    if side_a is None or side_b is None:
        return None

    start_time = datetime.fromisoformat(
        master_event["minAdvertisedStartTimeUtc"].replace("Z", "+00:00")
    )
    odds_a = side_a["price"] if _is_priced(side_a.get("price")) else None
    odds_b = side_b["price"] if _is_priced(side_b.get("price")) else None
    # masterCategoryId/categoryId ride along on event_id for match_url; the
    # masterEventId stays first so fetch_match_props can read it straight off.
    event_id = _ID_SEP.join(
        str(master_event[key]) for key in ("masterEventId", "masterCategoryId", "categoryId")
    )
    return NormalizedEvent(
        bookie="betright",
        event_id=event_id,
        sport="tennis",
        competition=category_name,
        start_time=start_time,
        side_a=side_a["outcomeName"],
        side_b=side_b["outcomeName"],
        odds_a=odds_a,
        odds_b=odds_b,
        is_live=start_time <= datetime.now(timezone.utc),
        region=master_event.get("masterCategoryName"),
    )


def _to_normalized_mlb(master_event: dict, category_name: str) -> NormalizedEvent | None:
    """MLB twin of _to_normalized -- same "read name+price off the same
    outcome object" shape (immune to whichever team Betright calls
    OutcomeId 1, see MLB_MONEYLINE_EVENT_NAME's comment), just a different
    moneyline event name ("Money Line", not tennis's "Match Result")."""
    by_outcome: dict[int, dict] = {}
    for outcome in master_event.get("markets") or []:
        if outcome.get("eventName") == MLB_MONEYLINE_EVENT_NAME:
            by_outcome[outcome["outcomeId"]] = outcome
    side_a, side_b = by_outcome.get(1), by_outcome.get(2)
    if side_a is None or side_b is None:
        return None

    start_time = datetime.fromisoformat(
        master_event["minAdvertisedStartTimeUtc"].replace("Z", "+00:00")
    )
    odds_a = side_a["price"] if _is_priced(side_a.get("price")) else None
    odds_b = side_b["price"] if _is_priced(side_b.get("price")) else None
    event_id = _ID_SEP.join(
        str(master_event[key]) for key in ("masterEventId", "masterCategoryId", "categoryId")
    )
    return NormalizedEvent(
        bookie="betright",
        event_id=event_id,
        sport="mlb",
        competition=category_name,
        start_time=start_time,
        side_a=side_a["outcomeName"],
        side_b=side_b["outcomeName"],
        odds_a=odds_a,
        odds_b=odds_b,
        is_live=start_time <= datetime.now(timezone.utc),
        region=master_event.get("masterCategoryName"),
    )


def _to_normalized_nfl(master_event: dict, category_name: str, sport: str = "nfl") -> NormalizedEvent | None:
    """NFL twin of _to_normalized_mlb -- a straight copy, just sport="nfl".
    NFL's Category-feed moneyline is MLB-shaped: a clean 2-way named "Money
    Line" (the SAME MLB_MONEYLINE_EVENT_NAME, not tennis's "Match Result" nor
    the footy bundle), outcomeId 1=home/2=away, name+price read off the same
    outcome object so it's immune to which team Betright calls "1"."""
    by_outcome: dict[int, dict] = {}
    for outcome in master_event.get("markets") or []:
        if outcome.get("eventName") == MLB_MONEYLINE_EVENT_NAME:
            by_outcome[outcome["outcomeId"]] = outcome
    side_a, side_b = by_outcome.get(1), by_outcome.get(2)
    if side_a is None or side_b is None:
        return None

    start_time = datetime.fromisoformat(
        master_event["minAdvertisedStartTimeUtc"].replace("Z", "+00:00")
    )
    odds_a = side_a["price"] if _is_priced(side_a.get("price")) else None
    odds_b = side_b["price"] if _is_priced(side_b.get("price")) else None
    event_id = _ID_SEP.join(
        str(master_event[key]) for key in ("masterEventId", "masterCategoryId", "categoryId")
    )
    return NormalizedEvent(
        bookie="betright",
        event_id=event_id,
        sport=sport,
        competition=category_name,
        start_time=start_time,
        side_a=side_a["outcomeName"],
        side_b=side_b["outcomeName"],
        odds_a=odds_a,
        odds_b=odds_b,
        is_live=start_time <= datetime.now(timezone.utc),
        region=master_event.get("masterCategoryName"),
    )


def _to_normalized_footy(master_event: dict, category_name: str, sport: str) -> NormalizedEvent | None:
    """AFL/NRL twin of _to_normalized. Unlike tennis, the footy Category feed
    packs the moneyline AND the handicap/margin sides under the SAME eventName
    "Match Result" and the SAME outcomeId 1/2, distinguished only by
    marketTypeCode -- "WIN" is the 2-way moneyline (verified live), "HCWEST"
    the line, "M1-39"/"M40+" the margins. Filtering to marketTypeCode=="WIN"
    is essential; without it the last-wins read grabbed a margin price (e.g.
    a 51.0 "win by 40+") in place of the head-to-head."""
    by_outcome: dict[int, dict] = {}
    for outcome in master_event.get("markets") or []:
        if outcome.get("eventName") == FOOTY_MONEYLINE_EVENT_NAME and outcome.get("marketTypeCode") == "WIN":
            by_outcome[outcome["outcomeId"]] = outcome
    side_a, side_b = by_outcome.get(1), by_outcome.get(2)
    if side_a is None or side_b is None:
        return None

    start_time = datetime.fromisoformat(
        master_event["minAdvertisedStartTimeUtc"].replace("Z", "+00:00")
    )
    odds_a = side_a["price"] if _is_priced(side_a.get("price")) else None
    odds_b = side_b["price"] if _is_priced(side_b.get("price")) else None
    event_id = _ID_SEP.join(
        str(master_event[key]) for key in ("masterEventId", "masterCategoryId", "categoryId")
    )
    return NormalizedEvent(
        bookie="betright",
        event_id=event_id,
        sport=sport,
        competition=category_name,
        start_time=start_time,
        side_a=side_a["outcomeName"],
        side_b=side_b["outcomeName"],
        odds_a=odds_a,
        odds_b=odds_b,
        is_live=start_time <= datetime.now(timezone.utc),
        region=master_event.get("masterCategoryName"),
    )

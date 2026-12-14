"""TabTouch (RWWA, ap.offering-api.kambicdn.com) tennis client.

Reference: docs/tabtouch.txt. TabTouch is run by Western Australia's RWWA
(the `rwwawa` brand key below) and is NOT the same platform as TAB.com.au
despite the branding -- it runs no odds API of its own at all. It's the same
Kambi white-label "offering" API bookies/unibet.py already talks to, so this
client mirrors that one's parsing logic almost exactly; only the endpoint
constants, extra required query params (client_id, in addition to
channel_id), and the align_key mapping's own module (tabtouch_align_key,
though its table is literally the same object as unibet_align_key's -- see
props.py) differ.

Nothing is gated: a plain `requests.Session` with no cookies, no TLS
impersonation and no headers beyond the defaults gets a normal 200 with full
odds data (confirmed live across a 182-event/1468-offer sweep, zero
failures), same as Unibet.

Two calls:
  listView/tennis/all/all/all/matches.json -- the *entire* tennis schedule,
                               live and pre-match together, in a single
                               response (182 match-tagged events on the
                               sweep this was built from). Each entry
                               inlines a cut-down 1-3 offer subset (Match
                               Odds/Game Handicap/Total Games), so only
                               Match Odds is read off this call.
  betoffer/event/{id}.json  -- every market for one match, in one response.

Kambi quotes both odds and line values as integers scaled by 1000 (odds 2450
== 2.45, line -1500 == -1.5) -- see _decimal_odds/_line, same encoding as
Unibet.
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
    TOTE_PLACE,
    TOTE_WIN,
    board_dates,
    headline_totes,
    put_extra,
)
from ..props import (
    KAMBI_US_TEAM_TOTAL_PREFIXES,
    rekey_categories,
    KAMBI_AFL_PLAYER_KEYS,
    KAMBI_AFL_TEAM_TOTAL_PREFIXES,
    KAMBI_NRL_TEAM_TOTAL_PREFIXES,
    MLB_PLAYER_PROP_ALIGN_KEYS,
    PropCategory,
    PropLine,
    PropOutcome,
    label_for,
    tabtouch_afl_align_key,
    tabtouch_align_key,
    tabtouch_mlb_align_key,
    tabtouch_nba_align_key,
    tabtouch_nfl_align_key,
    tabtouch_nrl_align_key,
)
from ..request_log import instrument_session
from .base import AttemptTally, BookieClient

LIST_URL = "https://ap.offering-api.kambicdn.com/offering/v2018/rwwawa/listView/tennis/all/all/all/matches.json"
BETOFFER_URL = "https://ap.offering-api.kambicdn.com/offering/v2018/rwwawa/betoffer/event/{event_id}.json"
# Verified live: same listView/betoffer shape as tennis, "baseball" sport
# segment. The listing spans every baseball league Kambi carries (NPB, KBO
# League, MLB, ...) -- MLB_PATH is how fetch_mlb_events filters to just MLB
# (event.path == ["Baseball", "MLB"], the same 2-level path shape
# _competition already joins, vs tennis's 3 levels).
MLB_LIST_URL = "https://ap.offering-api.kambicdn.com/offering/v2018/rwwawa/listView/baseball/all/all/all/matches.json"
MLB_PATH = ["Baseball", "MLB"]
# AFL/NRL: same Kambi listView shape under the rwwawa brand, the SAME
# underlying event ids and criteria Unibet's ubau brand serves (see
# props.py's shared _kambi_afl/nrl_align_key). Moneyline "Regular Time" (AFL)
# / "Including Overtime" (NRL), both clean 2-way.
AFL_LIST_URL = "https://ap.offering-api.kambicdn.com/offering/v2018/rwwawa/listView/australian_rules/all/all/all/matches.json"
AFL_PATH = ["Australian Rules", "AFL"]
NRL_LIST_URL = "https://ap.offering-api.kambicdn.com/offering/v2018/rwwawa/listView/rugby_league/all/all/all/matches.json"
NRL_PATH = ["Rugby League", "NRL"]
# NFL: same Kambi listView shape under the american_football sport slug, same
# rwwawa brand. Unlike AFL/NRL (one competition path each), this listing also
# carries NCAAF and CFL, so the NFL filter accepts TWO paths sharing path[0]
# "American Football": ["American Football","NFL"] (regular) and ["American
# Football","NFL Preseason"] (note: no "Matches" suffix). Moneyline criterion
# "Moneyline - Including Overtime" (NRL's "- Including Overtime" suffix, not
# MLB's bare "Moneyline"). Verified live 2026-07-26.
NFL_LIST_URL = "https://ap.offering-api.kambicdn.com/offering/v2018/rwwawa/listView/american_football/all/all/all/matches.json"
NFL_PATH_ROOT = "American Football"
NFL_PATHS = frozenset({"NFL", "NFL Preseason"})
# NBA: the basketball listView, filtered to path ["Basketball","NBA"]
# (the listing also carries NCAAB, Euroleague, NBL...). Verified live 2026-11-03.
NBA_LIST_URL = "https://ap.offering-api.kambicdn.com/offering/v2018/rwwawa/listView/basketball.json"
NBA_PATH = ["Basketball", "NBA"]

# Horse racing lives on a WHOLLY SEPARATE stack from the Kambi sports offering
# above -- TabTouch is the WA TAB, a racing-first tote/fixed-odds book, and its
# racing runs on the tabtouch.mobi site's own ASP.NET Web API (same-origin,
# no Kambi, no auth cookie). Discovered live 2026-07-26 from the site's JS
# bundle (see docs/tabtouch_racing.txt); the repo's HAR is a sports-only
# session and carries no racing traffic. Three JSON calls, none needing the
# Kambi PARAMS:
#   /api/meetings?date={YYYY-MM-DD}          -- the day's meeting index (every
#       code: Races/Trots/Dogs), keyed by meeting id; NO per-race times or odds.
#   /api/races?date={date}&meetingId={id}    -- one meeting's race list, with
#       each race's advertisedStartTime and fixed-odds availability flags; still
#       NO runner odds.
#   /api/meetings/{id}/{date}/race/{n}       -- one race's full field (starters)
#       with the FIXED win/place dividends. The only source of runner prices.
# So a board sweep is one index call per date, one race-list call per AU
# thoroughbred meeting, then one detail call per race -- bounded to the soonest
# RACING_MAX_RACES within RACING_BOARD_HORIZON (shared in racing.py), same
# per-race-call reasoning as tab.py/sportsbet.py.
RACING_BASE_URL = "https://www.tabtouch.mobi/api"
# meeting.code -> our canonical race_type. All three AU codes are carried (they
# never cross-match; racing.py). "Races" is thoroughbred (galloping); "Trots"
# harness, "Dogs" greyhound. Verified live 2026-07-26 / 2026-07-27.
_RACING_TYPE_BY_CODE = {
    "Races": THOROUGHBRED,
    "Trots": HARNESS,
    "Dogs": GREYHOUND,
}
# meeting.isoCountryCode -- restrict to AU so the board is the domestic card the
# other AU books also price, not TabTouch's full international feed.
RACING_AU_COUNTRY = "AU"
# Racing calls reuse the client's tabtouch.mobi HEADERS but NOT the Kambi
# offering PARAMS (lang/market/client_id/channel_id) -- those are for the
# ap.offering-api host only. An empty param dict is passed instead.
_RACING_PARAMS: dict = {}

# `market`/`lang` pick the AU offering and English labels; `client_id`/
# `channel_id` identify the web brand+channel -- TabTouch requires both
# (Unibet only needs channel_id), omitting either gets a 400.
PARAMS = {"lang": "en_AU", "market": "AU", "client_id": 200, "channel_id": 3}

HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Origin": "https://www.tabtouch.mobi",
    "Referer": "https://www.tabtouch.mobi/",
}

# What the real site sends on the listing call, kept so this call matches
# real traffic -- see docs/tabtouch.txt section 2, not confirmed to change
# the response but not worth removing.
_LIST_PARAMS = {**PARAMS, "useCombined": "true", "useCombinedLive": "true"}

# Kambi tags an ordinary head-to-head fixture "MATCH"; tournament outright
# futures ("US Open 2026" / Finishing Position) living in the same tennis
# listing don't carry it.
_MATCH_TAG = "MATCH"

# Kambi's own outcome-type codes -- language-independent, unlike the labels.
_HOME, _AWAY, _DRAW = "OT_ONE", "OT_TWO", "OT_CROSS"
_OVER, _UNDER = "OT_OVER", "OT_UNDER"
_OU_WORD = {_OVER: "Over", _UNDER: "Under"}
# The MLB player-prop "N+" ladders (home runs/doubles/runs/hits+runs+rbis --
# see props.py's _KAMBI_MLB_LADDER_ONLY_RE) are priced as a win-only Yes/No
# rather than Over/Under, but `line` is still the integer threshold N
# (scaled x1000) and OT_YES/OT_NO occupy the same complementary roles
# OT_OVER/OT_UNDER do -- "N or more" is "Over N-0.5", same conversion
# props.mlb_player_over_label does for every other bookie's own "N+" text --
# see unibet.py's identical constant, same Kambi platform.
_YES, _NO = "OT_YES", "OT_NO"
_YES_NO_WORD = {_YES: "Over", _NO: "Under"}

# A 3-way market whose outcomes Kambi labels only by position. Not observed
# on TabTouch's own sweep, but kept for the same reason unibet.py keeps it --
# same platform, same shape if it ever appears.
_POSITIONAL_LABELS = {"1", "X", "2"}

# "Total games won by Paula Badosa" -- the player is named only on the
# market, its outcomes being a bare Over/Under, so the name is re-attached
# the same way unibet.py/pointsbet.py/ladbrokes.py/sportsbet.py do.
_PLAYER_GAMES_NAME_RE = re.compile(r"^Total games won by (.+)$")

_SET_CORRECT_SCORE_KEY_RE = re.compile(r"^set\d+_correct_score$")

# "Total Runs by Atlanta Braves" -- MLB's per-team total, same bare-Over/
# Under-plus-reattach-the-name shape as _PLAYER_GAMES_NAME_RE's tennis one.
_TEAM_TOTAL_RUNS_NAME_RE = re.compile(r"^Total Runs by (.+)$")


def _is_closed(betoffer: dict) -> bool:
    """Whether this betOffer is ACTUALLY closed for betting right now.

    `closed` is not a boolean -- it's None (no scheduled close) or an ISO
    timestamp for WHEN the offer is due to close (e.g. at first pitch),
    confirmed live across both tennis and MLB offers. Treating any non-None
    value as "already closed" (a plain truthiness check) drops every offer
    with a scheduled-but-not-yet-passed close time -- caught live on an MLB
    match starting in a few hours, where literally all 416 of its betOffers
    carried `closed` set to the match's own start time and were silently
    dropped entirely, before this fix. This affects tennis too (same field,
    same bug), just less visibly -- tennis offers are typically fetched
    close enough to a match's live window that few have a future `closed`
    timestamp at fetch time, so the bug rarely bit there, but it's the same
    latent defect, not something MLB introduced."""
    if betoffer.get("suspended"):
        return True
    closed = betoffer.get("closed")
    if not closed:
        return False
    if closed is True:
        return True
    try:
        closed_at = datetime.fromisoformat(str(closed).replace("Z", "+00:00"))
    except ValueError:
        return True  # unparseable -- treat conservatively as closed rather than guess
    return closed_at <= datetime.now(timezone.utc)


def _decimal_odds(outcome: dict) -> float | None:
    """Kambi's `odds` is decimal x1000 (2450 -> 2.45). Absent exactly when
    the outcome is SUSPENDED, same as Unibet -- confirmed against this
    sweep's suspended/closed offers, no other cause."""
    odds = outcome.get("odds")
    return odds / 1000 if odds is not None else None


def _line(outcome: dict) -> float:
    return outcome["line"] / 1000


def _competition(event: dict) -> str:
    """Kambi splits the tournament across two `path` levels -- the tour and
    the venue -- joined into the one competition string the rest of this app
    quotes, same as unibet.py's _competition. Every tennis event observed
    live had exactly the three levels (sport / tour / venue)."""
    return " ".join(level["name"] for level in event.get("path", [])[1:])


def _scoreline_label(outcome: dict, home: str, away: str) -> str | None:
    """Name the winner of a scoreline outcome. Kambi prices Set Betting and
    per-set Correct Score as bare home:away scorelines ("2-1", "6-4") naming
    nobody -- every other bookie labels these with the winner. homeScore/
    awayScore arrive as strings here (observed live, e.g. "2"/"0"); cast to
    int before comparing since a tiebreak score can reach double digits,
    where string comparison would sort wrong. Returns None if either field
    is missing, leaving the caller to fall back to Kambi's own label."""
    home_score, away_score = outcome.get("homeScore"), outcome.get("awayScore")
    if home_score is None or away_score is None:
        return None
    home_score, away_score = int(home_score), int(away_score)
    winner = home if home_score > away_score else away
    return f"{winner} {max(home_score, away_score)}-{min(home_score, away_score)}"


def _to_normalized(entry: dict, sport: str = "tennis", money_line_criterion: str = "Match Odds") -> NormalizedEvent | None:
    event = entry["event"]
    if _MATCH_TAG not in event.get("tags", []):
        return None
    home, away = event.get("homeName"), event.get("awayName")
    if not home or not away:
        return None

    money_line = next(
        (bo for bo in entry.get("betOffers", []) if bo["criterion"]["englishLabel"] == money_line_criterion), None
    )
    odds_by_type: dict[str, float] = {}
    if money_line is not None and not _is_closed(money_line):
        for outcome in money_line.get("outcomes", []):
            price = _decimal_odds(outcome)
            if outcome.get("status") == "OPEN" and price is not None:
                odds_by_type[outcome["type"]] = price

    return NormalizedEvent(
        bookie="tabtouch",
        event_id=str(event["id"]),
        sport=sport,
        competition=_competition(event),
        start_time=datetime.fromisoformat(event["start"].replace("Z", "+00:00")),
        side_a=home,
        side_b=away,
        odds_a=odds_by_type.get(_HOME),
        odds_b=odds_by_type.get(_AWAY),
        is_live=event.get("state") == "STARTED",
    )


def _parse_tt_racing_time(value: str | None) -> datetime | None:
    """Parse a TabTouch racing timestamp to an aware UTC datetime, or None when
    absent/unparseable. The detail call's RaceKey.StartTime is already UTC
    ("2026-07-27T02:40:00+00:00") and the race-list's advertisedStartTime carries
    the WA offset ("...+08:00"); both are ISO-8601 with an explicit offset, so
    fromisoformat handles them and the result is normalised to UTC."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def _fixed_odds_state(detail: dict) -> dict:
    """RaceEvent.book_open/book_status from a race detail's own fixed-odds
    flags (MeetingInformation.SelectedRace.FixedOddsInfo, fetched every poll):
    open unless IsClosed / IsSuspended / IsResulted. Nothing when absent."""
    selected = (detail.get("MeetingInformation") or {}).get("SelectedRace") or {}
    info = selected.get("FixedOddsInfo")
    if not isinstance(info, dict):
        return {}
    flags = [k for k in ("IsClosed", "IsSuspended", "IsResulted") if info.get(k)]
    return {
        "book_open": not flags,
        "book_status": f"{selected.get('RaceStatus')}/{','.join(flags) or 'open'}",
        "book_status_at": time.time(),  # parsed straight after the detail call
    }


def _tt_dividend(value) -> float | None:
    """A TabTouch fixed-odds dividend string ("91.00", "7.00") to a decimal
    float, or None when it's the "-" placeholder / unparseable / not a real
    price (<= 1.0 -- a genuine fixed price is never that low). These dividends
    are ALREADY decimal odds, so no conversion is done."""
    try:
        odds = float(value)
    except (TypeError, ValueError):
        return None
    return odds if odds > 1.0 else None


class TabtouchClient(BookieClient):
    name = "tabtouch"
    poll_interval_seconds = 15.0

    def __init__(self) -> None:
        self._session = requests.Session()
        instrument_session(self._session, self.name)

    def fetch_tennis_events(self) -> list[NormalizedEvent]:
        payload = self._get(LIST_URL, _LIST_PARAMS)
        events = []
        for entry in payload.get("events", []):
            normalized = _to_normalized(entry)
            if normalized is not None:
                events.append(normalized)
        return events

    def _get(self, url: str, params: dict) -> dict:
        response = self._session.get(url, params=params, headers=HEADERS, timeout=20)
        response.raise_for_status()
        return response.json()

    # -- Horse racing ------------------------------------------------------

    def race_url(self, race: RaceEvent) -> str | None:
        """https://www.tabtouch.mobi/tote/meetings/{meetingCode}/{n}?date={date},
        all from the event id ("{meetingCode}-{n}-{date}"). Verified live 2026-10-16 for all three codes."""
        parts = race.event_id.split("-", 2)
        if len(parts) != 3:
            return None
        meeting, number, date = parts
        return f"https://www.tabtouch.mobi/tote/meetings/{meeting.lower()}/{number}?date={date}"

    def fetch_racing_board(self) -> list[RaceEvent]:
        """The soonest AU races across all three codes (thoroughbred, harness, greyhound) (up to RACING_MAX_RACES, within
        RACING_BOARD_HORIZON) with their full fields and decimal FIXED win/place
        odds. One /api/meetings index call per date lists the meetings (today and
        tomorrow, so late at night tomorrow's early races fill the board instead
        of it going empty); each AU thoroughbred meeting that still has an
        upcoming race then costs one /api/races call for its race times +
        fixed-odds flags, and each surviving race one /api/meetings/.../race
        detail call for its field and prices (the listings carry no odds). A
        meeting or a single race whose fetch fails is skipped -- one bad race
        must not sink the sweep, the same safe "no price from this book" state
        as a race TabTouch simply isn't pricing fixed. Only real AU racing books
        override this. See docs/tabtouch_racing.txt."""
        now = datetime.now(timezone.utc)
        # Candidates as (meeting_id, date, meeting, race, start) -- the date is
        # needed to build each race's detail URL, so tomorrow's races carry
        # their own board date.
        candidates: list[tuple[str, str, dict, dict, datetime, str]] = []
        listed: dict[tuple, float] = {}  # (meeting, date, race no.) -> when its race list landed
        tally = AttemptTally()
        for date in board_dates(now.astimezone().date()):
            tally.attempt()
            try:
                index = self._get(f"{RACING_BASE_URL}/meetings", {"date": date})
            except Exception as exc:  # noqa: BLE001 -- a bad date must not lose the other
                tally.fail(exc)
                continue
            meetings = ((index.get(date) or {}).get("meetings")) or {}
            for meeting_id, meeting in meetings.items():
                race_type = _RACING_TYPE_BY_CODE.get(meeting.get("code"))
                if race_type is None:
                    continue  # not one of the three AU codes we carry
                if meeting.get("isoCountryCode") != RACING_AU_COUNTRY:
                    continue
                # A finished meeting has no upcoming race -- skip its race-list
                # call entirely (nextRaceNumber goes null once the card is done),
                # rather than fetch it only to filter every race out.
                if meeting.get("status") == "Finished" or meeting.get("nextRaceNumber") is None:
                    continue
                try:
                    race_list = self._get(
                        f"{RACING_BASE_URL}/races", {"date": date, "meetingId": meeting_id}
                    )
                except Exception:  # noqa: BLE001 -- one meeting must not sink the sweep
                    continue
                listed_at = time.time()
                for race in race_list.get("races", []):
                    if not race.get("isFixedOddsRace"):
                        continue
                    if race.get("isFixedOddsRaceResulted"):
                        continue
                    # A CLOSED fixed-odds race is kept (no detail call -- see
                    # below) so the board can mark it shut rather than drop it.
                    start = _parse_tt_racing_time(race.get("advertisedStartTime"))
                    if start is None:
                        continue
                    if not (now - RACING_JUMP_GRACE <= start <= now + RACING_BOARD_HORIZON):
                        continue
                    candidates.append((meeting_id, date, meeting, race, start, race_type))
                    listed[(meeting_id, date, race.get("raceNumber"))] = listed_at
        tally.raise_if_all_failed("racing date")

        candidates.sort(key=lambda c: c[4])
        shut = [c for c in candidates if c[3].get("isFixedOddsRaceClosed")]
        candidates = [c for c in candidates if not c[3].get("isFixedOddsRaceClosed")][:RACING_MAX_RACES]
        # A shut race costs no detail call: its last open detail stands, marked
        # closed (book_open False) -- what history's close-lag record reads.
        # Never seen open this run -> nothing to show.
        last = self.__dict__.setdefault("_racing_last_open", {})
        events: list[RaceEvent] = []
        for meeting_id, date, _meeting, race, _start, _race_type in shut:
            prev = last.get((meeting_id, date, race.get("raceNumber")))
            if prev is not None:
                events.append(
                    replace(
                        prev,
                        book_open=False,
                        book_status="isFixedOddsRaceClosed",
                        book_status_at=listed.get((meeting_id, date, race.get("raceNumber"))),
                    )
                )
        keep = {(c[0], c[1], c[3].get("raceNumber")) for c in candidates + shut}
        for k in [k for k in last if k not in keep]:
            del last[k]
        tally = AttemptTally()
        for meeting_id, date, meeting, race, _start, race_type in candidates:
            tally.attempt()
            try:
                detail = self._get(
                    f"{RACING_BASE_URL}/meetings/{meeting_id}/{date}/race/{race['raceNumber']}",
                    _RACING_PARAMS,
                )
            except Exception as exc:  # noqa: BLE001 -- one race must not sink the sweep
                tally.fail(exc)
                continue
            event = self._to_race_event(detail, meeting, race_type)
            if event is not None:
                if event.book_open:
                    last[(meeting_id, date, race.get("raceNumber"))] = event
                events.append(event)
        tally.raise_if_all_failed("racing race card")
        return events

    @staticmethod
    def _to_race_event(detail: dict, meeting: dict, race_type: str) -> RaceEvent | None:
        """Build a RaceEvent from a single-race detail payload. None when the
        race carries no usable field.

        The detail's `RaceStarters` is a one-element list of {RaceKey, Starters}
        for the win/place race. Each starter carries its saddlecloth `Number`,
        `Name`, `Barrier`, and `IsScratched`; the FIXED win/place prices live in
        `FixedOddsInfo` (DisplayWinDividend / DisplayPlaceDividend, already
        decimal, "-" when unpriced), gated by HasWinDividend / HasPlaceDividend.
        The top-level tote DisplayWinDividend is ignored -- fixed odds only. A
        starter scratched from fixed odds (FixedOddsInfo.IsScratched, seen set
        even where the tote-level IsScratched wasn't) is flagged scratched so
        the dutch excludes it."""
        groups = detail.get("RaceStarters") or []
        if not groups:
            return None
        group = groups[0]
        race_key = group.get("RaceKey") or {}
        start = _parse_tt_racing_time(race_key.get("StartTime"))
        if start is None or race_key.get("RaceNumber") is None:
            return None
        runners: list[RaceRunner] = []
        for starter in group.get("Starters", []):
            number = starter.get("Number")
            if number is None:
                continue
            fixed = starter.get("FixedOddsInfo") or {}
            scratched = bool(starter.get("IsScratched") or fixed.get("IsScratched"))
            win = _tt_dividend(fixed.get("DisplayWinDividend")) if fixed.get("HasWinDividend") else None
            place = _tt_dividend(fixed.get("DisplayPlaceDividend")) if fixed.get("HasPlaceDividend") else None
            barrier = starter.get("Barrier")
            # The TOP-LEVEL DisplayWin/PlaceDividend is TabTouch's own tote
            # approximate (verified live 2026-10-15 against TAB's pool: same
            # runners, within a few cents) -- carried as the tote extras, never
            # as the fixed price above.
            extras: dict[str, float] = {}
            if starter.get("IsToteEnabled", True) and not starter.get("IsScratched"):
                put_extra(extras, TOTE_WIN, starter.get("DisplayWinDividend"))
                put_extra(extras, TOTE_PLACE, starter.get("DisplayPlaceDividend"))
            runners.append(
                RaceRunner(
                    number=int(number),
                    name=starter.get("Name") or "",
                    win_odds=win,
                    place_odds=place,
                    scratched=scratched,
                    barrier=int(barrier) if isinstance(barrier, int) else None,
                    extras=extras,
                    totes=headline_totes(extras, "TabTouch tote"),
                )
            )
        if not runners:
            return None
        venue = meeting.get("name") or ""
        return RaceEvent(
            bookie="tabtouch",
            event_id=f"{meeting.get('id')}-{race_key.get('RaceNumber')}-{start.date().isoformat()}",
            race_type=race_type,
            venue=venue,
            race_number=int(race_key["RaceNumber"]),
            start_time=start,
            runners=tuple(runners),
            country=meeting.get("geoLocationCode"),
            meeting_name=venue,
            tote_product="TabTouch tote" if any(r.extras for r in runners) else None,
            **_fixed_odds_state(detail),
        )

    def fetch_match_props(self, event_id: str) -> list[PropCategory]:
        """Every market for one match in a single response (32 offers on a
        typical pre-match singles event, matching Unibet's own typical
        count)."""
        payload = self._get(BETOFFER_URL.format(event_id=event_id), PARAMS)
        return self._build_categories(
            payload, event_id, tabtouch_align_key, {"player_games_won": _PLAYER_GAMES_NAME_RE}, MLB_PLAYER_PROP_ALIGN_KEYS
        )

    def match_url(self, event: NormalizedEvent) -> str | None:
        """https://www.tabtouch.mobi/tabtouch-sports/event/{eventId}
        The Kambi event id (event_id here) is the whole link -- no slug, no
        sport segment. Confirmed against the Melbourne v Geelong AFL page URL
        the user supplied. Restricted to AFL for now: only that sport's page
        URL has been verified, and the "a wrong link is worse than none" bar
        (base.py) means an unverified sport gets None rather than a guessed
        link, even though the URL shape itself carries no sport."""
        if event.sport != "afl":
            return None
        return f"https://www.tabtouch.mobi/tabtouch-sports/event/{event.event_id}"

    # -- AFL / NRL ---------------------------------------------------------

    def _footy_events(self, list_url: str, path: list[str], sport: str, money_line_criterion: str) -> list[NormalizedEvent]:
        payload = self._get(list_url, _LIST_PARAMS)
        events = []
        for entry in payload.get("events", []):
            if [level["name"] for level in entry.get("event", {}).get("path", [])] != path:
                continue
            normalized = _to_normalized(entry, sport=sport, money_line_criterion=money_line_criterion)
            if normalized is not None:
                events.append(normalized)
        return events

    def fetch_afl_events(self) -> list[NormalizedEvent]:
        return self._footy_events(AFL_LIST_URL, AFL_PATH, "afl", "Regular Time")

    def fetch_nrl_events(self) -> list[NormalizedEvent]:
        return self._footy_events(NRL_LIST_URL, NRL_PATH, "nrl", "Including Overtime")

    def fetch_afl_match_props(self, event_id: str) -> list[PropCategory]:
        payload = self._get(BETOFFER_URL.format(event_id=event_id), PARAMS)
        return self._build_categories(
            payload, event_id, tabtouch_afl_align_key, KAMBI_AFL_TEAM_TOTAL_PREFIXES, KAMBI_AFL_PLAYER_KEYS
        )

    def fetch_nrl_match_props(self, event_id: str) -> list[PropCategory]:
        payload = self._get(BETOFFER_URL.format(event_id=event_id), PARAMS)
        return self._build_categories(payload, event_id, tabtouch_nrl_align_key, KAMBI_NRL_TEAM_TOTAL_PREFIXES, frozenset())

    # -- NFL ---------------------------------------------------------------

    def fetch_nba_events(self) -> list[NormalizedEvent]:
        payload = self._get(NBA_LIST_URL, _LIST_PARAMS)
        events = []
        for entry in payload.get("events", []):
            path = [level["name"] for level in entry.get("event", {}).get("path", [])]
            if path[:2] != NBA_PATH:
                continue
            normalized = _to_normalized(entry, sport="nba", money_line_criterion="Moneyline - Including Overtime")
            if normalized is not None:
                events.append(normalized)
        return events

    def fetch_nba_match_props(self, event_id: str) -> list[PropCategory]:
        payload = self._get(BETOFFER_URL.format(event_id=event_id), PARAMS)
        # occurrence_players: NBA player props carry the player only in each
        # outcome's `participant` (same as NFL -- see fetch_nfl_match_props).
        return self._build_categories(
            payload, event_id, tabtouch_nba_align_key, KAMBI_US_TEAM_TOTAL_PREFIXES, frozenset(), occurrence_players=True
        )

    # -- College -----------------------------------------------------------
    # Same listViews, paths ["Basketball","NCAAB"] / ["American Football",
    # "NCAAF"] (exact -- a women's sibling would be its own path), the same
    # "- Including Overtime" criteria as the NBA/NFL (verified live
    # 2026-11-03), so the NBA/NFL builders run and are re-keyed.

    def _college_events(self, sport: str) -> list[NormalizedEvent]:
        url, want = (NBA_LIST_URL, ["Basketball", "NCAAB"]) if sport == "ncaab" else (NFL_LIST_URL, ["American Football", "NCAAF"])
        payload = self._get(url, _LIST_PARAMS)
        events = []
        for entry in payload.get("events", []):
            path = [level["name"] for level in entry.get("event", {}).get("path", [])]
            if path[:2] != want:
                continue
            normalized = _to_normalized(entry, sport=sport, money_line_criterion="Moneyline - Including Overtime")
            if normalized is not None:
                events.append(normalized)
        return events

    def fetch_ncaab_events(self) -> list[NormalizedEvent]:
        return self._college_events("ncaab")

    def fetch_ncaab_match_props(self, event_id: str) -> list[PropCategory]:
        return rekey_categories(self.fetch_nba_match_props(event_id), "ncaab")

    def fetch_ncaaf_events(self) -> list[NormalizedEvent]:
        return self._college_events("ncaaf")

    def fetch_ncaaf_match_props(self, event_id: str) -> list[PropCategory]:
        return rekey_categories(self.fetch_nfl_match_props(event_id), "ncaaf")

    def fetch_nfl_events(self) -> list[NormalizedEvent]:
        """Mirrors _footy_events but accepts either of two competition paths
        (["American Football","NFL"] / ["American Football","NFL Preseason"]),
        since the american_football listing bundles NCAAF and CFL siblings
        that must be excluded -- unlike AFL/NRL where one exact path suffices.
        Moneyline criterion carries NRL's "- Including Overtime" suffix."""
        payload = self._get(NFL_LIST_URL, _LIST_PARAMS)
        events = []
        for entry in payload.get("events", []):
            path = [level["name"] for level in entry.get("event", {}).get("path", [])]
            if len(path) < 2 or path[0] != NFL_PATH_ROOT or path[1] not in NFL_PATHS:
                continue
            normalized = _to_normalized(entry, sport="nfl", money_line_criterion="Moneyline - Including Overtime")
            if normalized is not None:
                events.append(normalized)
        return events

    def fetch_nfl_match_props(self, event_id: str) -> list[PropCategory]:
        payload = self._get(BETOFFER_URL.format(event_id=event_id), PARAMS)
        # occurrence_players: NFL player props are "Player Occurrence Line"
        # offers whose player is only in each outcome's `participant` --
        # without it every player's "Yes +1.0" collapsed into one row
        # (caught live 2026-11-04). us_player_props re-keys them.
        return self._build_categories(
            payload, event_id, tabtouch_nfl_align_key, KAMBI_US_TEAM_TOTAL_PREFIXES, frozenset(), occurrence_players=True
        )

    def _build_categories(
        self,
        payload: dict,
        event_id: str,
        align_key_fn,
        static_prefixes: dict[str, re.Pattern],
        yesno_player_keys,
        occurrence_players: bool = False,
    ) -> list[PropCategory]:
        """`align_key_fn(criterion_label) -> align_key` picks the tennis or
        MLB vocabulary. `prefix_align_key`/`prefix_re` is the one align_key
        whose outcomes are a bare Over/Under needing a name re-attached from
        the criterion text -- player_games_won ("Total games won by {X}")
        for tennis, team_total_runs ("Total Runs by {X}") for MLB. The MLB
        player/pitcher prop keys (MLB_PLAYER_PROP_ALIGN_KEYS) need the same
        re-attachment but never go through prefix_re -- Kambi gives the
        player's name as a structured `participant` field directly on each
        outcome, read per-outcome below, same as unibet.py."""
        event = next((e for e in payload.get("events", []) if str(e["id"]) == str(event_id)), {})
        home, away = event.get("homeName", ""), event.get("awayName", "")

        lines_by_key: dict[str, list[PropLine]] = defaultdict(list)
        fallback_labels: dict[str, str] = {}
        for offer in payload.get("betOffers", []):
            if _is_closed(offer):
                continue
            criterion = offer["criterion"]["englishLabel"]
            align_key = align_key_fn(criterion)

            static_prefix = None
            if (prefix_re := static_prefixes.get(align_key)) is not None:
                if name_match := prefix_re.match(criterion):
                    static_prefix = name_match.group(1)
            participant_prefixed = align_key in yesno_player_keys or (
                occurrence_players
                and (offer.get("betOfferType") or {}).get("englishName") == "Player Occurrence Line"
            )
            name_scoreline = align_key == "match_set_betting" or bool(
                _SET_CORRECT_SCORE_KEY_RE.match(align_key)
            )

            outcomes = []
            for outcome in offer.get("outcomes", []):
                price = _decimal_odds(outcome)
                if outcome.get("status") != "OPEN" or price is None:
                    continue
                player_prefix = outcome.get("participant") if participant_prefixed else static_prefix
                label = self._label(outcome, home, away, player_prefix, name_scoreline, participant_prefixed)
                outcomes.append(PropOutcome(label=label, price=price))
            if not outcomes:
                continue
            fallback_labels.setdefault(align_key, offer["criterion"]["label"])
            # Each betting line is already its own betOffer here, same as
            # Unibet -- one offer is one PropLine, nothing to split.
            lines_by_key[align_key].append(PropLine(outcomes=outcomes))

        return [
            PropCategory(
                align_key=align_key,
                label=label_for(align_key, fallback=fallback_labels[align_key]),
                lines=lines,
            )
            for align_key, lines in lines_by_key.items()
        ]

    # -- MLB ---------------------------------------------------------------

    def fetch_mlb_events(self) -> list[NormalizedEvent]:
        payload = self._get(MLB_LIST_URL, _LIST_PARAMS)
        events = []
        for entry in payload.get("events", []):
            path = [level["name"] for level in entry.get("event", {}).get("path", [])]
            if path != MLB_PATH:
                continue
            normalized = _to_normalized(entry, sport="mlb", money_line_criterion="Moneyline")
            if normalized is not None:
                events.append(normalized)
        return events

    def fetch_mlb_match_props(self, event_id: str) -> list[PropCategory]:
        payload = self._get(BETOFFER_URL.format(event_id=event_id), PARAMS)
        return self._build_categories(
            payload, event_id, tabtouch_mlb_align_key, {"team_total_runs": _TEAM_TOTAL_RUNS_NAME_RE}, MLB_PLAYER_PROP_ALIGN_KEYS
        )

    @staticmethod
    def _label(
        outcome: dict,
        home: str,
        away: str,
        player_prefix: str | None,
        name_scoreline: bool,
        yes_no_ladder: bool = False,
    ) -> str:
        """Turn one Kambi outcome into the self-describing label the shared
        clustering needs -- same construction as unibet.py's _label.
        `yes_no_ladder` is the caller's own align_key check
        (MLB_PLAYER_PROP_ALIGN_KEYS) -- see unibet.py's _label for why this
        is passed explicitly rather than inferred from the outcome shape."""
        outcome_type = outcome["type"]
        if name_scoreline and (named := _scoreline_label(outcome, home, away)):
            return named
        if outcome_type in _OU_WORD:
            side = _OU_WORD[outcome_type]
            base = f"{side} {_line(outcome):.1f}"
            return f"{player_prefix} {base}" if player_prefix else base
        if yes_no_ladder and outcome_type in _YES_NO_WORD:
            side = _YES_NO_WORD[outcome_type]
            base = f"{side} {_line(outcome) - 0.5:.1f}"
            return f"{player_prefix} {base}" if player_prefix else base
        label = outcome["label"]
        if label in _POSITIONAL_LABELS:
            label = {"1": home, "X": "Draw", "2": away}[label]
        elif len(label) == 3 and label[1] == "/" and {label[0], label[2]} <= _POSITIONAL_LABELS:
            # Half Time/Full Time "1/X" -> "{home}/Draw"
            pos = {"1": home, "X": "Draw", "2": away}
            label = f"{pos[label[0]]}/{pos[label[2]]}"
        if outcome.get("line") is not None:
            return f"{label} {_line(outcome):+.1f}"
        return label

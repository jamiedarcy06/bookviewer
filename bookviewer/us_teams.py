"""Deterministic team identity for the US leagues (NBA, NFL).

The two-sided matcher (matching.py) was built for tennis, where a side is a
person's name and the only way to compare two spellings is a careful fuzzy
comparison. A US league is the opposite case: a closed list of ~30 teams, each
spelled a handful of known ways ("Los Angeles Clippers", "LA Clippers",
"Clippers", "LAC", Kalshi's "Los Angeles C"). Fuzzy token overlap is exactly
wrong there -- "Los Angeles Clippers" and "Los Angeles Lakers" share two of
three tokens, "New York" alone is the Knicks on Kalshi but half of two NFL
teams. So for these sports every side is resolved to a canonical team code
(`resolve`), and two fixtures match only when both sides resolve and the two
code pairs are equal. A side that doesn't resolve never matches anything
(and is logged once so the alias can be added) -- the module's whole posture
is "unmatched is cheap, mismatched fabricates an edge", same as matching.py.

Resolution, in order:
  1. exact lookup of the normalised name in the alias table (full names,
     city+nickname, abbreviations, the books' own short forms);
  2. a unique nickname appearing as whole words anywhere in the name
     ("Boston Celtics (Home)", "Celtics", "BOS Celtics"). Every nickname is
     unique within its league, so one hit is decisive; two different teams'
     nicknames in one name is refused.
City-only forms are in the alias table ONLY where the city is unambiguous in
that league (no bare "los angeles"/"new york" for the NFL, no bare
"los angeles" for the NBA; NBA "new york" = Knicks because Brooklyn is always
spelled Brooklyn -- Kalshi's form, verified live 2026-11-03).
"""
from __future__ import annotations

import logging
import re
import unicodedata
from functools import lru_cache

_log = logging.getLogger(__name__)

# code -> (full name, nicknames, extra aliases)
_NBA: dict[str, tuple[str, tuple[str, ...], tuple[str, ...]]] = {
    "ATL": ("Atlanta Hawks", ("hawks",), ("atlanta", "atl")),
    "BOS": ("Boston Celtics", ("celtics",), ("boston", "bos")),
    "BKN": ("Brooklyn Nets", ("nets",), ("brooklyn", "bkn", "brk", "bk")),
    "CHA": ("Charlotte Hornets", ("hornets",), ("charlotte", "cha", "cho")),
    "CHI": ("Chicago Bulls", ("bulls",), ("chicago", "chi")),
    "CLE": ("Cleveland Cavaliers", ("cavaliers", "cavs"), ("cleveland", "cle")),
    "DAL": ("Dallas Mavericks", ("mavericks", "mavs"), ("dallas", "dal")),
    "DEN": ("Denver Nuggets", ("nuggets",), ("denver", "den")),
    "DET": ("Detroit Pistons", ("pistons",), ("detroit", "det")),
    "GSW": ("Golden State Warriors", ("warriors",), ("golden state", "gsw", "gs")),
    "HOU": ("Houston Rockets", ("rockets",), ("houston", "hou")),
    "IND": ("Indiana Pacers", ("pacers",), ("indiana", "ind")),
    "LAC": ("Los Angeles Clippers", ("clippers",), ("la clippers", "los angeles c", "lac")),
    "LAL": ("Los Angeles Lakers", ("lakers",), ("la lakers", "los angeles l", "lal")),
    "MEM": ("Memphis Grizzlies", ("grizzlies",), ("memphis", "mem")),
    "MIA": ("Miami Heat", ("heat",), ("miami", "mia")),
    "MIL": ("Milwaukee Bucks", ("bucks",), ("milwaukee", "mil")),
    "MIN": ("Minnesota Timberwolves", ("timberwolves", "wolves"), ("minnesota", "min")),
    "NOP": ("New Orleans Pelicans", ("pelicans",), ("new orleans", "nop", "no")),
    "NYK": ("New York Knicks", ("knicks",), ("new york", "ny knicks", "nyk", "ny")),
    "OKC": ("Oklahoma City Thunder", ("thunder",), ("oklahoma city", "okc", "oklahoma")),
    "ORL": ("Orlando Magic", ("magic",), ("orlando", "orl")),
    "PHI": ("Philadelphia 76ers", ("76ers", "sixers"), ("philadelphia", "phi", "phila")),
    "PHX": ("Phoenix Suns", ("suns",), ("phoenix", "phx", "pho")),
    "POR": ("Portland Trail Blazers", ("trail blazers", "blazers", "trailblazers"), ("portland", "por")),
    "SAC": ("Sacramento Kings", ("kings",), ("sacramento", "sac")),
    "SAS": ("San Antonio Spurs", ("spurs",), ("san antonio", "sas", "sa")),
    "TOR": ("Toronto Raptors", ("raptors",), ("toronto", "tor")),
    "UTA": ("Utah Jazz", ("jazz",), ("utah", "uta", "utah jazz")),
    "WAS": ("Washington Wizards", ("wizards",), ("washington", "was", "wsh")),
}

_NFL: dict[str, tuple[str, tuple[str, ...], tuple[str, ...]]] = {
    "ARI": ("Arizona Cardinals", ("cardinals",), ("arizona", "ari")),
    "ATL": ("Atlanta Falcons", ("falcons",), ("atlanta", "atl")),
    "BAL": ("Baltimore Ravens", ("ravens",), ("baltimore", "bal")),
    "BUF": ("Buffalo Bills", ("bills",), ("buffalo", "buf")),
    "CAR": ("Carolina Panthers", ("panthers",), ("carolina", "car")),
    "CHI": ("Chicago Bears", ("bears",), ("chicago", "chi")),
    "CIN": ("Cincinnati Bengals", ("bengals",), ("cincinnati", "cin")),
    "CLE": ("Cleveland Browns", ("browns",), ("cleveland", "cle")),
    "DAL": ("Dallas Cowboys", ("cowboys",), ("dallas", "dal")),
    "DEN": ("Denver Broncos", ("broncos",), ("denver", "den")),
    "DET": ("Detroit Lions", ("lions",), ("detroit", "det")),
    "GB": ("Green Bay Packers", ("packers",), ("green bay", "gb", "gnb")),
    "HOU": ("Houston Texans", ("texans",), ("houston", "hou")),
    "IND": ("Indianapolis Colts", ("colts",), ("indianapolis", "ind")),
    "JAX": ("Jacksonville Jaguars", ("jaguars", "jags"), ("jacksonville", "jax", "jac")),
    "KC": ("Kansas City Chiefs", ("chiefs",), ("kansas city", "kc", "kan")),
    "LV": ("Las Vegas Raiders", ("raiders",), ("las vegas", "lv", "lvr")),
    "LAC": ("Los Angeles Chargers", ("chargers",), ("la chargers", "los angeles c", "lac")),
    "LAR": ("Los Angeles Rams", ("rams",), ("la rams", "los angeles r", "lar")),
    "MIA": ("Miami Dolphins", ("dolphins",), ("miami", "mia")),
    "MIN": ("Minnesota Vikings", ("vikings",), ("minnesota", "min")),
    "NE": ("New England Patriots", ("patriots", "pats"), ("new england", "ne", "nwe")),
    "NO": ("New Orleans Saints", ("saints",), ("new orleans", "no", "nor")),
    "NYG": ("New York Giants", ("giants",), ("ny giants", "new york g", "nyg")),
    "NYJ": ("New York Jets", ("jets",), ("ny jets", "new york j", "nyj")),
    "PHI": ("Philadelphia Eagles", ("eagles",), ("philadelphia", "phi")),
    "PIT": ("Pittsburgh Steelers", ("steelers",), ("pittsburgh", "pit")),
    "SF": ("San Francisco 49ers", ("49ers", "niners"), ("san francisco", "sf", "sfo")),
    "SEA": ("Seattle Seahawks", ("seahawks",), ("seattle", "sea")),
    "TB": ("Tampa Bay Buccaneers", ("buccaneers", "bucs"), ("tampa bay", "tb", "tampa")),
    "TEN": ("Tennessee Titans", ("titans",), ("tennessee", "ten")),
    "WAS": ("Washington Commanders", ("commanders",), ("washington", "was", "wsh")),
}

LEAGUES = {"nba": _NBA, "nfl": _NFL}
# College leagues: ncaab = NCAA Division I men's basketball, ncaaf = FBS + FCS
# football. Resolved by the school-identity rules further down (see
# _resolve_college), not the pro-league nickname rule.
COLLEGE_SPORTS = frozenset({"ncaab", "ncaaf"})
TEAM_SPORTS = frozenset(LEAGUES) | COLLEGE_SPORTS

_PAREN_RE = re.compile(r"[\(\[][^\)\]]*[\)\]]")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def _norm(name: str) -> str:
    s = unicodedata.normalize("NFKD", name or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = _PAREN_RE.sub(" ", s)
    s = s.replace("&", " and ")
    return " ".join(_NON_ALNUM_RE.sub(" ", s).split())


def _build(table):
    exact: dict[str, str] = {}
    nick: dict[str, str] = {}
    for code, (full, nicknames, aliases) in table.items():
        city = _norm(full)
        for form in (full, *aliases, code):
            exact.setdefault(_norm(form), code)
        for n in nicknames:
            n = _norm(n)
            nick[n] = code
            exact.setdefault(n, code)
            # "<city> <nickname>" with each alias city ("LA Clippers" etc.)
            for a in aliases:
                exact.setdefault(f"{_norm(a)} {n}", code)
        exact.setdefault(city, code)
    return exact, nick


_TABLES = {sport: _build(t) for sport, t in LEAGUES.items()}
_warned: set[tuple[str, str]] = set()


@lru_cache(maxsize=16384)
def resolve(sport: str, name: str) -> str | None:
    """Canonical team code for `name` in `sport`'s league, or None."""
    if sport in COLLEGE_SPORTS:
        return _resolve_college(sport, name)
    tables = _TABLES.get(sport)
    if tables is None:
        return None
    exact, nick = tables
    n = _norm(name)
    if not n:
        return None
    if n in exact:
        return exact[n]
    padded = f" {n} "
    hits = {code for nn, code in nick.items() if f" {nn} " in padded}
    if len(hits) == 1:
        return next(iter(hits))
    if (sport, n) not in _warned:
        _warned.add((sport, n))
        _log.warning("us_teams: unresolved %s team name %r (%s)", sport, name,
                     "ambiguous" if hits else "unknown")
    return None


def full_name(sport: str, code: str) -> str:
    if sport in COLLEGE_SPORTS:
        return _college()[sport].teams[code]["display"]
    return LEAGUES[sport][code][0]


# ---------------------------------------------------------------------------
# College (ncaab / ncaaf)
#
# Why a different rule from the pro leagues: a college league is several
# hundred schools whose MASCOTS are not unique (dozens of Tigers, Bulldogs,
# Wildcats, Eagles; Boise State and Western Michigan are both "Broncos" in
# one Polymarket game), and whose school names nest inside each other
# ("Kansas" / "Kansas State" / "Kansas Wesleyan" -- the last not even D1).
# So a mascot is never decisive on its own, and a name resolves only when its
# SCHOOL part is a known spelling of exactly one school:
#
#   1. the whole name is a known spelling of one school (ESPN's school,
#      display, short forms; the hand-verified per-book ALIASES below; and
#      generated variants: "State"<->"St", "Saint"<->"St");
#   2. otherwise the longest leading part that IS a known school spelling,
#      provided everything after it is that school's own mascot (or the tail
#      of it: Polymarket's "Evansville Aces" for ESPN's "Purple Aces"). A
#      leading school followed by anything else -- "Kansas Wesleyan Coyotes",
#      "Indiana-Kokomo Cougars", "Texas A&M-Kingsville Javelinas" -- is a
#      different (usually non-D1) school and resolves to NOTHING.
#
# A spelling two schools would share is dropped from the table entirely
# (never first-wins). Within one tier a collision drops the spelling; a
# primary spelling (ESPN's own forms, ALIASES) always beats a generated
# variant. Non-D1 opponents (Polymarket lists every exhibition: "Paine Lions",
# "Cheyney Wolves") simply don't resolve, so those games never match --
# correct, since no two books' prices for them would be comparable anyway
# without a canonical identity.
#
# Parentheses are KEPT (unlike the pro-league _norm): "Miami (OH)" must stay
# "miami oh", never collapse into "miami" (the Hurricanes).
# ---------------------------------------------------------------------------

# Hand-verified per-book spellings ESPN's own forms don't cover: normalised
# spelling -> ESPN abbreviation. Every entry was seen live on a book (the
# comment says which) -- add, never guess.
# Shared school spellings (basketball and football alike), then the per-sport
# extras. Polymarket = "School Mascot" (CBB) / plain school (CFB); Kalshi =
# plain school with "St." for State.
_COLLEGE_COMMON_ALIASES = {
    # Polymarket CBB / CFB, Kalshi
    "Albany": "UALB",
    "University at Albany": "UALB",
    "Appalachian State": "APP",
    "Central Connecticut State": "CCSU",
    "Connecticut": "CONN",
    "Grambling State": "GRAM",
    "Louisiana-Lafayette": "UL",
    "Louisiana-Monroe": "ULM",
    "McNeese State": "MCN",
    "Miami (FL)": "MIA",
    "Miami Florida": "MIA",
    "Nicholls State": "NICH",
    "North Carolina State": "NCSU",
    "Southeastern Louisiana": "SELA",
    "Southern University": "SOU",
    "St. Thomas (MN)": "STMN",
    "Southern Methodist": "SMU",
    "Southern Mississippi": "USM",
    "University of Alabama Birmingham": "UAB",
    "Miami RedHawks": "M-OH",
    "CSU Fullerton": "CSUF",
    # Kambi (Unibet/TABtouch), Ladbrokes, PlayUp
    "Miami Florida Hurricanes": "MIA",
    "Delaware Fighting Blue Hens": "DEL",
    "Southern Methodist University": "SMU",
    "UT San Antonio": "UTSA",
    "Cal Baptist": "CBU",
    # TAB (fixed-width names)
    "Louisiana-Lfytte": "UL",
    # Betr / BetRight (BlueBet platform) long forms
    "Brigham Young": "BYU",
    "Ole Mississippi": "MISS",
    "Texas Christian": "TCU",
    "U.S. Air Force": "AF",
    "Indiana Purdue Fort Wayne": "PFW",
    "Tennessee-Martin": "UTM",
    "Texas-Rio Grande Valley": "RGV",
    # Pinnacle
    "Central Florida": "UCF",
    "Miami Ohio": "M-OH",
    "Middle Tennessee State": "MTSU",
    # Pinnacle's "Mississippi" is Ole Miss; Mississippi State / Mississippi
    # Valley State are always spelled out, so the bare state is unambiguous.
    "Mississippi": "MISS",
    "Sam Houston State": "SHSU",
    "UL Lafayette": "UL",
    # Polymarket CBB mascot forms that differ from ESPN's
    "Delaware Fightin' Blue Hens": "DEL",
    "Florida International Golden Panthers": "FIU",
    "Boston Terriers": "BU",
}
COLLEGE_ALIASES: dict[str, dict[str, str]] = {
    "ncaab": {
        # Polymarket CBB
        "California-San Diego": "UCSD",
        "Detroit": "DETM",
        "Grand Canyon Antelopes": "GCU",
        "Massachusetts-Lowell": "UML",
        "Merrimack College": "MRMK",
        "New Orleans": "NOLA",
        "Queens (NC)": "QUC",
        "Seattle": "SEA",
        "UNLV Runnin' Rebels": "UNLV",
        # Kalshi CBB
        "USC Upstate": "UPST",
        # Ladbrokes CBB
        "New Orleans U": "NOLA",
        # a UUID-keyed CBB feed (Novig/PickTheOdds), live 2026-12-01: "Brown U" at Rhode Island
        "Brown U": "BRWN",
        # Pinnacle CBB
        "CS Fullerton": "CSUF",
        "IPFW": "PFW",
        "Saint Marys CA": "SMC",
        # Polymarket US CBB/CFB (team objects' mascots checked, 2026-11-04:
        # Spartans, Golden Lions, Wildcats, Bulldogs)
        "Mich. State": "MSU",
        "ARK-Pine Bluff": "UAPB",
        "K-State": "KSU",
        "LA Tech": "LT",
        "NM State": "NMSU",  # Aggies
        "Utah Runnin' Utes": "UTAH",
        # 4casters exchange CBB (checked 2026-11-04 against the other books'
        # fixture: @ Wichita State 00:30Z, @ Santa Clara 03:00Z)
        "CS Northridge": "CSUN",
        "Wisc Milwaukee": "MILW",
        # BetR / BetRight / CrownBet / TradieBet CBB (each checked 2026-11-04
        # against the other books' fixture: v Radford 02:00Z)
        "California Berkeley": "CAL",
        "California Berkeley Golden Bears": "CAL",
        # Ladbrokes CBB (2026-11-04: @ High Point 00:00Z, @ Loyola Marymount 03:00Z)
        "MD Eastern Shore": "UMES",
        "Queens Charlotte": "QUC",
        # TAB fixed-width CBB (2026-11-04: @ Butler, @ High Point 00:00Z,
        # @ South Dakota 01:00Z, @ Saint Mary's 03:00Z). "Nth" is North in
        # one and Northern in the other, so these stay spellings, not a
        # token expansion.
        "FairleighDicknsn": "FDU",
        "MarylandEstnShre": "UMES",
        "Nth Dakota State": "NDSU",
        "Nth Kentucky": "NKU",
        "ArknsasPineBluff": "UAPB",
        # Seen in the 2026-11-04 startup log's unresolved names; the log
        # doesn't record the book. Each names exactly one D1 school (no
        # other school shares the spelling), the games were off the board
        # by the time of the live audit.
        "North Kentucky": "NKU",
        "Purdue Ft Wayne": "PFW",
        "Hampton University": "HAMP",
        "California State University Fullerton": "CSUF",
        "Texas AM": "TA&M",
        # 2026-12-01 Go live audit (native feeds + PTO/Unabated). Explicit
        # school spellings checked against the ESPN D1 roster; do not expand
        # "Cal", "NC", "MD" or mascots globally. IUPUI is IU Indianapolis'
        # former name (admissions.iupui.edu/about/iupui-transition/).
        "Albany NY": "UALB",
        "Arkansas Little Rock": "LR",
        "Arkansas Little Rock Trojans": "LR",
        "Arkansas LR": "LR",  # Ladbrokes' renamed NCAA listing
        "Georgia (US State)": "UGA",  # Ladbrokes; distinct from Georgia State
        "Cal Irvine": "UCI",
        "Cal Poly SLO": "CP",
        "Cal Riverside": "UCR",
        "Cal Santa Barbara": "UCSB",
        "Charleston Sou": "CHSO",
        "Charlotte U": "CLT",
        "College of Charleston": "COFC",
        "East Tenn State": "ETSU",
        "Fla Gulf Coast": "FGCU",
        "Florida AM": "FAMU",
        "IUPUI": "IUIN",
        "Illinois Chicago": "UIC",
        "Lindenwood University Lions": "LIN",
        "MD Baltimore Co": "UMBC",
        "Middle Tenn St": "MTSU",
        "Mt. St. Mary's": "MSM",
        "NC Asheville": "UNCA",
        "NC Greensboro": "UNCG",
        "NC Wilmington": "UNCW",
        "Nebraska Omaha": "OMA",
        "No. Colorado": "UNCO",
        "SE Missouri St": "SEMO",
        "SE Missouri State": "SEMO",
        "Southeast Missouri": "SEMO",
        "Texas A&M Corpus": "AMCC",
        "Texas Arlington Mavericks": "UTA",
        "Texas San Antonio": "UTSA",
        "UMKC": "KC",
        "Va Commonwealth": "VCU",
        "Virginia Military Institute Keydets": "VMI",
        "Wisc Green Bay": "GB",
    },
    "ncaaf": {
        # Polymarket US CFB (same team objects as its CBB)
        "Mich. State": "MSU",
        "ARK-Pine Bluff": "UAPB",
        "K-State": "KSU",
        "LA Tech": "LT",
        "NM State": "NMSU",  # Aggies
        "UNLV Runnin' Rebels": "UNLV",
        "Utah Runnin' Utes": "UTAH",
        # 2026-11-04 startup log, book not recorded (Southern Miss is the
        # only "So. Miss").
        "So. Miss": "USM",
    },
}

_APOSTROPHE_RE = re.compile(r"['’‘`]")


# Word abbreviations books use to fit a name in a fixed width (TAB:
# "Nthn Illinois", "Sthn Methodist", "Florida Intl"), expanded on every
# spelling -- ESPN's own forms never contain them, so this can't change what
# an existing spelling means.
_TOKEN_EXPANSIONS = {"nthn": "northern", "sthn": "southern", "intl": "international"}


# A leading poll ranking (Kambi: "(12) Arkansas Razorbacks"; "#12 Arkansas")
# -- never part of a school's name, unlike a trailing "(OH)".
_RANK_PREFIX_RE = re.compile(r"^\s*(?:\(\d{1,2}\)|#\d{1,2})\s*")
# A trailing division tag (Kambi: "Sacramento State Hornets (FBS)",
# "Milwaukee Panthers (D1)" on TABtouch/Unibet CBB, 2026-11-04).
_DIVISION_SUFFIX_RE = re.compile(r"\s*\((?:FBS|FCS|D1|D-I)\)\s*$", re.IGNORECASE)


def _cnorm(name: str) -> str:
    # An acute accent standing in for an apostrophe (Ladbrokes CBB: "St.
    # Joseph´s") must become one BEFORE NFKD, which splits it into a
    # space + combining mark and so "st joseph s".
    s = (name or "").replace("´", "'")
    s = unicodedata.normalize("NFKD", _DIVISION_SUFFIX_RE.sub("", _RANK_PREFIX_RE.sub("", s)))
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = _APOSTROPHE_RE.sub("", s)
    s = s.replace("&", " and ")
    return " ".join(_TOKEN_EXPANSIONS.get(t, t) for t in _NON_ALNUM_RE.sub(" ", s).split())


_TOKEN_SWAPS = (("state", "st"), ("st", "state"), ("saint", "st"), ("st", "saint"))


def _variants(form: str) -> set[str]:
    """Generated spellings of one normalised form: each State/St/Saint token
    swapped one way at a time (a name has at most a couple, so every
    combination is cheap)."""
    out = {form}
    for _ in range(2):
        for v in list(out):
            toks = v.split()
            for i, t in enumerate(toks):
                for a, b in _TOKEN_SWAPS:
                    if t == a:
                        out.add(" ".join(toks[:i] + [b] + toks[i + 1:]))
    out.discard(form)
    return out


class _CollegeTable:
    def __init__(self, sport: str, rows: list[dict]) -> None:
        self.sport = sport
        self.teams: dict[str, dict] = {}
        primary: dict[str, set[str]] = {}
        generated: dict[str, set[str]] = {}
        for r in rows:
            code = r["abbr"].upper()
            if not code or code in self.teams:
                raise ValueError(f"college_teams.json: bad/duplicate {sport} abbr {code!r}")
            self.teams[code] = r
            r["_mascot"] = _cnorm(r["mascot"]).split()
            forms = {_cnorm(f) for f in (r["school"], r["display"], r["short"], r["nickname"],
                                          f"{r['short']} {r['mascot']}") if f}
            for f in forms:
                primary.setdefault(f, set()).add(code)
            for f in forms:
                for v in _variants(f):
                    generated.setdefault(v, set()).add(code)
            generated.setdefault(_cnorm(r["abbr"]), set()).add(code)
        aliases = {}
        # Shared spellings apply where the sport has that school (Boston
        # University plays no football); per-sport ones must all exist.
        for spelling, code in _COLLEGE_COMMON_ALIASES.items():
            if code in self.teams:
                aliases[_cnorm(spelling)] = code
        for spelling, code in COLLEGE_ALIASES[sport].items():
            if code not in self.teams:
                raise ValueError(f"COLLEGE_ALIASES[{sport}]: unknown code {code!r} for {spelling!r}")
            aliases[_cnorm(spelling)] = code
        self.lookup: dict[str, str] = {}
        for f, codes in generated.items():
            if len(codes) == 1 and f not in primary:
                self.lookup[f] = next(iter(codes))
        for f, codes in primary.items():
            if len(codes) == 1:
                self.lookup[f] = next(iter(codes))
            else:
                self.lookup.pop(f, None)
        self.ambiguous = {f for f, c in primary.items() if len(c) > 1} | {
            f for f, c in generated.items() if len(c) > 1 and f not in primary}
        self.lookup.update(aliases)
        self.ambiguous -= set(aliases)
        # An alias's own State/St/Saint variants ("Nicholls State" ->
        # Kalshi's "Nicholls St."), never overriding a primary spelling and
        # dropped if they'd point two ways.
        alias_variants: dict[str, set[str]] = {}
        for spelling, code in aliases.items():
            for v in _variants(spelling):
                if v not in primary and v not in aliases:
                    alias_variants.setdefault(v, set()).add(code)
        for v, codes in alias_variants.items():
            current = self.lookup.get(v)
            if len(codes) == 1 and current in (None, next(iter(codes))) and v not in self.ambiguous:
                self.lookup[v] = next(iter(codes))
            else:
                self.lookup.pop(v, None)
                self.ambiguous.add(v)
        # Space-squeezed spellings (TAB: "MississippiState", "AppalachianState",
        # "MiddleTennessee"): every known spelling with its spaces removed,
        # kept only where that squeezed form points at one school.
        squeezed: dict[str, set[str]] = {}
        for f, code in self.lookup.items():
            squeezed.setdefault(f.replace(" ", ""), set()).add(code)
        for f in self.ambiguous:
            squeezed.setdefault(f.replace(" ", ""), set()).add("")
        self.squeezed = {f: next(iter(c)) for f, c in squeezed.items() if len(c) == 1 and "" not in c}

    def resolve(self, name: str) -> str | None:
        n = _cnorm(name)
        if not n:
            return None
        if n in self.lookup:
            return self.lookup[n]
        if " " not in n and n in self.squeezed:
            return self.squeezed[n]
        toks = n.split()
        for k in range(len(toks) - 1, 0, -1):
            prefix = " ".join(toks[:k])
            code = self.lookup.get(prefix)
            if code is None:
                if prefix in self.ambiguous:
                    return None
                continue
            tail, mascot = toks[k:], self.teams[code]["_mascot"]
            if mascot and len(tail) <= len(mascot) and mascot[-len(tail):] == tail:
                return code
            return None  # a known school followed by something that isn't its mascot
        return None


@lru_cache(maxsize=1)
def _college() -> dict[str, _CollegeTable]:
    import json
    from pathlib import Path

    data = json.loads((Path(__file__).with_name("data") / "college_teams.json").read_text(encoding="utf-8"))
    return {sport: _CollegeTable(sport, data[sport]) for sport in COLLEGE_SPORTS}


def _resolve_college(sport: str, name: str) -> str | None:
    code = _college()[sport].resolve(name)
    if code is None and (sport, name) not in _warned:
        _warned.add((sport, name))
        _log.info("us_teams: unresolved %s team name %r", sport, name)
    return code

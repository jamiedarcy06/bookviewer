"""Horse racing: cross-bookie race matching, runner alignment, and dutch arb.

Racing is an N-runner field, not a two-sided proposition, so it deliberately
does NOT ride the two-sided NormalizedEvent / matching.match_events /
moneyline path (side_a/side_b). Generalising that verified two-sided code to
N outcomes would put every existing sport (tennis/mlb/afl/nrl/nfl) at
regression risk for no benefit here -- the win market is already exactly the
N-outcome shape the prop/arb machinery handles. So this module is a
self-contained parallel subsystem: RaceEvent/RaceRunner (models.py) carry the
data, and a race's win market reuses arb.arb_edge (one {bookie: price} dict
per runner == one dict per outcome) for dutching.

Two matching problems, both asymmetric the same way the rest of the project
is -- a MISS costs one uncompared price, a WRONG match fabricates an arb out
of two unrelated things -- so both err toward not-matching:

  1. Matching a RACE across bookies (match_races). A race's identity is
     (race_type, venue, race_number), corroborated by scheduled start_time.
     This is a STRUCTURED key, not a fuzzy name compare: race_number is exact
     and venue is a track name every AU book sources from the same racing feed
     (so it agrees up to case/punctuation, canonicalised by normalize_venue).
     The tight start-time window is what separates a venue that runs two
     meetings in one day (twilight R5 vs night R5 -- hours apart) and the
     same-name-different-country track collision (Ascot WA races mid-morning
     UTC, Ascot GB mid-afternoon UTC), without needing every book to spell the
     jurisdiction identically.

  2. Aligning RUNNERS within a matched race (align_runners) -- the "sub-market"
     matching. The saddlecloth `number` is assigned by the racing authority and
     is IDENTICAL across every book for a given horse, so it is the strong key;
     the horse `name` corroborates it. Number agrees but names conflict => a
     book renumbered / substituted / has a stale field, so that runner is
     flagged and kept OUT of the dutch rather than trusted -- mislabelling one
     horse as another is exactly the fabricated-arb failure to avoid. The one
     tolerated name difference is a clean TRUNCATION (one book's name is a
     leading-token prefix of the other's) -- a book with a short name-field cap,
     not a different horse (see horses_match).

The dutch (race_win_dutch) only reports an arb over a COMPLETE field: every
runner that can still win must have a coverable price, or the market is
treated as unpriced (a partial field sums to under 1 trivially and would
fabricate an arb). Excludes the offshore books (polymarket/kalshi/pinnacle)
by construction -- no client overrides fetch_racing_* for them.
"""
from __future__ import annotations

import re
from collections import Counter
from functools import lru_cache
from dataclasses import dataclass, field
from datetime import timedelta

from .arb import (
    BETFAIR_COMMISSION_BY_SPORT,
    USABLE_BOOKIES,
    ArbLeg,
    after_fee_price,
    is_worthwhile_edge,
)
from .models import RaceEvent, RaceRunner
from .text_normalize import _fold_diacritics

RACING_SPORT = "racing"

# The three AU racing codes this app carries, as the canonical RaceEvent.race_type
# strings every client emits. match_races buckets on race_type FIRST, so a code
# can never cross-match another (a thoroughbred R5 and a greyhound R5 at the same
# venue are different races) -- the codes are kept apart structurally, exactly as
# the sports are partitioned in matching.match_events. Each client maps its own
# native code label onto one of these.
THOROUGHBRED = "thoroughbred"
HARNESS = "harness"
GREYHOUND = "greyhound"
RACE_TYPES = (THOROUGHBRED, HARNESS, GREYHOUND)

# UI labels: a one-letter code for the compact overview cell and a full word for
# the detail sheet / status. An unknown race_type falls back to its own titled
# string rather than erroring (so a future code shows up labelled, never blank).
_RACE_TYPE_CODES = {THOROUGHBRED: "T", HARNESS: "H", GREYHOUND: "G"}
_RACE_TYPE_LABELS = {THOROUGHBRED: "Thoroughbred", HARNESS: "Harness", GREYHOUND: "Greyhound"}


def race_type_code(race_type: str) -> str:
    """Single-letter code (T/H/G) for the overview grid's compact race cell."""
    return _RACE_TYPE_CODES.get(race_type, (race_type[:1].upper() or "?"))


def race_type_label(race_type: str) -> str:
    """Full race-code name for the detail sheet and status bar."""
    return _RACE_TYPE_LABELS.get(race_type, race_type.capitalize())


# -- extra per-runner markets & exotic pools --------------------------------

# The canonical keys of RaceRunner.extras -- every per-runner market a book
# offers BEYOND fixed win/place, in sheet order: (key, label, kind). Like the
# props align_key vocabulary, a book maps its native market onto one of these
# only once that mapping has been verified against live data (see each book's
# docs/{book}_racing.txt); anything else is simply not carried.
#
#   tote_win / tote_place -- the book's headline TOTE price for the runner. Books
#     sell different tote products (TAB's own pool, "Best Tote", "Mid Tote",
#     ...), named per book in RaceEvent.tote_product; a tote price is the pool's
#     live estimate, settled at the post-race dividend -- never lockable.
#   top2 / top3 / top4 -- FIXED odds for the runner to finish in the first N.
#
# All display-only: no arb reads them (a tote estimate can't be hedged, and
# nothing the app lays matches a Top-N proposition).
TOTE_WIN = "tote_win"
TOTE_PLACE = "tote_place"
TOP2 = "top2"
TOP3 = "top3"
TOP4 = "top4"
EXTRA_MARKETS: tuple[tuple[str, str, str], ...] = (
    (TOTE_WIN, "Tote Win", "tote"),
    (TOTE_PLACE, "Tote Place", "tote"),
    (TOP2, "Top 2", "fixed"),
    (TOP3, "Top 3", "fixed"),
    (TOP4, "Top 4", "fixed"),
)
EXTRA_MARKET_KEYS = frozenset(k for k, _, _ in EXTRA_MARKETS)


def extra_price(value) -> float | None:
    """A book's raw price for an extras market as a decimal, or None for the
    feeds' "no price" sentinels (0, 1, None, "-", unparseable). A real tote
    dividend or Top-N price is always above 1.0."""
    try:
        price = float(value)
    except (TypeError, ValueError):
        return None
    return price if price > 1.0 else None


def put_extra(extras: dict[str, float], key: str, value) -> None:
    """Store `value` under the canonical `key` when it's a real price."""
    assert key in EXTRA_MARKET_KEYS, key
    price = extra_price(value)
    if price is not None:
        extras[key] = price


def put_tote(totes: dict, product: str, win=None, place=None) -> None:
    """Record one tote product's (win, place) on a runner's RaceRunner.totes,
    merging with what's already there (books often serve win and place as
    separate entries). Nothing is stored when neither side is a real price."""
    w, p = extra_price(win), extra_price(place)
    old_w, old_p = totes.get(product, (None, None))
    w, p = w if w is not None else old_w, p if p is not None else old_p
    if w is not None or p is not None:
        totes[product] = (w, p)


def headline_totes(extras: dict[str, float], product: str | None) -> dict:
    """RaceRunner.totes for a book that sells ONE tote product: its headline
    tote extras under that product's name."""
    totes: dict = {}
    if product:
        put_tote(totes, product, extras.get(TOTE_WIN), extras.get(TOTE_PLACE))
    return totes


# A tote's pool product names -> (canonical key, display label), in the order
# the Exotics panel lists them. Keys are TAB's wageringProduct strings; pools
# not listed (jackpot novelties etc.) are skipped rather than guessed at.
EXOTIC_PRODUCTS: dict[str, tuple[str, str]] = {
    "Win": ("win", "Win"),
    "Place": ("place", "Place"),
    "Quinella": ("quinella", "Quinella"),
    "Exacta": ("exacta", "Exacta"),
    "Duet": ("duet", "Duet"),
    "Trifecta": ("trifecta", "Trifecta"),
    "FirstFour": ("first4", "First Four"),
    "RunningDouble": ("running_double", "Running Double"),
    "DailyDouble": ("daily_double", "Daily Double"),
    "Treble": ("treble", "Treble"),
    "Quaddie": ("quaddie", "Quaddie"),
    "EarlyQuaddie": ("early_quaddie", "Early Quaddie"),
    "BigSix": ("big6", "Big 6"),
}

# How far apart two books' quoted jump times for the SAME race can be and
# still cluster together. Books all quote the official scheduled off-time, so
# they agree to a minute or two; the window is kept tight because its whole
# job is to SEPARATE distinct races that share (venue, race_number) -- a
# venue's two meetings in one day, or two same-named tracks in different
# countries -- which are always far more than this apart. Wide enough to
# tolerate a book listing a minute-rounded or slightly delayed time, narrow
# enough that it can never bridge two genuinely different races.
RACE_TIME_WINDOW = timedelta(minutes=10)

# Board-sweep bounds, shared by every racing client's fetch_racing_board. A
# sweep returns the SOONEST RACING_MAX_RACES races that haven't jumped yet,
# looking ahead up to RACING_BOARD_HORIZON across today AND tomorrow -- so late
# at night, once today's card has finished, tomorrow's early races fill the
# board instead of it going empty ("No races jumping soon."). The MAX cap, not
# the horizon, is what bounds request load: each race costs its own per-race
# detail call, so a sweep never makes more than RACING_MAX_RACES of them no
# matter how wide the horizon -- widening it just changes WHICH soonest races
# are shown when few are imminent, not how many calls are made.
RACING_BOARD_HORIZON = timedelta(hours=18)
# How far past its SCHEDULED time a race is still fetched by every book. Races
# go late -- Gatton R3 on 2026-10-16 went off 285s after its time -- and this
# was 3 minutes, so a late race left the board before it had even jumped. It's
# now the outer bound only: the store drops a race RACING_POST_OFF_KEEP after
# Betfair reports it actually off (web/racing_store.py), and this cap applies
# to races Betfair doesn't carry or never reports.
RACING_JUMP_GRACE = timedelta(minutes=15)
# How long a race stays on the board (and polled at the fast cadence) after it
# has actually gone off, so the record shows what every book does after the
# jump -- which keep a price up, against Betfair's in-running prices
# (racing.runner_post_off_back_lay).
RACING_POST_OFF_KEEP = timedelta(minutes=4)
# A race no book reports the off of (Betfair doesn't carry it, or it had
# already closed and left Betfair's listing -- e.g. across a restart) can't be
# told late from gone, so it keeps the old rule: this long past its time.
RACING_UNREPORTED_GRACE = timedelta(minutes=3)
RACING_MAX_RACES = 40


def board_dates(now_local_date) -> list[str]:
    """The local calendar dates a board sweep spans -- today and tomorrow, as
    ISO strings -- for the date-keyed racing endpoints (TAB, Sportsbet). Always
    both, since an 18h horizon from any evening crosses midnight; the extra
    date is one cheap index call and its races are filtered by the horizon/cap
    like any other."""
    return [now_local_date.isoformat(), (now_local_date + timedelta(days=1)).isoformat()]


# -- venue / horse normalisation -------------------------------------------

# Hand-verified track-name aliases, canonicalising known cross-bookie spelling
# variants onto ONE form for comparison only (never rewrites a displayed
# name). Deliberately starts near-empty: an alias is added ONLY once a real
# cross-bookie split has been seen live, exactly like the footy/MLB team
# aliases in text_normalize -- guessing a venue equivalence is the wrong-match
# failure this whole module is built to avoid. Keys and values are already
# normalize_venue output (folded, lowercased, punctuation-stripped).
_VENUE_ALIASES: dict[str, str] = {
    # All live-verified 2026-07-29 the same way the Ballarat Synthetic case was:
    # the variant and canonical meetings had 100% identical fields (every
    # saddlecloth number -> the same horse) at identical scheduled off-times
    # across 11-13 books, so they are provably the same meeting split only by a
    # venue-name variant. Keys/values are normalize_venue output.
    #
    # One book spells the track differently from the other twelve:
    "q lakeside": "q1 lakeside",   # picklebet drops the "1" (Q1 Lakeside, QLD dogs)
    "belmont park": "belmont",     # picklebet adds "Park" (Belmont, Perth)
    "fannie bay": "darwin",        # betright uses the racecourse; others the city
    # Named SUB-TRACK configurations of one racecourse that most corporates
    # bare-name. Mapped to the bare form (never the reverse): the bare name is
    # what EVERY book uses when the main course runs, so aliasing bare->qualified
    # would split those days. Sandown (Hillside/Lakeside), Royal Randwick
    # (main/Kensington) and Morphettville (main/Parks) never run two meetings at
    # once -- they are inner/outer courses of ONE racecourse, so the two
    # configurations are physically exclusive -- and race_number + the tight
    # start-time window separate them even if they somehow did.
    "sandown hillside": "sandown",
    "randwick kensington": "randwick",
    # Live-verified 2026-08-01: picklebet alone served the SA card as
    # "Morphettville Parks" while the other twelve books served it as
    # "Morphettville", splitting every race of that meeting into a
    # picklebet-only singleton (R7/R8/R9 each: identical scheduled off-time to
    # the second, and every saddlecloth number -> the same horse across all 13
    # books), so picklebet's prices never reached the sheet or the arb.
    "morphettville parks": "morphettville",
    # Live-verified 2026-10-15: picklebet served the Sandown Park GREYHOUND card
    # as bare "Sandown" while the other eleven books said "Sandown Park"
    # (identical field by box number, identical off-times, R7-R12), splitting
    # every race into a picklebet-only singleton. Mapped onto picklebet's bare
    # form, which is also what the THOROUGHBRED Sandown (Hillside/Lakeside)
    # canonicalises to -- harmless, since race_type buckets first and a
    # greyhound race can never meet a thoroughbred one.
    "sandown park": "sandown",
    # Live-verified 2026-10-15 (full-board sweep): Sportsbet serves the Wagga
    # HARNESS card under the paceway's own name, "Riverina Paceway", while
    # picklebet/tabtouch/unibet say "Wagga" -- identical fields by saddlecloth
    # number, R1-R3, same off-times. Race_type keeps it clear of Wagga's
    # thoroughbred and greyhound meetings.
    "riverina paceway": "wagga",
}

# Trailing TRACK-SURFACE qualifiers some books append to a meeting name while
# others use the bare track name -- the surface is not part of the meeting's
# cross-book identity (one track runs one thoroughbred meeting per day, on
# whichever surface). Live-verified 2026-07-26: TAB "BALLARAT" and Sportsbet
# "Ballarat Synthetic" are the SAME meeting -- every saddlecloth number maps to
# the identical horse across the whole field -- so stripping the surface is what
# lets that card's cross-book arb line up. Kept safe by the matcher's other
# guards: even if two different same-day meetings at one track ever differed
# only by surface, the race_number + tight start-time window would still keep
# them apart. "poly"/"tapeta" are the other common synonyms for a synthetic
# surface (not yet seen live, but the same cosmetic-suffix class).
_SURFACE_SUFFIXES = frozenset({"synthetic", "poly", "tapeta"})

# Trailing country/jurisdiction code tokens a book may append to a horse name
# ("So You Think (NZ)" -> normalised "... nz"). Stripped before comparing so a
# book that carries the suffix aligns with one that doesn't. A conservative,
# explicit set -- an unknown trailing token is left on (kept as part of the
# name) rather than assumed to be a country code.
_COUNTRY_SUFFIXES = frozenset(
    {
        "nz", "gb", "ire", "usa", "us", "fr", "ger", "jpn", "jap",
        "aus", "saf", "arg", "bra", "chi", "uae", "hk", "ita",
        "can", "spa", "kor", "sin", "zim", "uru", "per",
    }
)

_PARENS_RE = re.compile(r"\([^)]*\)")


def url_slug(text: str) -> str:
    """A venue name as most books write it in their race-page URLs:
    lowercase, every run of non-alphanumerics one hyphen ("Gloucester Park"
    -> "gloucester-park", "Murray Bridge GH" -> "murray-bridge-gh")."""
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")


def normalize_venue(name: str) -> str:
    """Canonical form of a track name for cross-bookie comparison: accents
    folded, lowercased, any parenthetical qualifier dropped ("(AUS)", "(BM72)"),
    punctuation to spaces, collapsed, then a hand-verified alias applied. Two
    books' names for the same track agree here up to those cosmetic
    differences; anything they genuinely spell differently is left to fall
    through the (deliberately small) alias table rather than fuzzily merged."""
    s = _fold_diacritics(name or "")
    s = _PARENS_RE.sub(" ", s)
    s = s.lower()
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    tokens = s.split()
    if len(tokens) > 1 and tokens[-1] in _SURFACE_SUFFIXES:
        s = " ".join(tokens[:-1])
    return _VENUE_ALIASES.get(s, s)


# Cached: align_runners compares every book's name for every runner against
# every other's, so the same few hundred names were re-normalized ~76k times per
# board pass (~350ms of a 44-race board) -- the instant arb-alert check runs
# that on every poll. Pure function of the string, so caching is safe.
@lru_cache(maxsize=65536)
def normalize_horse(name: str) -> str:
    """Canonical form of a horse name for runner corroboration: accents
    folded, lowercased, parenthetical country suffix dropped, punctuation to
    spaces, collapsed, and a trailing bare country code ("... nz") stripped.
    Horse names are OFFICIAL (every book uses the registered name), so unlike
    player names this is compared for exact equality after canonicalising --
    no fuzzy edit tolerance, which keeps two different horses from ever being
    called the same runner."""
    s = _fold_diacritics(name or "")
    s = _PARENS_RE.sub(" ", s)
    s = s.lower()
    # Delete apostrophes rather than spacing them: a possessive is written
    # "She's A Con" by most books but "Shes A Con" by Betfair (it drops the
    # apostrophe entirely). Turning ' into a space (as the general punctuation
    # rule does) leaves a lone "s" token -> "she s a con" != "shes a con", a
    # false name-conflict that blocked the whole race's dutch. Deleting it makes
    # both collapse to "shes a con". Live-caught 2026-07-27 across ~8 Ballarat/
    # Albury runners once Betfair was added.
    s = s.replace("'", "").replace("’", "").replace("`", "")
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    tokens = s.split()
    if len(tokens) > 1 and tokens[-1] in _COUNTRY_SUFFIXES:
        tokens = tokens[:-1]
    joined = " ".join(tokens)
    # A greyhound "vacant box" is an empty box (a scratched dog leaving the box
    # empty), not a runner -- and every book spells it differently: "Vacant Box",
    # Sportsbet's "Vacant Box 5" (box number appended), TabTouch's "*** VACANT
    # BOX ***", and TAB/BetRight's bare "...." (which already folds to empty).
    # Collapse every named variant to one canonical string so the same empty box
    # doesn't read as a cross-book name CONFLICT (live-caught 2026-07-29 on
    # Taree/Bendigo dogs). The box is majority-scratched anyway, so it's dropped
    # from the field/arb regardless; this just stops it rendering as a conflict.
    # No real greyhound or horse name starts "vacant box".
    if joined.startswith("vacant box"):
        return "vacant box"
    return joined


def horses_match(a: str, b: str) -> bool:
    """Whether two book's names for a runner are the same horse. Normalized-string
    equality (see normalize_horse), plus a narrow allowance for TRUNCATION: one
    book's name being a clean whole-token PREFIX of the other's. An empty name on
    either side is treated as unknown, which never corroborates and never
    conflicts (see align_runners).

    The prefix allowance exists because a book with a short name-field cap
    truncates long names at a word boundary -- live-caught 2026-07-29: BetRight
    served harness runner #10 as "Wingate" while all twelve other books had
    "Wingate Guy", which under bare equality flagged a name CONFLICT and dropped a
    real runner (and its arb) from the whole race. This is NOT fuzzy edit
    tolerance: only an exact leading-token subsequence matches ("wingate" of
    "wingate guy" -> yes; "wingate star" vs "wingate guy" -> no). The saddlecloth
    number is the strong key and already agrees here; the name only corroborates,
    so accepting a truncation of it can't merge two genuinely different horses (a
    different horse diverges within the shared tokens, not by having fewer of
    them). Two books with the SAME token count but different names still conflict.
    """
    na, nb = normalize_horse(a), normalize_horse(b)
    if not na or not nb:
        return True  # unknown name can't contradict a number match
    if na == nb:
        return True
    ta, tb = na.split(), nb.split()
    short, long = (ta, tb) if len(ta) < len(tb) else (tb, ta)
    # A truncated name is the leading whole tokens of the full one. Equal-length
    # names that aren't identical never satisfy this (short == long slice fails),
    # so a same-length spelling difference stays a conflict.
    return len(short) < len(long) and long[: len(short)] == short


# -- race matching ----------------------------------------------------------


@dataclass
class RaceGroup:
    """One real-world race, with each bookie's own RaceEvent for it. The racing
    twin of matching.MatchedEvent."""

    key: str
    races: dict[str, RaceEvent] = field(default_factory=dict)  # bookie -> race

    @property
    def bookies(self) -> frozenset[str]:
        return frozenset(self.races)

    def representative(self) -> RaceEvent:
        """A stable representative race (most-complete field, then earliest
        bookie name) -- what the UI reads venue/number/time from."""
        return max(
            self.races.values(),
            key=lambda r: (len(r.runners), -_ord_key(r.bookie)),
        )


def _ord_key(s: str) -> int:
    """A cheap deterministic tiebreak weight from a string (so representative()
    is stable across poll cycles rather than dict-insertion-order dependent)."""
    return sum(ord(c) for c in s)


def race_key(race: RaceEvent) -> str:
    """Stable identity string for a real-world race, independent of which
    bookie supplied it -- the UI row key and open-detail tracking key across
    poll cycles (each poll re-runs matching from scratch), the racing analog of
    matching.match_key. Includes the UTC date so the same track+number on
    consecutive days stays distinct."""
    return make_race_key(race.race_type, race.venue, race.race_number, race.start_time)


def make_race_key(race_type: str, venue: str, race_number: int, start_time) -> str:
    """race_key from its parts -- for things that identify a race without being
    a RaceEvent (a tote's result listing, the history store)."""
    day = start_time.astimezone().date().isoformat() if start_time else "?"
    return f"{race_type}|{normalize_venue(venue)}|{race_number}|{day}"


def match_races(races_by_bookie: dict[str, list[RaceEvent]]) -> list[RaceGroup]:
    """Group the same real-world race across every bookie.

    Buckets by the structured identity (race_type, normalized venue,
    race_number), then within a bucket clusters by start_time so a venue's two
    meetings in a day -- or two same-named tracks in different countries -- that
    share (venue, number) split into separate races (see RACE_TIME_WINDOW). A
    bookie contributing two races to one time-cluster (a data anomaly) is
    dropped from that cluster rather than guessed. Returns one RaceGroup per
    real race, including singletons (a race only one bookie lists); callers
    comparing books filter to len(group.bookies) >= 2, exactly as
    match_events' callers do."""
    buckets: dict[tuple[str, str, int], list[RaceEvent]] = {}
    for bookie, races in races_by_bookie.items():
        for race in races:
            bkey = (race.race_type, normalize_venue(race.venue), race.race_number)
            buckets.setdefault(bkey, []).append(race)

    groups: list[RaceGroup] = []
    window = RACE_TIME_WINDOW.total_seconds()
    for races in buckets.values():
        for cluster in _time_clusters(races, window):
            # A bookie contributing two races to one time-cluster (a data
            # anomaly -- one book shouldn't list the same race twice) is
            # dropped entirely: we can't tell which of its two prices is real,
            # and trusting the wrong one fabricates an arb. A bookie appearing
            # exactly once is kept.
            counts = Counter(r.bookie for r in cluster)
            races_by_bookie = {r.bookie: r for r in cluster if counts[r.bookie] == 1}
            if not races_by_bookie:
                continue
            group = RaceGroup(key="", races=races_by_bookie)
            group.key = race_key(group.representative())
            groups.append(group)
    return groups


def suspect_splits(groups: list[RaceGroup], min_overlap: float = 0.6) -> list[tuple[RaceGroup, RaceGroup]]:
    """Pairs (singleton, matched group) that look like ONE race split by a
    venue-name difference: same code and race number, jump within
    RACE_TIME_WINDOW, a different canonical venue, and most of the singleton's
    runner names (normalize_horse) also in the other group's field. Detection
    only -- never merges; a confirmed split gets a hand-verified _VENUE_ALIASES
    entry, the same rule as every other alias."""
    window = RACE_TIME_WINDOW.total_seconds()
    multi = [g for g in groups if len(g.bookies) >= 2]

    def names(g: RaceGroup) -> set[str]:
        return {normalize_horse(r.name) for race in g.races.values() for r in race.runners} - {"", "vacant box"}

    out = []
    for single in (g for g in groups if len(g.bookies) == 1):
        rep = single.representative()
        mine = names(single)
        if not mine:
            continue
        for other in multi:
            o = other.representative()
            if (
                o.race_type != rep.race_type
                or o.race_number != rep.race_number
                or normalize_venue(o.venue) == normalize_venue(rep.venue)
                or abs((o.start_time - rep.start_time).total_seconds()) > window
            ):
                continue
            if len(mine & names(other)) / len(mine) >= min_overlap:
                out.append((single, other))
    return out


def _time_clusters(races: list[RaceEvent], window_seconds: float) -> list[list[RaceEvent]]:
    """Split races sharing a (venue, number) bucket into time-clusters: sorted
    by start_time, a race joins the current cluster only while it stays within
    `window_seconds` of that cluster's ANCHOR (first) time -- bounding each
    cluster's total span to the window so a chain of slightly-drifting times
    can't silently span two genuinely different races."""
    ordered = sorted(races, key=lambda r: r.start_time)
    clusters: list[list[RaceEvent]] = []
    for race in ordered:
        ts = race.start_time.timestamp()
        if clusters and ts - clusters[-1][0].start_time.timestamp() <= window_seconds:
            clusters[-1].append(race)
        else:
            clusters.append([race])
    return clusters


# -- runner alignment -------------------------------------------------------


@dataclass(frozen=True)
class AlignedRunner:
    """One horse across every bookie that lists it, keyed by saddlecloth
    number. `runners` maps bookie -> that book's RaceRunner. `name_conflict`
    is True when two books priced the same number as differently-named horses
    (see align_runners) -- such a runner still renders (so the disagreement is
    visible) but is excluded from the dutch.

    `majority_scratched` is True when MORE than half the books listing this
    runner report it scratched -- a late scratching a minority of books haven't
    caught up on yet. Such a runner is treated as scratched everywhere: it's
    dropped from the field/arb entirely (a stale non-scratched price on a horse
    that won't run would otherwise fabricate an arb), and the detail sheet shows
    the lagging books an inferred, italic "Scr" (distinct from the upright "SCR"
    a book that actually reported it scratched gets)."""

    number: int
    name: str  # canonical display name (the most-common non-empty spelling)
    runners: dict[str, RaceRunner]
    name_conflict: bool = False
    majority_scratched: bool = False


def align_runners(group: RaceGroup) -> list[AlignedRunner]:
    """Align a matched race's field across bookies by saddlecloth number,
    corroborated by horse name. Returns one AlignedRunner per number present on
    any book, ordered by number. A number whose books disagree on the horse
    name is flagged name_conflict (kept OUT of the dutch by race_win_dutch)."""
    by_number: dict[int, dict[str, RaceRunner]] = {}
    for bookie, race in group.races.items():
        for runner in race.runners:
            by_number.setdefault(runner.number, {})[bookie] = runner

    aligned: list[AlignedRunner] = []
    for number in sorted(by_number):
        runners = by_number[number]
        names = [r.name for r in runners.values() if r.name and r.name.strip()]
        conflict = False
        for i in range(len(names)):
            for j in range(i + 1, len(names)):
                if not horses_match(names[i], names[j]):
                    conflict = True
                    break
            if conflict:
                break
        # Canonical display name: the most common non-empty raw spelling.
        display = _most_common(names) if names else ""
        # A late scratching a minority of books haven't caught yet: if MORE
        # than half the books listing this number report it scratched, treat
        # the runner as scratched everywhere (see AlignedRunner). Strictly more
        # than half, so a 1-of-2 split isn't a "majority".
        scratched_n = sum(1 for r in runners.values() if r.scratched)
        majority_scratched = scratched_n * 2 > len(runners)
        aligned.append(AlignedRunner(number, display, runners, conflict, majority_scratched))
    return aligned


def _most_common(values: list[str]) -> str:
    best, best_n = values[0], 0
    for v in values:
        n = values.count(v)
        if n > best_n:
            best, best_n = v, n
    return best


# -- dutch arbitrage --------------------------------------------------------


@dataclass(frozen=True)
class DutchArb:
    """A realised win-market dutch: back one runner on its best book so that
    whichever wins pays out. `legs` maps saddlecloth number -> the best
    (bookie, executable price) for that runner; `overround` is Σ(1/best) across
    the covered field (< 1 == arb); `edge` is the guaranteed return fraction."""

    edge: float
    overround: float
    legs: dict[int, ArbLeg]


def _win_prices_per_runner(
    aligned: list[AlignedRunner],
    allowed_bookies: frozenset[str] | set[str] | None,
) -> list[dict[str, float]] | None:
    """One {bookie: win_price} dict per runner that can still win, restricted
    to `allowed_bookies` (None == all). Returns None -- meaning NOT a priceable
    dutch -- if any coverable runner has no active price within the allowed set,
    because a dutch is only valid over the complete field (a partial field
    sums under 1 trivially and would fabricate an arb).

    A runner scratched on every book it appears on can't win and is dropped
    from the field entirely. A runner active (not scratched, validly priced) on
    at least one book but with NO such price among the allowed books makes the
    field uncoverable -> None."""
    prices_per_runner: list[dict[str, float]] = []
    for ar in aligned:
        if ar.majority_scratched:
            # Scratched by a majority of books -> not part of the field (see
            # AlignedRunner). Dropped like a runner scratched everywhere, NOT
            # treated as an uncoverable live runner (which would nuke the whole
            # market's dutch), because it simply won't run.
            continue
        if ar.name_conflict:
            # A number the books disagree on isn't a trustworthy single
            # outcome -- treat the whole market as unpriceable rather than
            # dutch across a possibly-mislabelled runner.
            return None
        active: dict[str, float] = {}
        any_runnable = False
        for bookie, runner in ar.runners.items():
            if runner.scratched:
                continue
            any_runnable = True
            if runner.win_odds is not None and runner.win_odds > 1.0:
                if allowed_bookies is None or bookie in allowed_bookies:
                    active[bookie] = runner.win_odds
        if not any_runnable:
            continue  # scratched everywhere -- not part of the field
        if not active:
            return None  # a live runner we can't cover -> no valid dutch
        prices_per_runner.append(active)
    if len(prices_per_runner) < 2:
        return None
    return prices_per_runner


def race_win_dutch(
    group: RaceGroup,
    allowed_bookies: frozenset[str] | set[str] | None,
    after_fees: bool = False,
) -> DutchArb | None:
    """Best win-market dutch for a matched race over `allowed_bookies`, or None
    if backing every runner at its best available price doesn't lock in a
    profit (or the field can't be fully covered -- see _win_prices_per_runner).
    With `after_fees`, Betfair's racing commission is netted out of the edge and
    the best-book pick, exactly as arb.moneyline_arb does for the two-sided
    sports. Reported leg prices stay RAW (what you place on the book); only the
    edge/overround are net."""
    aligned = align_runners(group)
    raw = _win_prices_per_runner(aligned, allowed_bookies)
    if raw is None:
        return None
    net = raw
    if after_fees:
        net = [
            {b: after_fee_price(b, p, RACING_SPORT) for b, p in prices.items()}
            for prices in raw
        ]
    # Field order in `raw`/`net` follows the coverable runners in `aligned`
    # order; recover each runner's number in the same order.
    numbers = [
        ar.number
        for ar in aligned
        if any(not r.scratched for r in ar.runners.values())
        and not ar.name_conflict
        and not ar.majority_scratched  # kept in lockstep with _win_prices_per_runner
    ]
    total = 0.0
    legs: dict[int, ArbLeg] = {}
    for number, raw_prices, net_prices in zip(numbers, raw, net):
        best_bookie = max(net_prices, key=net_prices.get)
        total += 1.0 / net_prices[best_bookie]
        legs[number] = ArbLeg(best_bookie, raw_prices[best_bookie])
    if total >= 1.0:
        return None
    return DutchArb(edge=1.0 / total - 1.0, overround=total, legs=legs)


def best_race_dutch(group: RaceGroup) -> tuple[str | None, DutchArb | None]:
    """The race's best win-market dutch and its colour tier -- the racing twin
    of arb.best_moneyline_arb, the single source the overview cell and any
    count read from.

      "green"  realisable on usable books and still an arb once Betfair's
               racing commission is charged, with an edge that doesn't round to
               a displayed 0.0%;
      "yellow" realisable before commission but it erases the edge (or only to
               breakeven);
      None     no dutch at all.

    There is no "red" tier for racing: it excludes the offshore books
    (polymarket/kalshi/pinnacle) entirely, so every book that can price a
    racing leg is already a usable book."""
    after = race_win_dutch(group, allowed_bookies=USABLE_BOOKIES, after_fees=True)
    if after is not None and is_worthwhile_edge(after.edge):
        return "green", after
    before = race_win_dutch(group, allowed_bookies=USABLE_BOOKIES, after_fees=False)
    if before is not None:
        return "yellow", before
    return None, None


# -- back-at-bookie / lay-at-Betfair arbitrage ------------------------------
#
# The primary racing arb: back a runner at a corporate bookie's win price and
# lay the same runner on the Betfair exchange. Only Betfair quotes a lay side,
# so this is the one two-legged (back/lay) arb racing has -- distinct from the
# whole-field dutch above. It's per RUNNER, not per field, so it doesn't need
# the complete field to be priced (unlike the dutch), which makes it the
# reliable everyday racing edge.

BETFAIR = "betfair"

# Australian state/territory codes -- the jurisdiction a race is RUN in, which
# is what sets Betfair's racing commission (below) and gates out international
# races. Only some books report the state on RaceEvent.country (TAB and TabTouch
# give "NSW"/"VIC"/...); the rest give a bare "AU"/"AUS"/"Australia", so the
# group's state is resolved from whichever book carries it (see race_state).
AU_STATES = frozenset({"NSW", "VIC", "QLD", "SA", "WA", "TAS", "ACT", "NT"})
# The other AU-country spellings the books use -- a race is AU (not
# international, which we never show) if its country is one of these or a state.
_AU_COUNTRY = frozenset({"AU", "AUS", "AUSTRALIA"})

# Betfair's racing "Market Base Rate" (commission on net market winnings),
# charged on the LAY leg's winnings in a back/lay arb -- set PER STATE by where
# the race is run, NOT by where the bettor is (confirmed with the user
# 2026-07-27): thoroughbred is 10% in NSW & ACT and 8% in every other
# state/territory; harness and greyhound are 8% everywhere (greyhound rate
# confirmed with the user 2026-07-27 -- same flat 8% as harness). When the state
# can't be resolved (no book in the group reported it) the higher 10% is used
# for thoroughbred -- conservative, so an unknown-state race can never SHOW a
# back/lay arb that a 10% commission would erase. Betfair's own market
# description carries the exact per-market rate (`marketBaseRate`, seen 8.0 live
# on the AU harness board) which corroborates these hardcoded values.
_RACING_COMMISSION_HIGH = 0.10  # thoroughbred NSW / ACT
_RACING_COMMISSION_LOW = 0.08  # thoroughbred elsewhere; all harness & greyhound
_HIGH_COMMISSION_STATES = frozenset({"NSW", "ACT"})


def is_au_race(country: str | None) -> bool:
    """Whether a RaceEvent's country marks it as an Australian race (an AU
    state code, or a bare AU/AUS/Australia). International races are never
    shown, so the racing store drops anything this rejects."""
    return (country or "").strip().upper() in AU_STATES | _AU_COUNTRY


def race_state(group: RaceGroup) -> str | None:
    """The AU state/territory a matched race is run in, or None if no book in
    the group reported it (they mostly give a bare country). Read off
    RaceEvent.country, which TAB/TabTouch populate with the state."""
    for event in group.races.values():
        code = (event.country or "").strip().upper()
        if code in AU_STATES:
            return code
    return None


def betfair_racing_commission(state: str | None, race_type: str = THOROUGHBRED) -> float:
    """Betfair's per-state racing commission (see the constants above).
    Harness and greyhound are a flat 8%; thoroughbred is 10% in NSW/ACT and 8%
    elsewhere, with an unknown thoroughbred state defaulting to the conservative
    10%."""
    if race_type != THOROUGHBRED:  # harness / greyhound -- flat 8% everywhere
        return _RACING_COMMISSION_LOW
    if state is None:
        return _RACING_COMMISSION_HIGH  # conservative: never overstate an edge
    return _RACING_COMMISSION_HIGH if state in _HIGH_COMMISSION_STATES else _RACING_COMMISSION_LOW


def group_off(group: RaceGroup) -> bool | None:
    """Whether this race has actually gone off, from the books that report it
    (RaceEvent.off -- only Betfair today). None when no book in the group says,
    which callers must treat as "unknown", never as "not off"."""
    flags = [r.off for r in group.races.values() if r.off is not None]
    return any(flags) if flags else None


def group_betfair_commission(group: RaceGroup) -> float:
    """The Betfair racing commission to price this matched race's lay leg at --
    from its state (race_state) and race type. The single source both the
    race-level arb and the detail sheet's per-runner arb read, so they agree."""
    return betfair_racing_commission(race_state(group), group.representative().race_type)


@dataclass(frozen=True)
class BackLayArb:
    """A back-bookie / lay-Betfair arb on one runner: back it at `back_bookie`
    for `back_price`, lay it on Betfair at `lay_price`. `edge` is the guaranteed
    return as a fraction of the back stake, net of Betfair's lay commission.
    `market` is which Betfair market the lay is on -- "win" (the win-market
    back/lay) or "place" (the top-N place market, see place_back_lay_arb) -- so
    the UI can label a place arb distinctly from a win one."""

    edge: float
    number: int
    name: str
    back_bookie: str
    back_price: float
    lay_price: float
    market: str = "win"


def _back_lay_edge(back: float, lay: float, commission: float) -> float | None:
    """Guaranteed return (fraction of back stake) from backing at decimal odds
    `back` and fully hedging by laying at Betfair decimal odds `lay`, with
    Betfair charging `commission` on the lay's winnings. Derived by choosing the
    lay stake that equalises the win/lose outcomes: profit = back*(1-c)/(lay-c)
    - 1. None when the lay side is unusable (lay <= commission). Positive == arb.
    Worked: back 4.2, lay 4.0, c=0.06 -> 4.2*0.94/(4.0-0.06)-1 = 3.948/3.94-1 =
    +0.2% (a thin real arb); back=lay=4.0 -> 4.0*0.94/3.94-1 = -4.6% (commission
    eats a level back/lay, as it must)."""
    denom = lay - commission
    if denom <= 0.0 or back <= 1.0 or lay <= 1.0:
        return None
    return back * (1.0 - commission) / denom - 1.0


def runner_back_lay(
    ar: AlignedRunner,
    commission: float,
    allowed_bookies: frozenset[str] | set[str] | None = USABLE_BOOKIES,
) -> BackLayArb | None:
    """The back-bookie / lay-Betfair arb for ONE aligned runner, or None when
    it doesn't arb (no Betfair lay, name-conflicted, or the best corporate back
    doesn't beat Betfair's lay after `commission`). `commission` is Betfair's
    per-state racing commission for this race (see group_betfair_commission).
    The back leg is the best `allowed_bookies` book that isn't Betfair; the lay
    leg is Betfair. Shared by the race-level best (back_lay_arb) and the detail
    sheet's per-runner Arb cell so the two never disagree."""
    if ar.name_conflict or ar.majority_scratched:
        return None
    betfair_runner = ar.runners.get(BETFAIR)
    if betfair_runner is None or betfair_runner.scratched or not betfair_runner.lay_odds:
        return None
    backs = {
        b: r.win_odds
        for b, r in ar.runners.items()
        if b != BETFAIR
        and r.win_odds
        and not r.scratched
        and (allowed_bookies is None or b in allowed_bookies)
    }
    if not backs:
        return None
    back_bookie = max(backs, key=backs.get)
    edge = _back_lay_edge(backs[back_bookie], betfair_runner.lay_odds, commission)
    if edge is None or edge <= 0.0:
        return None
    return BackLayArb(
        edge=edge,
        number=ar.number,
        name=ar.name,
        back_bookie=back_bookie,
        back_price=backs[back_bookie],
        lay_price=betfair_runner.lay_odds,
    )


def runner_post_off_back_lay(
    ar: AlignedRunner,
    commission: float,
    allowed_bookies: frozenset[str] | set[str] | None = USABLE_BOOKIES,
) -> BackLayArb | None:
    """runner_back_lay's after-the-off twin: the best corporate win price still
    SHOWING once the race is running, against Betfair's IN-RUNNING lay
    (RaceRunner.ip_lay). Not an arb anyone can trust -- a book that still lists
    a price after the off may well have stopped taking bets, and which books
    keep accepting is exactly what this is recorded to find out -- so it's
    never shown as a live arb, only logged to history under its own market
    ("win_post_off"). Same edge math as the pre-off arb."""
    if ar.name_conflict or ar.majority_scratched:
        return None
    betfair_runner = ar.runners.get(BETFAIR)
    if betfair_runner is None or betfair_runner.scratched or not betfair_runner.ip_lay:
        return None
    backs = {
        b: r.win_odds
        for b, r in ar.runners.items()
        if b != BETFAIR
        and r.win_odds
        and not r.scratched
        and (allowed_bookies is None or b in allowed_bookies)
    }
    if not backs:
        return None
    back_bookie = max(backs, key=backs.get)
    edge = _back_lay_edge(backs[back_bookie], betfair_runner.ip_lay, commission)
    if edge is None or edge <= 0.0:
        return None
    return BackLayArb(
        edge=edge,
        number=ar.number,
        name=ar.name,
        back_bookie=back_bookie,
        back_price=backs[back_bookie],
        lay_price=betfair_runner.ip_lay,
    )


def back_lay_arb(
    group: RaceGroup, allowed_bookies: frozenset[str] | set[str] | None = USABLE_BOOKIES
) -> BackLayArb | None:
    """The race's best back-bookie / lay-Betfair arb across its runners (see
    runner_back_lay), or None if no runner arbs. Prices the lay leg at Betfair's
    commission for the state the race is run in (group_betfair_commission)."""
    if BETFAIR not in group.races:
        return None
    commission = group_betfair_commission(group)
    best: BackLayArb | None = None
    for ar in align_runners(group):
        arb = runner_back_lay(ar, commission, allowed_bookies)
        if arb is not None and (best is None or arb.edge > best.edge):
            best = arb
    return best


def best_back_lay(group: RaceGroup) -> tuple[str | None, BackLayArb | None]:
    """The race's best WIN-market back/lay arb and its colour tier -- green when
    the edge clears the displayed-0.0% threshold, yellow when it's a positive but
    barely-there edge, None when there's no arb. (No red tier: both legs are
    always on books the user holds.) The overview/detail read best_racing_arb,
    which folds in the place market too; this is the win-only source kept for the
    dutch-era tests and any win-specific caller."""
    arb = back_lay_arb(group)
    if arb is None:
        return None, None
    return ("green" if is_worthwhile_edge(arb.edge) else "yellow"), arb


# -- place-market back/lay arbitrage ----------------------------------------
#
# The win back/lay arb above, repeated on Betfair's separate PLACE ("to be
# placed" / top-N finish) market: back a runner TO PLACE at a corporate book's
# place price and lay it to place on Betfair. It only works when both legs pay
# out on the SAME "placed" event AND the Betfair lay is genuinely takeable, so it
# is gated on three facts a live audit (2026-07-28, ~13 books) each shaped:
#
#   1. PLACES PAID MUST MATCH. AU corporate fixed-odds place terms are
#      standardised (researched; uniform across codes): 3 places for 8+ runners,
#      2 for 5-7, none below 5 -- exactly standard_places below. Betfair reports
#      its own count as numberOfWinners (RaceEvent.place_positions).
#      confirmed_place_positions runs the arb only when the two agree, which
#      correctly rejects the real divergence seen live -- a 6-dog greyhound pays
#      2 at every corporate but Betfair's market pays 3, so it's never arbed.
#   2. THE BETFAIR PLACE LAY MUST BE TAKEABLE. Betfair place markets are far
#      thinner than the win markets and, away from the jump, are back-only
#      (lay = 250 placeholder). bookies/betfair.py only populates place_lay_odds
#      when the two-sided place book is tight + sized (PLACE_LAY_MAX_RATIO /
#      PLACE_LAY_MIN_SIZE), so a phantom lay can't seed an arb.
#   3. THE CORPORATE PLACE PRICE MUST BE SANE. runner_place_back_lay drops any
#      book whose place price isn't shorter than its own win price (placing is
#      easier than winning) -- the shape that produced absurd "back 26.0 to
#      place" legs from stale data.
#
# The win<->place JOIN is per-RACE, not per-event: a Betfair racing event is a
# whole MEETING (all its races share one event.id), so bookies/betfair.py matches
# the markets by (event.id, marketStartTime). Keying on event.id alone cross-
# contaminated every race in a meeting with one place market's prices -- caught
# live as identical place prices across Wagga R7-R10, which faked +100% "arbs".


# The place arb's Betfair-lay tradeability gate (see runner_place_back_lay).
# Betfair racing PLACE markets are thin: away from the jump they're back-only (a
# max-odds placeholder lay), and even near it the lay side can be a phantom
# far-out order. A place lay is only trusted for an ARB when its market is a
# genuine tight two-sided book -- the lay within PLACE_LAY_MAX_RATIO of Betfair's
# own place BACK -- with real depth (>= PLACE_LAY_MIN_SIZE to match). This is
# separate from DISPLAY, which shows any real two-sided lay (racing_render's own,
# looser ratio); the strict gate here is only about not fabricating an arb off an
# untradeable lay. Live-tuned 2026-07-28.
PLACE_LAY_MAX_RATIO = 1.15
PLACE_LAY_MIN_SIZE = 10.0


def standard_places(field_size: int) -> int:
    """The number of places a standard AU fixed-odds place market pays for a
    field of `field_size` runners, by the industry convention every AU corporate
    book AND Betfair follow: 3 places for 8+ runners, 2 for 5-7, none (win-only)
    for fewer than 5. This is what lets a place back/lay arb be trusted without
    each corporate reporting its own places count -- the corporate back leg and
    the Betfair lay leg both derive places-paid from the same declared field
    size, so they agree on what "placing" means. Corroborated against Betfair's
    own numberOfWinners before any place arb is run (see confirmed_place_positions)."""
    if field_size >= 8:
        return 3
    if field_size >= 5:
        return 2
    return 0


def group_place_positions(group: RaceGroup) -> int | None:
    """How many places Betfair's place market pays for this race
    (RaceEvent.place_positions, set from the market's numberOfWinners), or None
    when Betfair isn't in the group or carried no place market. The authoritative
    places-paid count -- only Betfair reports one, and the place arb needs it."""
    bf = group.races.get(BETFAIR)
    return bf.place_positions if bf is not None else None


def _active_field_size(aligned: list[AlignedRunner]) -> int:
    """The number of runners still contesting the race across the group -- not
    majority-scratched and priced (a win price) on at least one book. This is the
    field size the standard place count is read off (standard_places)."""
    return sum(
        1
        for ar in aligned
        if not ar.majority_scratched
        and any(not r.scratched and r.win_odds for r in ar.runners.values())
    )


def confirmed_place_positions(group: RaceGroup) -> int:
    """The number of places a PLACE-market back/lay arb may be run over for this
    race, or 0 when it can't be safely confirmed. It is Betfair's numberOfWinners
    (group_place_positions) but ONLY when that matches the standard AU place count
    for the active field size (standard_places); otherwise 0, so a places-paid
    disagreement -- Betfair paying a different number of places than the field
    size implies its corporate counterparts pay -- never yields a place arb.

    This is the single gate both place_back_lay_arb and the detail sheet's
    per-runner place arb read (via racing_render), so the counted overview arb and
    the displayed per-runner arb can never disagree, exactly as the win side keeps
    them in lockstep through runner_back_lay."""
    positions = group_place_positions(group)
    if not positions or positions < 2:
        return 0
    return positions if standard_places(_active_field_size(align_runners(group))) == positions else 0


def runner_place_back_lay(
    ar: AlignedRunner,
    commission: float,
    places: int,
    allowed_bookies: frozenset[str] | set[str] | None = USABLE_BOOKIES,
) -> BackLayArb | None:
    """The back-bookie / lay-Betfair arb for ONE aligned runner on the PLACE
    market: back it to place at the best allowed corporate place price, lay it to
    place on Betfair at its place-market lay price, net of `commission` (Betfair's
    per-state racing commission -- the same Market Base Rate applies to the win
    and place markets). `places` is the CONFIRMED number of places both sides pay
    (see confirmed_place_positions); a call with places < 2 is a no-op, so the
    caller's gate is what makes this safe. None when the runner is
    name-conflicted / majority-scratched, Betfair carries no place lay, or the
    best corporate place price doesn't beat Betfair's place lay after commission.
    Mirrors runner_back_lay (the win market) leg-for-leg.

    A corporate back leg is only trusted when its place price is SHORTER than
    that same book's win price for the runner (place_odds < win_odds) -- placing
    is strictly easier than winning, so a place quote at or above the win quote
    is stale/garbage and is excluded (it's the shape that produced absurd
    "back 26.0 to place" legs in the live audit)."""
    if places < 2:
        return None
    if ar.name_conflict or ar.majority_scratched:
        return None
    betfair_runner = ar.runners.get(BETFAIR)
    if betfair_runner is None or betfair_runner.scratched or not betfair_runner.place_lay_odds:
        return None
    # Only lay into a genuine tight, deep two-sided place market (see the
    # PLACE_LAY_* constants) -- Betfair place markets are otherwise back-only /
    # phantom-lay, and laying against those fabricates an arb. The raw lay is
    # still shown on the sheet; it just isn't arbed here unless it's takeable.
    bf_back, bf_lay = betfair_runner.place_odds, betfair_runner.place_lay_odds
    bf_size = betfair_runner.place_lay_size
    if not bf_back or bf_lay > bf_back * PLACE_LAY_MAX_RATIO:
        return None
    if bf_size is None or bf_size < PLACE_LAY_MIN_SIZE:
        return None
    backs = {
        b: r.place_odds
        for b, r in ar.runners.items()
        if b != BETFAIR
        and r.place_odds
        and not r.scratched
        and r.win_odds  # need the win price to sanity-check place < win
        and r.place_odds < r.win_odds  # placing is easier than winning -> shorter odds
        and (allowed_bookies is None or b in allowed_bookies)
    }
    if not backs:
        return None
    back_bookie = max(backs, key=backs.get)
    edge = _back_lay_edge(backs[back_bookie], betfair_runner.place_lay_odds, commission)
    if edge is None or edge <= 0.0:
        return None
    return BackLayArb(
        edge=edge,
        number=ar.number,
        name=ar.name,
        back_bookie=back_bookie,
        back_price=backs[back_bookie],
        lay_price=betfair_runner.place_lay_odds,
        market="place",
    )


def place_back_lay_arb(
    group: RaceGroup, allowed_bookies: frozenset[str] | set[str] | None = USABLE_BOOKIES
) -> BackLayArb | None:
    """The race's best PLACE-market back/lay arb across its runners (see
    runner_place_back_lay), or None. Gated on confirmed_place_positions: unless
    Betfair's places count and the field-size-implied standard count agree, no
    place arb is produced at all. Prices the lay leg at Betfair's commission for
    the state the race is run in (group_betfair_commission)."""
    if BETFAIR not in group.races:
        return None
    places = confirmed_place_positions(group)
    if places < 2:
        return None
    commission = group_betfair_commission(group)
    best: BackLayArb | None = None
    for ar in align_runners(group):
        arb = runner_place_back_lay(ar, commission, places, allowed_bookies)
        if arb is not None and (best is None or arb.edge > best.edge):
            best = arb
    return best


# -- SNR bonus-bet conversion ------------------------------------------------
#
# Not an arb: a bonus bet is free credit, so ANY hedge of it banks cash and
# there is no edge threshold to clear. The question is only WHICH runner and
# WHICH book converts the most, which is what the detail sheet's Bonus column
# ranks.
#
# An AU corporate bonus bet is SNR (stake-not-returned): a winning $F bonus at
# decimal odds B pays the winnings F*(B-1) only, not F*B. Laying the same runner
# on Betfair at L (commission c on the lay's winnings) with lay stake
# S = F*(B-1)/(L-c) equalises both outcomes:
#
#   runner wins:  F*(B-1) - S*(L-1)  =  F*(B-1)*(1-c)/(L-c)
#   runner loses: S*(1-c)            =  F*(B-1)*(1-c)/(L-c)
#
# so the guaranteed cash is F * (B-1)*(1-c)/(L-c) whichever way it lands. The
# per-dollar figure -- RETENTION -- is therefore independent of the bonus's face
# value, which is what makes it comparable across runners and books and lets the
# server rank the options without knowing how big the bonus is.
#
# Retention RISES with the back price, so the best conversion is normally the
# LONGEST-priced runner whose Betfair lay sits tight to it -- the opposite of an
# arb, which wants the corporate to beat the exchange. That's why this can't
# just reuse the arb path: an arbing runner is rarely the best bonus runner, and
# every runner is a candidate here, not only the ones that arb.


@dataclass(frozen=True)
class BonusOption:
    """One way to convert an SNR bonus on a runner: back it at `bookie` for
    `back_price` and lay it on Betfair at `lay_price`. `retention` is the
    fraction of the bonus's face value banked as guaranteed cash (see
    bonus_retention) -- 0.75 means a $100 bonus locks $75 whichever way the race
    runs. `lay_size` is Betfair's top-of-book depth at the lay when known (place
    market only; the win market's isn't carried), so the UI can warn that the
    lay may not fully match rather than silently assuming it does."""

    bookie: str
    back_price: float
    lay_price: float
    retention: float
    lay_size: float | None = None


def bonus_retention(back: float, lay: float, commission: float) -> float | None:
    """Fraction of an SNR bonus's face value banked as guaranteed cash by
    backing at decimal odds `back` and laying at Betfair decimal odds `lay`,
    with Betfair charging `commission` on the lay's winnings:
    (back-1)*(1-c)/(lay-c). Independent of the bonus amount (see the section
    note above). None when the legs can't hedge (lay <= commission, or a back
    price that isn't a real price). Worked: back 6.0, lay 6.2, c=0.08 ->
    5.0*0.92/6.12 = 75.2% of the bonus banked; back 2.0, lay 2.1 ->
    1.0*0.92/2.02 = 45.5% -- the short-priced runner converts far worse, which
    is why the column ranks them."""
    denom = lay - commission
    if denom <= 0.0 or back <= 1.0 or lay <= 1.0:
        return None
    return (back - 1.0) * (1.0 - commission) / denom


def runner_bonus_options(
    ar: AlignedRunner,
    commission: float,
    which: str = "win",
    allowed_bookies: frozenset[str] | set[str] | None = USABLE_BOOKIES,
) -> list[BonusOption]:
    """Every way to convert an SNR bonus on ONE aligned runner, best retention
    first -- one option per corporate book that prices it, all laying off against
    Betfair's `which` ("win" or "place") market. Empty when there's no hedge to
    place against (no Betfair lay on that market) or the runner isn't a
    trustworthy single outcome.

    Excludes Betfair as a BACK leg (an exchange issues no bonus bets) and, like
    the arbs, skips a name-conflicted or majority-scratched runner -- backing at
    one book and laying on Betfair only hedges if both books mean the same horse,
    which is exactly what a name conflict says they might not.

    The place market applies the same stale-price guard as the place arb (a
    book's place quote must be SHORTER than its own win quote), since a garbage
    place price would otherwise rank first on a retention that isn't real.
    Unlike the place ARB, no tightness/depth gate is applied: a wide or thin
    Betfair lay doesn't fabricate anything here -- it simply converts badly, and
    the honest low retention is what the user should see. Depth is reported via
    `lay_size` rather than hidden."""
    if ar.name_conflict or ar.majority_scratched:
        return []
    betfair_runner = ar.runners.get(BETFAIR)
    if betfair_runner is None or betfair_runner.scratched:
        return []
    lay = betfair_runner.lay_odds if which == "win" else betfair_runner.place_lay_odds
    if not lay:
        return []
    lay_size = None if which == "win" else betfair_runner.place_lay_size

    options: list[BonusOption] = []
    for bookie, runner in ar.runners.items():
        if bookie == BETFAIR or runner.scratched:
            continue
        if allowed_bookies is not None and bookie not in allowed_bookies:
            continue
        back = runner.win_odds if which == "win" else runner.place_odds
        if not back:
            continue
        if which == "place" and not (runner.win_odds and back < runner.win_odds):
            continue  # stale/garbage place quote -- see the docstring
        retention = bonus_retention(back, lay, commission)
        if retention is None or retention <= 0.0:
            continue
        options.append(BonusOption(bookie, back, lay, retention, lay_size))
    options.sort(key=lambda o: o.retention, reverse=True)
    return options


def best_racing_arb(group: RaceGroup) -> tuple[str | None, BackLayArb | None]:
    """The race's best back/lay arb across BOTH the win and place markets, and
    its colour tier -- the single source the overview Arb cell and the detail
    sheet's headline arb read, so a place arb surfaces there exactly like a win
    one. Picks the higher-edge of the win arb (back_lay_arb) and the place arb
    (place_back_lay_arb); the returned BackLayArb carries `market` so the label
    can distinguish them. Same tiering as best_back_lay (green worthwhile / yellow
    barely-there / None no arb; no red tier -- both legs are always on held books)."""
    best: BackLayArb | None = None
    for arb in (back_lay_arb(group), place_back_lay_arb(group)):
        if arb is not None and (best is None or arb.edge > best.edge):
            best = arb
    if best is None:
        return None, None
    return ("green" if is_worthwhile_edge(best.edge) else "yellow"), best

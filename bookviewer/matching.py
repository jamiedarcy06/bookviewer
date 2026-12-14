"""Cross-bookie event matching.

Verified against live Pinnacle/Betr tennis data (83 vs 81 events -> 70
matched, 0 ambiguous, 0 false positives on manual review) before this was
wired into the app. Two things that verification caught and this logic
accounts for:

  1. Compound surnames: one bookie may quote a fuller name than another
     ("Daniel Merida Aguilar" vs "Daniel Merida"). Comparing token sets
     with a "smaller name fully contained in the larger" rule (overlap
     coefficient, not Jaccard) handles this without drifting into false
     positives, since it still requires *every* token of the shorter name
     to be present.
  2. Doubles pairs list two players per side, possibly in a different
     order ("A / B" vs "B / A"), so the two sides are paired off rather
     than compared positionally.

Side comparison itself lives in text_normalize.names_match -- see there for
the per-player rules and, importantly, the two guards on them. Re-verified
live across all nine bookies (~1900 events) after PointsBet was added, by
sweeping for fixtures that *nearly* matched but didn't; that sweep found
four mechanical spelling classes the original token rule couldn't bridge
(Betfair truncating runner names mid-word, hyphen/period-separated compound
surnames, the German umlaut's two ASCII conventions, and single-character
transliteration variants) and, more seriously, one false positive it had
already produced -- a women's singles match merged into an unrelated men's
doubles match, on a side comparison built entirely out of single-letter
initials. Fixing all five took the matcher from 3867 to 3982 cross-bookie
links with no legitimate pairing lost. Both directions matter here: an
unmatched fixture costs one price comparison, but a wrongly matched one
puts two different matches' prices on the same row, where the arb detector
will happily read across them.

Matching is done pairwise between every pair of bookies, accepting only
*mutual*-unique pairs (event X's only candidate on bookie Y is event Y,
and vice versa) -- this is what stops a single event on a smaller list
from silently being bound into two different rows when it has multiple
candidates on a larger list (an earlier anchor-based version of this had
exactly that bug, caught by tests/test_matching.py). Pairwise matches are
then merged into per-real-world-match groups with a union-find, so a
match confirmed between bookies A/B and separately between B/C collapses
into one row spanning A/B/C -- this is what lets a third+ bookie plug in
without changing the algorithm.

A time-of-day sanity window guards against a rare surname collision
matching the wrong fixture. Anything left with more than one candidate is
reported ambiguous rather than guessed.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import timedelta
from itertools import combinations

from . import us_teams
from .models import NormalizedEvent
from .text_normalize import name_tokens, names_match, names_match_given_loose, substantive_initials_mask
from .util import UnionFind

TIME_WINDOW = timedelta(hours=18)

# MLB gets its own, much tighter window. Tennis needs the generous 18h
# default because order-of-play and rain delays can shift a match's actual
# start by hours in a way no bookie's quoted time predicts. Baseball has no
# such slack -- it's a broadcast-scheduled clock time -- confirmed live: every
# one of 33 real cross-bookie MLB groups (up to 17 bookies each) agreed on
# kickoff to within 5 minutes. The 18h default actively hurts MLB instead:
# a doubleheader (the same two teams playing again ~6-18h later) puts a
# second, same-named candidate inside the window on both sides, so neither
# game's *correct* pairing is unique any more and the mutual-uniqueness rule
# -- correctly -- refuses to guess, silently dropping both from the board.
# Caught live: Kalshi's and Polymarket's July 25 Angels @ Giants doubleheader
# (games 17h50m apart) went unmatched under the 18h window and matched
# instantly once MLB got its own.
#
# AFL and NRL are the same broadcast-scheduled-clock case as MLB (a fixed
# kickoff every bookie agrees on to the minute, no order-of-play slack), so
# they take the same tight window rather than tennis's generous 18h default --
# which would only invite a mismatch between two same-named fixtures a round
# apart (e.g. a team playing on consecutive weekends both sitting on a slow
# bookie's board at once).
_TIME_WINDOW_BY_SPORT: dict[str, timedelta] = {
    "mlb": timedelta(hours=3),
    "afl": timedelta(hours=3),
    "nrl": timedelta(hours=3),
    "nfl": timedelta(hours=3),
    # NBA: broadcast-scheduled tip-offs like the other US leagues. The 3h
    # window matters here beyond tidiness: the NBA schedule has same-opponent
    # back-to-back "mini series" (two games, consecutive nights, same venue),
    # which a wider window would put in reach of each other.
    "nba": timedelta(hours=3),
    # College basketball: no same-pair rematch within days (no NBA-style
    # mini-series), books' tip times agree to the minute (Kalshi/Polymarket
    # checked against ESPN 2026-11-03), so the pro 3h tolerance.
    "ncaab": timedelta(hours=3),
    # College football: the same two schools never meet twice within a week,
    # so a wide window can't merge different games -- and one is needed:
    # Kalshi's KXNCAAFGAME stamps are placeholders for ~30% of games (a fixed
    # 23:00Z for a whole Saturday, or a day early; see bookies/kalshi.py
    # _US_SERIES), which a 3h window would split off as unmatched rows.
    "ncaaf": timedelta(hours=30),
}


def _team_pair(e: NormalizedEvent) -> frozenset[str] | None:
    """Both sides' canonical team codes for a US-league fixture (see
    us_teams), or None if either side doesn't resolve or both resolve to the
    same team."""
    a = us_teams.resolve(e.sport, e.side_a)
    b = us_teams.resolve(e.sport, e.side_b)
    if a is None or b is None or a == b:
        return None
    return frozenset((a, b))


def _sides_match(a: NormalizedEvent, b: NormalizedEvent) -> bool:
    """Both sides of the fixture agree, in either listed order (bookies
    disagree about which player is "home"). See text_normalize.names_match
    for the per-player comparison and the two guards it applies.

    US leagues (us_teams.TEAM_SPORTS) don't use the fuzzy comparison at all:
    both fixtures' sides must resolve to the same pair of canonical team
    codes. Fuzzy token overlap is wrong for a closed list of teams that share
    city tokens ("Los Angeles Clippers"/"Los Angeles Lakers")."""
    if a.sport in us_teams.TEAM_SPORTS:
        pa = _team_pair(a)
        return pa is not None and pa == _team_pair(b)
    forward = names_match(a.side_a, b.side_a) and names_match(a.side_b, b.side_b)
    reverse = names_match(a.side_a, b.side_b) and names_match(a.side_b, b.side_a)
    return forward or reverse


def _corroborated_sides(a: NormalizedEvent, b: NormalizedEvent) -> bool:
    """Whether `a` and `b` are the same fixture under the looser given-name
    rule -- one side a full strict match, the OTHER differing only in a given
    name (nickname or transliteration) atop an exact surname.

    This never fires unless `_sides_match` already failed (it's strictly more
    permissive), and it is used ONLY by the group-merge second pass
    (_merge_corroborated_groups), never in the main strict pairwise scan --
    keeping a looser candidate from ever making a genuine strict pair
    ambiguous. Its safety rests on the strict side: if that side is really the
    same player and the two events fall in the same time window, the opponent
    must be the same fixture too, because one player can't be in two matches at
    once. That is what lets the other side be compared loosely enough to bridge
    Alex/Alejandro Hernandez, Siddhant/Siddanth Banthia, Abedallah/Abdullah
    Shelbayh and Caty/Catherine McNally (all live-caught 2026-07-26 as the same
    fixture split across two Overview rows) without merging two different
    players who merely share a surname -- for that to happen those different
    players would have to face the identical opponent at the identical time."""
    if a.sport in us_teams.TEAM_SPORTS:
        return False  # resolved team codes already decided it; no loose pass
    for x2, y2 in ((b.side_a, b.side_b), (b.side_b, b.side_a)):
        x_strict = names_match(a.side_a, x2)
        y_strict = names_match(a.side_b, y2)
        x_ok = x_strict or names_match_given_loose(a.side_a, x2)
        y_ok = y_strict or names_match_given_loose(a.side_b, y2)
        if x_ok and y_ok and (x_strict or y_strict):
            return True
    return False


WINDOW_SECONDS = TIME_WINDOW.total_seconds()


def match_key(event: NormalizedEvent) -> str:
    """Identity for a real-world match, independent of bookie/id. Used as the
    UI row key and to track open detail tabs across poll cycles (each poll
    re-runs matching from scratch).

    This freshly-derived key is only stable across cycles once `stabilize_keys`
    has carried it forward by event-id continuity -- on its own it can drift
    for the same real match as group composition changes (see that function).
    The coordinator (web/datastore.py) runs it on every recompute; anything
    computing keys outside that path gets the raw, drift-prone value.

    Prefixed with event.sport as defense-in-depth: match_events already
    partitions by sport before it ever compares two events (see below), so a
    tennis player and an MLB team can never actually reach _sides_match
    together, but keying the two sports' matches into the same namespace
    here too would still let a same-name collision (e.g. a surname that's
    also a team nickname) overwrite one match's cached detail-tab state with
    the other's if the sport prefix weren't part of the identity."""
    if event.sport in us_teams.TEAM_SPORTS and (pair := _team_pair(event)) is not None:
        return f"{event.sport}|" + "|".join(sorted(pair))
    tokens = name_tokens(event.side_a) | name_tokens(event.side_b)
    return f"{event.sport}|" + "|".join(sorted(tokens))


@dataclass
class MatchedEvent:
    key: str
    events: dict[str, NormalizedEvent] = field(default_factory=dict)  # bookie -> event

    @property
    def bookies(self) -> frozenset[str]:
        return frozenset(self.events)


# How close two of ONE book's listings must start to be the same fixture listed
# twice (see _collapse_same_book_duplicates). Far tighter than any sport's
# cross-book window on purpose: the duplicates seen live carry the identical
# start time, while the one legitimate same-pairing-twice case -- an MLB
# doubleheader -- is hours apart and must stay two games.
_SAME_BOOK_DUPLICATE_SECONDS = 15 * 60


def _collapse_same_book_duplicates(ordered: list[NormalizedEvent]) -> list[NormalizedEvent]:
    """Drop all but one of a single book's listings of the same fixture.

    Caught live 2026-10-15: PointsBet listed three Catania Challenger matches
    twice each, under two competitions ("ATP Catania Challenger" and "ATP
    Challenger Catania, Italy Men Singles"), as separate event ids with their
    own (slightly different) prices. Each copy is a valid candidate for every
    other book's event, so the mutual-uniqueness rule in _pairwise_matches
    -- correctly, from where it stands -- refused BOTH pairings, and PointsBet
    silently fell off the matched row into two orphan single-book rows, its
    prices never reaching the arb scan. Keeping one copy per fixture restores
    the unique pairing. Which copy is kept is the smallest event_id, purely so
    the choice (and with it the row's PointsBet cell and its props) is stable
    from one poll to the next.

    `ordered` must be sorted by start_time. Two of a book's events are the
    same fixture when their sides match (either order, via _sides_match) and
    they start within _SAME_BOOK_DUPLICATE_SECONDS of each other."""
    keep = [True] * len(ordered)
    stamps = [e.start_time.timestamp() for e in ordered]
    for i, ei in enumerate(ordered):
        if not keep[i]:
            continue
        j = i + 1
        while j < len(ordered) and stamps[j] - stamps[i] <= _SAME_BOOK_DUPLICATE_SECONDS:
            ej = ordered[j]
            if keep[j] and _sides_match(ei, ej):
                if ej.event_id < ei.event_id:
                    keep[i] = False
                    break  # j survives, and collapses any later copies in its own turn
                keep[j] = False
            j += 1
    if all(keep):
        return ordered
    return [e for e, k in zip(ordered, keep) if k]


def _pairwise_matches(
    events_a: list[NormalizedEvent],
    ts_a: list[float],
    events_b: list[NormalizedEvent],
    ts_b: list[float],
    window_seconds: float = WINDOW_SECONDS,
) -> tuple[list[tuple[NormalizedEvent, NormalizedEvent]], list[NormalizedEvent], list[NormalizedEvent]]:
    """Mutual-unique matches between two bookies' event lists.

    A pair is only accepted if each event is the *other's sole* candidate.
    Any event involved in more than one candidate pairing is reported
    ambiguous instead.

    `events_a`/`events_b` must be sorted ascending by start_time, with
    `ts_a`/`ts_b` the matching POSIX-second timestamps. Because a candidate
    pair must fall inside TIME_WINDOW, we sweep a sliding window over the
    sorted B list rather than comparing every A against every B -- the vast
    majority of cross-bookie pairs are hours or days apart and were never
    candidates. This keeps the expensive `_sides_match` (name tokenization
    + bipartite overlap) off pairs that the time gate would reject anyway.
    """
    n_b = len(events_b)
    candidate_pairs = []
    # Cheap exact pre-filter (see text_normalize.substantive_initials_mask):
    # a pair whose sides share no substantive first letter in either
    # orientation can't pass _sides_match, so it never reaches it. Inside
    # tennis's 18h window that's ~95% of candidates.
    masks_b = [(substantive_initials_mask(e.side_a), substantive_initials_mask(e.side_b)) for e in events_b]
    # The initials pre-filter is a tennis-name heuristic; team names are
    # compared by resolved code instead (and "NY" vs "Knicks" share no initial).
    team_sport = bool(events_a) and events_a[0].sport in us_teams.TEAM_SPORTS
    if team_sport:
        # Team sports match on the exact resolved code pair (_sides_match), so
        # index B by that pair instead of sweeping every in-window event: a
        # college slate is hundreds of games inside one window, and the sweep
        # was O(n^2) _sides_match calls per book pair. Same candidates, same
        # window test, same mutual-uniqueness pass below.
        by_pair: dict[frozenset[str], list[int]] = {}
        for j, eb in enumerate(events_b):
            if (pair := _team_pair(eb)) is not None:
                by_pair.setdefault(pair, []).append(j)
        for ea, ta in zip(events_a, ts_a):
            pair = _team_pair(ea)
            if pair is None:
                continue
            for j in by_pair.get(pair, ()):
                if abs(ts_b[j] - ta) <= window_seconds:
                    candidate_pairs.append((ea, events_b[j]))
    lo = hi = 0  # both advance monotonically as ta increases (A is sorted)
    for ea, ta in ([] if team_sport else zip(events_a, ts_a)):
        while lo < n_b and ts_b[lo] < ta - window_seconds:
            lo += 1
        if hi < lo:
            hi = lo
        while hi < n_b and ts_b[hi] <= ta + window_seconds:
            hi += 1
        ma_a = substantive_initials_mask(ea.side_a)
        ma_b = substantive_initials_mask(ea.side_b)
        for j in range(lo, hi):
            mb_a, mb_b = masks_b[j]
            if not team_sport and not ((ma_a & mb_a and ma_b & mb_b) or (ma_a & mb_b and ma_b & mb_a)):
                continue
            eb = events_b[j]
            if _sides_match(ea, eb):
                candidate_pairs.append((ea, eb))
    count_a = Counter(id(ea) for ea, _ in candidate_pairs)
    count_b = Counter(id(eb) for _, eb in candidate_pairs)

    matches = []
    ambiguous_a, ambiguous_b = [], []
    seen_a, seen_b = set(), set()
    for ea, eb in candidate_pairs:
        if count_a[id(ea)] == 1 and count_b[id(eb)] == 1:
            matches.append((ea, eb))
            continue
        if count_a[id(ea)] > 1 and id(ea) not in seen_a:
            ambiguous_a.append(ea)
            seen_a.add(id(ea))
        if count_b[id(eb)] > 1 and id(eb) not in seen_b:
            ambiguous_b.append(eb)
            seen_b.add(id(eb))
    return matches, ambiguous_a, ambiguous_b


def match_events(
    events_by_bookie: dict[str, list[NormalizedEvent]],
) -> tuple[list[MatchedEvent], dict[str, list[NormalizedEvent]]]:
    """Match the same real-world event across every pair of bookies, then
    merge into per-match groups. Returns (matched, ambiguous); matched
    includes events that didn't match anything (a group of size 1) --
    callers comparing bookies should filter to `len(group.bookies) >= 2`.

    Partitions by event.sport first and matches each sport's events
    entirely independently (own UnionFind, own candidate-pair search) --
    this is what makes a tennis fixture and an MLB fixture unable to ever
    reach _sides_match against each other, no matter how their name tokens
    might overlap. Cheap (a sport's slate is already disjoint from another's
    real-world matches) and it's the same "wrongly matched is worse than
    unmatched" principle the rest of this module is built around, just
    applied one level up before names are ever compared."""
    sports = sorted({event.sport for events in events_by_bookie.values() for event in events})
    matched: list[MatchedEvent] = []
    ambiguous: dict[str, list[NormalizedEvent]] = {b: [] for b in events_by_bookie}
    for sport in sports:
        by_sport = {
            bookie: [e for e in events if e.sport == sport]
            for bookie, events in events_by_bookie.items()
        }
        window_seconds = _TIME_WINDOW_BY_SPORT.get(sport, TIME_WINDOW).total_seconds()
        sport_matched, sport_ambiguous = _match_events_one_sport(by_sport, window_seconds, cache_scope=sport)
        matched.extend(sport_matched)
        for bookie, events in sport_ambiguous.items():
            ambiguous[bookie].extend(events)
    return matched, ambiguous


# Structural memo for the pairwise scan -- see _match_events_one_sport.
# (scope, bookie_a, bookie_b, window) -> (structure_a, structure_b, result as
# event ids). One entry per bookie pair per sport, so it's bounded by design.
_PAIR_CACHE: dict[tuple, tuple] = {}
# (scope, bookie) -> (structure before collapse, surviving event ids).
_COLLAPSE_CACHE: dict[tuple, tuple] = {}


def _structure(events: list[NormalizedEvent]) -> tuple:
    """Everything the pairing reads off a book's events -- ids, names and
    start times, never prices. Two lists with equal structures pair
    identically, whatever their odds."""
    return tuple((e.event_id, e.side_a, e.side_b, e.start_time) for e in events)


def _match_events_one_sport(
    events_by_bookie: dict[str, list[NormalizedEvent]],
    window_seconds: float = WINDOW_SECONDS,
    cache_scope: str | None = None,
) -> tuple[list[MatchedEvent], dict[str, list[NormalizedEvent]]]:
    """match_events' actual matching logic, run against events already
    known to be all the same sport (see match_events, which partitions
    before calling this).

    With a `cache_scope` (match_events passes the sport), each bookie pair's
    _pairwise_matches result is memoized on the two books' _structure and
    reused while neither book's fixture list has changed. The coordinator
    re-matches on EVERY poll that moves a price, but prices are all that move
    on almost every poll -- and pairing never reads a price. Caught live
    2026-10-15: a full tennis board re-ran all 120 bookie pairs (~1.5s even
    after the initials pre-filter, ~6s before) every couple of seconds, pinning
    the coordinator and starving request threads of the GIL. Now an odds-only
    refresh reuses every pair, and a real board change re-pairs only the 15
    pairs touching that one book. Union-find, grouping and the corroborated
    merge still run fresh each call on the CURRENT event objects, so the
    returned groups always carry this cycle's prices."""
    bookies = list(events_by_bookie)
    uf: UnionFind[tuple[str, str]] = UnionFind()

    def node(bookie: str, event: NormalizedEvent) -> tuple[str, str]:
        return (bookie, event.event_id)

    # Sort each bookie's events by start time once, alongside float
    # timestamps, so the O(bookies^2) pairwise scan below neither re-sorts
    # nor re-derives them (each bookie takes part in every other bookie's
    # pairing). The sliding window in _pairwise_matches relies on this order.
    sorted_events: dict[str, list[NormalizedEvent]] = {}
    timestamps: dict[str, list[float]] = {}
    structures: dict[str, tuple] = {}
    by_id: dict[str, dict[str, NormalizedEvent]] = {}
    for bookie, events in events_by_bookie.items():
        ordered = sorted(events, key=lambda e: e.start_time)
        raw_structure = _structure(ordered)
        cached = _COLLAPSE_CACHE.get((cache_scope, bookie)) if cache_scope is not None else None
        if cached is not None and cached[0] == raw_structure:
            keep_ids = cached[1]
            if len(keep_ids) != len(ordered):
                ordered = [e for e in ordered if e.event_id in keep_ids]
        else:
            collapsed = _collapse_same_book_duplicates(ordered)
            if cache_scope is not None:
                _COLLAPSE_CACHE[(cache_scope, bookie)] = (raw_structure, frozenset(e.event_id for e in collapsed))
            ordered = collapsed
        if len(ordered) != len(events):
            events_by_bookie = {**events_by_bookie, bookie: ordered}
        sorted_events[bookie] = ordered
        timestamps[bookie] = [e.start_time.timestamp() for e in ordered]
        structures[bookie] = _structure(ordered) if len(ordered) != len(raw_structure) else raw_structure
        by_id[bookie] = {e.event_id: e for e in ordered}

    ambiguous: dict[str, list[NormalizedEvent]] = {b: [] for b in bookies}
    ambiguous_seen: dict[str, set[str]] = {b: set() for b in bookies}

    for bookie_a, bookie_b in combinations(bookies, 2):
        cache_key = (cache_scope, bookie_a, bookie_b, window_seconds)
        cached = _PAIR_CACHE.get(cache_key) if cache_scope is not None else None
        if (
            cached is not None
            and cached[0] == structures[bookie_a]
            and cached[1] == structures[bookie_b]
        ):
            ids_a, ids_b = by_id[bookie_a], by_id[bookie_b]
            pairs = [(ids_a[x], ids_b[y]) for x, y in cached[2]]
            amb_a = [ids_a[x] for x in cached[3]]
            amb_b = [ids_b[y] for y in cached[4]]
        else:
            pairs, amb_a, amb_b = _pairwise_matches(
                sorted_events[bookie_a], timestamps[bookie_a], sorted_events[bookie_b], timestamps[bookie_b],
                window_seconds,
            )
            if cache_scope is not None:
                _PAIR_CACHE[cache_key] = (
                    structures[bookie_a],
                    structures[bookie_b],
                    tuple((x.event_id, y.event_id) for x, y in pairs),
                    tuple(x.event_id for x in amb_a),
                    tuple(y.event_id for y in amb_b),
                )
        for event_a, event_b in pairs:
            uf.union(node(bookie_a, event_a), node(bookie_b, event_b))
        for bookie, events in ((bookie_a, amb_a), (bookie_b, amb_b)):
            for event in events:
                if event.event_id not in ambiguous_seen[bookie]:
                    ambiguous[bookie].append(event)
                    ambiguous_seen[bookie].add(event.event_id)

    groups: dict[tuple[str, str], MatchedEvent] = {}
    for bookie, events in events_by_bookie.items():
        for event in events:
            root = uf.find(node(bookie, event))
            group = groups.setdefault(root, MatchedEvent(key=match_key(event)))
            group.events[bookie] = event

    merged = _merge_corroborated_groups(list(groups.values()), window_seconds)
    return merged, ambiguous


def _group_time_span(group: MatchedEvent) -> tuple[float, float]:
    """(earliest, latest) POSIX-second start time across a group's events --
    a group is one real match so these are essentially equal, but bookies do
    quote a match's start a little differently, so the merge below tests real
    event-pair time gaps rather than a single representative time."""
    ts = [e.start_time.timestamp() for e in group.events.values()]
    return min(ts), max(ts)


def _groups_corroborated(gi: MatchedEvent, gj: MatchedEvent, window_seconds: float) -> bool:
    """Whether two whole groups are the same fixture under `_corroborated_sides`
    -- any event of one within the time window of, and corroborating, any event
    of the other. `gi`/`gj` are assumed to share no bookie (the caller gates on
    that -- two groups that both carry a price from the same book can't be one
    match)."""
    for ei in gi.events.values():
        ti = ei.start_time.timestamp()
        for ej in gj.events.values():
            if abs(ti - ej.start_time.timestamp()) <= window_seconds and _corroborated_sides(ei, ej):
                return True
    return False


def _merge_corroborated_groups(
    groups: list[MatchedEvent], window_seconds: float
) -> list[MatchedEvent]:
    """Second pass over the strict groups: merge two whole groups that are the
    same fixture split apart by a given-name spelling difference the strict
    pass couldn't bridge (Alex/Alejandro Hernandez, Siddhant/Siddanth Banthia,
    Abedallah/Abdullah Shelbayh, Caty/Catherine McNally -- all live-caught
    2026-07-26 as one match sitting on two Overview rows with disjoint books).

    Deliberately a post-process on the already-formed groups, not a loosening
    of the strict pairwise scan: it can only ever *union* groups, so it can't
    make a genuine strict pair ambiguous or otherwise weaken strict matching.
    Two groups merge only when ALL of these hold, mirroring the strict pass's
    "wrongly matched is worse than unmatched" caution:

      * they share no bookie (else merging would put two prices from one book
        on the same match),
      * some event of each falls within the sport's time window of the other
        AND `_corroborated_sides` accepts them (one side strict, the other a
        given-name near-miss on an exact surname),
      * the pairing is mutually unique -- each group's ONLY corroborated
        partner is the other. A group with two candidate partners is left
        untouched (it isn't guessed), exactly as `_pairwise_matches` refuses a
        non-unique candidate.

    Mutual uniqueness keeps this to clean 1:1 merges; a 3-way split (rare, and
    none seen live) would need two independent 1:1 confirmations to fully
    collapse, which is the conservative behaviour we want."""
    n = len(groups)
    if n < 2:
        return groups

    spans = {i: _group_time_span(groups[i]) for i in range(n)}
    # Inverted index: a corroborated merge needs one side to strict-match AND
    # the other to share an exact surname, so the two groups always share
    # several name tokens (Mejia/Hernandez, Banthia/Compagnucci, Damm/Shelbayh,
    # Wang/McNally all overlap on >=2). Two unrelated fixtures share none. So
    # only group pairs that co-occur in some token's bucket are ever run
    # through the (comparatively costly) name corroboration -- this is what
    # keeps the second pass off the O(groups^2) all-pairs scan the generous
    # 18h tennis window barely prunes on its own.
    group_tokens: list[frozenset[str]] = []
    token_index: dict[str, list[int]] = defaultdict(list)
    for i, group in enumerate(groups):
        tokens: set[str] = set()
        for event in group.events.values():
            tokens |= name_tokens(event.side_a)
            tokens |= name_tokens(event.side_b)
        group_tokens.append(frozenset(tokens))
        for token in tokens:
            token_index[token].append(i)

    candidates: dict[int, set[int]] = defaultdict(set)
    checked: set[tuple[int, int]] = set()
    for i in range(n):
        i_lo, i_hi = spans[i]
        neighbours: set[int] = set()
        for token in group_tokens[i]:
            neighbours.update(token_index[token])
        neighbours.discard(i)
        for j in neighbours:
            pair = (i, j) if i < j else (j, i)
            if pair in checked:
                continue
            checked.add(pair)
            j_lo, j_hi = spans[j]
            if j_lo > i_hi + window_seconds or i_lo > j_hi + window_seconds:
                continue
            if groups[i].bookies & groups[j].bookies:
                continue
            if _groups_corroborated(groups[i], groups[j], window_seconds):
                candidates[i].add(j)
                candidates[j].add(i)

    if not candidates:
        return groups

    uf: UnionFind[int] = UnionFind()
    for i in range(n):
        uf.find(i)
    for i, partners in candidates.items():
        if len(partners) == 1:
            (j,) = tuple(partners)
            if candidates.get(j) == {i}:
                uf.union(i, j)

    root_to_subgroups: dict[int, list[MatchedEvent]] = defaultdict(list)
    for i in range(n):
        root_to_subgroups[uf.find(i)].append(groups[i])

    out: list[MatchedEvent] = []
    for subgroups in root_to_subgroups.values():
        if len(subgroups) == 1:
            out.append(subgroups[0])
            continue
        # Keep the dominant spelling's key (the sub-group with the most books,
        # then the lexicographically smallest key) so a merged match's row key
        # is stable across poll cycles and tracks open detail tabs.
        primary = min(subgroups, key=lambda g: (-len(g.events), g.key))
        combined = MatchedEvent(key=primary.key)
        for g in subgroups:
            combined.events.update(g.events)
        out.append(combined)
    return out


def match_events_only(
    events_by_bookie: dict[str, list[NormalizedEvent]],
) -> list[MatchedEvent]:
    """`match_events`' grouping without the ambiguous list -- the entry point
    the coordinator (web/datastore.py) calls, which discards the ambiguous
    events. Returning only `matched` avoids carrying the ambiguous list back.
    Module-level and taking only picklable arguments (NormalizedEvents are
    frozen dataclasses of primitives + datetime) so it can be dispatched to a
    worker process by reference if matching ever needs to move off the calling
    thread."""
    matched, _ambiguous = match_events(events_by_bookie)
    return matched


def stabilize_keys(
    matched: list[MatchedEvent],
    prev_key_by_node: dict[tuple[str, str], str],
) -> dict[tuple[str, str], str]:
    """Rewrite each group's key to the one it carried last cycle, so a match's
    identity survives composition churn. Mutates `group.key` in place and
    returns the (bookie, event_id) -> key map for the next cycle to feed back.

    `match_key` re-derives a group's key every cycle from a single
    representative event's name tokens. Two facts make that freshly-derived
    key change for the SAME real match between polls:

      * `names_match` deliberately tolerates spelling/token differences the key
        does NOT collapse -- accents, truncation, initials, transliteration --
        so two bookies correctly grouped as one fixture can carry DIFFERENT
        token bags (`name_tokens` of "Daniel Merida" vs "Daniel Merida
        Aguilar", "CJ" vs "C.J.", umlaut variants, ...).
      * which event is the representative depends on live group composition:
        the first bookie present in `_match_events_one_sport`'s setdefault, or
        the largest subgroup in `_merge_corroborated_groups`. As books join or
        leave a match (near start time, or as bulk/poll/scan fetches land at
        different cadences and flip which subgroup is largest), the
        representative flips to a differently-spelled event and the key string
        changes.

    A changed key orphans any open detail tab keyed on the old string -- the
    web UI's "This match is no longer on the board." even though it plainly is
    (group_for is a dict lookup on the key). The docstrings on `match_key` and
    the DataStore coordinator both assert the key stays stable per real match;
    on its own it does not, and this is what actually enforces it.

    Fix: carry keys forward by event-id continuity. A node is (bookie,
    event_id). A group inherits the prior key most of its nodes agree on; a
    brand-new group (no node seen before) keeps its freshly-derived key. So
    long as at least one node persists between consecutive cycles -- and a
    whole match's books never all change event_id at once -- the key never
    drifts. On a collision (a group split, or two groups claiming one prior
    key) the group with more bookies keeps the inherited key and the other
    reverts to its fresh key: the same "richer group wins" tie-break the
    coordinator's by_key map already applies to same-key groups.
    """
    fresh_key = {id(g): g.key for g in matched}
    # Each group's preferred inherited key: the prior key its nodes most agree
    # on (ties broken by smallest key string, purely for determinism).
    preferred: dict[int, str] = {}
    for g in matched:
        votes: Counter[str] = Counter()
        for bookie, ev in g.events.items():
            prior = prev_key_by_node.get((bookie, ev.event_id))
            if prior is not None:
                votes[prior] += 1
        if votes:
            preferred[id(g)] = min(votes.items(), key=lambda kv: (-kv[1], kv[0]))[0]

    # Resolve collisions: at most one group may keep any given inherited key.
    claimants: dict[str, list[MatchedEvent]] = defaultdict(list)
    for g in matched:
        if id(g) in preferred:
            claimants[preferred[id(g)]].append(g)
    assigned: dict[int, str] = {}
    for key, groups in claimants.items():
        winner = min(groups, key=lambda g: (-len(g.events), fresh_key[id(g)]))
        assigned[id(winner)] = key

    for g in matched:
        # Loser of a contested inherited key (and every brand-new group) falls
        # back to its fresh key; any residual same-string collision between two
        # fresh keys is left for the coordinator's by_key more-bookies rule.
        g.key = assigned.get(id(g), fresh_key[id(g)])

    new_map: dict[tuple[str, str], str] = {}
    for g in matched:
        for bookie, ev in g.events.items():
            new_map[(bookie, ev.event_id)] = g.key
    return new_map

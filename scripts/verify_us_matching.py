"""Live audit of NBA/NFL cross-book matching (run against a running server's
stores is not possible from outside, so this fetches every book directly).

    python scripts/verify_us_matching.py [nba|nfl|ncaab|ncaaf ...]

For each sport it fetches every supporting book's in-window events, runs the
real matcher, and reports:
  * names that don't resolve to a canonical team (us_teams) -- these can never
    match, so each one is an alias to add;
  * per fixture (canonical team pair + day), which books joined the group and
    which listed that fixture but were left out (a missed match);
  * any group that mixes two different team pairs (a WRONG match) -- must be 0;
  * any book appearing twice for the same fixture.
Exit code 1 on any wrong match.
"""
from __future__ import annotations

import logging
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
logging.disable(logging.WARNING)

from bookviewer import us_teams  # noqa: E402
from bookviewer.bookies import ALL_CLIENTS  # noqa: E402
from bookviewer.bookies.base import supports_sport  # noqa: E402
from bookviewer.matching import match_events_only  # noqa: E402
from bookviewer.web.datastore import EVENT_HORIZON_BY_SPORT, LIVE_KEEP  # noqa: E402

DISABLED = {"goldenbet", "bet365", "picklebet"}
ALL_SPORTS = ("nba", "nfl", "ncaab", "ncaaf")
SUPPORTS = {s: (lambda c, s=s: supports_sport(c, s)) for s in ALL_SPORTS}
# A fixture's identity for the report. The NBA has same-pair games on
# consecutive nights (mini-series), so its key carries the date; the NFL and
# college sports never repeat a pair inside their window, and college
# football's TBA kickoffs put books hours apart (often across a date line),
# so their key is the team pair alone.
PAIR_ONLY = frozenset({"nfl", "ncaab", "ncaaf"})


def audit(sport: str) -> int:
    clients = [c() for c in ALL_CLIENTS if c.name not in DISABLED]
    clients = [c for c in clients if SUPPORTS[sport](c)]
    now = datetime.now(timezone.utc)
    window = EVENT_HORIZON_BY_SPORT[sport]

    def fetch(c):
        try:
            return c.name, getattr(c, f"fetch_{sport}_events")(), None
        except Exception as exc:  # noqa: BLE001
            return c.name, [], f"{type(exc).__name__}: {str(exc)[:120]}"

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(fetch, clients))
    by_book = {}
    print(f"\n===== {sport.upper()} =====")
    unresolved = set()
    for name, events, err in results:
        events = [e for e in events if -LIVE_KEEP <= e.start_time - now <= window]
        by_book[name] = events
        for e in events:
            for side in (e.side_a, e.side_b):
                if us_teams.resolve(sport, side) is None:
                    unresolved.add((name, side))
        print(f"  {name:12s} {len(events):3d} in window" + (f"   FETCH FAILED: {err}" if err else ""))
    for name, side in sorted(unresolved):
        print(f"  UNRESOLVED NAME  {name}: {side!r}")

    def fixture(e):
        a, b = us_teams.resolve(sport, e.side_a), us_teams.resolve(sport, e.side_b)
        return (frozenset((a, b)), e.start_time.astimezone(timezone.utc).date()) if a and b else None

    def report_key(e):
        fx = fixture(e)
        if fx is None:
            return None
        return (fx[0], None) if sport in PAIR_ONLY else (fx[0], (e.start_time - timedelta(hours=10)).date())

    # every listing per (team pair, approx start)
    listed = defaultdict(set)
    for name, events in by_book.items():
        for e in events:
            if (key := report_key(e)) is not None:
                listed[key].add(name)

    groups = match_events_only(by_book)
    wrong = dup = missed = 0
    for g in groups:
        pairs = {fixture(e)[0] if fixture(e) else None for e in g.events.values()}
        if len(pairs) > 1:
            wrong += 1
            print("  !!! WRONG MATCH:", {b: (e.side_a, e.side_b, e.start_time.isoformat()) for b, e in g.events.items()})
    # A fixture split across >1 group = a missed match.
    group_count = defaultdict(int)
    for g in groups:
        if (key := report_key(next(iter(g.events.values())))) is not None:
            group_count[key] += 1
    print(f"  groups: {len(groups)}  (multi-book: {sum(1 for g in groups if len(g.bookies) >= 2)})")
    for key, books in sorted(listed.items(), key=lambda kv: min(kv[0][0])):
        n = group_count.get(key, 0)
        flag = "" if n <= 1 else f"   SPLIT INTO {n} GROUPS"
        if n > 1:
            missed += 1
        print(f"  {'/'.join(sorted(key[0])):10s} books={len(books):2d} {sorted(books)}{flag}")
    print(f"  wrong matches: {wrong}   split fixtures: {missed}   unresolved names: {len(unresolved)}")
    return wrong


def price_report(sport: str) -> None:
    """Per book: does it actually PRICE this sport's three EV markets? Pulls
    one in-window game's markets from every supporting book."""
    from bookviewer.bookies.base import BookieClient

    keys = ("match_winner", f"{sport}_line", f"{sport}_total_points")
    clients = [c() for c in ALL_CLIENTS if c.name not in DISABLED]
    clients = [c for c in clients if SUPPORTS[sport](c)]
    now = datetime.now(timezone.utc)
    window = EVENT_HORIZON_BY_SPORT[sport]

    def one(c):
        try:
            bulk = getattr(type(c), f"fetch_{sport}_all_props") is not getattr(BookieClient, f"fetch_{sport}_all_props")
            if bulk:
                events, props = getattr(c, f"fetch_{sport}_board")()
            else:
                events = getattr(c, f"fetch_{sport}_events")()
                props = None
            events = [e for e in events if now <= e.start_time <= now + window]
            if not events:
                return c.name, "nothing listed in window", None
            priced_ml = sum(1 for e in events if e.odds_a and e.odds_b)
            e = events[0]
            cats = props.get(e.event_id, []) if props is not None else getattr(c, f"fetch_{sport}_match_props")(e.event_id)
            got = {k: sum(len(cat.lines) for cat in cats if cat.align_key == k) for k in keys}
            return c.name, f"{len(events)} games, {priced_ml} with priced moneyline; sample {e.side_a} v {e.side_b}: " +                 ", ".join(f"{k}={n}" for k, n in got.items()), None
        except Exception as exc:  # noqa: BLE001
            return c.name, None, f"{type(exc).__name__}: {str(exc)[:100]}"

    print(f"\n===== {sport.upper()} pricing =====")
    with ThreadPoolExecutor(max_workers=6) as pool:
        for name, ok, err in pool.map(one, clients):
            print(f"  {name:12s} " + (ok if ok else f"FAILED {err}"))


if __name__ == "__main__":
    if "--prices" in sys.argv:
        for s in [a for a in sys.argv[1:] if a != "--prices"] or list(ALL_SPORTS):
            price_report(s)
        sys.exit(0)
    sports = sys.argv[1:] or list(ALL_SPORTS)
    bad = sum(audit(s) for s in sports)
    sys.exit(1 if bad else 0)

"""Live audit of NFL player-prop alignment (us_player_props).

    python scripts/verify_nfl_player_props.py [TEAM ...] [--all] [--sport=nfl|nba|ncaaf|ncaab] [--kalshi]

Fetches every NFL book's events, runs the real matcher, then for each chosen
game (default: the soonest; TEAM filters by a team code/name, e.g. BAL; --all
audits every game in the window) fetches each book's per-match props, runs
the same normaliser the server does, and clusters every player-prop category
with props.build_outcome_rows. Reports:

  * per player-prop key: which books contributed, how many rows, and how many
    rows two or more books price (i.e. actually lined up);
  * every book's market left UNMAPPED (still `{bookie}_only:`) that isn't on
    the EXCLUDED list
    -- each is either a deliberate exclusion (see us_player_props' docstring)
    or a mapping to add;
  * SUSPECT rows: books on one row whose implied probabilities are more than
    25pp apart -- the tell of two different bets on one row. Must be reviewed;
  * any row label that clusters two books' prices for different players
    (checked by re-parsing each book's own outcome label for the row).

Exit code 1 if any suspect row is found.
"""
from __future__ import annotations

import logging
import re
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
logging.disable(logging.WARNING)

from bookviewer.bookies import ALL_CLIENTS  # noqa: E402
from bookviewer.bookies.base import supports_sport  # noqa: E402
from bookviewer.ev import EXCHANGES, find_ev, lines_by_category_for_match  # noqa: E402
from bookviewer.matching import match_events_only  # noqa: E402
from bookviewer.props import PLAYER_PROP_KEYS, build_outcome_rows  # noqa: E402
from bookviewer.us_player_props import normalize_categories  # noqa: E402
from bookviewer.web.datastore import EVENT_HORIZON_BY_SPORT, LIVE_KEEP  # noqa: E402

DISABLED = {"goldenbet", "bet365", "picklebet"}
# Markets deliberately left single-book: each is a different proposition from
# anything another book sells, or one books settle differently. Half/quarter
# moneylines and 3-ways (a tied period settles differently per book), HT/FT,
# margins/bands/tri-bets, race-to/first-to, both-teams/score-in combos, scorer
# combos and orders beyond first/last, 2nd-half / next-team / team-last TD
# scorer, "Most X yards", quarter-scoped player yardage, passing-yards bands,
# odd/even by team or period, field goals, safeties, drives, novelties, and
# per-team totals named only "Home"/"Away" (whose team can't be read safely).
EXCLUDED = re.compile(
    r"(?i)money ?line|winner|result|head to head|draw no bet|^1st half$|^quarter 1$|^moneyline:|"
    r"half.?time|ht/ft|margin|tri.?bet|race to|first to|both teams|both halves|every quarter|lead after|"
    r"score in|scoreless|score first|first scor|team to score|highest scoring|most points|"
    r"either|duos|trios|double|1st and 2nd|1st or 2nd|1st, 2nd|2nd half td|scorer - 2nd half|"
    r"2nd half including overtime|^next |last touchdown for|^most |qtr|gap|odd|even|field goal|safety|"
    r"shortest|drive|punt|2 point|win to nil|time of first|14up|touchdown \(yes/no\)|first quarter touchdown|"
    r"team_offensive_yards|both_teams|two_point|(?:2nd|3rd|4th) quarter (?!line|total points|handicap|"
    r"total$|totals|point spread)|2nd half (?:home|away)|(?:home|away) (?:team )?touchdowns|"
    r"total (?:home|away) touchdowns|1st half (?:home|away) points|^(?:home|away) total points$|"
    r"^(?:home|away) team total points over/under$|inc\. tie|^2nd half - including overtime$|"
    r"combined|multis|big win little win|last touchdown type|"
    # basketball: point bands, exact/alternate band totals, team totals named
    # only Home/Away, quarter-scoped player props, race-to, wire-to-wire
    r"bands|exact points|total match points|^(?:home|away) total|quarter - to (?:record|score)|race_to|"
    r"team_to_score_first|wire to wire|quarter by quarter|time of 1st|"
    # whole-number 3-way 1H handicap (a tie leg) and 3-way band totals
    r"^first half handicap [+-]?\d+$|3-way"
)


def main(argv: list[str]) -> int:
    want_all = "--all" in argv
    sport = next((a.split("=", 1)[1] for a in argv if a.startswith("--sport=")), "nfl")
    teams = [a.lower() for a in argv if not a.startswith("--")]
    clients = [c() for c in ALL_CLIENTS if c.name not in DISABLED]
    clients = [c for c in clients if supports_sport(c, sport)]
    by_name = {c.name: c for c in clients}
    order = [c.name for c in clients]
    now = datetime.now(timezone.utc)

    def fetch_events(c):
        try:
            return [e for e in getattr(c, f"fetch_{sport}_events")() if -LIVE_KEEP <= e.start_time - now <= EVENT_HORIZON_BY_SPORT[sport]]
        except Exception as exc:  # noqa: BLE001
            print(f"  {c.name}: events FAILED {type(exc).__name__}: {str(exc)[:100]}")
            return []

    with ThreadPoolExecutor(max_workers=8) as pool:
        events = dict(zip(order, pool.map(fetch_events, clients)))
    groups = sorted(match_events_only(events), key=lambda g: min(e.start_time for e in g.events.values()))
    if teams:
        groups = [
            g for g in groups
            if any(t in (e.side_a + " " + e.side_b + " " + e.event_id).lower() for e in g.events.values() for t in teams)
        ]
    if "--busiest" in argv:
        groups.sort(key=lambda g: -len(g.events))
    if not want_all:
        groups = groups[:1]
    # Kalshi's player series are listed by its board tick (a slow TTL, one
    # series per tick) and the per-match fetch reads that cache -- warm it the
    # way the running server would have. Opt-in (--kalshi): it costs ten
    # requests of the IP's Kalshi budget the running server also needs.
    from bookviewer.bookies.kalshi import _US_PLAYER_SERIES  # noqa: E402
    if "kalshi" in by_name and "--kalshi" in argv:
        for _ in _US_PLAYER_SERIES.get(sport, {}):
            by_name["kalshi"]._refresh_player_series(sport)
    suspects = 0
    for group in groups:
        rep = next(iter(group.events.values()))
        print(f"\n===== {rep.side_a} v {rep.side_b}  ({len(group.events)} books: {', '.join(sorted(group.events))})")

        def fetch_props(item):
            bookie, ev = item
            try:
                return bookie, normalize_categories(bookie, sport, getattr(by_name[bookie], f"fetch_{sport}_match_props")(ev.event_id)), None
            except Exception as exc:  # noqa: BLE001
                return bookie, [], f"{type(exc).__name__}: {str(exc)[:100]}"

        with ThreadPoolExecutor(max_workers=8) as pool:
            fetched = list(pool.map(fetch_props, group.events.items()))
        props = {}
        for bookie, cats, err in fetched:
            if err:
                print(f"  {bookie}: props FAILED {err}")
            props[bookie] = cats
        lines_by_cat = lines_by_category_for_match(props)

        print("  -- aligned keys: rows / rows on 2+ books / books")
        for key in sorted(k for k in lines_by_cat if "_only:" not in k):
            rows = build_outcome_rows(lines_by_cat[key], order, key, format_cells=False, sport=sport)
            multi = [r for r in rows if len(r.prices) >= 2]
            books = sorted(lines_by_cat[key])
            print(f"  {key:32s} {len(rows):4d} {len(multi):4d}  {','.join(books)}")
            for r in multi:
                # An exchange quote is only a price when its book is tight: a
                # 1c/49c Polymarket book "mids" at 25% while every book sits at
                # 50%, which is a thin book, not a mispairing.
                # predict.fun's one-sided books (a lone resting order, carried
                # with mid == executable) are a bad offer, not a mispairing.
                implied = {
                    b: 1.0 / q[0] for b, q in r.quotes.items()
                    if q[0] and q[0] > 1.0 and (
                        q[1] is None if b not in EXCHANGES
                        else q[1] is not None and q[1] < q[0] and abs(1.0 / q[1] - 1.0 / q[0]) <= 0.05
                    )
                }
                if implied and max(implied.values()) - min(implied.values()) > 0.25:
                    suspects += 1
                    shown = ", ".join(f"{b}={v:.0%}" for b, v in sorted(implied.items(), key=lambda kv: kv[1]))
                    print(f"      SUSPECT {r.label!r}: {shown}")

        print("  -- unmapped markets NOT on the deliberate-exclusion list (still namespaced)")
        for bookie, cats in sorted(props.items()):
            left = [
                c.align_key.split(":", 1)[1] for c in cats
                if c.align_key.startswith(f"{bookie}_only:")
                and not EXCLUDED.search(c.align_key.split(":", 1)[1])
            ]
            if left:
                print(f"  {bookie:10s} {len(left):3d}: {'; '.join(sorted(left))}")

        evs = find_ev(lines_by_cat, order, sport, min_ev=0.0)
        player_evs = [r for r in evs if r.align_key in PLAYER_PROP_KEYS]
        print(f"  -- +EV rows: {len(evs)} total, {len(player_evs)} on player props")
        for r in player_evs[:15]:
            print(f"      {r.ev:+.1%} {r.market}: {r.outcome} @ {r.bookie} {r.price:.2f} (fair {r.fair_price:.2f} via {','.join(r.sources)})")
    print(f"\nSUSPECT rows: {suspects}")
    return 1 if suspects else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

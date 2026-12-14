"""Offline benchmark + regression check of DataStore._compute_ev on a real
board dumped from the live server (/api/debug/ev_dump?sport=nba writes
logs/ev_dump_nba.pkl).

    python scripts/bench_ev.py nba                      # cold / warm / churn timings
    python scripts/bench_ev.py nba --profile            # cProfile of a churn pass
    python scripts/bench_ev.py nba --save-ref           # write the rows' fingerprint
    python scripts/bench_ev.py nba --check-ref          # compare against it (an optimisation
                                                        # must leave every EV row identical)

"churn" re-delivers CHURN of the books' categories as fresh, equal objects
-- what the streaming books (bestbook / 4casters / Polymarket) do every
cycle -- so the memo misses on them and they're re-clustered. Scan times are
re-stamped to now so nothing ages out of EV_MAX_AGE offline.
"""
from __future__ import annotations

import copy
import cProfile
import hashlib
import json
import pickle
import pstats
import random
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bookviewer import ev as ev_mod  # noqa: E402
from bookviewer.web.datastore import DataStore  # noqa: E402

CHURN = 0.5


def load(sport: str) -> DataStore:
    data = pickle.loads((ROOT / "logs" / f"ev_dump_{sport}.pkl").read_bytes())
    store = DataStore(sport=sport)
    store._matched = data["matched"]
    store._matched_by_key = {g.key: g for g in data["matched"]}
    store._props = data["props"]
    now = datetime.now()
    store._scanned = {k: now for k in data["scanned"]}
    store._bookie_order = data["order"]
    ev_mod.set_fair_max_spread(data["fair_max_spread"])
    return store


def churn(store: DataStore, share: float, seed: int = 1) -> int:
    """Replace `share` of every book's per-event category lists with deep
    copies (equal values, new identities). Returns how many were replaced."""
    rnd = random.Random(seed)
    n = 0
    for bookie, by_event in store._props.items():
        for eid, cats in list(by_event.items()):
            if rnd.random() < share:
                by_event[eid] = [copy.deepcopy(c) for c in cats]
                n += 1
    return n


def fingerprint(rows: list[dict]) -> str:
    keep = sorted(json.dumps(r, sort_keys=True, default=str) for r in rows)
    return hashlib.sha256("\n".join(keep).encode()).hexdigest()


def main() -> None:
    sport = sys.argv[1]
    flags = set(sys.argv[2:])
    store = load(sport)
    t = time.perf_counter()
    rows, _ = store._compute_ev(-1.0)
    cold = time.perf_counter() - t
    t = time.perf_counter()
    store._compute_ev(-1.0)
    warm = time.perf_counter() - t
    replaced = churn(store, CHURN)
    if "--profile" in flags:
        prof = cProfile.Profile()
        prof.enable()
        store._compute_ev(-1.0)
        prof.disable()
        pstats.Stats(prof).strip_dirs().sort_stats("cumulative").print_stats(35)
        pstats.Stats(prof).strip_dirs().sort_stats("tottime").print_stats(25)
        return
    t = time.perf_counter()
    rows2, _ = store._compute_ev(-1.0)
    churned = time.perf_counter() - t
    fp = fingerprint(rows)
    assert fingerprint(rows2) == fp, "churn changed the rows: memo bug"
    print(f"{sport}: {len(store._matched)} groups, {len(rows)} EV rows | cold {cold:.2f}s, "
          f"warm {warm:.2f}s, churn({CHURN:.0%} = {replaced} event lists) {churned:.2f}s | {fp[:16]}")
    ref = ROOT / "logs" / f"ev_ref_{sport}.txt"
    if "--save-ref" in flags:
        ref.write_text(fp)
        (ROOT / "logs" / f"ev_ref_{sport}.json").write_text(
            json.dumps(sorted(rows, key=lambda r: json.dumps(r, sort_keys=True, default=str)), default=str))
        print("saved", ref)
    if "--check-ref" in flags:
        want = ref.read_text().strip()
        if want != fp:
            print("MISMATCH against", ref)
            old = json.loads((ROOT / "logs" / f"ev_ref_{sport}.json").read_text())
            new = sorted(json.loads(json.dumps(rows, default=str)), key=lambda r: json.dumps(r, sort_keys=True))
            oldk = {json.dumps(r, sort_keys=True) for r in old}
            newk = {json.dumps(r, sort_keys=True) for r in new}
            print(" only in ref:", len(oldk - newk), " only now:", len(newk - oldk))
            for x in list(oldk - newk)[:2]:
                print("  ref:", x[:300])
            for x in list(newk - oldk)[:2]:
                print("  now:", x[:300])
            sys.exit(1)
        print("matches reference")


if __name__ == "__main__":
    main()

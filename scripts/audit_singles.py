"""One-off diagnostic: fetch fresh events from every bookie, run the real
matcher, and for every resulting singleton (matched to nobody) look for
plausible near-misses on other bookies that a bug might have failed to pair.

Not part of the app; safe to delete after use. Read-only network calls only
(fetch_tennis_events), same as what the pollers already do every cycle.
"""
from __future__ import annotations

import sys
import traceback
from datetime import timedelta

from bookviewer.bookies import ALL_CLIENTS
from bookviewer.matching import match_events
from bookviewer.text_normalize import name_tokens, token_overlap
from bookviewer.models import NormalizedEvent

WIDE_WINDOW = timedelta(hours=48)  # wider than the matcher's own 18h, to catch time-gate misses


def fetch_all() -> dict[str, list[NormalizedEvent]]:
    events_by_bookie: dict[str, list[NormalizedEvent]] = {}
    for cls in ALL_CLIENTS:
        client = cls()
        try:
            events = client.fetch_tennis_events()
        except Exception as exc:
            print(f"  [{client.name}] FETCH FAILED: {exc}", file=sys.stderr)
            traceback.print_exc(file=sys.stderr)
            events = []
        events_by_bookie[client.name] = events
        print(f"  [{client.name}] {len(events)} events")
    return events_by_bookie


def overlap_score(ev: NormalizedEvent, other: NormalizedEvent) -> float:
    fwd = min(
        token_overlap(name_tokens(ev.side_a), name_tokens(other.side_a)),
        token_overlap(name_tokens(ev.side_b), name_tokens(other.side_b)),
    )
    rev = min(
        token_overlap(name_tokens(ev.side_a), name_tokens(other.side_b)),
        token_overlap(name_tokens(ev.side_b), name_tokens(other.side_a)),
    )
    return max(fwd, rev)


def main() -> None:
    print("Fetching fresh events from every bookie...")
    events_by_bookie = fetch_all()

    total = sum(len(v) for v in events_by_bookie.values())
    print(f"\nTotal events across all bookies: {total}\n")

    matched, ambiguous = match_events(events_by_bookie)
    singles = [g for g in matched if len(g.bookies) < 2]
    multi = [g for g in matched if len(g.bookies) >= 2]
    print(f"Matched groups: {len(matched)}  ({len(multi)} multi-bookie, {len(singles)} single-bookie)")

    ambiguous_ids: dict[str, set[str]] = {b: {e.event_id for e in evs} for b, evs in ambiguous.items()}
    total_ambiguous = sum(len(v) for v in ambiguous_ids.values())
    print(f"Ambiguous events (had >1 candidate, excluded from any pairing): {total_ambiguous}\n")

    print("=" * 100)
    flagged_ambiguous = []
    flagged_near_miss = []
    clean_alone = []

    for g in sorted(singles, key=lambda g: next(iter(g.events.values())).start_time):
        bookie, ev = next(iter(g.events.items()))
        is_ambiguous = ev.event_id in ambiguous_ids.get(bookie, set())

        # Search every OTHER bookie's events within a widened time window for
        # anything with meaningful name overlap that names_match rejected.
        candidates = []
        for other_bookie, other_events in events_by_bookie.items():
            if other_bookie == bookie:
                continue
            for other_ev in other_events:
                if abs((other_ev.start_time - ev.start_time)) > WIDE_WINDOW:
                    continue
                score = overlap_score(ev, other_ev)
                if score <= 0:
                    continue
                candidates.append((score, other_bookie, other_ev))
        candidates.sort(key=lambda t: -t[0])

        entry = (bookie, ev, is_ambiguous, candidates[:5])
        if is_ambiguous:
            flagged_ambiguous.append(entry)
        elif candidates and candidates[0][0] >= 0.5:
            flagged_near_miss.append(entry)
        else:
            clean_alone.append(entry)

    def show(entry):
        bookie, ev, is_ambiguous, candidates = entry
        tag = "AMBIGUOUS" if is_ambiguous else ("NEAR-MISS" if candidates and candidates[0][0] >= 0.5 else "alone")
        print(f"[{tag}] {bookie}: '{ev.side_a}' v '{ev.side_b}'  ({ev.competition})  {ev.start_time}")
        for score, ob, oev in candidates:
            marker = "->" if score >= 0.5 else "  "
            print(f"    {marker} {score:.2f} {ob}: '{oev.side_a}' v '{oev.side_b}'  ({oev.competition})  {oev.start_time}")

    print(f"\n### {len(flagged_ambiguous)} SINGLES THAT WERE AMBIGUOUS (multiple candidates, needs a human look) ###\n")
    for e in flagged_ambiguous:
        show(e)
        print()

    print(f"\n### {len(flagged_near_miss)} SINGLES WITH A STRONG NAME-OVERLAP NEAR-MISS (possible matcher bug) ###\n")
    for e in flagged_near_miss:
        show(e)
        print()

    print(f"\n### {len(clean_alone)} SINGLES WITH NO PLAUSIBLE CANDIDATE ANYWHERE (genuinely alone) ###\n")
    for e in clean_alone:
        bookie, ev, _, candidates = e
        best = f" (best other-bookie overlap: {candidates[0][0]:.2f} vs {candidates[0][1]})" if candidates else " (no other bookie has anything nearby in time)"
        print(f"  {bookie}: '{ev.side_a}' v '{ev.side_b}'  ({ev.competition})  {ev.start_time}{best}")


if __name__ == "__main__":
    main()

"""Read-only coverage/freshness/depth audit of a running native Go backend.

No bookmaker requests or database scans. Zero errors validates structural
invariants only; absent markets and unknown depth are reported, never inferred.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sys
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.verify_go_matching import audit as matching_audit

SPORTS = ('nba', 'nfl', 'ncaab', 'ncaaf')


def timestamp(value):
    if not value or value.startswith('0001-'):
        return None
    return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()


def quantiles(values):
    values = sorted(values)
    if not values:
        return None
    return {name: round(values[math.ceil((len(values)-1)*p)], 3)
            for name, p in [('p50', .5), ('p95', .95), ('max', 1)]}


def audit(markets, health, now=None, max_age=300):
    now = datetime.now(timezone.utc).timestamp() if now is None else now
    identity = matching_audit(markets)
    errors = list(identity['errors'])
    groups = defaultdict(lambda: {'fixtures': set(), 'markets': Counter(), 'ages': [],
                                 'source_ages': [], 'depth_ages': [], 'legs': 0,
                                 'depth_known': 0, 'depth_unknown': 0, 'refs': 0,
                                 'delayed_legs': 0, 'one_sided': 0})
    for m in markets:
        f = m['fixture']; sport = f['sport']; key = m['key']
        start = timestamp(f['start'])
        if sport not in SPORTS or f.get('live') or not start or not now-5 < start <= now+86405:
            errors.append(f"Outside supported pre-match horizon: {m['id']}")
        for venue, q in m['quotes'].items():
            tag = f"{venue}/{sport}/{m['id']}"
            g = groups[(venue, sport)]; g['fixtures'].add(f['id']); g['markets'][key] += 1
            observed = timestamp(q.get('observed'))
            if observed is None or not -5 <= now-observed <= max_age+5:
                errors.append(f"Stale/future quote: {tag}")
            else:
                g['ages'].append(max(0, now-observed))
            line = q.get('line')
            if q.get('subject', '') != m.get('subject', '') or line != m.get('line'):
                errors.append(f"Mismatched pairing identity: {tag}")
            if key != 'match_winner' and not key.startswith(sport+'_'):
                errors.append(f"Wrong sport market: {tag}")
            if 'moneyline' in key or (sport == 'ncaab' and '_q1_' in key):
                errors.append(f"Unsupported period semantics: {tag}")
            if '_player_' in key and not q.get('subject'):
                errors.append(f"Missing player identity: {tag}")
            if q.get('ev_eligible') and line is not None and abs(abs(line-round(line))-.5) > 1e-8:
                errors.append(f"Push line enabled for EV: {tag}")
            priced = 0
            for leg in q['legs']:
                odds = leg['odds']
                if odds == 0:
                    continue
                priced += 1; g['legs'] += 1
                if not math.isfinite(odds) or odds <= 1:
                    errors.append(f"Invalid odds: {tag}")
                g['refs'] += bool(leg.get('ref')); g['delayed_legs'] += bool(leg.get('delayed'))
                source = timestamp(leg.get('source_at'))
                if source:
                    g['source_ages'].append(max(0, now-source))
                    if source > now+5:
                        errors.append(f"Future source time: {tag}")
                levels = leg.get('levels') or []
                limit = leg.get('limit')
                known = bool(levels) or limit is not None
                g['depth_known' if known else 'depth_unknown'] += 1
                depth_at = timestamp(leg.get('depth_at'))
                if known:
                    g['depth_ages'].append(max(0, now-(depth_at or observed or now)))
                if levels and abs(levels[0]['odds']-odds) > 1e-4:
                    errors.append(f"Depth top does not match executable odds: {tag}")
                previous = math.inf
                for level in levels:
                    if not math.isfinite(level['stake']) or level['stake'] < 0 or not 1 < level['odds'] <= previous+1e-8:
                        errors.append(f"Invalid dollar depth/order: {tag}")
                    previous = level['odds']
                if limit is not None and (not math.isfinite(limit) or limit < 0):
                    errors.append(f"Invalid stake limit: {tag}")
            g['one_sided'] += priced == 1
    feed_health = {(h['venue'], h['sport']): h for h in health.get('feeds', [])}
    rows = []
    for pair in sorted(set(groups) | set(feed_health)):
        venue, sport = pair; g = groups[pair]; h = feed_health.get(pair, {})
        success = timestamp(h.get('last_success'))
        status = 'available' if g['legs'] else 'empty'
        if not success:
            status = 'not_loaded'
        if h.get('error'):
            status = 'partial_or_failed'
        if success and now-success > max_age:
            status = 'overdue'
        rows.append({'venue': venue, 'sport': sport, 'status': status,
                     'fixtures': len(g['fixtures']), 'markets': dict(sorted(g['markets'].items())),
                     'quote_age_seconds': quantiles(g['ages']),
                     'source_age_seconds': quantiles(g['source_ages']),
                     'depth_age_seconds': quantiles(g['depth_ages']),
                     **{k: g[k] for k in ('legs', 'depth_known', 'depth_unknown', 'refs', 'delayed_legs', 'one_sided')},
                     'sweep_ms': h.get('duration_ms'), 'in_flight': h.get('in_flight', False),
                     'last_success_age_seconds': round(now-success, 3) if success else None,
                     'error': h.get('error')})
    return {'at': datetime.fromtimestamp(now, timezone.utc).isoformat(),
            'sports': identity['sports'], 'errors': errors, 'error_count': len(errors),
            'coverage': rows, 'rest_depth': health.get('rest_depth'),
            'polymarket_stream': health.get('polymarket_stream'),
            'note': 'Empty slates are not proof of unsupported coverage. Unknown depth remains unknown; source times can precede fetch times.'}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--url', default='http://127.0.0.1:4100')
    p.add_argument('--output', type=Path)
    a = p.parse_args()
    def load(route):
        with urlopen(a.url.rstrip('/')+route, timeout=60) as r:
            return json.load(r)
    health = load('/api/health')
    markets = load('/api/markets')
    report = audit(markets, health)
    text = json.dumps(report, indent=2)
    if a.output:
        a.output.write_text(text+'\n', encoding='utf-8')
    print(text)
    return bool(report['error_count'])


if __name__ == '__main__':
    raise SystemExit(main())

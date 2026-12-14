"""Read-only audit of the running Go EPL player board and source coverage."""
import argparse
import collections
import json
import re
from pathlib import Path
from urllib.request import urlopen

parser = argparse.ArgumentParser()
parser.add_argument('--sport', choices=('epl', 'ucl', 'laliga'), default='epl')
parser.add_argument('--url', default='http://127.0.0.1:4100')
args = parser.parse_args()
with urlopen(args.url + '/api/health', timeout=20) as r:
    health = json.load(r)
with urlopen(args.url + '/api/markets?sport=' + args.sport, timeout=120) as r:
    markets = [m for m in json.load(r) if m['key'].startswith(args.sport + '_player_')]
aliases = dict(re.findall(r'"([^"]+)"\s*:\s*"([^"]+)"', (Path(__file__).resolve().parents[1] / 'backend/internal/identity/epl_players.go').read_text(encoding='utf8')))
issues = []
feeds = collections.Counter()
examples = []
for m in markets:
    who = m.get('subject', '')
    if not who or who in aliases:
        issues.append([m['id'], 'unresolved alias', who])
    for venue, q in m['quotes'].items():
        feeds[q.get('feed') or venue] += 1
        if q.get('subject') != who or q.get('line') != m.get('line'):
            issues.append([m['id'], 'identity mismatch', venue])
    if who in {'rayan cherki', 'allan', 'mohammed kudus', 'erling haaland'} and m['key'] == args.sport + '_player_goals' and m.get('line') == .5:
        examples.append(dict(player=who, books=sorted(m['quotes'])))
print(json.dumps(dict(markets=len(markets), matched=sum(len(m['quotes']) > 1 for m in markets), sources=feeds,
    issues=issues, examples=examples, recording=health.get('recording'), recording_error=health.get('recording_error'),
    unavailable=[dict(venue=f['venue'], disabled=f.get('disabled', False), error=f.get('error')) for f in health['feeds'] if f.get('sport') == args.sport and (f.get('disabled') or f.get('error'))]), indent=2))
raise SystemExit(bool(issues))

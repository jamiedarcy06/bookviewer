"""Read-only audit of a running Go backend against the verified Python team
tables, optionally comparing a collector-only process with the main server.
No bookmaker requests, credentials, or old databases are used.
"""
from __future__ import annotations
import argparse
from collections import defaultdict
from datetime import datetime
import json
from pathlib import Path
import sys
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bookviewer.us_teams import resolve

def load(url, sport=None):
    path='/api/markets'+('?sport='+sport if sport else '')
    with urlopen(url.rstrip('/')+path, timeout=60) as response:
        return json.load(response)

def audit(markets, comparison=None):
    fixtures={m['fixture']['id']:m['fixture'] for m in markets}
    reference={m['fixture']['id']:m['fixture'] for m in comparison or ()}
    errors=[];counts=defaultdict(lambda: {'fixtures':0,'markets':0})
    for f in fixtures.values():
        sport=f['sport'];counts[sport]['fixtures']+=1
        for side in ('a','b'):
            if resolve(sport,f['name_'+side])!=f['team_'+side]:
                errors.append(f"Wrong canonical team: {sport} {f['name_'+side]}")
        tolerance=30*3600 if sport=='ncaaf' else 3*3600
        start=datetime.fromisoformat(f['start'].replace('Z','+00:00')).timestamp()
        def same(other):
            return other['sport']==sport and (other['team_a'],other['team_b'])==(f['team_a'],f['team_b']) and abs(datetime.fromisoformat(other['start'].replace('Z','+00:00')).timestamp()-start)<=tolerance
        if sum(same(other) for other in fixtures.values())>1:errors.append(f"Split fixture: {sport} {f['name_a']} v {f['name_b']}")
        paired=sum(same(other) for other in reference.values())
        if comparison is not None:
            key='paired' if paired else 'unpaired'
            counts[sport][key]=counts[sport].get(key,0)+1
        if paired>1:errors.append(f"Ambiguous cross-server fixture: {sport} {f['name_a']} v {f['name_b']}")
    for m in markets:
        counts[m['fixture']['sport']]['markets']+=1
        for venue,q in m['quotes'].items():
            if q['fixture']!=m['fixture']['id']:errors.append(f"Wrong quote fixture: {venue} {m['id']}")
            if q['market']!=m['key']:errors.append(f"Wrong quote market: {venue} {m['id']}")
    return {'sports':dict(counts),'compared':comparison is not None,'wrong_or_split':len(errors),'errors':errors}

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--url',default='http://127.0.0.1:4100');p.add_argument('--compare-url');p.add_argument('--sport',choices=('nba','nfl','ncaab','ncaaf'));a=p.parse_args()
    markets=load(a.url,a.sport)
    report=audit(markets,load(a.compare_url,a.sport) if a.compare_url else None)
    venues=defaultdict(lambda: {'fixtures':set(),'markets':0})
    for m in markets:
        for venue in m['quotes']:
            venues[venue]['fixtures'].add(m['fixture']['id'])
            venues[venue]['markets']+=1
    report['venues']={v:{'fixtures':len(x['fixtures']),'markets':x['markets']} for v,x in sorted(venues.items())}
    print(json.dumps(report,indent=2))
    raise SystemExit(bool(report['wrong_or_split']))

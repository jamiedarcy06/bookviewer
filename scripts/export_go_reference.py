"""Export verified Python reference tables for Go (build time only).

Run from the repo root; --check detects drift without writing. The native
server has no Python runtime dependency. Fair golden cases are fixed test
inputs and intentionally remain pinned independently of future model changes.
"""
from pathlib import Path
import argparse
import json
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from bookviewer import us_teams as teams
from bookviewer import us_player_props as upp
import re
from bookviewer.bookies import polymarket_us as polyus
from bookviewer.bookies.polymarket import _NBA_PLAYER_MARKETS, _NFL_PLAYER_MARKETS
from bookviewer.bookies.novig import PLAYER_TYPES
from bookviewer.bookies.fourcasters import _PROP_STATS
from bookviewer.us_player_props import _KAMBI_BB_STATS, _KAMBI_STATS, _SPORTSBET_STATS, _SPORTSBET_BB_STATS

def au_rules():
    result = {"players": {}, "games": {}, "lookups": {"stat": upp._STAT_WORDS, "bbstat": upp._BB_STAT_WORDS, "bluebb": upp._BLUEBET_BB, "pbbb": {k.lower():v for k,v in upp._POINTSBET_BB.items()}, "tabbb": {k.lower():v for k,v in upp._TAB_BB.items()}}}
    for family, players, games in (("football", upp.BOOK_RULES, upp.GAME_RULES), ("basketball", upp.BASKETBALL_RULES, upp.BASKETBALL_GAME_RULES)):
        for venue in ("betr", "tab", "ladbrokes", "pointsbet"):
            key = venue + ":" + family
            result["players"][key] = [{"pattern": "(?i)"+p.pattern, "key":stat, "mode":mode, "n":n or 0} for p,stat,mode,n in players.get(venue,()) if mode != "scorer"]
            result["games"][key] = [{"pattern":"(?i)"+p.pattern, "key":suffix, "mode":mode} for p,suffix,mode,label in games.get(venue,()) if label is None and mode in ("line","ou","team_ou")]
    return result

def exports():
    identity={}
    for sport in ("nba","nfl"):
        identity[sport]={"lookup":teams._TABLES[sport][0],"nick":teams._TABLES[sport][1],"names":{c:r[0] for c,r in teams.LEAGUES[sport].items()}}
    for sport in ("ncaab","ncaaf"):
        table=teams._college()[sport]
        identity[sport]={"lookup":table.lookup,"squeezed":table.squeezed,"ambiguous":sorted(table.ambiguous),"mascots":{c:r["_mascot"] for c,r in table.teams.items()},"names":{c:r["display"] for c,r in table.teams.items()}}
    return {"backend/internal/feeds/data/au_rules.json":au_rules(), "backend/internal/identity/teams.json":identity,
        "backend/internal/feeds/data/polyus.json":{"basketball":polyus.BASKETBALL_MARKETS,"football":polyus.FOOTBALL_MARKETS,"players":polyus.PLAYER_MARKETS},
        "backend/internal/feeds/data/poly_players.json":{"nba":_NBA_PLAYER_MARKETS,"nfl":_NFL_PLAYER_MARKETS},
        "backend/internal/feeds/data/stats.json":{"novig":PLAYER_TYPES,"kambi_basketball":_KAMBI_BB_STATS,"kambi_football":_KAMBI_STATS,"sportsbet_football":_SPORTSBET_STATS,"sportsbet_basketball":_SPORTSBET_BB_STATS,"fourcasters":_PROP_STATS}}

if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("--check",action="store_true");a=p.parse_args();bad=[];root=Path(__file__).resolve().parents[1]
    for name,data in exports().items():
        path=root/name
        if a.check:
            existing=json.loads(path.read_text(encoding="utf8"))
            if name.endswith("teams.json"):
                for table in existing.values():
                    if "ambiguous" in table:table["ambiguous"].sort()
            if existing!=json.loads(json.dumps(data)):bad.append(name)
        else:
            path.parent.mkdir(parents=True,exist_ok=True);path.write_text(json.dumps(data,separators=(",",":")),encoding="utf8")
    if bad:raise SystemExit("Reference drift: "+", ".join(bad))
    print("Go reference tables match Python" if a.check else "Go reference tables regenerated")

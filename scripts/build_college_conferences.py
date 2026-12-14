"""Regenerate backend/internal/identity/college_conferences.json from ESPN.

    python scripts/build_college_conferences.py

The +EV board's "Power conf" game filter (user's call, 2026-12-01: don't
pick off books on tiny college games -- bet the games recreational money is
on). Power = ACC, Big Ten, Big 12, SEC, plus the Big East for basketball and
Notre Dame (FBS independent) for football. Pac-12 / Mountain West / AAC are
deliberately out.

Codes are the identity table's canonical codes (ESPN abbreviations); every
team is checked against identity's display name for that code, so a code
ESPN reassigns can't silently tag the wrong school. Re-run after conference
realignment (each summer).
"""
from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
TEAMS = ROOT / "backend" / "internal" / "identity" / "teams.json"
OUT = ROOT / "backend" / "internal" / "identity" / "college_conferences.json"
CORE = "https://sports.core.api.espn.com/v2/sports/{path}/seasons/{season}/types/2/groups/{group}/teams"
SITE = "https://site.api.espn.com/apis/site/v2/sports/{path}/teams"

# ESPN group ids (checked live 2026-12-01 by group name).
LEAGUES = {
    "ncaab": ("basketball/leagues/mens-college-basketball",
              {"ACC": 2, "Big East": 4, "Big Ten": 7, "Big 12": 8, "SEC": 23}),
    "ncaaf": ("football/leagues/college-football",
              {"ACC": 1, "Big 12": 4, "Big Ten": 5, "SEC": 8}),
}
# FBS independents that count as power (UConn football does not).
EXTRA = {"ncaaf": {"ND": "Independent"}}


def main() -> None:
    today = date.today()
    seasons = {"ncaab": today.year + 1 if today.month >= 7 else today.year,
               "ncaaf": today.year if today.month >= 3 else today.year - 1}
    names = {s: t["names"] for s, t in json.loads(TEAMS.read_text(encoding="utf-8")).items()}
    out: dict[str, dict[str, str]] = {}
    for sport, (path, groups) in LEAGUES.items():
        site = SITE.format(path=path.replace("/leagues", ""))
        listed = {t["team"]["id"]: t["team"] for t in
                  requests.get(site, params={"limit": 1000}, timeout=30).json()["sports"][0]["leagues"][0]["teams"]}
        teams: dict[str, str] = {}
        for conf, group in groups.items():
            items = requests.get(CORE.format(path=path, season=seasons[sport], group=group),
                                 params={"limit": 100}, timeout=30).json().get("items", [])
            if len(items) < 8:
                raise SystemExit(f"{sport} {conf}: only {len(items)} teams -- not writing")
            for item in items:
                tid = re.search(r"teams/(\d+)", item["$ref"]).group(1)
                t = listed.get(tid) or requests.get(f"{site}/{tid}", timeout=30).json()["team"]
                code = t["abbreviation"]
                if names[sport].get(code) != t["displayName"]:
                    raise SystemExit(f"{sport} {conf}: ESPN {code}={t['displayName']!r} but identity has {names[sport].get(code)!r}")
                teams[code] = conf
        for code, conf in EXTRA.get(sport, {}).items():
            if code not in names[sport]:
                raise SystemExit(f"{sport}: {code} missing from identity")
            teams[code] = conf
        out[sport] = dict(sorted(teams.items()))
        print(sport, len(teams), "power-conference teams")
    OUT.write_text(json.dumps(out, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print("wrote", OUT)


if __name__ == "__main__":
    main()

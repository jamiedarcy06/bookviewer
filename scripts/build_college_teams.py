"""Regenerate bookviewer/data/college_teams.json from ESPN's public team lists.

    python scripts/build_college_teams.py

The college leagues (ncaab = NCAA Division I men's basketball, ncaaf = FBS +
FCS football) are closed lists of a few hundred schools each, so team
identity works like the NBA/NFL: every side resolves to a canonical school
(us_teams), never a fuzzy name comparison. This script only snapshots WHO the
schools are (ESPN team id, school, mascot, ESPN's short forms); every
book-specific spelling lives in us_teams' hand-written alias table, added as
the live audit (scripts/verify_us_matching.py) reports unresolved names.

Re-run when conference realignment adds/removes D1 programs (once a year).
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import requests

OUT = Path(__file__).resolve().parents[1] / "bookviewer" / "data" / "college_teams.json"
SITE = "https://site.api.espn.com/apis/site/v2/sports"
CORE = "https://sports.core.api.espn.com/v2/sports/{path}/seasons/{season}/types/2/groups/{group}/teams"
FBS, FCS, MBB_D1 = 80, 81, 50
MBB_PATH, CFB_PATH = "basketball/mens-college-basketball", "football/college-football"
_PLACEHOLDER = re.compile(r"all-stars|\bstars\b|\btba\b|^team |^national$|^american$", re.I)


def _teams(path: str) -> list[dict]:
    data = requests.get(f"{SITE}/{path}/teams", params={"limit": 1000}, timeout=30).json()
    return [t["team"] for t in data["sports"][0]["leagues"][0]["teams"]]


def _group_ids(path: str, season: int, group: int) -> set[str]:
    league = path.replace("/", "/leagues/", 1)
    data = requests.get(CORE.format(path=league, season=season, group=group), params={"limit": 500}, timeout=30).json()
    return {re.search(r"teams/(\d+)", item["$ref"]).group(1) for item in data.get("items", [])}


def _row(t: dict) -> dict:
    return {
        "id": t["id"],
        "abbr": t.get("abbreviation") or "",
        "school": t.get("location") or "",
        "mascot": t.get("name") or "",
        "display": t.get("displayName") or "",
        "short": t.get("shortDisplayName") or "",
        "nickname": t.get("nickname") or "",
    }


def _roster(path: str, ids: set[str]) -> list[dict]:
    """Every team in `ids`: the site list first, then any it omits (ESPN
    leaves recent D1 arrivals and some reclassifying programs out of it --
    Queens, Lindenwood, Southern Indiana, UT Rio Grande Valley football)
    fetched one by one, all-star/TBA placeholders dropped."""
    rows = [_row(t) for t in _teams(path) if t["id"] in ids]
    for missing in sorted(ids - {r["id"] for r in rows}):
        t = requests.get(f"{SITE}/{path}/teams/{missing}", timeout=30).json().get("team") or {}
        if not t.get("location") or _PLACEHOLDER.search(t.get("displayName") or ""):
            continue
        rows.append(_row(t))
    return rows


def main() -> None:
    from datetime import date

    today = date.today()
    # ESPN files a season under the year it ENDS for basketball (2026-27 =
    # 2027) and the year it's played for football.
    mbb_season = today.year + 1 if today.month >= 7 else today.year
    cfb_season = today.year if today.month >= 3 else today.year - 1
    mbb = _roster(MBB_PATH, _group_ids(MBB_PATH, mbb_season, MBB_D1))
    cfb = _roster(CFB_PATH, _group_ids(CFB_PATH, cfb_season, FBS) | _group_ids(CFB_PATH, cfb_season, FCS))
    if len(mbb) < 340 or len(cfb) < 250:
        raise SystemExit(f"suspiciously short lists (mbb={len(mbb)}, cfb={len(cfb)}) -- not writing")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "source": "ESPN site/core APIs",
        "seasons": {"ncaab": mbb_season, "ncaaf": cfb_season},
        "ncaab": sorted(mbb, key=lambda r: r["display"]),
        "ncaaf": sorted(cfb, key=lambda r: r["display"]),
    }
    OUT.write_text(json.dumps(payload, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {OUT} (ncaab {len(mbb)}, ncaaf {len(cfb)})")


if __name__ == "__main__":
    main()

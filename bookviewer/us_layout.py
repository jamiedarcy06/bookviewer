"""Detail-sheet layout for the US leagues (NBA / NFL / NCAAB / NCAAF).

The sheet's markets are arranged under overarching groups, in the order the
user asked for (2026-11-04):

  Moneyline     full game, then 1st/2nd half, then quarters
  Line          same periods
  Total Points  match total, team totals, half/quarter totals and team totals,
                then touchdown counts and odd/even
  1x2           three-way results, HT/FT, winning margins, tri-bets
  Scores        highest scoring half, first team to score / kick a field goal,
                first scoring play, race-to-N, both-teams-to-score, overtime...
  Scorers       the many-way player lists (first/last TD, first basket, ...)
  one group per PLAYER, holding every stat line of theirs
  Other markets everything not aligned across books (`{bookie}_only:` keys)

Ordering only: nothing here changes what aligns or arbs. A section keeps its
align_key (arb plans, cell removal and fair values all key on it); a player's
section is the slice of that align_key's rows whose subject is the player, so a
section also carries `key`, unique on the sheet, for the collapse toggle.
"""

from __future__ import annotations

import re

from bookviewer.props import PLAYER_DISPLAY_ONLY, PLAYER_PROPS_BY_SPORT
from bookviewer.text_normalize import names_match

US_SPORTS = frozenset({"nfl", "nba", "ncaab", "ncaaf"})

GROUP_MONEYLINE = "Moneyline"
GROUP_LINE = "Line"
GROUP_TOTALS = "Total Points"
GROUP_RESULT = "1x2"
GROUP_SCORES = "Scores"
GROUP_SCORERS = "Scorers"
GROUP_OTHER = "Other markets (not matched across books)"

_PERIODS = ("", "h1_", "h2_", "q1_", "q2_", "q3_", "q4_")

# group -> suffixes (the align_key minus its "{sport}_" prefix), in display order.
# A suffix ending in "_" is a numbered family ("tribet_7"), sorted by its number.
_GROUPS: list[tuple[str, list[str]]] = [
    (
        GROUP_MONEYLINE,
        ["match_winner"]
        + [s for p in _PERIODS[1:] for s in (f"{p}moneyline", f"{p}moneyline_5050")],
    ),
    (GROUP_LINE, [f"{p}line" for p in _PERIODS]),
    (
        GROUP_TOTALS,
        [s for p in _PERIODS for s in (f"{p}total_points", f"{p}team_total_points")]
        + [
            "total_touchdowns", "team_total_touchdowns", "h1_total_touchdowns", "h1_team_total_touchdowns",
            "total_odd_even", "team_total_odd_even", "h1_total_odd_even", "q1_total_odd_even",
        ],
    ),
    (
        GROUP_RESULT,
        ["result_3way"] + [f"{p}result" for p in _PERIODS[1:]]
        + ["half_time_full_time", "winning_margin", "h1_winning_margin", "tribet_", "team_win_both_halves"],
    ),
    (
        GROUP_SCORES,
        [
            "highest_scoring_half", "highest_scoring_quarter", "first_team_to_score", "first_team_field_goal",
            "first_scoring_play", "race_to_", "both_teams_points_",
            "q1_both_teams_score", "q2_both_teams_score", "q3_both_teams_score", "q4_both_teams_score",
            "team_score_every_quarter", "q1_touchdown", "two_point_conversion", "overtime",
        ],
    ),
    (
        GROUP_SCORERS,
        [
            "player_first_td", "player_last_td", "player_team_first_td",
            "first_td_winner_double", "anytime_td_winner_double",
            "player_first_basket", "player_first_team_basket", "player_most_points",
        ],
    ),
]
_GROUP_RANK = {name: i for i, (name, _) in enumerate(_GROUPS)}
_PLAYER_RANK = len(_GROUPS)
_OTHER_RANK = _PLAYER_RANK + 1
_NUMBERED_RE = re.compile(r"^(.*_)(\d+)$")
_OVER_UNDER_TAIL_RE = re.compile(r"\s+(?:over|under)\s+[\d.]+\s*$", re.I)
_NAME_SUFFIXES = frozenset({"jr", "sr", "ii", "iii", "iv", "v"})


def _suffix(sport: str, align_key: str) -> str | None:
    if align_key == "match_winner":
        return "match_winner"
    prefix = f"{sport}_"
    return align_key[len(prefix):] if align_key.startswith(prefix) else None


def classify(sport: str, align_key: str) -> tuple[str, tuple]:
    """(group, sort key) for one market. Player stat keys return group "player"
    (the caller splits them by player); anything unrecognised is GROUP_OTHER."""
    suffix = _suffix(sport, align_key)
    if suffix is None:
        return GROUP_OTHER, (_OTHER_RANK, 0, 0, align_key)
    for name, suffixes in _GROUPS:
        if suffix in suffixes:
            return name, (_GROUP_RANK[name], suffixes.index(suffix), 0, "")
        if match := _NUMBERED_RE.match(suffix):
            if match.group(1) in suffixes:
                return name, (_GROUP_RANK[name], suffixes.index(match.group(1)), int(match.group(2)), "")
    table = list(PLAYER_PROPS_BY_SPORT.get(sport, {}))
    if suffix in table and align_key not in PLAYER_DISPLAY_ONLY:
        return "player", (_PLAYER_RANK, table.index(suffix), 0, "")
    return GROUP_OTHER, (_OTHER_RANK, 0, 0, align_key)


def _spelling_rank(name: str) -> tuple[int, int]:
    """Which book's spelling of a player to show: normal casing first (one book
    sends "REED Austin"), then the fullest ("Patrick Mahomes" over "P. Mahomes")."""
    shouted = sum(1 for w in name.split() if len(w) > 2 and w.isupper() and "/" not in w)
    return (-shouted, len(name))


def _tidy_case(name: str) -> str:
    """'REED Austin' -> 'Reed Austin' when no book spells it normally."""
    return " ".join(w.capitalize() if len(w) > 2 and w.isalpha() and w.isupper() else w for w in name.split())


def _stat_label(label: str) -> str:
    """'1st Half Player Passing Yards' -> '1st Half Passing Yards' (the player's
    own name heads the group)."""
    return re.sub(r"\bPlayer\s+", "", label, count=1).strip() or label


def arrange(sport: str, sections: list[dict]) -> list[dict]:
    """Reorder the detail sheet's sections into the US groups, splitting each
    player-stat section into one section per player. Each section dict carries
    the rendered rows plus `subjects` (row-parallel OutcomeRow.subject); the
    returned sections each gain `group` and a unique `key`, and lose
    `subjects`."""
    ordered: list[tuple[tuple, dict]] = []
    players: list[str] = []  # matching identity: the rows' subjects
    display: list[str] = []  # as the books spell it, longest spelling seen

    def player_index(subject: str, shown: str) -> int:
        hits = [i for i, name in enumerate(players) if names_match(subject, name)]
        exact = [i for i in hits if players[i].lower() == subject.lower()]
        if len(hits) == 1 or exact:
            idx = exact[0] if exact else hits[0]
            if _spelling_rank(shown) > _spelling_rank(display[idx]):
                display[idx] = shown
            return idx
        players.append(subject)
        display.append(shown)
        return len(players) - 1

    player_sections: list[tuple[int, tuple, dict]] = []
    for section in sections:
        subjects = section.pop("subjects", None) or [""] * len(section["rows"])
        group, sort_key = classify(sport, section["align_key"])
        if group != "player":
            label = section["label"]
            ordered.append(((sort_key[0], sort_key[1], sort_key[2], label.lower() if group == GROUP_OTHER else ""),
                            {**section, "group": group, "key": section["align_key"]}))
            continue
        by_player: dict[int, list[dict]] = {}
        for row, subject in zip(section["rows"], subjects):
            subject = subject.strip() or "Unnamed player"
            shown = _OVER_UNDER_TAIL_RE.sub("", row.get("label", "")).strip() or subject
            by_player.setdefault(player_index(subject, shown), []).append(row)
        for idx, rows in by_player.items():
            player_sections.append(
                (idx, sort_key, {
                    **section,
                    "label": _stat_label(section["label"]),
                    "rows": rows,
                    "key": f"{section['align_key']}|{idx}",
                })
            )

    # Players alphabetically by surname, then first name (how a team sheet
    # reads; "Jr."/"III" aren't surnames), team defences ("Baltimore Ravens
    # D/ST") after every player.
    def player_order(idx: int) -> tuple[bool, str, str]:
        name = display[idx]
        parts = [p for p in name.split() if p.lower().strip(".") not in _NAME_SUFFIXES]
        return ("d/st" in name.lower(), parts[-1].lower() if parts else "", name.lower())

    rank = {idx: n for n, idx in enumerate(sorted(range(len(players)), key=player_order))}
    for idx, sort_key, section in player_sections:
        section["group"] = _tidy_case(display[idx])
        section["group_kind"] = "player"
        ordered.append(((_PLAYER_RANK, rank[idx], sort_key[1], ""), section))

    ordered.sort(key=lambda item: item[0])
    return [section for _, section in ordered]

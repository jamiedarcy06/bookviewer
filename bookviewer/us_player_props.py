"""NFL player props: every book's player markets onto one shared vocabulary.

Before this, no player prop lined up across books at all: each book's player
markets fell through to its own `{bookie}_only:` key, so the detail sheet
showed ~1,000 single-book sections per NFL game and ev.py never saw a player
prop. Caught live 2026-11-04 on Jacksonville @ Baltimore.

The vocabulary (props.NFL_PLAYER_PROPS) is one key per stat, every outcome
spelled "{Player} Over 69.5" / "{Player} Under 69.5" -- the (subject, marker,
point) shape props.build_outcome_rows already clusters on, with names compared
by text_normalize.names_match (initials, Jr./III, apostrophes, surname-first
all already handled, mutual-uniqueness guarding ambiguity). Conversions:

  * an "N+" milestone ("Derrick Henry 70+ Rushing Yards", TAB's "70+ Rushing
    Yards" market listing names, Kalshi's "Derrick Henry: 70+") is exactly
    Over N-0.5;
  * anytime / 2+ / 3+ touchdown scorer is Over 0.5 / 1.5 / 2.5 on
    player_touchdowns (rushing + receiving + return TDs, never passing --
    every book's anytime-TD rules say so; passing TDs are player_pass_tds);
  * first / last / a team's first touchdown scorer keep the bare player name
    and are display-only (many-way, each book adds its own no-TD / D/ST / "any
    other" legs -- props.NFL_PLAYER_DISPLAY_ONLY).

Two jobs, in `normalize_categories` (run on every NFL props delivery, see
web/datastore.py::_on_props_ready and web/app.py::_fetch_one_props):

  1. re-key the soft books' `{bookie}_only:` player markets, by the book's own
     market name (BOOK_RULES -- each name copied from that book's live NFL
     board on 2026-11-04, nothing guessed), rewriting each outcome label;
  2. split every player-prop line into ONE LINE PER (player, line value), for
     every book including the exchanges that emit canonical keys themselves
     (pinnacle/kalshi/polymarket/unibet/tabtouch). build_outcome_rows treats a
     PropLine's legs as one mutually-exclusive market; a book's "Anytime TD
     Scorer" arrives as one line of 30 players, which is not a two-way, while
     "Mark Andrews Over 2.5" + "Mark Andrews Under 2.5" is. One-per-player is
     exactly what lets the arb/fair machinery see each Over/Under pair.

Markets deliberately NOT mapped (they stay `{bookie}_only:`): either-player
duos/trios, scorer/winner doubles, 1st-and-2nd TD, 2nd-half scorer, "Most
Passing Yards", passing-yards bands ("151-200"), quarter-scoped yardage.
"""
from __future__ import annotations

import re
from dataclasses import replace

from .props import fast_replace

from .props import (
    BASKETBALL_SPORTS,
    FOOTBALL_SPORTS,
    PLAYER_DISPLAY_ONLY,
    PLAYER_PROP_KEYS,
    PropCategory,
    PropLine,
    PropOutcome,
    label_for,
)

# ---------------------------------------------------------------------------
# names

_TRAILING_PAREN = re.compile(r"\s*\([^)]*\)\s*$")
# Selections that are not a player: team defences, catch-alls, no-score legs.
_NOT_A_PLAYER = re.compile(
    # "^no ... touchdown": Ladbrokes' "No Baltimore Ravens Touchdown Scorer".
    r"(?i)(\bd\s*/\s*st\b|\bdst\b|\bdefen[cs]e\b|\bany ?other\b|\bno (?:touchdown|td)\b|^no\b.*\b(?:touchdown|td)\b|\bfield goal\b)"
)


_DEFENSE_RE = re.compile(r"(?i)^(?P<team>.+?)\s*(?:-\s*)?(?:\bd\s*/\s*st\b|\bdst\b|\bdefen[cs]e\b)\s*$")
_PAREN_RE = re.compile(r"\(([^)]*)\)\s*$")


def defense_label(raw: str, sport: str | None) -> str | None:
    """A team defence / special-teams selection -> "{Full Team Name} D/ST", or
    None. Every book spells it differently -- Ladbrokes "Jaguars Defence
    (Jacksonville Jaguars)", Sportsbet / Betfair "Jacksonville Defense",
    PointsBet "Jacksonville Jaguars D/St" -- and before this each was dropped as
    "not a player", so a defence touchdown never lined up anywhere (caught on
    JAX @ BAL 2026-11-04). The team is resolved through us_teams (the book's
    own parenthesised team first), so it can only ever name a real team."""
    if not sport:
        return None
    from . import us_teams

    text = " ".join((raw or "").replace("\u2019", "'").split())
    paren = _PAREN_RE.search(text)
    body = _PAREN_RE.sub("", text).strip()
    m = _DEFENSE_RE.match(body)
    if not m:
        return None
    for candidate in ((paren.group(1) if paren else None), m.group("team")):
        if candidate and (team := us_teams.resolve(sport, candidate.strip(" -"))):
            return f"{us_teams.full_name(sport, team)} D/ST"
    return None


def clean_player(raw: str, sport: str | None = None) -> str | None:
    """A book's spelling of a player -> a comparable display name, or None for
    a selection that isn't a player at all.

    "Mark Andrews (BAL)" / "Rasheen Ali (Baltimore Ravens)" -> team suffix
    dropped; "Ali, R" / "Thomas Jr., B" (TradieBet) -> "R Ali" / "B Thomas
    Jr."; curly apostrophes straightened. Initials, surname-first capitals
    (TAB's "ABDULLAH Ameer") and Jr. suffixes are left for names_match, which
    already treats them as the same player."""
    if sport and (defense := defense_label(raw, sport)):
        return defense
    text = " ".join((raw or "").replace("’", "'").split())
    text = _TRAILING_PAREN.sub("", text).strip()
    if not text or _NOT_A_PLAYER.search(text):
        return None
    if "," in text:
        last, _, first = text.partition(",")
        text = f"{first.strip()} {last.strip()}".strip()
    return text or None


def ou_label(player: str, marker: str, point: float) -> str:
    return f"{player} {marker.capitalize()} {point:.1f}"


# ---------------------------------------------------------------------------
# outcome-label parsing

_NUM = r"[+-]?\d+(?:\.\d+)?"
_OU_RE = re.compile(rf"^(?P<player>.*?)\s*\b(?P<side>over|ovr|under|und)\b\s*(?P<pt>{_NUM})", re.IGNORECASE)
_NPLUS_RE = re.compile(r"^(?P<player>.*?)\s*\b(?P<n>\d+)\s*\+")
_ANYTIME_RE = re.compile(r"^(?P<player>.*?)\s*\banytime\b", re.IGNORECASE)


_VERB_TAIL = re.compile(r"(?:\s+to (?:score|get|record|make|have)|\s*-)$", re.IGNORECASE)
_DD_TAIL = re.compile(r"\s+to record an? (?:double|triple) double$", re.IGNORECASE)


def _who(raw: str, hint: str | None) -> str | None:
    return _VERB_TAIL.sub("", raw.strip()).strip() or hint


def parse_threshold(label: str, hint: str | None = None, n: int | None = None) -> tuple[str, str, float] | None:
    """One outcome -> (player, "over"/"under", point), or None if it can't be
    read. `hint` is the player when the book only names them in the market
    ("Receptions O/U - Zay Flowers" -> "Over 4.5"); `n` is a threshold the
    market name fixes ("To Have 60+ Receiving Yards" -> a bare player name)."""
    text = " ".join(label.split())
    if m := _OU_RE.match(text):
        player = _who(m.group("player"), hint)
        side = "over" if m.group("side").lower().startswith("o") else "under"
        return (player, side, abs(float(m.group("pt")))) if player else None
    if m := _NPLUS_RE.match(text):
        player = _who(m.group("player"), hint)
        return (player, "over", int(m.group("n")) - 0.5) if player else None
    if m := _ANYTIME_RE.match(text):
        player = _who(m.group("player"), hint)
        return (player, "over", 0.5) if player else None
    if n is not None:
        text = _DD_TAIL.sub("", text).strip()
        return (text or hint, "over", n - 0.5) if (text or hint) else None
    return None


# ---------------------------------------------------------------------------
# per-book rules: (native market name regex, stat suffix, mode, fixed n)
#   mode "line"   outcomes are O/U or N+ (player from the label, or the
#                 regex's (?P<player>) group)
#   mode "named"  outcomes are bare player names, threshold `n` (or the
#                 regex's (?P<n>) group)
#   mode "scorer" outcomes are bare player names of a many-way scorer market

_STAT_WORDS = {
    # ladbrokes / generic "{stat} - {Player}" names
    "interceptions": "player_interceptions",
    "passing attempts": "player_pass_attempts",
    "passing completions": "player_pass_completions",
    "passing yards": "player_pass_yards",
    "touchdown passes": "player_pass_tds",
    "rushing + receiving yards": "player_rush_rec_yards",
    "rushing attempts": "player_rush_attempts",
    "rushing yards": "player_rush_yards",
    "receiving yards": "player_rec_yards",
    "receptions": "player_receptions",
}
_SPORTSBET_STATS = {
    "Receiving Yds": "player_rec_yards",
    "Alt Receiving Yds": "player_rec_yards",
    "Total Receptions": "player_receptions",
    "Alt Receptions": "player_receptions",
    "Rushing Yds": "player_rush_yards",
    "Alt Rushing Yds": "player_rush_yards",
    "Rushing + Receiving Yds": "player_rush_rec_yards",
    "Alt Rushing + Receiving Yds": "player_rush_rec_yards",
    "Rush Attempts": "player_rush_attempts",
    "Pass Attempts": "player_pass_attempts",
    "Pass Completions": "player_pass_completions",
    "Passing Yds": "player_pass_yards",
    "Alt Passing Yds": "player_pass_yards",
    "Passing TDs": "player_pass_tds",
    "Alt Passing TDs": "player_pass_tds",
    "Interception": "player_interceptions",  # O/U 0.5 interceptions thrown
    "Longest Reception": "player_longest_reception",
    "Longest Rush": "player_longest_rush",
    "Passing + Rushing Yds": "player_pass_rush_yards",
    "Longest Pass": "player_longest_pass",
}
# Kambi (Unibet/TABtouch) "...By The Player"/"...by the Player" stat words.
_KAMBI_STATS = {
    "receptions": "receptions",
    "receiving yards": "rec_yards",
    "rushing yards": "rush_yards",
    "rushing & receiving yards": "rush_rec_yards",
    "passing yards": "pass_yards",
    "pass completions": "pass_completions",
    "pass attempts": "pass_attempts",
    "rush attempts": "rush_attempts",
    "rushing attempts": "rush_attempts",
    "interceptions thrown": "interceptions",
    "touchdown passes": "pass_tds",
    "touchdown passes thrown": "pass_tds",
    "touchdown to be scored": "touchdowns",
    "passing & rushing yards": "pass_rush_yards",
    "yards of longest completed pass": "longest_pass",
    "yards of longest reception": "longest_reception",
    "yards of longest rush": "longest_rush",
}
_KAMBI_H1 = {"pass_yards", "pass_tds", "rush_yards", "rec_yards", "receptions"}


def _r(pattern: str) -> re.Pattern:
    return re.compile(pattern)


_COMMON_SCORERS = [
    (_r(r"^(?:1st|First) Touchdown Scorer$"), "player_first_td", "scorer", None),
    (_r(r"^Last Touchdown Scorer$"), "player_last_td", "scorer", None),
]

BOOK_RULES: dict[str, list[tuple[re.Pattern, str, str, int | None]]] = {
    "betright": [
        (_r(r"^Match Player Touchdowns$"), "player_touchdowns", "line", None),
        (_r(r"^First Half Player Touchdowns$"), "player_h1_touchdowns", "line", None),
        (_r(r"^1st Quarter Player Touchdowns$"), "player_q1_touchdowns", "line", None),
        (_r(r"^First Touchdown Scorer$"), "player_first_td", "scorer", None),
        (_r(r"^Match Player Score Last Touchdown$"), "player_last_td", "scorer", None),
        (_r(r"^Match Player Score Particular Touchdown For (?:Away|Home) Team$"), "player_team_first_td", "scorer", None),
        (_r(r"^Player Pass Yards(?: Over Under)?$"), "player_pass_yards", "line", None),
        (_r(r"^Player Receive Yards(?: Over Under)?$"), "player_rec_yards", "line", None),
        (_r(r"^Player Receptions(?: Over Under)?$"), "player_receptions", "line", None),
        (_r(r"^Player Rush Yards(?: Over Under)?$"), "player_rush_yards", "line", None),
        (_r(r"^Match Player Thrown Touchdowns$"), "player_pass_tds", "line", None),
        (_r(r"^Player Passes Completed$"), "player_pass_completions", "line", None),
        (_r(r"^Player Total Passes Attempted$"), "player_pass_attempts", "line", None),
        (_r(r"^Player Passing And Rushing Yards$"), "player_pass_rush_yards", "line", None),
        (_r(r"^Player Receiving And Rushing Yards$"), "player_rush_rec_yards", "line", None),
    ],
    # BetR labels carry the player only once the client re-attaches its
    # GroupByHeader ("Receiving Yards - Brenton Strange"), see betr.py.
    "betr": [
        (_r(r"^Match player touchdowns$"), "player_touchdowns", "line", None),
        (_r(r"^First half player touchdowns$"), "player_h1_touchdowns", "line", None),
        (_r(r"^1st quarter player touchdowns$"), "player_q1_touchdowns", "line", None),
        (_r(r"^Match player score particular touchdown$"), "player_first_td", "scorer", None),
        (_r(r"^Match player score particular touchdown for (?:home|away) team$"), "player_team_first_td", "scorer", None),
        (_r(r"^Match player score last touchdown$"), "player_last_td", "scorer", None),
        (_r(r"^Player pass yards$"), "player_pass_yards", "line", None),
        (_r(r"^Player receive yards$"), "player_rec_yards", "line", None),
        (_r(r"^Player receptions$"), "player_receptions", "line", None),
        (_r(r"^Player rush yards$"), "player_rush_yards", "line", None),
        (_r(r"^Player thrown touchdowns$"), "player_pass_tds", "line", None),
        (_r(r"^Player passes completed$"), "player_pass_completions", "line", None),
        (_r(r"^Player total passes attempted$"), "player_pass_attempts", "line", None),
        (_r(r"^Player receiving and rushing yards$"), "player_rush_rec_yards", "line", None),
        (_r(r"^Player passing and rushing yards$"), "player_pass_rush_yards", "line", None),
    ],
    "crownbet": [
        (_r(r"^first touchdown$"), "player_first_td", "scorer", None),
        # " D. Henry Anytime " / "D. Henry 2+ Touchdowns"
        (_r(r"^touchdowns - (?P<player>.+)$"), "player_touchdowns", "line", None),
    ],
    "pointsbet": [
        (_r(r"^Anytime Touchdown Scorer$"), "player_touchdowns", "named", 1),
        (_r(r"^To Score (?P<n>\d+)\+ Touchdowns$"), "player_touchdowns", "named", None),
        *_COMMON_SCORERS,
        (_r(r"^(?:Away|Home) Team First Touchdown Scorer$"), "player_team_first_td", "scorer", None),
        (_r(r"^(?:Alternate Passing TDs|Quarterback Passing Touchdowns)$"), "player_pass_tds", "line", None),
        (_r(r"^(?:Alternate Receptions|Player Receptions)$"), "player_receptions", "line", None),
        (_r(r"^(?:Quarterback Passing Yards|Quarterback To Get)$"), "player_pass_yards", "line", None),
        (_r(r"^(?:Receiver To Get|Receiving Yards)$"), "player_rec_yards", "line", None),
        (_r(r"^(?:Rusher To Get|Rushing Yards)$"), "player_rush_yards", "line", None),
        (_r(r"^Rushing \+ Receiving Yards$"), "player_rush_rec_yards", "line", None),
    ],
    "tab": [
        (_r(r"^(?P<n>\d+)\+ Receiving Yards$"), "player_rec_yards", "named", None),
        (_r(r"^(?P<n>\d+)\+ Rushing Yards$"), "player_rush_yards", "named", None),
        *_COMMON_SCORERS,
        (_r(r"^To Score a Touchdown$"), "player_touchdowns", "named", 1),
        (_r(r"^To Score (?P<n>\d+)\+ Touchdowns$"), "player_touchdowns", "named", None),
        (_r(r"^(?:Alternate Interceptions|Interceptions O/U)$"), "player_interceptions", "line", None),
        (_r(r"^(?:Alternate Longest Pass Completion|Longest Pass Completion O/U)$"), "player_longest_pass", "line", None),
        (_r(r"^(?:Alternate Passing Yards|Passing Yards O/U)$"), "player_pass_yards", "line", None),
        (_r(r"^(?:Alternate Receptions|Receptions O/U)$"), "player_receptions", "line", None),
        (_r(r"^(?:Alternate Receiving Yards|Receiving Yards O/U)$"), "player_rec_yards", "line", None),
        (_r(r"^(?:Alternate Rushing Yards|Rushing Yards O/U)$"), "player_rush_yards", "line", None),
        (_r(r"^(?:Alternate Rushing \+ Receiving Yards|Rushing \+ Receiving Yards OU)$"), "player_rush_rec_yards", "line", None),
        (_r(r"^(?:Alternate Rushing Attempts|Rushing Attempts O/U)$"), "player_rush_attempts", "line", None),
        (_r(r"^(?:QB Passing Touchdowns|Passing Touchdowns O/U)$"), "player_pass_tds", "line", None),
    ],
    "tradiebet": [
        (_r(r"^Anytime Touchdown Scorer$"), "player_touchdowns", "named", 1),
        *_COMMON_SCORERS,
    ],
    "ladbrokes": [
        (_r(r"^Anytime Touchdown Scorer$"), "player_touchdowns", "named", 1),
        (_r(r"^To Score (?P<n>\d+)\+ TD's$"), "player_touchdowns", "named", None),
        *_COMMON_SCORERS,
        # "1st Baltimore Ravens Touchdown Scorer". Never "1st and 2nd" / "1st or
        # 2nd Touchdown Scorer" (caught live 2026-11-04 on JAX @ BAL: both were
        # landing here, and their "X To Score 1st AND 2nd TD" legs also split
        # Ladbrokes' real team-first rows off every other book's).
        (_r(r"^1st (?!Touchdown\b)(?!(?:and|or) )(?:.+) Touchdown Scorer$"), "player_team_first_td", "scorer", None),
        (_r(r"^To Have (?P<n>\d+)\+ Receiving Yards$"), "player_rec_yards", "named", None),
        (_r(r"^To Have (?P<n>\d+)\+ Rushing Yards$"), "player_rush_yards", "named", None),
        (_r(r"^To Have (?P<n>\d+)\+ Receptions$"), "player_receptions", "named", None),
        # "QB Passing Yards O/U - Trevor Lawrence", "RB Rushing Attempts -
        # Derrick Henry", "Receptions O/U - Zay Flowers" (stat via _STAT_WORDS)
        (_r(r"^(?:QB |RB |WR |TE )?(?P<stat>[A-Za-z +]+?)(?: O/U)? - (?P<player>.+)$"), "", "line", None),
    ],
    "sportsbet": [
        (_r(r"^Any Time Touchdown Scorer$"), "player_touchdowns", "named", 1),
        (_r(r"^To Score (?P<n>\d+)\+ Touchdowns$"), "player_touchdowns", "named", None),
        (_r(r"^Anytime 1st Half TD Scorer$"), "player_h1_touchdowns", "named", 1),
        (_r(r"^Anytime 2nd Half TD Scorer$"), "player_h2_touchdowns", "named", 1),
        *_COMMON_SCORERS,
        (_r(r"^Player To Record a (?P<n>\d+)\+ yard reception$"), "player_longest_reception", "named", None),
        (_r(r"^(?P<player>.+?) - (?P<sbstat>" + "|".join(re.escape(k) for k in _SPORTSBET_STATS) + r")$"), "", "line", None),
    ],
}


# ---------------------------------------------------------------------------
# basketball (NBA; NCAAB books run the same parsers). Names copied from each
# book's live NBA board 2026-11-04 (Pistons v 76ers).

_BB_STAT_WORDS = {
    "points": "player_points",
    "rebounds": "player_rebounds",
    "assists": "player_assists",
    "threes": "player_threes",
    "pra": "player_pra",
    "steals": "player_steals",
    "blocks": "player_blocks",
}
_SPORTSBET_BB_STATS = {
    "Points": "player_points",
    "Rebounds": "player_rebounds",
    "Assists": "player_assists",
    "Made Threes": "player_threes",
    "Pts + Reb + Ast": "player_pra",
    "Pts + Reb": "player_pts_reb",
    "Pts + Ast": "player_pts_ast",
    "Reb + Ast": "player_reb_ast",
    "Steals": "player_steals",
    "Blocks": "player_blocks",
}
_SB_RECORD = {
    "Rebounds": "player_rebounds", "Assists": "player_assists", "Pts + Reb + Ast": "player_pra",
    "Pts + Reb": "player_pts_reb", "Pts + Ast": "player_pts_ast", "Reb + Ast": "player_reb_ast",
    "Steals": "player_steals", "Blocks": "player_blocks",
}
_POINTSBET_BB = {
    "Player Points Over/Under": "player_points", "Alternate Points": "player_points",
    "Player Assists Over/Under": "player_assists", "Alternate Assists": "player_assists",
    "Player Rebounds Over/Under": "player_rebounds", "Alternate Rebounds": "player_rebounds",
    "Player 3-Pointers Made": "player_threes", "Alternate Threes": "player_threes",
    "Player Pts + Rebs + Asts Over/Under": "player_pra", "Alternate Points + Rebounds + Assists": "player_pra",
    "Player Points + Assists Over/Under": "player_pts_ast", "Alternate Points + Assists": "player_pts_ast",
    "Player Points + Rebounds Over/Under": "player_pts_reb", "Alternate Points + Rebounds": "player_pts_reb",
    "Player Assists + Rebounds Over/Under": "player_reb_ast", "Alternate Rebounds + Assists": "player_reb_ast",
    "Player Steals Over/Under": "player_steals", "Player Blocks Over/Under": "player_blocks",
    "Alternate Steals": "player_steals", "Alternate Blocks": "player_blocks",
}
# BetR / BetRight (one platform) NBA, posted later the same day: "John Collins
# 10+" (BetRight), "Ausar Thompson - 10+ Points" / "- Over 10.5" (BetR).
_BLUEBET_BB = {
    "player points": "player_points", "player rebounds": "player_rebounds", "player assists": "player_assists",
    "player three pointers": "player_threes", "player points + assists + rebounds": "player_pra",
    "player points + rebounds": "player_pts_reb", "player points + assists": "player_pts_ast",
    "player assists + rebounds": "player_reb_ast", "player points over under": "player_points",
    "player rebounds over under": "player_rebounds", "player assists over under": "player_assists",
}
_BLUEBET_BB_RULES = [
    (re.compile(r"^(?P<bluebb>" + "|".join(re.escape(k) for k in _BLUEBET_BB) + r")$", re.IGNORECASE), "", "line", None),
    (re.compile(r"^Player Double Double$", re.IGNORECASE), "player_double_double", "named", 1),
    (re.compile(r"^Player Triple Double$", re.IGNORECASE), "player_triple_double", "named", 1),
]
# CrownBet NBA, posted later on 2026-11-04: "points - Cade Cunningham" (N+
# ladder, "Cade Cunningham 20+ Points") and "points over/under - Cade
# Cunningham 24.5" ("Cade Cunningham - Over 24.5").
_CROWNBET_BB = {
    "points": "player_points", "rebounds": "player_rebounds", "assists": "player_assists",
    "threes": "player_threes", "three pointers": "player_threes",
    "points + assists + rebounds": "player_pra", "points + rebounds + assists": "player_pra",
    "points + rebounds": "player_pts_reb", "points + assists": "player_pts_ast",
    "rebounds + assists": "player_reb_ast", "assists + rebounds": "player_reb_ast",
}
_TAB_BB = {
    "Points": "player_points", "Rebounds": "player_rebounds", "Assists": "player_assists",
    "Threes": "player_threes", "PRA": "player_pra", "Points and Rebounds": "player_pts_reb",
    "Points and Assists": "player_pts_ast", "Assists and Rebounds": "player_reb_ast",
    "Steals": "player_steals", "Blocks": "player_blocks",
}
BASKETBALL_RULES: dict[str, list[tuple[re.Pattern, str, str, int | None]]] = {
    "crownbet": [
        (re.compile(r"^(?P<cbbb>" + "|".join(re.escape(k) for k in sorted(_CROWNBET_BB, key=len, reverse=True))
                    + r")(?: over/under)? - (?P<player>.+?)(?: [\d.]+)?$"), "", "line", None),
    ],
    "betr": _BLUEBET_BB_RULES,
    "betright": _BLUEBET_BB_RULES,
    "sportsbet": [
        (_r(r"^To Score (?P<n>\d+)\+ Points$"), "player_points", "named", None),
        (_r(r"^To Record (?P<n>\d+)\+ (?P<sbrec>" + "|".join(re.escape(k) for k in _SB_RECORD) + r")$"), "", "named", None),
        (_r(r"^(?P<n>\d+)\+ Made Threes$"), "player_threes", "named", None),
        (_r(r"^To Record A Double Double$"), "player_double_double", "named", 1),
        (_r(r"^To Record A Triple Double$"), "player_triple_double", "named", 1),
        (_r(r"^First Basket$"), "player_first_basket", "scorer", None),
        (_r(r"^First Team Basket Scorer$"), "player_first_team_basket", "scorer", None),
        (_r(r"^(?P<player>.+?) - (?P<sbbb>" + "|".join(re.escape(k) for k in _SPORTSBET_BB_STATS) + r")$"), "", "line", None),
    ],
    "ladbrokes": [
        (_r(r"^To Score (?P<n>\d+)\+ Points$"), "player_points", "named", None),
        (_r(r"^To Have (?P<n>\d+)\+ Rebounds$"), "player_rebounds", "named", None),
        (_r(r"^To Have (?P<n>\d+)\+ Assists$"), "player_assists", "named", None),
        (_r(r"^To Make (?P<n>\d+)\+ Three Point FG$"), "player_threes", "named", None),
        (_r(r"^Player to have (?P<n>\d+)\+ PRA$"), "player_pra", "named", None),
        # "Player Rebounds O/U - Joel Embiid" (stat via _BB_STAT_WORDS)
        (_r(r"^Player (?P<bbstat>[A-Za-z]+) O/U - (?P<player>.+)$"), "", "line", None),
    ],
    "pointsbet": [
        (_r(r"^(?P<pbbb>" + "|".join(re.escape(k) for k in _POINTSBET_BB) + r")$"), "", "line", None),
        (_r(r"^Player To Record A Double Double$"), "player_double_double", "named", 1),
        (_r(r"^Player To Record A Triple Double$"), "player_triple_double", "named", 1),
        (_r(r"^Player To Score First Basket$"), "player_first_basket", "scorer", None),
        (_r(r"^Player To Score Most Points$"), "player_most_points", "scorer", None),
    ],
    # TAB NBA, seen live on NOP @ MIN 2026-11-06: one market per rung ("15+
    # Points and Assists", shortName "15+PnA"), bare "{Player} (MIN)" outcomes.
    # "Threes" = made threes (shortName "1+ 3s"). No O/U markets on the board.
    "tab": [
        (_r(r"^(?P<n>\d+)\+ (?P<tabbb>" + "|".join(re.escape(k) for k in sorted(_TAB_BB, key=len, reverse=True)) + r")$"),
         "", "named", None),
    ],
}
# Kambi basketball stat words, O/U ("Points scored by the player - Including
# Overtime") and ladder ("12+ Points Scored By The Player - Including Overtime").
_KAMBI_BB_STATS = {
    "points": "points", "points scored": "points", "rebounds": "rebounds", "assists": "assists",
    "3-point field goals made": "threes", "three-point field goals made": "threes",
    "points & rebounds": "pts_reb", "points & assists": "pts_ast", "rebounds & assists": "reb_ast",
    "points, rebounds & assists": "pra", "steals": "steals", "blocks": "blocks",
}


def _kambi_bb_rule(native: str) -> tuple[str, str, int | None] | None:
    low = native.lower()
    if low == "to record a double-double - including overtime":
        return "player_double_double", "dd", None
    if low == "to record a triple-double - including overtime":
        return "player_triple_double", "dd", None
    # Ladder first: the O/U pattern would also swallow "12+ points scored".
    m = re.match(r"^\d+\+ (?P<stat>.+?) by the player - including overtime$", low) or re.match(
        r"^(?:total )?(?P<stat>.+?) by the player - including overtime$", low
    )
    if m and (stat := _KAMBI_BB_STATS.get(m.group("stat"))):
        return f"player_{stat}", "line", None
    return None


def _kambi_rule(native: str) -> tuple[str, str, int | None] | None:
    """Kambi (Unibet/TABtouch) criterion -> (stat suffix, mode, n). The client
    has already prefixed each outcome with its `participant` and turned a
    Yes "N+" rung into "Over N-0.5" (see unibet/tabtouch _build_categories)."""
    if native == "Touchdown Scorer":
        return "player_touchdowns", "line", None
    if native in ("Player to score a Touchdown - First Half", "Player to score a touchdown in the 1st half"):
        return "player_h1_touchdowns", "line", None
    if native == "Player to score a Touchdown - Quarter 1":
        return "player_q1_touchdowns", "line", None
    if m := re.match(r"^Player to score a Touchdown - Quarter ([234])$", native):
        return f"player_q{m.group(1)}_touchdowns", "line", None
    if native == "Player to score a Touchdown - 2nd Half Including Overtime":
        return "player_h2_touchdowns", "line", None
    # "Next Baltimore Ravens Touchdown Scorer. No Touchdown, No Bet (1)" -- pre-
    # game, the next is the team's first (display-only, like every scorer order).
    if re.match(r"^Next .+ Touchdown Scorer\. No Touchdown, No Bet \(1\)$", native):
        return "player_team_first_td", "scorer", None
    if native == "First Touchdown Scorer - Including Overtime":
        return "player_first_td", "scorer", None
    if native == "Last Touchdown Scorer":
        return "player_last_td", "scorer", None
    m = re.match(r"^Total (?P<stat>.+?) by the Player - Including Overtime$", native, re.IGNORECASE) or re.match(
        r"^\d+\+ (?P<stat>.+?) By The Player - Including Overtime$", native, re.IGNORECASE
    )
    if m and (stat := _KAMBI_STATS.get(m.group("stat").lower())):
        return f"player_{stat}", "line", None
    m = re.match(r"^\d+\+ (?P<stat>.+?) By The Player - First Half$", native, re.IGNORECASE)
    if m and (stat := _KAMBI_STATS.get(m.group("stat").lower())) in _KAMBI_H1:
        return f"player_h1_{stat}", "line", None
    return None


def _rule_for(bookie: str, native: str, basketball: bool = False) -> tuple[str, str, int | None, str | None] | None:
    """(stat suffix, mode, n, player hint) for one book's native market name."""
    if bookie in ("unibet", "tabtouch"):
        hit = _kambi_bb_rule(native) if basketball else _kambi_rule(native)
        return (*hit, None) if hit else None
    for pattern, stat, mode, n in (BASKETBALL_RULES if basketball else BOOK_RULES).get(bookie, ()):
        m = pattern.match(native)
        if not m:
            continue
        groups = m.groupdict()
        if groups.get("sbstat"):
            stat = _SPORTSBET_STATS[groups["sbstat"]]
        elif groups.get("sbbb"):
            stat = _SPORTSBET_BB_STATS[groups["sbbb"]]
        elif groups.get("sbrec"):
            stat = _SB_RECORD[groups["sbrec"]]
        elif groups.get("pbbb"):
            stat = _POINTSBET_BB[groups["pbbb"]]
        elif groups.get("tabbb"):
            stat = _TAB_BB[next(k for k in _TAB_BB if k.lower() == groups["tabbb"].lower())]
        elif groups.get("cbbb"):
            stat = _CROWNBET_BB[groups["cbbb"]]
        elif groups.get("bluebb"):
            stat = _BLUEBET_BB[groups["bluebb"].lower()]
        elif "bbstat" in groups:
            stat = _BB_STAT_WORDS.get((groups["bbstat"] or "").strip().lower(), "")
            if not stat:
                continue
        elif "stat" in groups:
            stat = _STAT_WORDS.get((groups["stat"] or "").strip().lower(), "")
            if not stat:
                continue
        if groups.get("n"):
            n = int(groups["n"])
        return stat, mode, n, groups.get("player")
    return None


# ---------------------------------------------------------------------------
# game-level two-ways (props.NFL_GAME_MARKETS): (native regex, key suffix, mode)
#   "ou"       whole-game Over/Under: label -> "Over 4.5"
#   "nplus"    a "... N+" rung of a whole-game count -> "Over N-0.5" (TAB)
#   "team_ou"  one team's Over/Under: label -> "{Team} Over 6.5", the team from
#              the regex's (?P<team>) group, else from the category's own
#              label via (?P<team>) in the rule's 4th element, else the label
#   "line"     a signed handicap, label already "{Team} -3.5" (kept)
# A "{N}" in a pattern is the quarter: 2nd/3rd/4th -> q2/q3/q4.

_Q = r"(?P<q>2nd|3rd|4th)"
_QN = {"2nd": "q2", "3rd": "q3", "4th": "q4"}

GAME_RULES: dict[str, list[tuple[re.Pattern, str, str, re.Pattern | None]]] = {
    "betr": [
        (_r(r"^Total Touchdowns Over/Under$"), "total_touchdowns", "ou", None),
        (_r(r"^1st Half Total Touchdowns Over/Under$"), "h1_total_touchdowns", "ou", None),
        (_r(r"^1st Quarter Totals Over/Under$"), "q1_total_points", "ou", None),
    ],
    "betright": [
        (_r(rf"^{_Q} Quarter Handicap$"), "{q}_line", "line", None),
        (_r(rf"^{_Q} Quarter Totals Over/Under$"), "{q}_total_points", "ou", None),
        # "Baltimore Ravens Total Points Over/Under 14.5" is the category label
        (_r(r"^(?:Home|Away) Team Total Points Over/Under$"), "team_total_points", "team_ou",
         _r(r"^(?P<team>.+?) Total Points Over/Under")),
        (_r(r"^1st Quarter Totals Over/Under$"), "q1_total_points", "ou", None),
        # "First Half Atlanta Falcons Total Points Over/Under 11.5"
        (_r(r"^1st Half (?:Home|Away) Team Totals Over/Under$"), "h1_team_total_points", "team_ou",
         _r(r"^First Half (?P<team>.+?) Total Points Over/Under")),
        # "Atlanta Falcons First Quarter Total Points Over/Under 3.5"
        (_r(r"^1st Quarter (?:Home|Away) Team Totals Over/Under$"), "q1_team_total_points", "team_ou",
         _r(r"^(?P<team>.+?) First Quarter Total Points Over/Under")),
    ],
    "ladbrokes": [
        (_r(r"^Total Touchdowns \(Over/Under\)$"), "total_touchdowns", "ou", None),
        (_r(r"^1st Half Total Touchdowns$"), "h1_total_touchdowns", "ou", None),
        (_r(r"^1st Half (?P<team>.+) Total$"), "h1_team_total_points", "team_ou", None),
        (_r(r"^1st Quarter (?P<team>.+) Total$"), "q1_team_total_points", "team_ou", None),
    ],
    "playup": [
        (_r(r"^1st Half (?P<team>.+) Total Points O/U$"), "h1_team_total_points", "team_ou", None),
        (_r(r"^1st Quarter (?P<team>.+) Total Points O/U$"), "q1_team_total_points", "team_ou", None),
        (_r(rf"^{_Q} Quarter Line$"), "{q}_line", "line", None),
        (_r(rf"^{_Q} Quarter Total Points O/U$"), "{q}_total_points", "ou", None),
    ],
    "pointsbet": [
        (_r(r"^Total Touchdowns Over/Under$"), "total_touchdowns", "ou", None),
        # seen on the college board (NCAAF runs the NFL parser), 2026-11-04
        (_r(rf"^{_Q} Quarter Handicap$"), "{q}_line", "line", None),
        (_r(rf"^{_Q} Quarter Totals Over/Under$"), "{q}_total_points", "ou", None),
        (_r(r"^1st Half Total Touchdowns$"), "h1_total_touchdowns", "ou", None),
        # category label "Baltimore Ravens Total 1st Half"
        (_r(r"^(?:HOMETEAM|AWAYTEAM) Total 1st Half$"), "h1_team_total_points", "team_ou",
         _r(r"^(?P<team>.+?) Total 1st Half$")),
    ],
    "sportsbet": [
        (_r(r"^Total Touchdowns Scored$"), "total_touchdowns", "ou", None),
        (_r(r"^Total Touchdowns 1st Half$"), "h1_total_touchdowns", "ou", None),
        (_r(r"^1st Half Total Touchdowns - (?P<team>.+)$"), "h1_team_total_touchdowns", "team_ou", None),
        (_r(r"^1st Half (?P<team>.+) Total Points$"), "h1_team_total_points", "team_ou", None),
        (_r(rf"^{_Q} Quarter Handicap$"), "{q}_line", "line", None),
        (_r(rf"^{_Q} Quarter Total$"), "{q}_total_points", "ou", None),
        (_r(r"^Second Half Handicap$"), "h2_line", "line", None),
        (_r(r"^Second Half Total$"), "h2_total_points", "ou", None),
        (_r(r"^2nd Half (?P<team>.+) Total Points$"), "h2_team_total_points", "team_ou", None),
    ],
    "tab": [
        (_r(r"^Total Match Touchdowns$"), "total_touchdowns", "nplus", None),
    ],
    "tradiebet": [
        (_r(r"^Total Touchdowns Over/Under \(Including Overtime\)"), "total_touchdowns", "ou", None),
        (_r(rf"^{_Q} Quarter Point Spread [+-]?[\d.]+$"), "{q}_line", "line", None),
        (_r(rf"^{_Q} Quarter Total Points Over/Under [+-]?[\d.]+$"), "{q}_total_points", "ou", None),
        (_r(r"^2nd Half Point Spread \(Including Overtime\)"), "h2_line", "line", None),
        (_r(r"^2nd Half Total Points Over/Under \(Including Overtime\)"), "h2_total_points", "ou", None),
        # Team re-attached by tradiebet.py from the event's home/away names.
        (_r(r"^(?:Home|Away) Team Total Points Over/Under \(Including Overtime\)"), "team_total_points", "team_ou", None),
        (_r(r"^1st Half (?:Home|Away) Team Total Points Over/Under"), "h1_team_total_points", "team_ou", None),
        (_r(r"^1st Quarter (?:Home|Away) Team Total Points Over/Under"), "q1_team_total_points", "team_ou", None),
        (_r(r"^2nd Half (?:Home|Away) Team Total Points Over/Under \(Including Overtime\)"), "h2_team_total_points", "team_ou", None),
    ],
    "polymarket": [
        (_r(r"^first_half_team_totals$"), "h1_team_total_points", "team_ou", None),
        (_r(r"^team_touchdowns$"), "team_total_touchdowns", "team_ou", None),
        (_r(r"^q(?P<qd>[234])_spreads$"), "{q}_line", "line", None),
        (_r(r"^q(?P<qd>[234])_totals$"), "{q}_total_points", "ou", None),
        # 2nd half: "Points scored in the second half and in any overtime
        # count" (each market's own rules, 2026-11-04) -- same as the books'.
        (_r(r"^second_half_spreads$"), "h2_line", "line", None),
        (_r(r"^second_half_totals$"), "h2_total_points", "ou", None),
        (_r(r"^second_half_team_totals$"), "h2_team_total_points", "team_ou", None),
    ],
}
_KAMBI_GAME = [
    (_r(r"^Total Touchdowns - Including Overtime$"), "total_touchdowns", "ou", None),
    (_r(r"^Total Touchdowns - 1st Half$"), "h1_total_touchdowns", "ou", None),
    (_r(r"^Total Touchdowns by (?P<team>.+) - Including Overtime$"), "team_total_touchdowns", "team_ou", None),
    (_r(r"^Total Touchdowns by (?P<team>.+) - 1st Half$"), "h1_team_total_touchdowns", "team_ou", None),
    (_r(r"^Total Points by (?P<team>.+) - 1st Half$"), "h1_team_total_points", "team_ou", None),
    (_r(r"^Total Points by (?P<team>.+) - Quarter 1$"), "q1_team_total_points", "team_ou", None),
    (_r(r"^Handicap - 2nd Half - Including Overtime$"), "h2_line", "line", None),
    (_r(r"^Total Points - 2nd Half - Including Overtime$"), "h2_total_points", "ou", None),
    (_r(r"^Handicap - Quarter (?P<qd>[234])$"), "{q}_line", "line", None),
    (_r(r"^Total Points - Quarter (?P<qd>[234])$"), "{q}_total_points", "ou", None),
]
# Basketball game markets left unmapped by a book's own align function.
# CrownBet's NBA board grew a plain "total points 217.5" (one market per line,
# "Over +217.5"/"Under +217.5") after its NBA rollout -- seen live 2026-11-04.
BASKETBALL_GAME_RULES: dict[str, list[tuple[re.Pattern, str, str, re.Pattern | None]]] = {
    "crownbet": [
        (_r(r"^total points [\d.]+$"), "total_points", "ou", None),
        # 1st half, one market per line ("1st half handicap +12.5"); the
        # whole-number "First half handicap +12" is a 3-way with a tie leg and
        # deliberately not matched.
        (_r(r"^1st half handicap [+-]?\d+\.5$"), "h1_line", "line", None),
        (_r(r"^1st half points [\d.]+$"), "h1_total_points", "ou", None),
    ],
    "pointsbet": [(_r(r"^Spread 1st Half$"), "h1_line", "line", None)],
    "betr": [(_r(r"^4th Quarter Point Spread$"), "q4_line", "line", None)],
    "sportsbet": [
        (_r(r"^1st Half Total$"), "h1_total_points", "ou", None),
        (_r(r"^1st Half Alternate Total Points \d+$"), "h1_total_points", "ou", None),
        (_r(r"^2nd Half Total$"), "h2_total_points", "ou", None),
        # College board's numbered alternate ladders (NCAAB, 2026-11-04):
        # "Alternate Handicap 3" ("UNLV -23.5"), "Alternate Total Points 2",
        # "UNLV Alternate Total Points 4" -- rungs of the main line / total /
        # team total.
        (_r(r"^Alternate Handicap \d+$"), "line", "line", None),
        (_r(r"^Alternate Total Points \d+$"), "total_points", "ou", None),
        (_r(r"^(?!1st Half|2nd Half)(?P<team>.+) Alternate Total Points \d+$"), "team_total_points", "team_ou", None),
    ],
    "betright": [
        (_r(r"^4th Quarter Point Spread$"), "q4_line", "line", None),
        (_r(r"^2nd Half Point Spread \(Including Overtime\)$"), "h2_line", "line", None),
        (_r(r"^2nd Half Total Points Over / Under \(Including Overtime\)$"), "h2_total_points", "ou", None),
    ],
}
for _kambi in ("unibet", "tabtouch"):
    BASKETBALL_GAME_RULES[_kambi] = [
        (_r(r"^Total Points by (?P<team>.+) - 1st Half$"), "h1_team_total_points", "team_ou", None),
    ]
GAME_RULES["unibet"] = _KAMBI_GAME
GAME_RULES["tabtouch"] = _KAMBI_GAME

# ---------------------------------------------------------------------------
# Period moneylines, three-ways and the novelty game markets (props.
# NFL_GAME_MARKETS / NFL_NUMBERED_GAME_MARKETS), each book's name read off the
# live JAX @ BAL board on 2026-11-04. Extra modes (see _convert_game_line):
#   "ml"      bare team / Draw|Tie -> "{Team}" / "Tie"
#   "race"    bare team / Neither|Neither Team|Draw -> "{Team}" / "Neither"
#   "tribet"  "{T} by 8+" | "{T} -7.5" | "{T} Win By 8+" / "Either Team (By) 7
#             or Less" | "Any Other Result" -> "{T}" / "Neither", each leg's
#             own number checked against the key's N (else the line is dropped)
#   "both"    Yes/No; BetR's "Each Team Over 14.5" -> Yes on both_teams_points_15
#   "yesno"   Yes/No (and Odd/Even) kept as-is
#   "team_label" "{team} Odd" -- team from the regex / category label
#   "team_yes" a per-team Yes/No -> its Yes leg as "{team}"
#   "wbh"     "{T} (To) Win Both Halves" -> "{T}"
#   "htft"    "A/B" with Tie -> Draw (props canonicalises the ordered pair)
#   "margin"  "{T} (7-12)" -> "{T} 7-12", Tie -> Draw (props canonicalises)
#   "hsh"/"hsq" highest-scoring half / quarter -> "Half 1" / "Quarter 3" / "Tie"
#   "fsp"     first scoring play "{T} - Field Goal" -> "{T} Field Goal"
#   "double"  "{Player} ({Team}) / {Team}" -> "{Player} / {Team}"
# "{n}" in a suffix is the regex's (?P<n>) group.
_EXTRA_GAME_RULES: dict[str, list[tuple[re.Pattern, str, str, re.Pattern | None]]] = {
    "betr": [
        (_r(r"^1st Half Result$"), "h1_result", "ml", None),
        # team re-attached into the category label by betr.py ("Away @ Home")
        (_r(r"^(?:Home|Away) Team Total Points Over/Under$"), "team_total_points", "team_ou",
         _r(r"^(?P<team>.+?) Team Total Points Over/Under$")),
        (_r(r"^Half most points$"), "highest_scoring_half", "hsh", None),
        (_r(r"^Half-time/Normal-time$"), "half_time_full_time", "htft", None),
        (_r(r"^Match both teams points under/over$"), "both_teams_points_{n}", "both", None),
        (_r(r"^Match winning margin range$"), "winning_margin", "margin", None),
        (_r(r"^Win both halves$"), "team_win_both_halves", "wbh", None),
    ],
    "betright": [
        (_r(r"^1st Half Result$"), "h1_result", "ml", None),
        (_r(r"^(?:Alternate |Super )?Margin$"), "winning_margin", "margin", None),
        (_r(r"^Half-time/Full-time$"), "half_time_full_time", "htft", None),
        (_r(r"^Tribet (?P<n>\d+)\.5$"), "tribet_{n}", "tribet", None),
        (_r(r"^Win Both Halves$"), "team_win_both_halves", "wbh", None),
        # category label "Baltimore Ravens Total Points Odd/Even"
        (_r(r"^(?:Home|Away) Team Total Points \(Odd/Even\)$"), "team_total_odd_even", "team_label",
         _r(r"^(?P<team>.+?) Total Points Odd/Even$")),
    ],
    "ladbrokes": [
        (_r(r"^1st Half Head To Head$"), "h1_moneyline", "ml", None),
        (_r(r"^1st Quarter Head To Head$"), "q1_moneyline", "ml", None),
        (_r(r"^HT/FT Double$"), "half_time_full_time", "htft", None),
        (_r(r"^Highest Scoring Quarter$"), "highest_scoring_quarter", "hsq", None),
        (_r(r"^Race to (?P<n>\d+) Points$"), "race_to_{n}", "race", None),
        (_r(r"^Winning Margin 1-13$"), "winning_margin", "margin", None),
        (_r(r"^Both teams to score (?P<n>\d+)\+ points$"), "both_teams_points_{n}", "both", None),
        (_r(r"^1st Touchdown / Winner Double$"), "first_td_winner_double", "double", None),
        (_r(r"^Anytime Touchdown / Winner Double$"), "anytime_td_winner_double", "double", None),
    ],
    "pinnacle": [
        # period 1 = 1st half, period 3 = 1st quarter (prices checked against
        # every book's 1H / Q1 draw-no-bet); a tied period pushes.
        (_r(r"^moneyline:p1$"), "h1_moneyline", "ml", None),
        (_r(r"^moneyline:p3$"), "q1_moneyline", "ml", None),
    ],
    "pointsbet": [
        (_r(r"^Moneyline 1st Half$"), "h1_moneyline", "ml", None),
        (_r(r"^Moneyline 1st Quarter$"), "q1_moneyline", "ml", None),
        (_r(rf"^Moneyline {_Q} Quarter$"), "{q}_moneyline", "ml", None),
        (_r(r"^Moneyline 3 Way\s*$"), "result_3way", "ml", None),
        (_r(r"^Moneyline 3 Way 1st Half$"), "h1_result", "ml", None),
        (_r(r"^Moneyline 3 Way 1st Quarter$"), "q1_result", "ml", None),
        (_r(r"^1st Quarter Odd/Even$"), "q1_total_odd_even", "yesno", None),
        (_r(r"^First Half Odd or Even Total$"), "h1_total_odd_even", "yesno", None),
        (_r(r"^Will There Be A First Quarter Touchdown\?$"), "q1_touchdown", "yesno", None),
        (_r(r"^Will There Be A Successful 2 Point Conversion\?$"), "two_point_conversion", "yesno", None),
        (_r(r"^Race to (?P<n>\d+) Points$"), "race_to_{n}", "race", None),
        (_r(r"^Winning Margin$"), "winning_margin", "margin", None),
        (_r(r"^(?:Halftime/Full Time|Half Time & Full Time)$"), "half_time_full_time", "htft", None),
        (_r(r"^Highest Scoring Half$"), "highest_scoring_half", "hsh", None),
        (_r(r"^Highest Scoring Quarter$"), "highest_scoring_quarter", "hsq", None),
        (_r(r"^Team to Win Both Halves$"), "team_win_both_halves", "wbh", None),
        (_r(r"^Team To Score in Each Quarter\?$"), "team_score_every_quarter", "ml", None),
        (_r(r"^First team to score a Field Goal$"), "first_team_field_goal", "race", None),
        # team re-attached by pointsbet.py from the payload's homeTeam/awayTeam
        (_r(r"^(?:Home|Away) Team Touchdowns Over/Under$"), "team_total_touchdowns", "team_ou", None),
        (_r(r"^1st Half Total (?:Home|Away) Touchdowns$"), "h1_team_total_touchdowns", "team_ou", None),
    ],
    "polymarket": [
        # tie resolves 50-50 (each market's own rules) -- not the books' refund
        (_r(r"^first_half_moneyline$"), "h1_moneyline_5050", "ml", None),
        (_r(r"^q(?P<qd>[1234])_both_teams_to_score_points$"), "{q}_both_teams_score", "yesno", None),
        (_r(r"^two_point_conversions$"), "two_point_conversion", "ou_yes", None),
        # band Yes legs only, labelled "Jaguars by 7-12" by polymarket.py
        (_r(r"^exact_margin$"), "winning_margin", "margin", None),
        (_r(r"^q1_moneyline$"), "q1_moneyline_5050", "ml", None),
    ],
    "sportsbet": [
        (_r(r"^1st Half Winner$"), "h1_moneyline", "ml", None),
        (_r(r"^1st Quarter Winner$"), "q1_moneyline", "ml", None),
        (_r(rf"^{_Q} Quarter Winner$"), "{q}_moneyline", "ml", None),
        # Sportsbet's 2nd half includes overtime (as its Second Half Handicap)
        (_r(r"^2nd Half Winner$"), "h2_moneyline", "ml", None),
        (_r(r"^1st Half Winner Three Way$"), "h1_result", "ml", None),
        (_r(r"^1st Quarter Winner Three Way$"), "q1_result", "ml", None),
        (_r(rf"^{_Q} Quarter Winner Three Way$"), "{q}_result", "ml", None),
        (_r(r"^2nd Half Winner Three Way$"), "h2_result", "ml", None),
        (_r(r"^1st Quarter Total Points Odd/Even$"), "q1_total_odd_even", "yesno", None),
        (_r(r"^1st Quarter Touchdown \(Yes/No\)$"), "q1_touchdown", "yesno", None),
        (_r(r"^Both Teams to Score - 1st Quarter$"), "q1_both_teams_score", "yesno", None),
        (_r(rf"^Both Teams to Score - {_Q} Quarter$"), "{q}_both_teams_score", "yesno", None),
        (_r(r"^Both Teams to Score (?P<n>\d+) Points$"), "both_teams_points_{n}", "both", None),
        (_r(r"^Double Result$"), "half_time_full_time", "htft", None),
        (_r(r"^First Scoring Play$"), "first_scoring_play", "fsp", None),
        (_r(r"^Team to Score First$"), "first_team_to_score", "ml", None),
        (_r(r"^Team to have 1st Field Goal$"), "first_team_field_goal", "race", None),
        (_r(r"^Tri-Bet(?: \d+)?$"), "tribet_{n}", "tribet", None),
        (_r(r"^1st Touchdown / Match Winner Double$"), "first_td_winner_double", "double", None),
        (_r(r"^Any Time TD / Match Winner Double$"), "anytime_td_winner_double", "double", None),
    ],
    "tab": [
        (_r(r"^1st Half Head to Head$"), "h1_moneyline", "ml", None),
        (_r(r"^1st Half Result$"), "h1_result", "ml", None),
        # team re-attached by tab.py from the HOME/AWAY contestants
        (_r(r"^1st Half (?:Home|Away) Points O/U$"), "h1_team_total_points", "team_ou", None),
        (_r(r"^(?:Winning Margin|Margin 1-13|Super Margin)$"), "winning_margin", "margin", None),
        (_r(r"^1st Half (?:Winning Margin|Margin 1-13|Super Margin)$"), "h1_winning_margin", "margin", None),
        (_r(r"^Tri Bet 1-(?P<n>\d+)$"), "tribet_{n}", "tribet", None),
    ],
    "tradiebet": [
        (_r(r"^1st Half Money Line$"), "h1_moneyline", "ml", None),
        (_r(r"^1st Quarter Money Line$"), "q1_moneyline", "ml", None),
        (_r(rf"^{_Q} Quarter Money Line$"), "{q}_moneyline", "ml", None),
        (_r(r"^1st Half Result$"), "h1_result", "ml", None),
        (_r(r"^1st Half Total Points Odd/Even$"), "h1_total_odd_even", "yesno", None),
        (_r(r"^Half-time/Full-time$"), "half_time_full_time", "htft", None),
        # team re-attached by tradiebet.py ("Baltimore Ravens Odd")
        (_r(r"^(?:Home|Away) Team Total Points Odd/Even \(Including Overtime\)$"), "team_total_odd_even", "yesno", None),
        # NOT its "2nd Half Money Line" / "2nd Half Result": TradieBet tags
        # every overtime-inclusive 2nd-half market "(Including Overtime)" and
        # these two aren't tagged, so they may be regulation-only.
    ],
}
_KAMBI_EXTRA = [
    (_r(r"^1st Half$"), "h1_result", "ml", None),
    (_r(r"^Quarter 1$"), "q1_result", "ml", None),
    (_r(r"^2nd Half - Including Overtime$"), "h2_result", "ml", None),
    (_r(r"^Result at end of Quarter 4$"), "result_3way", "ml", None),
    (_r(r"^Draw No Bet - 1st Half$"), "h1_moneyline", "ml", None),
    (_r(r"^Draw No Bet - Quarter 1$"), "q1_moneyline", "ml", None),
    (_r(r"^Draw No Bet - Quarter (?P<qd>[234])$"), "{q}_moneyline", "ml", None),
    (_r(r"^Draw No Bet - 2nd Half - Including Overtime$"), "h2_moneyline", "ml", None),
    (_r(r"^First Team to Score - Including Overtime$"), "first_team_to_score", "ml", None),
    (_r(r"^First Successful Field Goal - Including Overtime$"), "first_team_field_goal", "race", None),
    (_r(r"^First Scoring Play - Including Overtime$"), "first_scoring_play", "fsp", None),
    (_r(r"^First to (?P<n>\d+) Points \(Draw: No Teams to Reach \d+\) - Including Overtime$"), "race_to_{n}", "race", None),
    (_r(r"^(?P<team>.+) to win both halves$"), "team_win_both_halves", "team_yes", None),
    (_r(r"^(?P<team>.+) to Score in every Quarter - Regular Time$"), "team_score_every_quarter", "team_yes", None),
    (_r(r"^Winning Margin(?: Bands)? - Including Overtime$"), "winning_margin", "margin", None),
    (_r(r"^Winning Margin Bands - 1st Half$"), "h1_winning_margin", "margin", None),
    # "1/X" codes turned into "{home}/Draw" by unibet.py / tabtouch.py; FT =
    # end of regulation, as the other books' HT/FT
    (_r(r"^Half Time/Full Time - End of Quarter 4$"), "half_time_full_time", "htft", None),
]
for _book, _rules in _EXTRA_GAME_RULES.items():
    GAME_RULES.setdefault(_book, [])
    GAME_RULES[_book] = [*GAME_RULES[_book], *_rules]
GAME_RULES["unibet"] = [*_KAMBI_GAME, *_KAMBI_EXTRA]
GAME_RULES["tabtouch"] = [*_KAMBI_GAME, *_KAMBI_EXTRA]

_GAME_OU_RE = re.compile(rf"^(?P<team>.*?)\s*\b(?P<side>over|under)\b\s*(?P<pt>{_NUM})", re.IGNORECASE)


def _game_rule(
    bookie: str, native: str, cat_label: str, basketball: bool = False
) -> tuple[str, str, str | None] | None:
    """(key suffix, mode, team) for one book's game-level market, or None."""
    for pattern, suffix, mode, label_re in (BASKETBALL_GAME_RULES if basketball else GAME_RULES).get(bookie, ()):
        m = pattern.match(native)
        if not m:
            continue
        groups = m.groupdict()
        q = groups.get("q") and _QN[groups["q"]] or (groups.get("qd") and f"q{groups['qd']}")
        if "{q}" in suffix:
            if not q:
                continue
            suffix = suffix.replace("{q}", q)
        if "{n}" in suffix and groups.get("n"):
            suffix = suffix.replace("{n}", str(int(groups["n"])))
        team = (groups.get("team") or "").strip() or None
        if team is None and label_re is not None:
            lm = label_re.match(cat_label or "")
            if lm is None:
                continue  # can't tell whose total it is -- don't guess
            team = lm.group("team").strip()
            if re.search(r"(?i)\b(?:home|away)(?:team)?\b|_only:", team):
                continue  # the label never got its real team -- don't guess
        return suffix, mode, team
    return None


_TIE_WORDS = re.compile(r"(?i)^(?:draw|tie)$")
_NEITHER_WORDS = re.compile(r"(?i)^(?:draw|tie|neither(?: team)?|no field goal(?: scored)?|any other result)$")
_TRIBET_MIDDLE = re.compile(r"(?i)^(?:either team (?:by )?(?P<n>\d+) or less|any other result)$")
_TRIBET_TEAM = re.compile(r"(?i)^(?P<team>.+?)\s+(?:(?:win )?by (?P<plus>\d+)\+|-(?P<hcp>\d+)\.5)$")
_HALF_WORDS = {"1st half": "Half 1", "first": "Half 1", "2nd half": "Half 2", "second": "Half 2"}
_QUARTER_WORDS = {"first": 1, "second": 2, "third": 3, "fourth": 4}
_EACH_TEAM_OVER = re.compile(r"(?i)^each team over (?P<pt>\d+)\.5$")


def _tribet_n(line: PropLine) -> int | None:
    for o in line.outcomes:
        m = _TRIBET_MIDDLE.match(" ".join(o.label.split()))
        if m and m.group("n"):
            return int(m.group("n"))
    return None


def convert_game_lines(line: PropLine, suffix: str, mode: str, team: str | None) -> list[tuple[str, PropLine]]:
    """One native line -> [(key suffix, canonical line)]. Usually one pair;
    BetR's both-teams ladder splits one key per N, and a "{n}" suffix whose N
    isn't in the market name (Sportsbet's "Tri-Bet") takes it from the legs."""
    if mode == "both":
        yes_no, ladder = [], {}
        for o in line.outcomes:
            label = " ".join(o.label.split())
            if label.lower() in ("yes", "no"):
                yes_no.append(fast_replace(o, label=label.capitalize()))
            elif m := _EACH_TEAM_OVER.match(label):
                ladder.setdefault(int(m.group("pt")) + 1, []).append(fast_replace(o, label="Yes"))
        out = [(suffix, PropLine(outcomes=yes_no))] if yes_no and "{n}" not in suffix else []
        out += [(f"both_teams_points_{n}", PropLine(outcomes=legs)) for n, legs in ladder.items()]
        return out
    if mode == "tribet" and "{n}" in suffix:
        n = _tribet_n(line)
        if n is None:
            return []
        suffix = suffix.replace("{n}", str(n))
    if "{n}" in suffix:
        return []
    conv = _convert_game_line(line, mode, team, suffix)
    return [(suffix, conv)] if conv is not None else []


def _convert_game_line(line: PropLine, mode: str, team: str | None, suffix: str = "") -> PropLine | None:
    if mode == "line":
        return line
    if mode in ("ml", "race", "yesno", "ou_yes", "team_label", "team_yes", "wbh", "htft", "margin", "hsh", "hsq",
                "fsp", "double", "tribet"):
        outs = []
        for o in line.outcomes:
            label = _clean_game_label(o.label, mode, team, suffix)
            if label:
                outs.append(fast_replace(o, label=label))
        return PropLine(outcomes=outs) if outs else None
    outcomes = []
    for o in line.outcomes:
        if mode == "nplus":
            m = re.search(r"(\d+)\s*\+", o.label)
            if m:
                outcomes.append(fast_replace(o, label=f"Over {int(m.group(1)) - 0.5:.1f}"))
            continue
        m = _GAME_OU_RE.match(" ".join(o.label.split()))
        if not m:
            continue
        side = m.group("side").capitalize()
        point = abs(float(m.group("pt")))
        if mode == "team_ou":
            who = team or m.group("team").strip()
            if not who:
                continue
            outcomes.append(fast_replace(o, label=f"{who} {side} {point:.1f}"))
        else:
            outcomes.append(fast_replace(o, label=f"{side} {point:.1f}"))
    return PropLine(outcomes=outcomes) if outcomes else None


def _clean_game_label(raw: str, mode: str, team: str | None, suffix: str) -> str | None:
    label = " ".join((raw or "").replace("\u2019", "'").split())
    if not label:
        return None
    if mode == "ml":
        return "Tie" if _TIE_WORDS.match(label) else label
    if mode == "race":
        return "Neither" if _NEITHER_WORDS.match(label) else label
    if mode == "yesno":
        return label
    if mode == "ou_yes":
        side = re.match(r"(?i)^(over|under) 0\.5$", label)
        return ("Yes" if side.group(1).lower() == "over" else "No") if side else None
    if mode == "team_label":
        return f"{team} {label}" if team else None
    if mode == "team_yes":
        return team if team and label.lower() == "yes" else None
    if mode == "wbh":
        return re.sub(r"(?i)\s+(?:to\s+)?win both halves$", "", label)
    if mode == "htft":
        parts = re.split(r"(\s*/\s*|\s+-\s+)", label, maxsplit=1)
        return "".join("Draw" if _TIE_WORDS.match(p.strip()) else p for p in parts)
    if mode == "margin":
        if _TIE_WORDS.match(label):
            return "Draw"
        return re.sub(r"\((\d+(?:-\d+|\+)?)\)$", r"\1", label).strip()
    if mode == "hsh":
        if _TIE_WORDS.match(label):
            return "Tie"
        return _HALF_WORDS.get(label.lower())
    if mode == "hsq":
        if _TIE_WORDS.match(label):
            return "Tie"
        if m := re.match(r"(?i)^(first|second|third|fourth) ?quarter$", label):
            return f"Quarter {_QUARTER_WORDS[m.group(1).lower()]}"
        if m := re.match(r"(?i)^quarter ([1-4])$", label):
            return f"Quarter {m.group(1)}"
        return None
    if mode == "fsp":
        m = re.match(r"(?i)^(?P<team>.+?)\s*-?\s+(?P<play>touchdown|field goal|safety)$", label)
        return f"{m.group('team').strip(' -')} {m.group('play').title()}" if m else None
    if mode == "double":
        parts = [_TRAILING_PAREN.sub("", p).strip() for p in label.split(" / ")]
        return " / ".join(parts) if len(parts) == 2 and all(parts) else None
    if mode == "tribet":
        n = int(suffix.rsplit("_", 1)[1])
        if m := _TRIBET_MIDDLE.match(label):
            if m.group("n") and int(m.group("n")) != n:
                return None
            return "Neither"
        if m := _TRIBET_TEAM.match(label):
            edge = int(m.group("plus")) - 1 if m.group("plus") else int(m.group("hcp"))
            return m.group("team").strip() if edge == n else None
        return None
    return None


# ---------------------------------------------------------------------------
# normalisation


def _convert_line(
    line: PropLine, mode: str, n: int | None, hint: str | None, sport: str | None = None
) -> list[PropLine]:
    if mode == "dd":
        # Kambi's double/triple-double rung is "Yes +2.0"/"+3.0" (the number
        # of categories, not a stat line) -> just Over 0.5 on its own key.
        outs = []
        for o in line.outcomes:
            parsed = parse_threshold(o.label)
            if parsed and (player := clean_player(parsed[0], sport)):
                outs.append(fast_replace(o, label=ou_label(player, parsed[1], 0.5)))
        return [PropLine(outcomes=outs)] if outs else []
    if mode == "scorer":
        outcomes = []
        for o in line.outcomes:
            name = clean_player(o.label, sport)
            if name:
                outcomes.append(fast_replace(o, label=name))
        return [PropLine(outcomes=outcomes)] if outcomes else []
    groups: dict[tuple[str, float], list[PropOutcome]] = {}
    for o in line.outcomes:
        parsed = parse_threshold(o.label, hint=hint, n=n if mode == "named" else None)
        if parsed is None:
            continue
        raw_player, side, point = parsed
        player = clean_player(raw_player, sport)
        if player is None:
            continue
        groups.setdefault((player.lower(), point), []).append(fast_replace(o, label=ou_label(player, side, point)))
    return [PropLine(outcomes=outs) for outs in groups.values()]


def split_player_line(line: PropLine) -> list[PropLine]:
    """An already-canonical player line ("{Player} Over p" outcomes, as the
    exchanges emit them) split one line per (player, point), non-player
    selections (D/ST, "No Touchdown") dropped. Idempotent."""
    return _convert_line(line, "line", None, None)


def normalize_categories(bookie: str, sport: str, categories: list[PropCategory]) -> list[PropCategory]:
    """One book's categories with its player markets (and, for football, the
    extra game markets) on the shared vocabulary (see module docstring).
    Anything unrecognised passes through untouched; sports outside the US
    football/basketball families are returned as-is."""
    football = sport in FOOTBALL_SPORTS
    basketball = sport in BASKETBALL_SPORTS
    if not (football or basketball) or not categories:
        return categories
    out: list[PropCategory] = []
    merged: dict[str, list[PropLine]] = {}
    prefix = f"{bookie}_only:"
    for cat in categories:
        key = cat.align_key
        if key in PLAYER_PROP_KEYS:
            mode = "scorer" if key in PLAYER_DISPLAY_ONLY else (
                "dd" if key.endswith(("_double_double", "_triple_double")) else "line")
            lines = [part for line in cat.lines for part in _convert_line(line, mode, None, None, sport)]
            merged.setdefault(key, []).extend(lines)
            continue
        if not key.startswith(prefix):
            out.append(cat)
            continue
        native = key[len(prefix):]
        rule = _rule_for(bookie, native, basketball)
        if rule is None:
            game = _game_rule(bookie, native, cat.label, basketball)
            if game is None:
                out.append(cat)
                continue
            suffix, mode, team = game
            for line in cat.lines:
                for key_suffix, conv in convert_game_lines(line, suffix, mode, team):
                    merged.setdefault(f"{sport}_{key_suffix}", []).append(conv)
            continue
        stat, mode, n, hint = rule
        new_key = f"{sport}_{stat}"
        lines = [part for line in cat.lines for part in _convert_line(line, mode, n, hint, sport)]
        if lines:
            merged.setdefault(new_key, []).extend(lines)
    for key, lines in merged.items():
        out.append(PropCategory(align_key=key, label=label_for(key, fallback=key), lines=lines))
    return out

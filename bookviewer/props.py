"""Shared prop-market data model + the alignment-key vocabulary used to pair
equivalent markets across bookies in the match detail view, and the
outcome-row builder that turns per-bookie categories into one row per
individual outcome (e.g. "Sofia Costoulas -1.5" is its own row, "Nao
Hibino +1.5" is its own row) so a user can scan a proper sheet.

Each bookie client translates its native market representation into a list
of PropCategory objects tagged with a canonical `align_key`. Every
category is shown -- there's no special "this bookie only" treatment; a
bookie that doesn't offer a given category, or a given specific outcome
within it, just leaves that cell blank.

The align_key vocabulary below is a short, explicit, hand-verified list
built by inspecting real responses from both bookies for the same live
match (see conversation history) -- not a fuzzy string-similarity guess.
Getting a category wrong here would silently mislabel one market as
another, which matters far more than a market staying unpaired, so
anything not on this list still renders (under its own bookie's native
label), just not lined up next to an equivalent from the other bookie.
"""
from __future__ import annotations

from functools import lru_cache
from collections import OrderedDict
import threading

import re
from dataclasses import dataclass, field
from dataclasses import replace as _dc_replace
from itertools import combinations

from . import us_teams
from .arb import USABLE_BOOKIES, FairLeg, arb_edge, fair_market
from .models import NormalizedEvent
from .odds_math import implied_probability
from .text_normalize import names_match, normalize_text
from .util import UnionFind

# Never a number glued to a letter: "Milwaukee Panthers (D1)" is a moneyline
# team, not "Milwaukee Panthers (D" at +1 (caught live 2026-11-04: the bogus
# point put a str-keyed ladder row beside float-keyed ones and crashed EV).
_TRAILING_NUMBER_RE = re.compile(r"(?<![A-Za-z])\(?([+-]?\d+\.?\d*)\)?\s*$")
_OU_WORDS = {"over", "under"}
# A trailing scoreline -- "Ho/Kittay 2-0", "Daniel Merida 6-4". extract_point
# deliberately reads only its second half (as -0 / -4) to bucket the rows, so
# stripping just that would leave the first half glued to the subject, and on a
# doubles label the leftover digit lands on whichever player happens to be
# written last: "Matos/Luz 2-0" attributes the stray "2" to Luz while
# "O. Luz/R. Matos 2-0" attributes it to Matos. That is enough to stop the two
# from pairing, which is what kept a live Set Betting market from lining up
# across TAB and Ladbrokes. Only the subject strips this; the point parsing
# and the displayed label are untouched.
_TRAILING_SCORELINE_RE = re.compile(r"\s+\d+\s*-\s*\d+\s*$")
# A tie/draw outcome in the per-set "score after N games" checkpoint markets: a
# SYMMETRIC scoreline "N-N" (the score is level), optionally prefixed by the word
# each book uses for it -- Ladbrokes "Draw 3-3", PlayUp "Tie 3-3", Palmerbet's
# bare "3-3". These are the one same outcome spelled three ways, so the subject
# collapses to empty for all of them (see _subject_name) and they cluster into a
# single row on the shared (marker, point) instead of rendering as three
# near-identical single-book rows.
#
# The backreference (\1 matches the SAME digits) is what keeps this to genuine
# ties, and nothing else on the board produces one: set betting (2-0/2-1) and set
# correct score (6-0..7-6) can never be level, and a handicap carries a single
# signed number -- so this can't fold two genuinely different outcomes together,
# only the identically-scored tie. A named symmetric scoreline ("Aksu 5-5", which
# no book emits since a level score has no winner to name) would keep its subject:
# the optional prefix is only the bare words draw/tie, never a player.
_TIE_LABEL_RE = re.compile(r"^(?:draw|tie)?\s*(\d+)\s*-\s*\1\s*$", re.IGNORECASE)


def fast_replace(obj, **changes):
    """dataclasses.replace for the props/models dataclasses, ~6x faster: a
    shallow copy of the instance dict with `changes` applied, bypassing the
    generated __init__ (replace re-runs it through field introspection --
    78% of Kalshi's prop normalisation, 2026-11-06). Equal to replace's
    result. Falls back to replace for a class with __post_init__ or slots
    (which a dict copy would skip or can't do)."""
    cls = type(obj)
    if hasattr(cls, "__post_init__") or not hasattr(obj, "__dict__"):
        return _dc_replace(obj, **changes)
    new = object.__new__(cls)
    d = new.__dict__
    d.update(obj.__dict__)
    d.update(changes)
    return new


@dataclass(frozen=True)
class PropOutcome:
    label: str  # fully self-describing, e.g. "Daniel Merida -1.5", "Over 20.5"
    price: float  # decimal odds -- always populated, even when `display` overrides the cell text
    # Pre-formatted cell text overriding the default f"{price:.2f}", e.g.
    # Polymarket's "29@58" bid@offer fallback when its order book is too
    # wide to trust the midpoint (see polymarket.py). None (the default)
    # means "format `price` the normal way" -- everything except that one
    # fallback case.
    display: str | None = None
    # Same override as `display`, but for implied-percentage mode (the "Show as
    # implied %" toggle) -- e.g. Polymarket's
    # bid/offer fallback quoted as "29.0%@58.0%" instead of "3.45@1.72".
    # None means "format `price` as a plain implied percentage."
    display_percent: str | None = None
    # The price actually tradeable right now. Only differs from `price`
    # for Polymarket, where `price` is a bid/ask midpoint you can't
    # actually transact at -- see polymarket.py. None (the default) means
    # `price` itself is executable, true for every other bookie.
    executable_price: float | None = None
    # Size available to back this outcome at `executable_price` (or `price`
    # when executable_price is None) right now -- top-of-book depth only, not
    # a walked/blended deeper-book figure. Only populated for an order-book
    # exchange that reports it (currently Betfair -- see
    # bookies/betfair.py::_best_back_size); None everywhere else means "no
    # known liquidity ceiling," not "zero available." Carried through to
    # OutcomeRow.sizes so arb_plan.py can stop a stake plan proposing more
    # than the quoted price can actually fill.
    available_size: float | None = None
    # Whether there are any real orders behind this price. False only for
    # the order-book exchanges, where a market can be listed with an
    # entirely empty book -- Polymarket returns a placeholder 0.01@0.99 for
    # most tennis props, which its own website hides. Such an outcome still
    # renders (greyed, per the wide-spread display rule) so it's visible
    # that the exchange lists the market, but a whole category in which
    # *nothing* has a real book is dropped rather than shown as a phantom
    # row -- see has_any_real_book.
    has_book: bool = True
    # Drill-down identifiers for an order-book exchange whose per-outcome
    # book and trade tape can be opened in the standalone book viewer (see
    # web/book_api.py): the market's condition id and this outcome's own token
    # id. Populated only by Polymarket; None everywhere else means "no live
    # book behind this cell to open." Carried through to OutcomeRow.book_refs so
    # the detail sheet can open the right market from a double-clicked cell.
    book_condition_id: str | None = None
    book_token_id: str | None = None
    # For an aggregator quoting someone else's price, the book it came from
    # and how old ("DK, 8h" -- 4codds' best-of-books side). None everywhere
    # else. Carried to OutcomeRow.vias for the +EV breakdown's labels.
    via: str | None = None
    # For an aggregator screen that shows every book's price, not just the
    # best (bestbook): each book's (name, decimal odds, quote age or None),
    # best first. Display-only -- the +EV breakdown lists them so the whole
    # market is visible; nothing prices off it. Carried to OutcomeRow.via_books.
    via_books: tuple[tuple[str, float, str | None], ...] | None = None
    # The book's own ladder behind this outcome, best first, at most 3 levels:
    # (decimal odds you'd get backing at that level, DOLLARS stakeable there).
    # Only set where the feed already carries the levels (4casters' order
    # slices, Betfair's EX_BEST_OFFERS); a book reporting just the top size
    # leaves this None and ev.py derives one level from available_size.
    # Recorded with every +EV spell (ev_history open_depth / ticks.depth) so
    # stakes can be sized against real liquidity in a backtest (2026-11-05:
    # the first archive had no depth at all).
    levels: tuple[tuple[float, float], ...] | None = None
    # The book's declared maximum stake on this market (Pinnacle's guest
    # `limits` maxRiskStake, USD). None = not published.
    max_stake: float | None = None


@dataclass(frozen=True)
class PropLine:
    outcomes: list[PropOutcome]


@dataclass(frozen=True)
class PropCategory:
    align_key: str
    label: str
    lines: list[PropLine]


@lru_cache(maxsize=1 << 18)  # pure in the label; labels repeat every cycle
def extract_point(text: str) -> float | None:
    """Pull the trailing signed number off a label, e.g. "Daniel Merida
    -1.5" -> -1.5, "Over 20.5" -> 20.5, "Daniel Merida" -> None. Also
    strips an optional wrapping paren -- Sportsbet quotes its handicap
    outcomes as "Daniel Merida (-3.5)" where every other bookie quotes a
    bare trailing number; without the paren tolerated here this returned
    None for every Sportsbet handicap outcome, which silently broke both
    cross-bookie row alignment and arb detection for those markets (their
    point never matched any other bookie's parsed float)."""
    match = _TRAILING_NUMBER_RE.search(text)
    return float(match.group(1)) if match else None


def mlb_player_over_label(player: str, threshold: int) -> str:
    """Normalise a batter/pitcher count-stat threshold to the "{subject}
    Over {point}" shape build_outcome_rows' (subject, marker, point)
    clustering already understands -- so a new MLB player-prop stat needs no
    new clustering code, only this shared conversion at each bookie's own
    label-building step.

    Several bookies quote these as a win-only "N+" line ("Player hits -
    Austin Riley 1+", betr/picklebet/playup/crownbet) or an unadorned
    single-outcome market with the threshold only implied as 1 (Sportsbet's
    "To Record A Hit", TAB's "Get 1+ Hits"/"To Hit A Home Run") rather than
    the explicit Over/Under pair PointsBet/Ladbrokes/Unibet/TabTouch quote
    ("A. Riley Over 0.5"). "N or more" is exactly "Over N-0.5" (Austin Riley
    1+ hits === Austin Riley Over 0.5 hits), so this is the one conversion
    that lets every bookie's own notation land on the same point value and
    cluster together. Only ever produces the Over side -- a bookie quoting
    the complementary "fewer than N" leg supplies its own Under label for
    the same point directly; nothing here needs to invent one."""
    return f"{player} Over {threshold - 0.5:.1f}"


def _is_handicap_key(align_key: str) -> bool:
    """A signed-line handicap market (tennis handicaps, the MLB/first-5 run
    line, and the AFL/NRL point-spread "Line"). The suffix test only ever
    matches the hand-verified vocabulary keys -- a namespaced `{bookie}_only:`
    fallback carries the bookie's raw market name ("Game Handicap 3-Way",
    "Pick Your Own Line"), which is never snake_case, so `_line` (lowercase,
    underscore) can't match it -- so the paired ordering and label rewrite
    below stay off unverified market shapes."""
    return (
        align_key.endswith("_handicap")
        or align_key.endswith("_run_line")
        or align_key.endswith("_line")
    )


def _is_total_key(align_key: str) -> bool:
    """An Over/Under total market (games, sets, runs, or AFL/NRL points and
    tries). Same suffix-only gate as _is_handicap_key -- a `{bookie}_only:`
    raw name never ends snake_case."""
    return (
        align_key.endswith("_total_games")
        or align_key.endswith("_total_sets")
        or align_key.endswith("_total_runs")
        or align_key.endswith("_total_points")
        or align_key.endswith("_total_tries")
        or align_key.endswith("_total_goals")
        or align_key.endswith("_total_touchdowns")
    )


def _line_value_str(point: float, signed: bool) -> str:
    """A line value in one consistent format: "+2.5"/"-1.5" for a handicap
    (`signed` -- the sign is the whole meaning of the line), "8.5" for a total's
    bare magnitude. `:g` drops the redundant ".0" on a whole-number line."""
    return f"{point:+g}" if signed else f"{point:g}"


def _canonical_line_label(label: str, point: float, signed: bool) -> str:
    """Render a handicap/total outcome's trailing line value in one consistent
    format, so the same bet spelled "Merida (-3.5)" (Sportsbet's parenthesised
    form), "Merida -3.5" and "Merida 3.5" by different bookies all render
    identically on the sheet. Only the trailing number is rewritten -- the
    subject text before it (player/team name, its casing, the Over/Under word)
    is preserved verbatim.

    A label with no trailing number (never expected for these markets) is
    returned untouched."""
    num = _line_value_str(point, signed)
    return _TRAILING_NUMBER_RE.sub(lambda _m: num, label, count=1)


# The moneyline align_key, duplicated from arb_scan.MONEYLINE_ALIGN_KEY to name
# the source of a match's canonical side names without importing it (arb_scan
# imports props, not the reverse). It is already the shared "match_winner"
# literal every *_align_key function here emits.
_MONEYLINE_ALIGN_KEY = "match_winner"


def canonical_subject_names(
    lines_by_category: dict[str, list], bookie_order: list[str]
) -> list[str]:
    """The match's two side names, taken from its moneyline -- the same names
    the Overview grid and the sheet's own header show for this fixture. The
    moneyline clusters to exactly one row per side (see build_outcome_rows), so
    its row labels ARE the canonical spellings; handicap/total rows are then
    renamed onto these so every market spells each side identically (`canonical_
    subjects=` below).

    Returned only when the moneyline clusters cleanly to exactly two sides.
    Anything else -- no moneyline, or a moneyline that itself failed to dedupe
    the two bookies' spellings into two rows -- yields no canonical set, so every
    row keeps its own representative bookie's spelling rather than being renamed
    against a set we can't trust to be the two real sides (a three-name set would
    leave one side matching two candidates, hence ambiguous, so half a category
    would rename and half wouldn't)."""
    lines = lines_by_category.get(_MONEYLINE_ALIGN_KEY)
    if not lines:
        return []
    names = [
        row.label
        for row in build_outcome_rows(lines, bookie_order, _MONEYLINE_ALIGN_KEY, format_cells=False)
    ]
    return names if len(names) == 2 else []


def _canonical_subject(subject_name: str, canonical_subjects: list[str]) -> str | None:
    """The one canonical side name this outcome's subject uniquely matches, or
    None when it matches none -- or, deliberately, more than one. An ambiguous
    subject keeps its own spelling rather than being guessed onto a side, the
    same caution the row clustering itself uses (see _unique_subject_pairs)."""
    if not subject_name or not canonical_subjects:
        return None
    hits = [name for name in canonical_subjects if names_match(subject_name, name)]
    return hits[0] if len(hits) == 1 else None


@lru_cache(maxsize=1 << 18)  # pure in the label; labels repeat every cycle
def _ou_marker(label: str) -> str | None:
    tokens = set(normalize_text(label).split())
    if "over" in tokens:
        return "over"
    if "under" in tokens:
        return "under"
    return None


def _subject_tokens(label: str) -> frozenset[str]:
    """Name tokens an outcome's label is about, with the line number and
    Over/Under stripped -- e.g. "Daniel Merida -1.5" -> {"daniel",
    "merida"}, "Over 20.5" -> set().

    Doubles outcomes join two players with '/', possibly with no
    surrounding spaces ("Arribage/Cabral") or with them ("R. Arribage / G.
    Cabral") depending on the bookie -- split on '/' explicitly (same as
    name_tokens in text_normalize.py) rather than relying on whitespace
    splitting, otherwise the slash glues onto a neighbouring name in the
    no-space case and produces a token that can never overlap with the
    spaced-out form. Caught live: this left every doubles match-winner row
    unmatched across bookies."""
    return frozenset(_subject_name(label).replace("/", " ").split())


# A trailing line on a team label, only as its own word: "Texas A&M -3.5",
# "Kentucky Over 70.5", "UCLA (+4.5)" -- never the "1" of "Milwaukee Panthers
# (D1)" (_TRAILING_NUMBER_RE would strip that "1)" and leave "(D").
_TEAM_TRAILING_LINE_RE = re.compile(r"(?:^|\s)\(?[+-]?\d+(?:\.\d+)?\)?\s*$")
_TEAM_OU_RE = re.compile(r"\b(?:over|under)\b", re.IGNORECASE)


def _team_subject_raw(label: str) -> str:
    """The team an outcome label names, in the book's own spelling: line and
    Over/Under dropped, nothing else touched -- for `us_teams.resolve`, which
    must see the raw name. Resolving `_subject_name`'s normalised text instead
    lost every school spelled with '&', an apostrophe, a ranking or a bracketed
    tag ("texas a m", "saint mary s", "9 alabama crimson tide", "milwaukee
    panthers d1" all resolve to nothing), so those rows never clustered across
    books. Caught live 2026-11-04 in the startup log's unresolved names."""
    text = _TEAM_TRAILING_LINE_RE.sub("", label)
    return " ".join(_TEAM_OU_RE.sub(" ", text).split())


# A pure function of the label, and the same labels come back every cycle:
# ~8% of the EV compute uncached (2026-11-06).
@lru_cache(maxsize=1 << 17)
def _subject_name(label: str) -> str:
    """The same subject `_subject_tokens` describes, but kept as a display-name
    string with its doubles '/' separator intact -- "R. Arribage / G. Cabral"
    -> "r arribage/g cabral", "Over 20.5" -> "".

    Which player a token belongs to is exactly what flattening to a token bag
    throws away, and text_normalize.names_match needs it: comparing two doubles
    pairs as one bag lets one pair's initials be "used up" by the other pair's
    surnames, so "Kalyanpur/Nedunchezhiyan" scores a perfect overlap against
    "S D P Dev / N K Sinha" (kalyanpur->K, nedunchezhiyan->N) -- two completely
    different pairs. Caught live on a Chennai doubles fixture, where it merged
    both sides of the match into a single Match Winner row. It is the same
    failure `_player_match` documents at the fixture level, and the reason the
    clustering below compares names with `names_match` rather than a bare
    token overlap.

    A level "score after N games" tie ("Draw 3-3"/"Tie 3-3"/bare "3-3") has no
    player subject at all -- it collapses to empty here so its three per-book
    spellings cluster into one row rather than three (see _TIE_LABEL_RE for why
    this can't catch anything but a genuine tie)."""
    if _TIE_LABEL_RE.match(label):
        return ""
    text = _TRAILING_SCORELINE_RE.sub("", label)
    if text == label:  # not a scoreline -- strip a plain trailing line value
        text = _TRAILING_NUMBER_RE.sub("", label)
    players = [
        " ".join(t for t in p.split() if t not in _OU_WORDS)
        for p in normalize_text(text).split("/")
    ]
    return "/".join(p for p in players if p)


_LABELS = {
    "match_winner": "Match Winner",
    "match_set_handicap": "Set Handicap",
    "match_total_sets": "Total Sets",
    "match_set_betting": "Set Betting",
    "match_set_exacta": "Set Exacta",
    "match_games_handicap": "Handicap (Games)",
    "match_total_games": "Total Games",
    "player_games_won": "Player Games Won",
    "player_sets_won": "Player Sets Won",
    # -- MLB (baseball) -- match_winner above doubles as the moneyline key
    # for baseball too (same two-way proposition, same header). The rest are
    # new keys, added here and in is_verified_market as each is confirmed;
    # see props.py's module docstring / bookies/base.py for the sport-
    # extension pattern this follows.
    "game_run_line": "Run Line",
    "game_total_runs": "Total Runs",
    "first5_run_line": "1st 5 Innings Run Line",
    "first5_total_runs": "1st 5 Innings Total Runs",
    "nrfi": "Run in 1st Inning?",
    "team_total_runs": "Team Total Runs",
    "extra_innings": "Extra Innings?",
    # -- MLB player/pitcher props -- verified live across the 5 nearest
    # fixtures on 2026-07-23 (Braves/Padres, Guardians/Twins, Blue Jays/Rays,
    # Cardinals/Diamondbacks, Tigers/Royals). Every one of these is a plain
    # Over/Under-on-a-count-stat proposition, one subject (the named player),
    # so the same (subject, marker, point) clustering build_outcome_rows
    # already runs for player_games_won applies unchanged -- see
    # mlb_player_over_label for the "N+" -> "Over N-0.5" normalisation that
    # lets every bookie's own notation ("1+", a bare win-only line, or an
    # explicit "Over 0.5"/"Under 0.5" pair) land on the same point value.
    "player_hits": "Player Hits",
    "player_home_runs": "Player Home Runs",
    "player_rbis": "Player RBIs",
    "player_runs": "Player Runs Scored",
    "player_total_bases": "Player Total Bases",
    "player_doubles": "Player Doubles",
    "player_singles": "Player Singles",
    "player_triples": "Player Triples",
    "player_stolen_bases": "Player Stolen Bases",
    "player_walks": "Player Walks",
    "player_strikeouts": "Player Strikeouts",
    "player_hits_runs_rbis": "Player Hits + Runs + RBIs",
    "pitcher_strikeouts": "Pitcher Strikeouts",
    "pitcher_outs_recorded": "Pitcher Outs Recorded",
    "pitcher_hits_allowed": "Pitcher Hits Allowed",
    "pitcher_walks_allowed": "Pitcher Walks Allowed",
    # -- AFL (Australian rules) -- match_winner (top of this dict) doubles as
    # the AFL head-to-head key (same two-way proposition; AFL's 2-way H2H
    # offers no draw selection -- a drawn match refunds, so backing both
    # sides stays a safe arb). The rest are AFL-specific vocabulary, each a
    # plain two-way proposition verified live on Sportsbet (see
    # docs/sportsbet_afl.txt): the Line (point spread), the whole-game points
    # total, and per-player Over/Under count-stats. Same sport-extension
    # pattern the MLB block above follows.
    "afl_line": "Line",
    "afl_total_points": "Total Points",
    # Whole-match and per-team total GOALS (not points) Over/Under -- a clean
    # two-way O/U on the goal count, offered by ~6 books, so it arbs cross-bookie
    # exactly like afl_total_points. Distinct key from _points (goals != points;
    # a book lists both). Verified live 2026-07-24.
    "afl_total_goals": "Total Goals",
    "afl_team_total_goals": "Team Total Goals",
    # Per-team whole-game points total ("Melbourne Over 88.5") -- a clean two-way
    # Over/Under, live-verified on Palmerbet and PlayUp (both offer it, so it
    # arbs cross-bookie), added the same way the NRL team-total key was.
    "afl_team_total_points": "Team Total Points",
    "afl_player_disposals": "Player Disposals",
    "afl_player_goals": "Player Goals",
    "afl_player_marks": "Player Marks",
    "afl_player_tackles": "Player Tackles",
    "afl_player_kicks": "Player Kicks",
    "afl_player_handballs": "Player Handballs",
    "afl_player_clearances": "Player Clearances",
    "afl_player_fantasy": "Player Fantasy Points",
    # Whole-match first/last goalscorer -- a single market listing every player
    # (each a bare-name outcome), offered by nearly every book. Aligned for
    # side-by-side display only, NOT arb-verified (see is_verified_market /
    # _AFL_DISPLAY_ONLY_KEYS): the priced player list is never exhaustive (bench
    # players omitted, "any other player" worded differently per book), so the
    # outcome set can't be trusted mutually-exclusive-AND-exhaustive the way arb
    # math needs -- same "aligned but not underwritten" treatment as correct
    # score. The bare player names cluster across books through names_match, no
    # per-book label normalisation needed (team tags like "(MEL)"/"(Geelong
    # Cats)" and picklebet's "Player goals - X First goalscorer (Match)" wrapper
    # are absorbed; verified live 2026-07-24 Melbourne v Geelong).
    "afl_first_goal": "First Goalscorer",
    "afl_last_goal": "Last Goalscorer",
    # Whole-match winning-margin markets, one key per DISTINCT band partition
    # (a book's market only aligns with another's if their outcome bands are the
    # identical mutually-exclusive-and-exhaustive set -- verified live 2026-07-24
    # across the whole AFL slate). The band boundaries genuinely differ between
    # books (Betfair caps 20pt bands at 60+, Ladbrokes at 100+; PointsBet shifts
    # the edges to 1-20; the 10pt-band caps vary 80+/90+/100+), so those
    # non-matching schemes stay namespaced rather than being force-merged. Only
    # these three partitions recur identically across >=3 books:
    #   _25    two-way cut at 25:  {TEAM 1-24, TEAM 25+, Draw}
    #   _40    two-way cut at 40:  {TEAM 1-39, TEAM 40+, Draw}
    #   _20band four 20pt bands:   {TEAM 1-19/20-39/40-59/60+, Draw}
    # Outcome labels are canonicalised to "{team} {band}" (normalize_afl_margin_
    # label) so a book's "Melbourne to win by 1-24"/"...by 25 or more"/"Win By
    # 25+" all cluster with another's plain "Melbourne 1-24"/"25+". Display-only
    # for now (see _AFL_DISPLAY_ONLY_KEYS): the bands ARE MECE with a Draw leg,
    # but cross-book draw handling (some books omit the Draw outcome) isn't
    # trusted enough to run arb math on yet.
    "afl_margin_25": "Winning Margin (1-24 / 25+)",
    "afl_margin_40": "Winning Margin (1-39 / 40+)",
    "afl_margin_20band": "Winning Margin (20pt Bands)",
    #   _10band four+ 10pt bands to 100+: {TEAM 1-9/10-19/.../90-99/100+, Draw}
    #          (betright/ladbrokes; sportsbet's "Super Margin" caps at 90-99 -> out)
    #   _exact per-point:                 {TEAM by 1..59, TEAM 60+, Draw}
    #          (ladbrokes/sportsbet/unibet/tabtouch/palmerbet; the 2pt-band "Exact
    #           Winning Margin II"/tab variant is a different partition -> out)
    "afl_margin_10band": "Winning Margin (10pt Bands)",
    "afl_margin_exact": "Exact Winning Margin",
    # -- NRL (rugby league) -- match_winner doubles as the NRL head-to-head
    # key (same as AFL/MLB). NRL-specific two-way vocabulary, verified live on
    # Sportsbet (see docs/sportsbet_nrl.txt): line, whole-match and per-team /
    # per-half points totals, total tries, and per-player Over/Under stats.
    "nrl_line": "Line",
    "nrl_total_points": "Total Match Points",
    "nrl_team_total_points": "Team Total Points",
    "nrl_first_half_total_points": "1st Half Total Points",
    "nrl_second_half_total_points": "2nd Half Total Points",
    # Per-half total tries -- clean 2-way Over/Under, same shape as the half
    # total points, offered by betr/betright/pointsbet/tab/tabtouch/unibet.
    # Verified arb-able (a plain O/U on a count); added as normal keys.
    "nrl_first_half_total_tries": "1st Half Total Tries",
    "nrl_second_half_total_tries": "2nd Half Total Tries",
    # Per-(team, half) totals -- a specific team's points/tries in one half.
    # Widely offered (betr/ladbrokes/playup/sportsbet/tab/tabtouch/unibet/
    # picklebet); each book carries the team in the market name/criterion and a
    # bare Over/Under, reattached in the client so rows cluster per team+half.
    # Clean 2-way O/U -> arb-verified.
    "nrl_team_first_half_total_points": "1st Half Team Total Points",
    "nrl_team_second_half_total_points": "2nd Half Team Total Points",
    "nrl_team_first_half_total_tries": "1st Half Team Total Tries",
    "nrl_team_second_half_total_tries": "2nd Half Team Total Tries",
    "nrl_total_tries": "Total Tries",
    "nrl_team_total_tries": "Team Total Tries",
    "nrl_player_tries": "Player Tries",
    "nrl_player_points": "Player Points Scored",
    "nrl_player_tackles": "Player Tackles",
    "nrl_player_run_metres": "Player Run Metres",
    # -- NRL markets added by the cross-bookie coverage sweep (train fixture
    # Canberra Raiders v Wests Tigers, verified live 2026-07-24; re-verified on
    # test fixture North Queensland Cowboys v Brisbane Broncos). Every one of
    # these already reached the board as a `{bookie}_only:` fallback on 5-11
    # books apiece -- the client fetches and builds them already, so mapping the
    # align_key is the whole change. ALL are display-only (see
    # _NRL_DISPLAY_ONLY_KEYS): they line up under one header for side-by-side
    # price comparison but are NOT arb-verified, so the arb counter never runs
    # on them. Reasons per key are with _NRL_DISPLAY_ONLY_KEYS.
    #
    # nrl_first_tryscorer -- whole-match first tryscorer, one market listing
    # every player as a bare-name outcome (betr/betright/crownbet/playup/
    # pointsbet/sportsbet "1st Try"/tab "1st Try Scorer"/tradiebet). Same shape
    # and treatment as afl_first_goal: the priced player list is never
    # exhaustive (bench omitted, "no tryscorer" worded differently), so it's
    # aligned-for-display only. Bare player names cluster via names_match; the
    # per-book "(Can)"/"(Canberra Raiders)" team tags and tradiebet's "Surname,
    # First" form are absorbed the same way the anytime-tryscorer rows are.
    # Team-scoped ("Home Team First Tryscorer"), 2nd-half and exacta/quinella
    # siblings deliberately stay namespaced (different propositions).
    "nrl_first_tryscorer": "First Try Scorer",
    # nrl_last_tryscorer -- whole-match last tryscorer, the mirror of
    # nrl_first_tryscorer and treated identically (bare-name players, aligned for
    # display only, team-scoped/half siblings stay namespaced). betr/betright/
    # playup/pointsbet/sportsbet "Last Try"/tab "Last Try Scorer"/tradiebet.
    "nrl_last_tryscorer": "Last Try Scorer",
    # nrl_first_half_result / nrl_second_half_result -- the 3-way half result
    # {home, Draw, away} (betr "Half-Time Result"/betright "First Half Result"/
    # ladbrokes "1st Half Betting"/playup "1st Half Winner"/picklebet 3-way/
    # sportsbet "1st Half Head to Head"/tab "1st Half Result"/tradiebet "1st
    # Half Result (3 Way)"/Kambi "Half Time (3-way)"). The 2-way draw-no-bet
    # half markets (betr "Half-Time Result 2-Way", tab "1st Half Head to Head",
    # pointsbet/ladbrokes "1st Half Match Betting") are a DIFFERENT proposition
    # (draw refunds vs draw loses) and are deliberately NOT mapped here -- only
    # the genuine 3-way is. Display-only: MECE as a 3-way, but not promoted to
    # arb until the 3-way-with-Draw path through build_outcome_rows/the arb
    # counter is confirmed as safe as the 2-way match_winner one.
    "nrl_first_half_result": "1st Half Result",
    "nrl_second_half_result": "2nd Half Result",
    # nrl_first_half_line / nrl_second_half_line -- the 2-way per-half points
    # handicap, same shape as nrl_line (betr "1st Half Handicap"/betright/
    # ladbrokes/playup/pointsbet/picklebet/sportsbet/tab/tabtouch+unibet "Line -
    # 1st Half"/tradiebet). The Kambi 3-way "3-Way Line - 1st Half" (a handicap
    # WITH a Draw leg) is a different market and stays namespaced. Display-only:
    # some books (ladbrokes/sportsbet) emit the half handicap with bare-team
    # outcome labels carrying no line number, so the lines can't be trusted to
    # bucket cleanly the way arb math on a handicap needs -- aligned for the
    # header, not underwritten.
    "nrl_first_half_line": "1st Half Line",
    "nrl_second_half_line": "2nd Half Line",
    # nrl_first_to_score -- 2-way first team to score any points (betr/betright/
    # ladbrokes/tab "1st Team to Score"/Kambi "First Team to Score - Including
    # Overtime"/tradiebet/sportsbet "Team to Score First"). Distinct from "Team
    # to Score 1st TRY" (a 3-way with a Neither leg) which stays namespaced.
    # Display-only for now: a 0-0 result is vanishingly rare but the two-way
    # exhaustiveness isn't hand-confirmed across books, so aligned not arb'd.
    "nrl_first_to_score": "First Team to Score",
    # -- Second coverage-sweep pass (deferred categories, verified live
    # 2026-07-24 on the same train/test fixtures). All display-only.
    #
    # nrl_half_time_full_time -- the 9-cell {HT winner} x {FT winner} double
    # (betr/betright/crownbet/ladbrokes "... Double"/picklebet/playup "...
    # Double"/pointsbet/sportsbet/tab "Half/Full Double"/tradiebet). One fixed
    # partition on every book; only the outcome-label FORMAT differs ("A/A",
    # "A / A", "A - A", "A-A"), normalised to "{HT} / {FT}" with an order index
    # in build_outcome_rows so the ordered pair "A/B" never merges with "B/A".
    # Kambi's coded "2/1"/"X/2" form (unibet/tabtouch) is deliberately NOT
    # mapped: 1/2 are home/away codes and the moneyline row order isn't a
    # trustworthy home/away signal, so decoding them risks swapping a book's
    # home/home onto another's away/away. tab's "Halftime/Fulltime Margin" (a
    # margin-double, not a result-double) stays namespaced.
    "nrl_half_time_full_time": "Half Time / Full Time",
    # nrl_margin / nrl_margin_exact -- winning-margin markets. A single band key
    # rather than AFL's one-key-per-partition scheme: a band outcome ("win by
    # 1-12") is a self-contained proposition, so clustering by the normalised
    # "{team} {band}" label lines up whatever books share that exact band and
    # leaves the rest as their own rows -- correct across differing partitions
    # without hand-pinning each book's scheme (safe only because these are
    # display-only; arb math WOULD need the MECE partition AFL splits out). The
    # per-point "Exact Winning Margin" family is split off into its own key so a
    # 60-row exact ladder doesn't swamp the band rows. Half-scoped, combo/double,
    # one-team "N+" ladders and the 3-way "Triple Margin"/"Tri Bet" stay
    # namespaced.
    "nrl_margin": "Winning Margin",
    "nrl_margin_exact": "Exact Winning Margin",
    # -- NFL (American football) -- match_winner (top of this dict) doubles as
    # the NFL head-to-head moneyline, the same shared two-way key MLB/AFL/NRL
    # reuse. Only the whole-game two-way markets a human has confirmed live are
    # given keys here, one bookie at a time (the NFL rollout started while the
    # season was still weeks off, so only the core markets -- point spread and
    # total -- were open to verify; player props, scorers, half/quarter and
    # team-total variants get their own keys as each is confirmed live, exactly
    # like the incremental MLB/AFL vocab above). Everything else stays
    # namespaced ({bookie}_only:) until verified.
    #
    # nfl_line -- the 2-way point spread ("Handicap Betting"/"Handicap" on
    # Sportsbet: each team its own signed line, a clean complementary pair).
    # The 3-way push-inclusive variant ("Handicap Betting (Inc. Tie)") carries
    # a Tie leg and is NOT this market -- it stays namespaced so it can never
    # arb against the clean 2-way.
    "nfl_line": "Line",
    # nfl_total_points -- the whole-game Over/Under on total points scored
    # ("Total Match Points"/"Total Points" on Sportsbet). Plain 2-way over/under.
    "nfl_total_points": "Total Points",
    # -- NBA (basketball) -- match_winner doubles as the NBA head-to-head
    # (overtime included on every book: there is no draw). Same rule as NFL:
    # only the whole-game 2-way point spread and Over/Under total get shared
    # keys; quarters/halves, team totals, 3-way/"inc. tie" handicaps, race-to
    # and player props stay namespaced until hand-verified per book.
    "nba_line": "Line",
    "nba_total_points": "Total Points",
    # -- College (NCAA) -- ncaab = D1 men's basketball, ncaaf = FBS+FCS
    # football. Same three whole-game two-way markets, each book's college
    # market names checked live against its NBA/NFL ones (see
    # rekey_categories): the point spread and the Over/Under total.
    "ncaab_line": "Line",
    "ncaab_total_points": "Total Points",
    "ncaaf_line": "Line",
    "ncaaf_total_points": "Total Points",
}
# -- US-league sub-markets (NBA / NFL / NCAAB / NCAAF) -- one vocabulary per
# sport, built from these suffixes. Each is a clean two-way, keyed only where a
# book's market was checked live to be exactly this proposition:
#   h1_line / h1_total_points   1st-half point spread / total (a half never
#                               includes overtime, so every book means the
#                               same thing)
#   q1_line / q1_total_points   1st-quarter spread / total (NBA, NFL, NCAAF --
#                               men's college basketball plays halves)
#   team_total_points           one team's full-game points Over/Under,
#                               overtime included; labelled "{Team} Over 23.5"
#                               and team-resolved like the spread
#   total_odd_even              full-game total points Odd/Even, OT included
#   overtime                    "Will there be overtime?" Yes/No
# Half/quarter MONEYLINES live in NFL_GAME_MARKETS, split by how a tied period
# settles -- the one thing that makes two books' "1st Half Winner" different
# bets: `{p}_moneyline` = two-way, tie refunded (every AU book, Pinnacle,
# Kambi's "Draw No Bet"); `{p}_moneyline_5050` = two-way, tie pays 50-50
# (Polymarket, per each market's own rules); `{p}_result` = three-way with a
# Tie leg. Spreads/totals at .5 can't tie, and whole-number ones push
# identically everywhere.
US_SUBMARKETS = {
    "h1_line": "1st Half Line",
    "h1_total_points": "1st Half Total Points",
    "q1_line": "1st Quarter Line",
    "q1_total_points": "1st Quarter Total Points",
    "team_total_points": "Team Total Points",
    "total_odd_even": "Total Points Odd/Even",
    "overtime": "Overtime",
}
US_TEAM_SUBJECT_SUFFIXES = ("line", "h1_line", "q1_line", "team_total_points")
for _sport in ("nba", "nfl", "ncaab", "ncaaf"):
    for _suffix, _label in US_SUBMARKETS.items():
        if _sport == "ncaab" and _suffix.startswith("q1_"):
            continue
        _LABELS[f"{_sport}_{_suffix}"] = _label

# NFL player props (us_player_props.py maps every book onto these; see its
# module docstring for the per-book evidence). Every count/yardage stat is one
# key whose outcomes read "{Player} Over 69.5" / "{Player} Under 69.5": a
# book's "N+" milestone ("Derrick Henry 70+ Rushing Yards") is exactly Over
# N-0.5, and an anytime / 2+ / 3+ touchdown scorer is Over 0.5 / 1.5 / 2.5 on
# player_touchdowns. All are full game including overtime unless the key says
# h1_/q1_. The scorer-ORDER markets (first / last / a team's first TD) are
# many-way, not a two-way, and each book adds its own "no touchdown" / D/ST /
# "any other" legs, so they're aligned for display only (NFL_PLAYER_DISPLAY_ONLY).
NFL_PLAYER_PROPS = {
    "player_touchdowns": "Player Touchdowns (Anytime / 2+ / 3+)",
    "player_h1_touchdowns": "1st Half Player Touchdowns",
    "player_q1_touchdowns": "1st Quarter Player Touchdowns",
    "player_q2_touchdowns": "2nd Quarter Player Touchdowns",
    "player_q3_touchdowns": "3rd Quarter Player Touchdowns",
    "player_q4_touchdowns": "4th Quarter Player Touchdowns",
    "player_h2_touchdowns": "2nd Half Player Touchdowns (incl. OT)",
    "player_first_td": "First Touchdown Scorer",
    "player_last_td": "Last Touchdown Scorer",
    "player_team_first_td": "Team First Touchdown Scorer",
    "player_pass_yards": "Player Passing Yards",
    "player_pass_tds": "Player Passing Touchdowns",
    "player_pass_completions": "Player Pass Completions",
    "player_pass_attempts": "Player Pass Attempts",
    "player_interceptions": "Player Interceptions Thrown",
    "player_rush_yards": "Player Rushing Yards",
    "player_rush_attempts": "Player Rushing Attempts",
    "player_rec_yards": "Player Receiving Yards",
    "player_receptions": "Player Receptions",
    "player_rush_rec_yards": "Player Rushing + Receiving Yards",
    "player_pass_rush_yards": "Player Passing + Rushing Yards",
    "player_longest_reception": "Player Longest Reception",
    "player_longest_rush": "Player Longest Rush",
    "player_longest_pass": "Player Longest Pass Completion",
    "player_h1_pass_yards": "1st Half Player Passing Yards",
    "player_h1_pass_tds": "1st Half Player Passing Touchdowns",
    "player_h1_rush_yards": "1st Half Player Rushing Yards",
    "player_h1_rec_yards": "1st Half Player Receiving Yards",
    "player_h1_receptions": "1st Half Player Receptions",
}
# NFL game-level two-ways beyond US_SUBMARKETS, aligned by us_player_props'
# GAME_RULES (each book's market name checked live 2026-11-04). Touchdown counts
# include every touchdown (offence, defence, special teams) and overtime; the
# 2nd half includes overtime (only books that say so are mapped); Q2-Q4 are
# regulation quarters. Team keys are labelled "{Team} Over 6.5", team-resolved.
NFL_GAME_MARKETS = {
    "total_touchdowns": "Total Touchdowns",
    "h1_total_touchdowns": "1st Half Total Touchdowns",
    "team_total_touchdowns": "Team Total Touchdowns",
    "h1_team_total_touchdowns": "1st Half Team Total Touchdowns",
    "h1_team_total_points": "1st Half Team Total Points",
    "q1_team_total_points": "1st Quarter Team Total Points",
    "q2_line": "2nd Quarter Line",
    "q2_total_points": "2nd Quarter Total Points",
    "q3_line": "3rd Quarter Line",
    "q3_total_points": "3rd Quarter Total Points",
    "q4_line": "4th Quarter Line",
    "q4_total_points": "4th Quarter Total Points",
    "h2_line": "2nd Half Line (incl. OT)",
    "h2_total_points": "2nd Half Total Points (incl. OT)",
    "h2_team_total_points": "2nd Half Team Total Points (incl. OT)",
    # Period moneylines (aligned 2026-11-04 on JAX @ BAL). Every book's two-way
    # half/quarter winner REFUNDS a tie: checked from the prices themselves --
    # each book's two legs sum to ~1.04-1.09 implied, the same overround as its
    # full-game moneyline, where a tie-loses-both market would sum to ~0.97 (a
    # 1H tie is ~10%, a Q1 tie ~25%, per the same books' three-ways). Pinnacle
    # period 1 = 1st half, 3 = 1st quarter (3.64/1.315 and 2.96/1.429 against
    # the books' 1H/Q1 draw-no-bets). Polymarket's resolve 50-50 on a tie (each
    # market's rules) -- a different bet (the tie returns half a share, not the
    # stake), so its own key; never on the same row as a refund price.
    "h1_moneyline": "1st Half Moneyline (tie refunded)",
    "q1_moneyline": "1st Quarter Moneyline (tie refunded)",
    "q2_moneyline": "2nd Quarter Moneyline (tie refunded)",
    "q3_moneyline": "3rd Quarter Moneyline (tie refunded)",
    "q4_moneyline": "4th Quarter Moneyline (tie refunded)",
    "h2_moneyline": "2nd Half Moneyline (incl. OT, tie refunded)",
    "h1_moneyline_5050": "1st Half Moneyline (tie pays 50-50)",
    "q1_moneyline_5050": "1st Quarter Moneyline (tie pays 50-50)",
    # Three-ways: {Team} / Tie / {Team}. result_3way is regulation time (60
    # minutes: PointsBet "Moneyline 3 Way", Kambi "Result at end of Quarter 4").
    "result_3way": "Result (regulation, 3-way)",
    "h1_result": "1st Half Result (3-way)",
    "q1_result": "1st Quarter Result (3-way)",
    "q2_result": "2nd Quarter Result (3-way)",
    "q3_result": "3rd Quarter Result (3-way)",
    "q4_result": "4th Quarter Result (3-way)",
    "h2_result": "2nd Half Result (incl. OT, 3-way)",
    "q1_touchdown": "1st Quarter Touchdown (Yes/No)",
    "h1_total_odd_even": "1st Half Total Points Odd/Even",
    "q1_total_odd_even": "1st Quarter Total Points Odd/Even",
    # "{Team} Odd" / "{Team} Even", full game incl. OT. NOT team-resolved:
    # us_teams.resolve reads "Baltimore Ravens Odd" as BAL, which would put a
    # team's Odd and Even legs on one row; plain names_match keeps them apart.
    "team_total_odd_even": "Team Total Points Odd/Even",
    # each team scores at least one point in that (regulation) quarter
    "q1_both_teams_score": "Both Teams to Score - 1st Quarter",
    "q2_both_teams_score": "Both Teams to Score - 2nd Quarter",
    "q3_both_teams_score": "Both Teams to Score - 3rd Quarter",
    "q4_both_teams_score": "Both Teams to Score - 4th Quarter",
    # 1+ successful two-point conversion in the game, OT included (Polymarket's
    # "Total Two-Point Conversions O/U 0.5": Over == Yes)
    "two_point_conversion": "Successful 2-Point Conversion (Yes/No)",
    # Display-only many-ways (NFL_GAME_DISPLAY_ONLY).
    "half_time_full_time": "Half Time / Full Time",
    "winning_margin": "Winning Margin (incl. OT)",
    "h1_winning_margin": "1st Half Winning Margin",
    "highest_scoring_half": "Highest Scoring Half",
    "highest_scoring_quarter": "Highest Scoring Quarter",
    "first_team_to_score": "First Team to Score",
    "first_team_field_goal": "First Team to Kick a Field Goal",
    "first_scoring_play": "First Scoring Play",
    "team_win_both_halves": "Team to Win Both Halves",
    "team_score_every_quarter": "Team to Score in Every Quarter",
    "first_td_winner_double": "1st Touchdown Scorer / Match Winner Double",
    "anytime_td_winner_double": "Anytime Touchdown Scorer / Match Winner Double",
}
# Numbered families, one key per N (so each N is its own clean market):
#   race_to_{n}            first to N points: {Team} / {Team} / Neither
#   tribet_{n}             {Team} by N+1 or more / {Team} by N+1 or more /
#                          Neither (either team by N or less, a tie included):
#                          TAB "Tri Bet 1-7" == Sportsbet "Tri-Bet" ("Either
#                          Team 7 or Less"); BetRight "Tribet 6.5" ("Win By
#                          7+" / "Any Other Result") is tribet_6
#   both_teams_points_{n}  both teams score N+ points: Yes / No (BetR's "Each
#                          Team Over N-0.5" is the Yes leg; its "Each Team
#                          Under" is NOT the No leg -- No is "at least one
#                          under" -- so it's dropped)
NFL_NUMBERED_GAME_MARKETS = {
    **{f"race_to_{n}": f"Race to {n} Points" for n in range(1, 71)},
    **{f"tribet_{n}": f"Tri-Bet (either team by {n} or less)" for n in range(1, 41)},
    **{f"both_teams_points_{n}": f"Both Teams to Score {n}+ Points" for n in range(1, 71)},
}
NFL_GAME_DISPLAY_SUFFIXES = (
    "half_time_full_time", "winning_margin", "h1_winning_margin", "highest_scoring_half",
    "highest_scoring_quarter", "first_team_to_score", "first_team_field_goal", "first_scoring_play",
    "team_win_both_halves", "team_score_every_quarter", "first_td_winner_double", "anytime_td_winner_double",
)
# Basketball player props (NBA, and NCAAB on the same vocabulary): one key per
# stat, "{Player} Over 22.5"/"Under", full game including overtime. A double-
# / triple-double is Over 0.5 on its own key. First basket / a team's first
# basket / most points are many-way and display-only.
BASKETBALL_PLAYER_PROPS = {
    "player_points": "Player Points",
    "player_rebounds": "Player Rebounds",
    "player_assists": "Player Assists",
    "player_threes": "Player Threes Made",
    "player_pra": "Player Points + Rebounds + Assists",
    "player_pts_reb": "Player Points + Rebounds",
    "player_pts_ast": "Player Points + Assists",
    "player_reb_ast": "Player Rebounds + Assists",
    "player_steals": "Player Steals",
    "player_blocks": "Player Blocks",
    "player_double_double": "Player Double-Double",
    "player_triple_double": "Player Triple-Double",
    "player_first_basket": "First Basket Scorer",
    "player_first_team_basket": "Team First Basket Scorer",
    "player_most_points": "Player To Score Most Points",
}
# Sport families: college runs on its pro league's vocabulary (every book's
# college path runs its pro parser -- see as_sport_key).
FOOTBALL_SPORTS = ("nfl", "ncaaf")
BASKETBALL_SPORTS = ("nba", "ncaab")
PLAYER_PROPS_BY_SPORT = {
    **{sp: NFL_PLAYER_PROPS for sp in FOOTBALL_SPORTS},
    **{sp: BASKETBALL_PLAYER_PROPS for sp in BASKETBALL_SPORTS},
}
NFL_GAME_TEAM_SUFFIXES = (
    "team_total_touchdowns", "h1_team_total_touchdowns", "h1_team_total_points", "q1_team_total_points",
    "q2_line", "q3_line", "q4_line", "h2_line", "h2_team_total_points",
    # outcomes are a bare team (or Tie / Neither -- see _NON_TEAM_SUBJECTS)
    "h1_moneyline", "q1_moneyline", "q2_moneyline", "q3_moneyline", "q4_moneyline", "h2_moneyline",
    "h1_moneyline_5050", "q1_moneyline_5050",
    "result_3way", "h1_result", "q1_result", "q2_result", "q3_result", "q4_result", "h2_result",
    "first_team_to_score", "first_team_field_goal", "team_win_both_halves", "team_score_every_quarter",
    *(s for s in NFL_NUMBERED_GAME_MARKETS if not s.startswith("both_teams_points_")),
)
for _sp in FOOTBALL_SPORTS:
    for _suffix, _label in {**NFL_GAME_MARKETS, **NFL_NUMBERED_GAME_MARKETS}.items():
        _LABELS[f"{_sp}_{_suffix}"] = _label
NFL_GAME_DISPLAY_ONLY = frozenset(f"{sp}_{s}" for sp in FOOTBALL_SPORTS for s in NFL_GAME_DISPLAY_SUFFIXES)
# Basketball half markets beyond US_SUBMARKETS (each book's name checked live
# 2026-11-04; the 2nd half includes overtime, as every mapped book says).
BASKETBALL_GAME_MARKETS = {
    "h1_team_total_points": "1st Half Team Total Points",
    "h2_line": "2nd Half Line (incl. OT)",
    "h2_total_points": "2nd Half Total Points (incl. OT)",
    "q4_line": "4th Quarter Line",
}
BASKETBALL_GAME_TEAM_SUFFIXES = ("h1_team_total_points", "h2_line", "q4_line")
for _sp in BASKETBALL_SPORTS:
    for _suffix, _label in BASKETBALL_GAME_MARKETS.items():
        _LABELS[f"{_sp}_{_suffix}"] = _label
_DISPLAY_SUFFIXES = (
    "player_first_td", "player_last_td", "player_team_first_td",
    "player_first_basket", "player_first_team_basket", "player_most_points",
)
PLAYER_PROP_KEYS = frozenset(f"{sp}_{s}" for sp, table in PLAYER_PROPS_BY_SPORT.items() for s in table)
PLAYER_DISPLAY_ONLY = frozenset(k for k in PLAYER_PROP_KEYS if k.split("_", 1)[1] in _DISPLAY_SUFFIXES)
for _sp, _table in PLAYER_PROPS_BY_SPORT.items():
    for _suffix, _label in _table.items():
        _LABELS[f"{_sp}_{_suffix}"] = _label
# Back-compat names (NFL-first code paths).
NFL_PLAYER_KEYS = PLAYER_PROP_KEYS
NFL_PLAYER_DISPLAY_ONLY = PLAYER_DISPLAY_ONLY

_ORDINALS = {1: "1st", 2: "2nd", 3: "3rd", 4: "4th", 5: "5th"}
for _n, _word in _ORDINALS.items():
    _LABELS[f"set{_n}_winner"] = f"{_word} Set Winner"
    _LABELS[f"set{_n}_total_games"] = f"{_word} Set Total Games"
    _LABELS[f"set{_n}_games_handicap"] = f"{_word} Set Handicap (Games)"
    _LABELS[f"set{_n}_set_handicap"] = f"{_word} Set Handicap"
    _LABELS[f"set{_n}_total_sets"] = f"{_word} Set Total Sets"
    _LABELS[f"set{_n}_correct_score"] = f"{_word} Set Correct Score"

_ORDER = [
    "match_winner",
    "match_set_handicap",
    "match_total_sets",
    "match_set_betting",
    "match_set_exacta",
    "match_games_handicap",
    "match_total_games",
    "player_games_won",
    "player_sets_won",
    "set1_winner",
    "set1_total_games",
    "set1_games_handicap",
    "set1_correct_score",
    "set2_winner",
    "set2_total_games",
    "set2_games_handicap",
    "set2_correct_score",
    # -- MLB -- match_winner (top of this list) is shared with tennis.
    "game_run_line",
    "game_total_runs",
    "team_total_runs",
    "first5_run_line",
    "first5_total_runs",
    "nrfi",
    "extra_innings",
    "player_hits",
    "player_runs",
    "player_rbis",
    "player_total_bases",
    "player_doubles",
    "player_singles",
    "player_triples",
    "player_stolen_bases",
    "player_walks",
    "player_strikeouts",
    "player_hits_runs_rbis",
    "player_home_runs",
    "pitcher_strikeouts",
    "pitcher_outs_recorded",
    "pitcher_hits_allowed",
    "pitcher_walks_allowed",
    # -- AFL -- match_winner (top of this list) is shared.
    "afl_line",
    "afl_total_points",
    "afl_total_goals",
    "afl_team_total_points",
    "afl_team_total_goals",
    "afl_player_disposals",
    "afl_player_goals",
    "afl_player_marks",
    "afl_player_tackles",
    "afl_player_kicks",
    "afl_player_handballs",
    "afl_player_clearances",
    "afl_player_fantasy",
    "afl_first_goal",
    "afl_last_goal",
    "afl_margin_25",
    "afl_margin_40",
    "afl_margin_20band",
    "afl_margin_10band",
    "afl_margin_exact",
    # -- NRL -- match_winner is shared.
    "nrl_line",
    "nrl_first_half_line",
    "nrl_second_half_line",
    "nrl_first_half_result",
    "nrl_second_half_result",
    "nrl_first_to_score",
    "nrl_half_time_full_time",
    "nrl_margin",
    "nrl_margin_exact",
    "nrl_total_points",
    "nrl_team_total_points",
    "nrl_first_half_total_points",
    "nrl_second_half_total_points",
    "nrl_total_tries",
    "nrl_team_total_tries",
    "nrl_first_half_total_tries",
    "nrl_second_half_total_tries",
    "nrl_team_first_half_total_points",
    "nrl_team_second_half_total_points",
    "nrl_team_first_half_total_tries",
    "nrl_team_second_half_total_tries",
    "nrl_first_tryscorer",
    "nrl_last_tryscorer",
    "nrl_player_tries",
    "nrl_player_points",
    "nrl_player_tackles",
    "nrl_player_run_metres",
    # NFL
    "nfl_line",
    "nfl_total_points",
    # NBA
    "nba_line",
    "nba_total_points",
    # College
    "ncaab_line",
    "ncaab_total_points",
    "ncaaf_line",
    "ncaaf_total_points",
]
# Each US sport's sub-markets sort straight after its spread/total, in the
# US_SUBMARKETS order.
for _sport in ("nfl", "nba", "ncaab", "ncaaf"):
    _at = _ORDER.index(f"{_sport}_total_points") + 1
    _ORDER[_at:_at] = [f"{_sport}_{suffix}" for suffix in US_SUBMARKETS if f"{_sport}_{suffix}" in _LABELS]
# Game extras (football), then player props, sort after each sport's game
# sub-markets.
for _sp, _table in PLAYER_PROPS_BY_SPORT.items():
    _at = _ORDER.index(f"{_sp}_overtime") + 1
    _extra = (
        [*NFL_GAME_MARKETS, *NFL_NUMBERED_GAME_MARKETS] if _sp in FOOTBALL_SPORTS else list(BASKETBALL_GAME_MARKETS)
    )
    _ORDER[_at:_at] = [f"{_sp}_{suffix}" for suffix in (*_extra, *_table)]


# The per-set "score after N games" checkpoint markets -- the exact set
# scoreline once a fixed number of games have been played (Ladbrokes "Set 1
# score after 6 games", Palmerbet/Sportsbet "1st Set Score after 6 games",
# PlayUp "Set 1 Score after 6 Games"; outcomes "Ayla Aksu 4-2"/"Daria Snigur
# 5-1" plus a tie "Draw 3-3"/"3-3"/"Tie 3-3"). BOTH numbers go into the key:
# the set, and the games-played checkpoint. "after 2" / "after 4" / "after 6"
# are disjoint outcome spaces (a 4-2 cannot occur after 2 games) that must
# never collapse together, exactly as set1_ and set2_ must not -- so the key is
# a full family (set{n}_score_after_{m}), not a single vocabulary entry, and its
# canonical header label is synthesised rather than enumerated in _LABELS.
#
# The player scorelines cluster across books on (subject, point) like correct
# score does; the level tie, worded differently per book ("Draw 3-3"/"3-3"/"Tie
# 3-3"), is collapsed to one row via _TIE_LABEL_RE so it lines up too.
#
# Aligned for side-by-side display only, NOT arb-verified (see
# is_verified_market): like the correct-score keys it carries the scoreline in
# the outcome label -- extract_point reads "4-2" as -2 purely to bucket the rows
# -- so the rows are a display/clustering convenience, not a money signal this
# app underwrites. TAB's version ("Set 1 Aksu A 4-2") is deliberately left
# namespaced for the same lossy "Surname Initial" reason its Set Correct Score
# is (see tab_align_key).
_SCORE_AFTER_RE = re.compile(r"^set(\d+)_score_after_(\d+)$")


def _ordinal(n: int) -> str:
    return _ORDINALS.get(n, f"{n}th")


def _score_after_label(align_key: str) -> str | None:
    if match := _SCORE_AFTER_RE.match(align_key):
        set_n, games = int(match.group(1)), int(match.group(2))
        return f"{_ordinal(set_n)} Set Score After {games} Games"
    return None


def _race_to_label(align_key: str) -> str | None:
    if match := _NRL_RACE_TO_RE.match(align_key):
        return f"Race to {int(match.group(1))} Points"
    return None


def label_for(align_key: str, fallback: str) -> str:
    if (synthesised := _score_after_label(align_key)) is not None:
        return synthesised
    if (synthesised := _race_to_label(align_key)) is not None:
        return synthesised
    return _LABELS.get(align_key, fallback)


def moneyline_category_from_event(event: NormalizedEvent) -> PropCategory | None:
    """Synthesize a match_winner category straight from the live-polled
    moneyline (NormalizedEvent) -- the same odds already feeding the Overview
    grid, refreshed on that bookie's own poll/bulk-fetch cadence independently
    of the much heavier per-match props fetch the detail sheet otherwise
    depends on for this row. Used as a fallback (see web/app.py) so a bookie
    whose props fetch is slow, erroring, or simply hasn't been swept yet for a
    just-matched fixture still shows a Match Winner row instead of a blank one
    -- the price is already sitting in memory either way.

    None when either side's price is missing (suspended/unavailable) -- a
    one-legged "market" isn't a usable fallback."""
    if event.odds_a is None or event.odds_b is None:
        return None
    # The order-book refs, ladders and limits ride along (NormalizedEvent
    # book_ref_*/levels_*/max_stake_*), so the +EV model's moneyline rows
    # record the same depth as every other market's.
    ref_a, ref_b = event.book_ref_a or (None, None), event.book_ref_b or (None, None)
    outcomes = [
        PropOutcome(
            label=event.side_a, price=event.odds_a, executable_price=event.executable_odds_a,
            available_size=event.available_size_a,
            book_condition_id=ref_a[0], book_token_id=ref_a[1],
            levels=event.levels_a, max_stake=event.max_stake_a,
        ),
        PropOutcome(
            label=event.side_b, price=event.odds_b, executable_price=event.executable_odds_b,
            available_size=event.available_size_b,
            book_condition_id=ref_b[0], book_token_id=ref_b[1],
            levels=event.levels_b, max_stake=event.max_stake_b,
        ),
    ]
    return PropCategory(
        align_key=_MONEYLINE_ALIGN_KEY,
        label=_LABELS[_MONEYLINE_ALIGN_KEY],
        lines=[PropLine(outcomes)],
    )


def sets_count_threshold_labels(counts: list[int]) -> list[str] | None:
    """Translate a set-count market's exhaustive outcomes ("2 Sets"/"3
    Sets", or Betfair's worded "Two Sets"/"Three Sets") into the
    Over/Under-threshold labels most bookies' match_total_sets already
    uses ("Under 2.5"/"Over 2.5"), so all of them cluster into one row.

    `counts` is the outcome set counts in outcome order; the returned
    labels come back in the same order. The set-count wording differs per
    bookie (digits on Sportsbet/Ladbrokes, words on Betfair) so parsing
    stays in each client, but the trust rule and the threshold arithmetic
    live here once: only exactly two outcomes whose counts differ by one
    is translatable. Anything else returns None and the caller leaves the
    market under its own namespaced key rather than force a lossy fit --
    a best-of-5 "Four Sets"/"Five Sets" pair is a different threshold, and
    a 3-way count shape can't be reduced to one Over/Under line at all."""
    if len(counts) != 2 or abs(counts[0] - counts[1]) != 1:
        return None
    threshold = min(counts) + 0.5
    return [f"{'Over' if count > threshold else 'Under'} {threshold:.1f}" for count in counts]


# AFL markets aligned for side-by-side display but deliberately NOT run through
# arb math (is_verified_market returns False for them), even though they live in
# _LABELS. Two reasons, both "the outcome set isn't a mutually-exclusive-AND-
# exhaustive two-or-more-way we'd underwrite":
#   * first/last goalscorer -- the priced player list is never exhaustive (bench
#     omitted; the "any other player" catch-all is worded differently per book or
#     absent), so Σ(1/price) across the shown players isn't a real book.
#   * winning-margin bands -- MECE with a Draw leg, but some books omit the Draw
#     outcome (e.g. Crownbet's 25+ market) so a cross-book Σ isn't trustworthy;
#     aligned for side-by-side viewing, not arbed. Same correct-score pattern.
_AFL_MARGIN_KEYS = frozenset(
    {"afl_margin_25", "afl_margin_40", "afl_margin_20band", "afl_margin_10band", "afl_margin_exact"}
)
_AFL_DISPLAY_ONLY_KEYS = frozenset({"afl_first_goal", "afl_last_goal"}) | _AFL_MARGIN_KEYS

# NRL markets aligned for side-by-side display but deliberately NOT arb-verified
# (added by the 2026-07-24 cross-bookie coverage sweep; see the _LABELS block for
# the per-key market lists and why each is display-only). In short:
#   * nrl_first_tryscorer -- non-exhaustive priced player list, same as
#     afl_first_goal.
#   * nrl_first_half_result / nrl_second_half_result -- genuine 3-way {home,
#     Draw, away}; MECE, but the 3-way-with-Draw path isn't confirmed through
#     arb math yet, so aligned not underwritten (the 2-way draw-no-bet siblings
#     are never mapped to these keys at all).
#   * nrl_first_half_line / nrl_second_half_line -- some books emit the half
#     handicap with bare-team labels carrying no line number, so the per-book
#     lines can't be trusted to bucket the way handicap arb math needs.
#   * nrl_first_to_score -- two-way exhaustiveness (0-0 edge case) not
#     hand-confirmed across books.
# Promoting any of these to arb-verified later is a deliberate, separately
# verified step -- keeping them here means a future maintainer can't do it by
# accident just by leaving them in _LABELS.
# The NRL winning-margin keys -- like _AFL_MARGIN_KEYS, their outcome labels are
# canonicalised to "{team} {band}" in build_outcome_rows so each book's band
# phrasing clusters. Display-only.
_NRL_MARGIN_KEYS = frozenset({"nrl_margin", "nrl_margin_exact"})
_FOOTBALL_MARGIN_KEYS = frozenset(
    f"{sp}_{s}" for sp in ("nfl", "ncaaf") for s in ("winning_margin", "h1_winning_margin")
)
_FOOTBALL_HTFT_KEYS = frozenset(f"{sp}_half_time_full_time" for sp in ("nfl", "ncaaf"))

_NRL_DISPLAY_ONLY_KEYS = frozenset({
    "nrl_first_tryscorer",
    "nrl_last_tryscorer",
    "nrl_first_half_result",
    "nrl_second_half_result",
    "nrl_first_half_line",
    "nrl_second_half_line",
    "nrl_first_to_score",
    "nrl_half_time_full_time",
}) | _NRL_MARGIN_KEYS

# Race-to-N-points markets (nrl_race_to_10, ..._40): a per-threshold family so a
# "race to 10" never lines up with a "race to 20". The threshold lives in the
# key (the outcomes are just team names + a Neither/Draw leg), the header label
# is synthesised, and -- like the score-after family -- it's display-only and
# guarded here rather than via a _LABELS entry. betr is deliberately unmapped:
# it bundles all seven thresholds into one market with identically-labelled
# lines, so the threshold can't be recovered per line.
_NRL_RACE_TO_RE = re.compile(r"^nrl_race_to_(\d+)$")


# Native winning-margin outcome phrasings differ per book -- "Melbourne to win
# by 1-24", "Melbourne by 1-24", "Melbourne Win By 25+", "Geelong to win by 25
# or more", or already-plain "Melbourne 1-24"/"Melbourne 60+" -- and the draw is
# "Draw" or "Head To Head - Draw". Canonicalise every one to "{team} {band}"
# ("Melbourne 1-24"/"Melbourne 25+") or "Draw" so the same band clusters across
# books in build_outcome_rows. Applied only to the _AFL_MARGIN_KEYS categories;
# every other market's labels pass through untouched. The team spelling is left
# as the book gives it ("Geelong" vs "Geelong Cats") -- names_match bridges that
# in clustering, exactly as it does for player names.
_MARGIN_CONNECTIVE_RE = re.compile(r"^(.*?)\s+(?:to\s+win\s+by|win\s+by|to\s+win|by)\s+(.+)$", re.I)
_MARGIN_PLAIN_RE = re.compile(r"^(.*?)\s+(\d+(?:-\d+|\s*\+|\+)?(?:\s*or\s*more)?)$", re.I)


def normalize_afl_margin_label(label: str) -> str:
    s = label.strip()
    if "draw" in s.lower():  # "Draw" / "Head To Head - Draw"
        return "Draw"
    if match := _MARGIN_CONNECTIVE_RE.match(s):
        team, band = match.group(1).strip(), match.group(2).strip()
    elif match := _MARGIN_PLAIN_RE.match(s):
        team, band = match.group(1).strip(), match.group(2).strip()
    else:
        return s  # unrecognised -- leave verbatim rather than mangle it
    band = re.sub(r"\s*or\s*more$", "+", band, flags=re.I).replace(" ", "")
    return f"{team} {band}"


# NRL winning-margin phrasings are wider than AFL's: bands come as "1-12", "1 to
# 12"/"1 To 12", "By 1-6 Points"; open tops as "13+", "51 or more"; exact as "by
# 5", "By Exactly 5 Points". Canonicalise every one to "{team} {band}" ("Canberra
# Raiders 1-12" / "Canberra Raiders 13+" / "Canberra Raiders 5") so the same band
# clusters across books in build_outcome_rows, exactly as the AFL margin path
# does. The team spelling is left as the book gives it ("Canberra" vs "Canberra
# Raiders") -- names_match bridges that in clustering. Applied only to the
# _NRL_MARGIN_KEYS categories; an unparseable label is returned verbatim rather
# than mangled (it just won't cluster -- never wrong, and these are display-only).
_NRL_MARGIN_RANGE_RE = re.compile(r"(\d+)\s*(?:-|to)\s*(\d+)\s*$", re.I)
_NRL_MARGIN_OPEN_RE = re.compile(r"(\d+)\s*(?:\+|or\s+more)\s*$", re.I)
_NRL_MARGIN_EXACT_RE = re.compile(r"(?:exactly\s+)?(\d+)\s*$", re.I)
_NRL_MARGIN_CONNECTIVE_RE = re.compile(
    r"\b(?:to\s+win\s+by|win\s+by|by\s+exactly|by|win|first\s+to)\s*$", re.I
)


def normalize_nrl_margin_label(label: str) -> str:
    s = label.strip()
    if "draw" in s.lower():
        return "Draw"
    body = re.sub(r"\s*points?\s*$", "", s, flags=re.I)  # drop trailing "Points"
    if match := _NRL_MARGIN_RANGE_RE.search(body):
        band, cut = f"{match.group(1)}-{match.group(2)}", match.start()
    elif match := _NRL_MARGIN_OPEN_RE.search(body):
        band, cut = f"{match.group(1)}+", match.start()
    elif match := _NRL_MARGIN_EXACT_RE.search(body):
        band, cut = match.group(1), match.start()
    else:
        return s
    team = _NRL_MARGIN_CONNECTIVE_RE.sub("", body[:cut]).strip(" -/").strip()
    if not team:
        return s
    return f"{team} {band}"


# Half-Time/Full-Time outcome labels: an ORDERED pair of results, "{HT}{sep}{FT}",
# where each half is a team name or "Draw". Books differ only in the separator
# ("A/A", "A / A", "A - A", "A-A") and their team spelling. Canonicalise to
# "{HT} / {FT}" against the match's two moneyline sides (canonical_subjects), and
# return an order index (home=0, Draw=1, away=2; HT*3+FT, 0..8) so
# build_outcome_rows can bucket the nine ordered pairs distinctly -- a plain
# token set can't tell "A/B" from "B/A". Returns (label, None) when it can't
# resolve both halves (no clean two-side set, or the Kambi "2/1"/"X/2" code form
# whose 1=home/2=away can't be trusted against an unordered canonical set) -- the
# caller then leaves the row on the normal (uncluster-able) path.
_NRL_HTFT_CODE_RE = re.compile(r"^\s*[12X]\s*/\s*[12X]\s*$")


def normalize_nrl_htft_label(label: str, canonical_subjects: list[str]) -> tuple[str, int | None]:
    if len(canonical_subjects) != 2:
        return (label, None)
    if _NRL_HTFT_CODE_RE.match(label):
        return (label, None)
    home, away = canonical_subjects
    for sep in ("/", " - ", "-"):
        if sep in label:
            parts = label.split(sep, 1)
            break
    else:
        return (label, None)
    resolved: list[tuple[str, int]] = []
    for part in parts:
        p = part.strip()
        if p.lower() == "draw":
            resolved.append(("Draw", 1))
        elif names_match(p, home):
            resolved.append((home, 0))
        elif names_match(p, away):
            resolved.append((away, 2))
        else:
            return (label, None)
    (ht_name, ht_idx), (ft_name, ft_idx) = resolved
    return (f"{ht_name} / {ft_name}", ht_idx * 3 + ft_idx)


# Winning-margin rows must cluster on the FULL band, not just its trailing
# number: mixing partitions under one key means "1-12" and "7-12" (a 12-cut vs a
# 6pt band) would otherwise both read as point 12 and wrongly merge. Encode the
# whole band into a synthetic point instead -- range "a-b" -> a*1000+b, open
# "N+" -> N*1000+999 (no real range tops out at 999), exact "N" -> N -- and take
# the team as the subject. "Draw" has no band and clusters by name.
_NRL_MARGIN_BAND_PARSE_RE = re.compile(r"^(.*?)\s+(\d+)(?:-(\d+)|(\+))?$")


def _nrl_margin_subject_point(eff_label: str) -> tuple[str, float | None]:
    if eff_label.lower() == "draw":
        return ("Draw", None)
    match = _NRL_MARGIN_BAND_PARSE_RE.match(eff_label)
    if not match:
        return (_subject_name(eff_label), None)
    team, lo, hi, plus = match.groups()
    lo_i = int(lo)
    if hi is not None:
        point = lo_i * 1000 + int(hi)
    elif plus is not None:
        point = lo_i * 1000 + 999
    else:
        point = lo_i
    return (team.strip(), float(point))


def _ladder_slot(label: str) -> tuple:
    """A leg's identity within one line value: a named subject (a handicap's
    team) keys by that subject, a bare Over/Under keys by side. Two legs sharing
    a slot can't share a line -- so a handicap's two teams (or a total's
    Over/Under) pair into one line, while a ladder's repeats of a side split off
    (and both directions of a near-pick'em handicap stay separate lines)."""
    tokens = set(re.findall(r"[a-z]+", _TRAILING_NUMBER_RE.sub("", label).lower()))
    subject = tokens - _OU_WORDS
    if subject:
        return ("subj", frozenset(subject))
    return ("ou", "over" if "over" in tokens else "under" if "under" in tokens else None)


def split_line_total_ladder(outcomes: list[PropOutcome]) -> list[PropLine]:
    """Split a flat handicap/total ladder (one PropOutcome per selection across
    many line values, e.g. a "Pick Your Own Line") into one PropLine per line
    value, pairing the two truly-complementary legs at each value. This is what
    lets an alternate ladder share the main Line/Total's verified align_key
    without its flat many-leg PropLine poisoning that market's arb detection
    (see build_outcome_rows' candidate_markets).

    A TOTAL pairs Over N with Under N (same magnitude, opposite side). A
    HANDICAP pairs a favourite "{T1} -N" with the OTHER team's underdog
    "{T2} +N" -- crucially requiring OPPOSITE SIGNS and different teams, NOT
    merely different subjects at the same magnitude. A symmetric pick-your-own
    quotes both teams at both -N and +N, so a subject-only pairing would wrongly
    marry "{T1} -N" to "{T2} -N" (two favourites) and fabricate a huge arb --
    the two prices are for two unrelated bets, not a two-way. An outcome with no
    line value, or a favourite with no complementary underdog, becomes its own
    single leg rather than being force-fitted."""
    over_by_mag: dict[float, list[PropOutcome]] = {}
    under_by_mag: dict[float, list[PropOutcome]] = {}
    neg: list[tuple[float, str, PropOutcome]] = []
    pos: list[tuple[float, str, PropOutcome]] = []
    lines: list[list[PropOutcome]] = []
    for outcome in outcomes:
        point = extract_point(outcome.label)
        if point is None:
            lines.append([outcome])
            continue
        marker = _ou_marker(outcome.label)
        if marker == "over":
            over_by_mag.setdefault(abs(point), []).append(outcome)
        elif marker == "under":
            under_by_mag.setdefault(abs(point), []).append(outcome)
        elif point < 0:
            neg.append((point, _subject_name(outcome.label), outcome))
        elif point > 0:
            pos.append((point, _subject_name(outcome.label), outcome))
        else:  # a bare pick'em (0.0) with no side -- can't pair it
            lines.append([outcome])
    # Totals: Over N with Under N.
    for mag in list(over_by_mag) + [m for m in under_by_mag if m not in over_by_mag]:
        overs, unders = over_by_mag.get(mag, []), under_by_mag.get(mag, [])
        for i in range(max(len(overs), len(unders))):
            leg = ([overs[i]] if i < len(overs) else []) + ([unders[i]] if i < len(unders) else [])
            if leg:
                lines.append(leg)
    # Handicaps: favourite "{T1} -N" with the OTHER team's "{T2} +N".
    used: set[int] = set()
    for point, subject, outcome in neg:
        idx = next(
            (
                j
                for j, (p2, s2, _) in enumerate(pos)
                if p2 == -point and j not in used and not names_match(s2, subject)
            ),
            None,
        )
        if idx is not None:
            used.add(idx)
            lines.append([outcome, pos[idx][2]])
        else:
            lines.append([outcome])
    lines.extend([o] for j, (_, _, o) in enumerate(pos) if j not in used)
    return [PropLine(outcomes=leg) for leg in lines]


def is_verified_market(align_key: str) -> bool:
    """True only for the hand-verified market types a human has actually
    confirmed are a clean two-way (or per-leg two-way, for ladders)
    proposition where backing every priced selection covers 100% of
    possible results and no more.

    False for every bookie's own "unmapped market" fallback key (e.g.
    "sportsbet_only:To Win Match & Both Players To Win A Set") -- an
    unrecognised market's selections might not be mutually exclusive and
    exhaustive at all. A combo market like that can offer exactly two
    priced selections that *look* like a moneyline's two complementary
    outcomes to the clustering in build_outcome_rows (same shape: one
    PropLine, one selection per player, no line/point), while actually
    leaving a large chunk of the outcome space -- e.g. a straight-sets win
    -- where neither selection pays out. Backing "both sides" of that is
    not an arb; it's two bets that can both lose together. Arb detection
    must never run on a market whose outcome space hasn't been verified,
    no matter how the price math on its selections happens to work out.

    Also False for the `set{n}_correct_score` keys, even though they carry
    a friendly `_LABELS` entry and DO line up across bookies for
    side-by-side price comparison. Alignment and arb-eligibility are
    deliberately decoupled here: a per-set scoreline market is only a clean
    MECE set in the pre-match, full-book case, and each bookie also ships
    near-identical siblings that must stay unaligned (Sportsbet/TAB's
    grouped and "any player" variants, TAB's "Head To Head/First Set
    Correct Score" combo) -- plus the scoreline-in-the-label parsing
    (props' extract_point reading "6-4" as -4) is a display/clustering
    convenience never intended to underwrite a money signal. Showing these
    lined up is useful; auto-flagging an arb on them is not something this
    app vouches for.

    "match_set_betting" (the whole-match set scoreline -- "Kawa 2-0"/"Badosa
    2-1", offered by Betfair/TAB/Sportsbet/Ladbrokes/Betr/Kalshi) is excluded
    for the same reason as the correct-score keys: it lines up cleanly for
    side-by-side comparison, but its selections carry a scoreline in the
    label ("2-1") that extract_point reads as a -1 point purely to bucket the
    rows -- a display convenience, not a money signal this app will underwrite
    an arb on. It also has bookie-specific sibling combos ("...& win each set
    6-3, 6-4"). Aligned, not arb-verified.

    "match_set_exacta" (TAB's "Set by Set", PlayUp's "Set Exacta" -- the ordered
    per-set winner sequence, distinct from the 2-0/2-1 set *score* that
    match_set_betting already carries) is excluded on the same terms: it's
    aligned so the two books' versions render under one header for side-by-side
    comparison, but each book spells its scoreline outcomes its own way (TAB's
    lossy "Surname Initial" form vs PlayUp's fuller names), so the outcome rows
    are not guaranteed to be the same verified MECE set across books. Showing
    them together is useful; auto-flagging an arb across them is not something
    this app vouches for. Aligned, not arb-verified.

    The `set{n}_score_after_{m}` family (the per-set "score after N games"
    scoreline checkpoints) is excluded on identical terms, and explicitly here
    rather than only via the `not in _LABELS` gate below -- its header label is
    synthesised so it never enters _LABELS, but the intent is the same: it lines
    up cleanly for side-by-side comparison (its level tie collapses across the
    books' three spellings via _TIE_LABEL_RE) yet carries a scoreline in the
    outcome label (extract_point reads "4-2" as -2 only to bucket the rows), so
    it is aligned, not arb-verified. Guarding it here means a future maintainer
    who gives it a friendly _LABELS entry can't silently promote it to
    arb-eligible.

    The MLB keys added alongside the tennis ones (game_run_line,
    game_total_runs, team_total_runs, first5_run_line, first5_total_runs,
    nrfi, extra_innings) fall through to the default True: each is a plain
    two-way proposition (favourite/underdog, over/under, yes/no) with no
    scoreline-in-the-label wrinkle, so -- unlike tennis's correct-score-style
    keys -- there's no reason to carve them out here. If a bookie's actual
    market for one of these ever turns out not to be a clean two-way (found
    live during that bookie's MLB rollout), the fix is to route that bookie's
    align_key function to a namespaced `{bookie}_only:` key instead, not to
    exclude the shared key here and blind every other bookie's clean version
    too.

    The MLB player/pitcher count-stat props (player_hits, player_home_runs,
    player_rbis, player_runs, player_total_bases, player_doubles,
    player_singles, player_stolen_bases, player_walks,
    player_hits_runs_rbis, pitcher_strikeouts, pitcher_outs_recorded,
    pitcher_hits_allowed, pitcher_walks_allowed) fall through to True on the
    same reasoning: each is a per-player Over/Under-on-a-count proposition,
    verified live to be genuinely two-way wherever a bookie prices both
    sides (see mlb_player_over_label). A candidate market only ever forms
    here from a single bookie's own PropLine bundling a player's Over AND
    Under for the same threshold together -- exactly the same per-line proof
    every other verified key relies on -- so a bookie that only ever prices
    the "N+" side alone (no complementary Under anywhere on its own board)
    never manufactures a false market on its own; it just rides along once
    some OTHER bookie's own line proves that player's threshold is a clean
    two-way. If a bookie's actual construction ever bundles two DIFFERENT
    players' outcomes into one PropLine for one of these keys, that is a
    bug in that bookie's client (fix the grouping there), not a reason to
    exclude the key here."""
    if _SCORE_AFTER_RE.match(align_key):
        return False
    if _NRL_RACE_TO_RE.match(align_key):  # display-only family, synthesised label (not in _LABELS)
        return False
    if align_key not in _LABELS:
        return False
    return not (
        align_key.endswith("_correct_score")
        or align_key in ("match_set_betting", "match_set_exacta")
        or align_key in _AFL_DISPLAY_ONLY_KEYS
        or align_key in _NRL_DISPLAY_ONLY_KEYS
        or align_key in NFL_PLAYER_DISPLAY_ONLY
        or align_key in NFL_GAME_DISPLAY_ONLY
    )


def category_sort_key(align_key: str) -> tuple[int, str]:
    # Slot each "score after N games" checkpoint directly after its own set's
    # block (right past that set's correct score), ordered by the checkpoint --
    # so set 1's after-2/4/6 sit together in sequence rather than scattering to
    # the unknown-key tail. The zero-padded games keep 2 < 4 < 6 < 10 numeric.
    if match := _SCORE_AFTER_RE.match(align_key):
        anchor = f"set{match.group(1)}_correct_score"
        base = _ORDER.index(anchor) if anchor in _ORDER else len(_ORDER)
        return (base, f"score_after:{int(match.group(2)):04d}")
    # Race-to-N points: keep the thresholds together in numeric order, slotted
    # right after first-to-score (the closest neighbour in the NRL block). The
    # zero-padded threshold keeps 10 < 20 < 100 numeric.
    if match := _NRL_RACE_TO_RE.match(align_key):
        base = _ORDER.index("nrl_first_to_score") if "nrl_first_to_score" in _ORDER else len(_ORDER)
        return (base, f"race_to:{int(match.group(1)):04d}")
    try:
        return (_ORDER.index(align_key), "")
    except ValueError:
        return (len(_ORDER), align_key)


def pinnacle_afl_align_key(units: str, market_type: str, period: int) -> str:
    """AFL twin of pinnacle_align_key -- needs its own function because AFL's
    game matchup carries units=="Regular", the SAME string baseball uses, so
    folding it into pinnacle_align_key would read an AFL spread/total as
    MLB's game_run_line/game_total_runs (verified live -- see the pinnacle
    AFL/NRL rollout). Pinnacle carries only the whole-game (period 0) three:
    moneyline (clean 2-way home/away, no draw), spread, total. Anything else
    (a period-scoped or novelty market) stays namespaced."""
    if period == 0 and units == "Regular":
        if market_type == "moneyline":
            return "match_winner"
        if market_type == "spread":
            return "afl_line"
        if market_type == "total":
            return "afl_total_points"
    return f"pinnacle_only:{market_type}:p{period}"


def pinnacle_nrl_align_key(units: str, market_type: str, period: int) -> str:
    """NRL twin of pinnacle_afl_align_key (same "Regular" collision reason).
    NRL adds team_total to the whole-game three, mapped to the shared
    nrl_team_total_points key in case Pinnacle lists it; the live sweep saw
    only moneyline/spread/total, so team_total is defensive."""
    if period == 0 and units == "Regular":
        if market_type == "moneyline":
            return "match_winner"
        if market_type == "spread":
            return "nrl_line"
        if market_type == "total":
            return "nrl_total_points"
        if market_type == "team_total":
            return "nrl_team_total_points"
    return f"pinnacle_only:{market_type}:p{period}"


def pinnacle_nfl_align_key(units: str, market_type: str, period: int) -> str:
    """NFL twin of pinnacle_nrl_align_key (same "Regular" collision reason --
    Pinnacle's NFL spread/total carry units=="Regular", the SAME string
    baseball uses, so folding them into pinnacle_align_key would read an NFL
    spread/total as MLB's game_run_line/game_total_runs). Verified live
    2026-07-26 (see docs/pinnacle_nfl.txt): the whole-game (period 0) markets
    are moneyline (clean 2-way home/away, no draw), spread, total. Pinnacle also
    lists a per-team total, but there is no hand-verified shared nfl_team_total
    key yet, so it stays namespaced (add the branch here if/when that key is
    introduced). Anything period-scoped or novel stays namespaced too."""
    if period == 0 and units == "Regular":
        if market_type == "moneyline":
            return "match_winner"
        if market_type == "spread":
            return "nfl_line"
        if market_type == "total":
            return "nfl_total_points"
        if market_type == "team_total":
            return "nfl_team_total_points"
    # Football periods, verified live 2026-11-03 against every other book's
    # lines on the same NFL/NCAAF games: period 1 is the 1st half (spread
    # ~+5.5 / total ~21 where the books' 1H line/total sat), period 3 the 1st
    # quarter (+2.5 / ~7.5). Labels already carry the team / Over-Under.
    if units == "Regular" and period in (1, 3):
        if market_type == "spread":
            return f"nfl_{'h1' if period == 1 else 'q1'}_line"
        if market_type == "total":
            return f"nfl_{'h1' if period == 1 else 'q1'}_total_points"
        if market_type == "team_total":
            # Same periods; lines ~7.5 (1H) / ~3.5 (Q1) where every other
            # book's 1H/Q1 team totals sat, 2026-11-04.
            return f"nfl_{'h1' if period == 1 else 'q1'}_team_total_points"
    return f"pinnacle_only:{market_type}:p{period}"


def pinnacle_nba_align_key(units: str, market_type: str, period: int) -> str:
    """NBA twin of pinnacle_nfl_align_key (same "Regular" units collision with
    baseball). Period 0 is the full game including overtime; the moneyline is
    a clean 2-way. Halves/quarters (periods 1-6) and team totals stay
    namespaced."""
    if period == 0 and units == "Regular":
        if market_type == "moneyline":
            return "match_winner"
        if market_type == "spread":
            return "nba_line"
        if market_type == "total":
            return "nba_total_points"
        if market_type == "team_total":
            return "nba_team_total_points"
    # Basketball halves/quarters are NOT mapped: no basketball period market
    # was posted to verify Pinnacle's period numbering against (2026-11-03).
    return f"pinnacle_only:{market_type}:p{period}"


def pinnacle_align_key(units: str, market_type: str, period: int) -> str:
    """Pinnacle exposes tennis props across two 'related' matchups per
    event: one scored in Sets (match winner/set handicap/total sets), one
    in Games (games handicap/total/player games won). See docs/pinnacle.txt.

    -- MLB -- baseball's markets all live on the SAME "Regular"-unit matchup
    as each other (no separate Games/Sets-style child for the whole-game vs
    first-5-innings split -- that split is `period` alone: 0 = whole game, 1
    = first 5 innings, verified live by each period's total/team_total line
    roughly halving between period 0 and period 1, e.g. 8.0 -> 4.5 on Atlanta
    Braves v San Diego Padres). "Regular" never collides with tennis's own
    "Sets"/"Games" unit strings, so this is a new top-level branch, not a
    change to either existing one. Every alternate line arrives as its OWN
    market object sharing the same (units, type, period) -- unlike Sportsbet's/
    Palmerbet's/PointsBet's flattened alt-line ladders, nothing needs
    splitting here; bookies/pinnacle.py's existing one-PropLine-per-market
    loop already appends each one under this same key.

    period 3 (verified live: home/away/DRAW moneyline, a tiny 0.5 total line)
    is a 1st-inning-scoped market family with no equivalent in the shared
    vocabulary and no two-way moneyline to align against -- left unmapped.
    Baseball's team_total ALSO appears at period 1 (a first-5-innings
    per-team total) -- deliberately left unmapped rather than merged into the
    whole-game team_total_runs key, since no first5_team_total_runs key
    exists in the shared vocabulary yet and conflating the two would put two
    different propositions on the same row."""
    if units == "Regular":
        if period == 0:
            if market_type == "moneyline":
                return "match_winner"
            if market_type == "spread":
                return "game_run_line"
            if market_type == "total":
                return "game_total_runs"
            if market_type == "team_total":
                return "team_total_runs"
        elif period == 1:
            if market_type == "spread":
                return "first5_run_line"
            if market_type == "total":
                return "first5_total_runs"
        return f"pinnacle_only:{units}:{market_type}:p{period}"
    prefix = "match" if period == 0 else f"set{period}"
    if units == "Sets":
        if market_type == "moneyline":
            return "match_winner" if period == 0 else f"{prefix}_winner"
        if market_type == "spread":
            return "match_set_handicap" if period == 0 else f"{prefix}_set_handicap"
        if market_type == "total":
            return "match_total_sets" if period == 0 else f"{prefix}_total_sets"
    elif units == "Games":
        if market_type == "spread":
            return "match_games_handicap" if period == 0 else f"{prefix}_games_handicap"
        if market_type == "total":
            return "match_total_games" if period == 0 else f"{prefix}_total_games"
        if market_type == "team_total":
            return "player_games_won" if period == 0 else f"{prefix}_player_games_won"
    return f"pinnacle_only:{units}:{market_type}:p{period}"


# Verified against a live match's full GroupLinks sweep (all 6 tennis
# groups + the default "Popular Markets" bundle) -- see conversation
# history for the raw dump this was built from.
_BETR_EVENT_CLASS_MAP = {
    "Match Result": "match_winner",
    "Set Handicap": "match_set_handicap",
    "Set Betting": "match_set_betting",  # "Antonia Ruzic 2-0" -- whole-match set scoreline
    "Match Sets over/under": "match_total_sets",
    "Handicap Games": "match_games_handicap",
    "Total Games Over/Under": "match_total_games",
    "First Set Winner": "set1_winner",
    "First Set Total Games Over/Under": "set1_total_games",
    "First Set Correct Score": "set1_correct_score",
    "Second Set Winner": "set2_winner",
    "Second Set Total Games Over/Under": "set2_total_games",
    "Second Set Correct Score": "set2_correct_score",
}


# -- MLB -- no collision with the tennis map above (verified: none of these
# strings appear there), shared here rather than in a separate function.
# Every outcome here is already fully self-labelled (e.g. "Atlanta Braves
# -1.5", "Over 10.5"), including "Home/Away Team Total Runs Over/Under"'s
# bare "Over 4.5"/"Under 4.5" pair -- the one exception, whose team name
# bookies/betr.py reattaches from the EventName suffix rather than the
# outcome label (see its _MLB_TEAM_NAMES_RE). "1st 5 Innings Money Line" (a
# clean two-way first-5-innings winner, no Tie outcome unlike Kalshi's
# KXMLBF5/TabTouch's "Lead After 5 Innings") is deliberately left unmapped:
# no other bookie in this rollout ships a directly comparable 2-way shape
# yet, so there's nothing to verify it against.
_BETR_MLB_EVENT_CLASS_MAP = {
    "Money Line": "match_winner",
    "Run Line": "game_run_line",
    "Total Runs Over/Under": "game_total_runs",
    "1st 5 Innings Run Line": "first5_run_line",
    "1st 5 Innings Total Runs": "first5_total_runs",
    "Extra Innings": "extra_innings",
    "Home Team Total Runs Over/Under": "team_total_runs",
    "Away Team Total Runs Over/Under": "team_total_runs",
    # -- MLB player/pitcher props -- verified live 2026-07-23 (see
    # betr.py's fetch_mlb_match_props: each of these EventClasses is one
    # player's own event, whose Outcomes bundle that player's whole "N+"
    # ladder together and get split into one PropLine per rung there).
    "Player hits": "player_hits",
    "Player home-runs": "player_home_runs",
    "Player runs batted in": "player_rbis",
    "Player Doubles": "player_doubles",
    "Player Singles": "player_singles",
    "Player stolen bases": "player_stolen_bases",
    "Player batters struck out": "pitcher_strikeouts",
    "Player hits allowed": "pitcher_hits_allowed",
    "Player walks allowed": "pitcher_walks_allowed",
}


# -- Betr AFL / NRL ------------------------------------------------------
# Betr (BlueBet) serves AFL (EventTypeId 101, category "AFL Premiership") and
# NRL (102, "NRL"). Verified live 2026-07-24. Unusual shape: the moneyline
# AND the point-spread line are BOTH outcomes of one "Draw No Bet" event,
# separated by MarketTypeCode (WIN = moneyline, HCWEST = the signed line) --
# so the client special-cases that event and splits it by code; these maps
# cover only the OTHER (single-align-key) event classes. The moneyline is the
# 2-way "Draw No Bet" (safe: a draw refunds); Betr's separate 3-way "Match
# Winner" event is deliberately NOT mapped (stays betr_only).
_BETR_AFL_MONEYLINE_EC = "Draw No Bet"
_BETR_NRL_MONEYLINE_EC = "Match Result (Draw No Bet Inc. Overtime)"

_BETR_AFL_FOOTY_MAP = {
    "Total Match Points": "afl_total_points",
    "Player Totals - Disposals": "afl_player_disposals",
    "Player Totals - Goals": "afl_player_goals",
    "Player marks": "afl_player_marks",
    "Player tackles": "afl_player_tackles",
    # Coverage-sweep addition (verified live 2026-07-30 against a real AFL
    # match): same win-only "{Player} N+" ladder shape as marks/tackles above,
    # already handled generically by the _player_ branch in
    # BetrClient._footy_match_props -- just missing from this map.
    "Player kicks": "afl_player_kicks",
    "Player handballs": "afl_player_handballs",
    "First Goalscorer": "afl_first_goal",
    "Last Goalscorer": "afl_last_goal",
    # 1-24/25+ cut (+Draw). Betr's "Winning Margin" (10pt bands, caps 80+),
    # "Triple Margin" and quarter/half margins are other partitions -> namespaced.
    "Winning Margin 25+": "afl_margin_25",
}
_BETR_NRL_FOOTY_MAP = {
    "Total Match Points Over/Under": "nrl_total_points",
    "Total Match Tries Over/Under": "nrl_total_tries",
    "Home Team Total Match Points Over/Under": "nrl_team_total_points",
    "Away Team Total Match Points Over/Under": "nrl_team_total_points",
    "Home Team Total Tries Over/Under": "nrl_team_total_tries",
    "Away Team Total Tries Over/Under": "nrl_team_total_tries",
    "1st Half Total Points Over/Under": "nrl_first_half_total_points",
    "2nd Half Total Points Over/Under": "nrl_second_half_total_points",
    "First half total tries under/over": "nrl_first_half_total_tries",
    # Per-(team, 1st half) totals -- betr.py reattaches the team from the
    # "home team"/"away team" in the class (bare Over/Under selections).
    "First half home team points under/over": "nrl_team_first_half_total_points",
    "First half away team points under/over": "nrl_team_first_half_total_points",
    "First half home team tries under/over": "nrl_team_first_half_total_tries",
    "First half away team tries under/over": "nrl_team_first_half_total_tries",
    "Match player points": "nrl_player_points",
    "Anytime Tryscorer": "nrl_player_tries",
    "Player to Score 2 Tries": "nrl_player_tries",
    "Hat-trick (Players)": "nrl_player_tries",
    # Coverage-sweep additions (display-only keys). Exact-string so the sibling
    # variants ("First Tryscorer 2nd Half", "Home/Away Team First Tryscorer",
    # "First Tryscorer Exacta/Quinella", "Half-Time Result 2-Way") never map.
    "First Tryscorer": "nrl_first_tryscorer",
    "Half-Time Result": "nrl_first_half_result",
    "Second Half Result": "nrl_second_half_result",
    "1st Half Handicap": "nrl_first_half_line",
    "First Team to Score": "nrl_first_to_score",
    # Deferred-category additions. "Half-time/Full-time" is the 9-cell result
    # double; all three of betr's "Winning Margin" band markets share that exact
    # class so one mapping covers them (the band clusters in build_outcome_rows).
    # "Triple Margin" (a 3-way handicap) and the "Match total points ... winning
    # margin" combos stay namespaced. betr's "... race to" markets bundle every
    # threshold under one identically-labelled class, so they're left namespaced.
    "Half-time/Full-time": "nrl_half_time_full_time",
    "Winning Margin": "nrl_margin",
    "Last Tryscorer": "nrl_last_tryscorer",
}
# Try markets whose outcomes are bare player names -- threshold from the class.
_BETR_NRL_TRIES_THRESHOLD = {
    "Anytime Tryscorer": 1,
    "Player to Score 2 Tries": 2,
    "Hat-trick (Players)": 3,
}


def betr_afl_align_key(event_class: str) -> str:
    return _BETR_AFL_FOOTY_MAP.get(event_class, f"betr_only:{event_class}")


def betr_nrl_align_key(event_class: str) -> str:
    return _BETR_NRL_FOOTY_MAP.get(event_class, f"betr_only:{event_class}")


def betr_nrl_tries_threshold(event_class: str) -> int | None:
    """Over threshold for a betr NRL bare-player try class (Anytime -> 1),
    else None (the player market carries its own "{Player} N+" threshold)."""
    return _BETR_NRL_TRIES_THRESHOLD.get(event_class)


def betr_align_key(event_class: str) -> str:
    if event_class in _BETR_EVENT_CLASS_MAP:
        return _BETR_EVENT_CLASS_MAP[event_class]
    if "Games won over/under" in event_class:  # "PlayerA/PlayerB Games won over/under"
        return "player_games_won"
    if "Sets won over/under" in event_class:  # "PlayerA/PlayerB Sets won over/under"
        return "player_sets_won"
    if event_class in _BETR_MLB_EVENT_CLASS_MAP:
        return _BETR_MLB_EVENT_CLASS_MAP[event_class]
    return f"betr_only:{event_class}"


# Polymarket's own `sportsMarketType` is inconsistent for set-level markets
# (the first set is "tennis_first_set_winner"/"tennis_first_set_totals", every
# later set is "tennis_set_winner"/"tennis_set_games_totals") -- verified live
# against a real match's full 15-market sweep, see conversation history. The
# set number is parsed out of `question` instead, which is consistent across
# all sets.
_SET_WINNER_RE = re.compile(r"Set (\d+) Winner", re.IGNORECASE)
_SET_TOTAL_GAMES_RE = re.compile(r"Set (\d+) Games O/U", re.IGNORECASE)


def polymarket_align_key(sports_market_type: str, question: str) -> str:
    if sports_market_type == "moneyline":
        return "match_winner"
    if sports_market_type == "tennis_set_handicap":
        return "match_set_handicap"
    if sports_market_type == "tennis_set_totals":
        return "match_total_sets"
    if sports_market_type == "tennis_match_totals":
        return "match_total_games"
    if match := _SET_WINNER_RE.search(question):
        return f"set{match.group(1)}_winner"
    if match := _SET_TOTAL_GAMES_RE.search(question):
        return f"set{match.group(1)}_total_games"
    return f"polymarket_only:{sports_market_type}"


# Verified live against a real MLB game event (gamma-api's /events?series_id=3
# -- MLB's series id, confirmed via /series?search=MLB -- see
# bookies/polymarket.py's _fetch_mlb_events) full market sweep: one event per
# game carries moneyline, several "spreads" markets (the run line, one per alt
# line/direction), several "totals" (whole-game runs O/U, several alt lines),
# "nrfi" (will a run score in the 1st inning -- Yes/No), several
# "baseball_team_first_five_spread"/"baseball_team_first_five_total" (the same
# shapes as spreads/totals, scoped to the first 5 innings), and
# "baseball_game_extra_innings" (Yes/No). Unlike tennis's set-level markets,
# MLB's spreads/totals carry the set number nowhere -- there's exactly one
# game, so no per-set disambiguation is needed at all. Multiple markets can
# and do share one sportsMarketType (alternate lines) -- that's fine, they
# collapse into one PropCategory with multiple PropLines exactly the way
# props.build_outcome_rows already expects (see polymarket.py::_build_line,
# which is unchanged/shared with tennis).
#
# Two sibling Gamma "events" per game (`mlb-{away}-{home}-{date}
# -first-five-winner` and `...-player-props`) carry additional markets not
# reachable from the main game event at all -- not pulled in yet (no
# moneyline of their own, so fetch_mlb_events's moneyline-gated event list
# never surfaces them as separate NormalizedEvents, and nothing here
# currently reads their sibling ids to fold their categories into the main
# game's PropCategory list either). Left for a follow-up once the base
# markets are confirmed working end-to-end.
def polymarket_mlb_align_key(sports_market_type: str) -> str:
    if sports_market_type == "moneyline":
        return "match_winner"
    if sports_market_type == "spreads":
        return "game_run_line"
    if sports_market_type == "totals":
        return "game_total_runs"
    if sports_market_type == "nrfi":
        return "nrfi"
    if sports_market_type == "baseball_team_first_five_spread":
        return "first5_run_line"
    if sports_market_type == "baseball_team_first_five_total":
        return "first5_total_runs"
    if sports_market_type == "baseball_game_extra_innings":
        return "extra_innings"
    return f"polymarket_only:{sports_market_type}"


_BETFAIR_SET_RE = re.compile(r"^Set (\d+)\b")


def betfair_align_key(market_type: str, market_name: str = "") -> str:
    """Betfair's own marketType code (from MARKET_DESCRIPTION projection)
    maps directly for MATCH_ODDS. SET_WINNER (the per-set match-winner
    market, "Set 2 Winner") and SET_CORRECT_SCORE (the per-player set
    scoreline market) both reuse the same marketType code for every set --
    the set number appears only in the human marketName ("Set 2 Winner",
    "Set 1 - Correct Score"), so the set{n} is parsed from there via
    _BETFAIR_SET_RE, the same set-number-lives-elsewhere situation
    Polymarket's set markets have. SET_WINNER's runners are the two full
    player names ("Katarzyna Kawa"/"Paula Badosa"), so they cluster
    straight away with Betr's "Second Set Winner" and Sportsbet's "Set 2
    Winner" outcomes; SET_CORRECT_SCORE's runner labels ("M Bouzkova 6 - 0")
    keep the real surname and cluster via initial matching (betfair.py
    normalises the spaced "6 - 0" to "6-0" first so the scoreline parses
    identically). COMBINED_TOTAL ("Total Games"), HANDICAP (whole-match
    games handicap) and NUMBER_OF_SETS ("Two Sets"/"Three Sets") are the
    whole-match totals/handicap equivalents -- each an Over/Under or signed
    ladder whose line value lives on the runner rather than in the name, so
    betfair.py rebuilds the outcome labels (appending the line, translating
    the set-count words to an Over/Under threshold) before they cluster.
    Every remaining market type (Set Betting, To Win A Set, etc.) has no
    confirmed equivalent in the shared vocabulary, so it falls back to its
    own namespaced key."""
    if market_type == "MATCH_ODDS":
        return "match_winner"
    if market_type == "SET_WINNER":
        if match := _BETFAIR_SET_RE.match(market_name):
            return f"set{match.group(1)}_winner"
    if market_type == "SET_CORRECT_SCORE":
        if match := _BETFAIR_SET_RE.match(market_name):
            return f"set{match.group(1)}_correct_score"
    if market_type == "SET_BETTING":  # "Kawa 2-0"/"P Badosa 2-1" -- whole-match set scoreline
        return "match_set_betting"
    if market_type == "COMBINED_TOTAL":  # "Total Games" -- Over/Under whole-match games ladder
        return "match_total_games"
    if market_type == "HANDICAP":  # "Handicap" -- whole-match games handicap ladder
        return "match_games_handicap"
    if market_type == "NUMBER_OF_SETS":  # "Two Sets"/"Three Sets" -- see betfair.py's word translation
        return "match_total_sets"
    return f"betfair_only:{market_type}"


def betfair_mlb_align_key(market_type: str) -> str:
    """Betfair's MLB board is spartan -- verified live across all 5 live
    fixtures, exactly 3 markets per event: Moneyline (MATCH_ODDS), Total Runs
    (COMBINED_TOTAL, a full alternate ladder 0.5-20.5) and Handicap (HANDICAP,
    a full alternate run-line ladder -10.5..+10.5). No first-5-innings,
    per-team-total, NRFI or extra-innings market exists at all.

    Caught before shipping: COMBINED_TOTAL and HANDICAP are the SAME
    marketType codes tennis's own match_total_games/match_games_handicap use
    -- but for baseball they quote RUNS, not games, a different unit
    entirely. Sharing betfair_align_key directly would have silently
    mislabelled MLB's run totals/run line as tennis's game totals/games
    handicap (both would still "look" like a clean two-way ladder and pass
    is_verified_market, so the mistake wouldn't be visually obvious -- it
    would just line prices up against the wrong-unit market on every other
    bookie and corrupt arb detection). Kept as a fully separate function
    rather than a branch inside betfair_align_key, the same fix Betright's/
    Tradiebet's identically-named "Match Result" collision used. bookies/
    betfair.py's _build_categories/_build_market_lines dispatch to this
    function instead of betfair_align_key when building an MLB match's
    categories; the ladder-building logic itself (_combined_total_lines/
    _handicap_lines, keyed off market_type not align_key) needed no changes,
    since both markets are shaped identically to tennis's own ladders."""
    if market_type == "MATCH_ODDS":
        return "match_winner"
    if market_type == "COMBINED_TOTAL":
        return "game_total_runs"
    if market_type == "HANDICAP":
        return "game_run_line"
    return f"betfair_only:mlb:{market_type}"


# Betfair AFL/NRL, verified live 2026-07-24 (AFL Melbourne v Geelong,
# NRL Newcastle Knights v Sydney Roosters). Same COMBINED_TOTAL/HANDICAP
# marketType-code collision as MLB (they mean points/line here, not games),
# so footy gets its own align functions rather than a branch in
# betfair_align_key. The two whole-match ladders build through the SAME
# _combined_total_lines/_handicap_lines helpers (keyed off market_type), so
# only the align key changes.
#
# The 2-way moneyline is MATCH_ODDS (verified exactly 2 runners, no Draw).
# CRITICAL: NRL also lists a 3-way "Regular Time Match Odds" under marketType
# SPECIAL (has a Draw runner) -- that never reaches match_winner because only
# MATCH_ODDS maps, everything else namespaces. The AFL player markets are
# marketType UNDIFFERENTIATED with the player only in the market NAME
# ("Player Disposals - Tom Sparrow", "Goals - Tom Sparrow"), a clean two-way
# Over/Under; bookies/betfair.py reattaches the player to each outcome. NRL
# "To Score A Try" (marketType TO_SCORE) is a win-only anytime-tryscorer market
# bundling every player as a bare-name runner -- split per player there.
def betfair_afl_align_key(market_type: str, market_name: str = "") -> str:
    if market_type == "MATCH_ODDS":
        return "match_winner"
    if market_type == "HANDICAP":
        return "afl_line"
    if market_type == "COMBINED_TOTAL":
        return "afl_total_points"
    name = market_name.strip()
    if name.startswith("Player Disposals -") or name.startswith("Disposals -"):
        return "afl_player_disposals"
    if name.startswith("Player Goals -") or name.startswith("Goals -"):
        return "afl_player_goals"
    if name == "First Goalscorer":
        return "afl_first_goal"
    if name == "Last Goalscorer":
        return "afl_last_goal"
    # 20pt-band winning margin (1-19/20-39/40-59/60+ + Draw). The "Winning Margin
    # 39.5"/"24.5" over/under-a-line markets are a different shape and stay
    # namespaced.
    if name == "Winning Margin Spread":
        return "afl_margin_20band"
    return f"betfair_only:afl:{market_name or market_type}"


def betfair_nrl_align_key(market_type: str, market_name: str = "") -> str:
    if market_type == "MATCH_ODDS":
        return "match_winner"
    if market_type == "HANDICAP":
        return "nrl_line"
    if market_type == "COMBINED_TOTAL":
        return "nrl_total_points"
    if market_type == "TO_SCORE":  # "To Score A Try" -- anytime tryscorer, split per player
        return "nrl_player_tries"
    return f"betfair_only:nrl:{market_name or market_type}"


# Betfair footy player-prop align keys whose one market either reattaches a
# single player (the AFL 2-way O/U) or bundles many players' win-only rungs
# (the NRL tryscorer) -- bookies/betfair.py handles each shape specially.
BETFAIR_AFL_PLAYER_OU_KEYS = frozenset({"afl_player_disposals", "afl_player_goals"})


def kalshi_align_key(series_ticker: str) -> str:
    """Kalshi's own per-match tennis series tickers (see bookies/kalshi.py)
    map straight to the shared vocabulary. Its "Exact Match Score" series is
    the whole-match set scoreline ("Henrique Rocha wins 2-0"), the same market
    the sportsbooks call "Set Betting" -- so it aligns to match_set_betting
    (the "wins" wording still clusters against the other bookies' "Rocha 2-0"
    via token containment).

    "Total Games" (KX{ATP,WTA}GTOTAL) and "Game Spread" (KX{ATP,WTA}GSPREAD)
    are whole-match games over/under and games handicap ladders -- verified
    live 2026-07-23 as clean two-way propositions per rung (.5 lines, no push),
    the same markets the sportsbooks quote under match_total_games /
    match_games_handicap. Their per-rung Yes/No complement is derived in
    bookies/kalshi.py::_tennis_ladder_labels (the No side is the mathematical
    complement of the Yes side, exactly as the MLB ladders' is). The per-set
    winner series (KX{ATP,WTA}SETWINNER-{code}-{n}) doesn't come through here:
    its set number lives in the ticker, not the series, so its set{n}_winner
    key is derived in the client. Anything else has no verified equivalent and
    falls back to its own namespaced key rather than being guessed into one."""
    if series_ticker in ("KXATPMATCH", "KXWTAMATCH"):
        return "match_winner"
    if series_ticker in ("KXATPEXACTMATCH", "KXWTAEXACTMATCH"):
        return "match_set_betting"
    if series_ticker in ("KXATPGTOTAL", "KXWTAGTOTAL"):
        return "match_total_games"
    if series_ticker in ("KXATPGSPREAD", "KXWTAGSPREAD"):
        return "match_games_handicap"
    return f"kalshi_only:{series_ticker}"


# Verified live against a real MLB game's sibling series (all sharing one
# event-code suffix, e.g. KXMLBGAME-26JUL231840KCDET /
# KXMLBSPREAD-26JUL231840KCDET / ... -- see bookies/kalshi.py's
# MLB_PROP_SERIES). KXMLBGAME is the moneyline, shaped exactly like the
# tennis tour series (two mutually-exclusive yes-framed binary markets).
# Every other series here is a "ladder": mutually_exclusive is False and
# EACH market is its own single Yes/No proposition whose No side is the
# verified mathematical complement of its Yes side (e.g. KXMLBSPREAD's
# "Detroit wins by over 1.5 runs" Yes = Detroit -1.5 covers; No = Kansas
# City wins outright or loses by exactly 1 = Kansas City +1.5 covers,
# exhaustive since baseball has no ties) -- see bookies/kalshi.py's
# _mlb_ladder_labels for the per-series label derivation this key feeds.
# KXMLBF5 (First 5 Innings Winner) is deliberately NOT mapped here even
# though it's fetched and rendered: it's mutually_exclusive with THREE
# outcomes (team/team/Tie -- a first-5-innings tie is common, unlike a
# final result), which has no two-way equivalent in the shared vocabulary
# and no other bookie in this rollout ships a directly comparable market;
# it falls through to the namespaced kalshi_only: key like any other
# unrecognised market, still shown, just unpaired.
_KALSHI_MLB_SERIES_MAP = {
    "KXMLBGAME": "match_winner",
    "KXMLBSPREAD": "game_run_line",
    "KXMLBTOTAL": "game_total_runs",
    "KXMLBRFI": "nrfi",
    "KXMLBEXTRAS": "extra_innings",
    "KXMLBF5SPREAD": "first5_run_line",
    "KXMLBF5TOTAL": "first5_total_runs",
    "KXMLBTEAMTOTAL": "team_total_runs",
}


def kalshi_mlb_align_key(series_ticker: str) -> str:
    return _KALSHI_MLB_SERIES_MAP.get(series_ticker, f"kalshi_only:{series_ticker}")


# Sportsbet's own market `name` strings embed the category -- and for
# set-level markets, the set number -- directly in the text, unlike
# Pinnacle's separate type/period fields or Betr's fixed EventClass enum.
# Verified against a live match's full market-grouping sweep (see
# docs/sportsbet.txt for the raw dump this was built from). Ordered so the
# specific "Set N ..." forms are checked before the general match-level
# prefixes they'd otherwise collide with (e.g. "Set 1 Game Handicap -1.5"
# before the bare "Game Handicap" prefix).
_SPORTSBET_SET_WINNER_RE = re.compile(r"^Set (\d+) Winner$")
_SPORTSBET_SET_TOTAL_GAMES_RE = re.compile(r"^Set (\d+) Total Games")
_SPORTSBET_SET_GAMES_HANDICAP_RE = re.compile(r"^Set (\d+) Game Handicap")
_SPORTSBET_PLAYER_TOTAL_GAMES_RE = re.compile(r"Total Games \d")
# The per-player scoreline market, e.g. "Correct Score 1st Set" (outcomes
# "Daniel Merida 6-4"). Deliberately anchored on this exact "Correct Score
# {ordinal} Set" shape so it does NOT swallow Sportsbet's own sibling
# markets that name the set the other way round -- "Set 1 Correct Score Any
# Player" (scoreline regardless of who wins it) and "Set 1 Correct Score
# Groups Any Player" (bundled scoreline ranges) are genuinely different
# outcome spaces and must stay unaligned (verified live, see docs/sportsbet.txt).
_SPORTSBET_SET_CORRECT_SCORE_RE = re.compile(r"^Correct Score (\d+)(?:st|nd|rd|th) Set$")
# Sportsbet also names that identical market the other way round on some events
# -- "Set 1 Correct Score", outcomes "Sofya Lansere 6-0" -- and the two
# spellings are mutually exclusive per match (verified across a full live
# sweep: 24 fixtures used "Correct Score 1st Set", 3 used "Set 1 Correct
# Score", none used both), so mapping this one can't put two of Sportsbet's
# own lines in one category. Anchored with $ for exactly the reason the sibling
# regex above is: "Set 1 Correct Score Any Player" and "Set 1 Correct Score
# Groups Any Player" are genuinely different outcome spaces and must NOT be
# swallowed by this.
_SPORTSBET_SET_CORRECT_SCORE_ALT_RE = re.compile(r"^Set (\d+) Correct Score$")
# The per-set score-after-N-games checkpoint ("1st Set Score after 6 games",
# outcomes "Daniel Merida 4-2" in the same clean full-name form as its correct
# score) -- distinct from "Set Betting" (which the exact-match rule below keeps
# separate) and from "1st Set Score Double Chance" (a grouped sibling that never
# reaches this anchored "Score after N games" shape and stays namespaced).
_SPORTSBET_SCORE_AFTER_RE = re.compile(r"^(\d+)(?:st|nd|rd|th) Set Score after (\d+) games?$", re.IGNORECASE)
# Sportsbet ships a 3-way sibling of several of its own 2-way markets, named
# by appending "3-Way"/"3 Way" (the spelling varies) to the 2-way name:
#
#   "Total Match Games 3-Way 20"   -> Over 20 / Exactly 20 / Under 20
#   "Set 1 Total Games 3 Way"      -> Under 8.5 / 9 or 10 / Over 10.5
#   "Game Handicap 3-Way"          -> Muller (+5) / Handicap Draw / Navone (-5)
#   "Set 1 Game Handicap 3 Way -2" -> Bouzkova (-2) / Handicap Draw / Bouzas (+2)
#
# These must NOT share their 2-way sibling's align_key. Their legs carry the
# same labels a 2-way ladder uses while meaning something different, because
# the exact-line result is carved out into its own third leg: Sportsbet's
# 3-way "Over 20" excludes a 20-game match, while a 2-way "Over 20" doesn't.
# Betfair's whole-match totals ladder quotes integer lines too, so the two
# genuinely collide -- caught live on Muller v Navone, where Betfair's 2-way
# "Over 20.0" (1.79, complementary with its "Under 20.0" at 2.26 -- 100.1%)
# rendered in the same row as Sportsbet's 3-way "Over 20" (1.91, one leg of a
# 110.1% three-way book). Two different bets shown as one price comparison,
# and one the arb math would have read as a 3.4% edge that isn't there: an
# exactly-20 match loses both sides of it.
#
# Namespaced on the name up to and including the 3-way token so a whole 3-way
# ladder still gathers under one category ("Total Match Games 3-Way") instead
# of fragmenting into one category per line, and so is_verified_market keeps
# arb detection off it -- these are shown for reference, not underwritten.
_SPORTSBET_THREE_WAY_RE = re.compile(r"^(.*?\b3[- ]Way)\b", re.IGNORECASE)

# Per-team whole-match total ("San Diego Padres Total Runs"). The negative
# lookahead excludes every live-confirmed sibling that shares the same
# "... Total Runs" suffix but isn't a team name: "N Inning(s) Total Runs"
# for every inning 1st-8th plus the "3 Innings"/"7 Innings" whole-match-
# scoped-to-N-innings variants (no confirmed align_key for any of these --
# caught live: "2nd Inning Total Runs"' selections are a per-inning
# 0/1/2+-runs bucket market, NOT a team total, and an earlier narrower
# exclusion here that only special-cased "1st " let it slip through and
# mislabel as team_total_runs).
_SPORTSBET_TEAM_TOTAL_RUNS_RE = re.compile(r"^(?!\d+(?:st|nd|rd|th)?\s+Inning).+ Total Runs$")

# MLB player-prop markets, verified live 2026-07-23 against the 5 nearest
# fixtures: each is a bundled market whose `selections` list is EVERY player
# on both teams (not one player's own line), so bookies/sportsbet.py's
# ingest() special-cases these the same way it already does
# _MLB_ALT_SPREAD_MARKETS/_MLB_ALT_TOTAL_MARKETS -- one PropLine (single,
# win-only outcome) per selection instead of one PropLine for the whole
# market, since the rungs of this ladder are NOT mutually exclusive (a
# player recording 2 hits also satisfies "To Record A Hit"). The int is the
# market's own implicit threshold ("N or more"), fed to
# mlb_player_over_label the same way every other bookie's own "N+" notation
# is. Sportsbet's pitcher strikeout markets ("Chris Sale - Strikeouts") are
# NOT in this table -- those are already scoped to one pitcher's own
# Over/Under pair per market, so they need only an align_key (matched by
# regex below), no restructuring.
#
# Only the N=1 rung of each ladder is a literal entry here (its wording is
# irregular -- "To Record A Hit"/"An RBI"/"A Run", not "1+"); every higher
# rung ("To Record 2+ Hits", "...3+ Hits", "...4+ Hits", ...) is matched by
# _SPORTSBET_MLB_PLAYER_PROP_LADDER_RE instead of enumerated here, since the
# live board keeps adding higher rungs as the match approaches (caught live:
# an earlier sweep only found rungs up to 2+ for Hits/RBIs/Runs/the combo,
# and a later re-check of the same match found 3+ and 4+ had since appeared,
# uncovered by a fixed dict) -- see sportsbet_mlb_player_prop.
SPORTSBET_MLB_PLAYER_PROP_MARKETS: dict[str, tuple[str, int]] = {
    "To Record A Hit": ("player_hits", 1),
    "To Hit A Home Run": ("player_home_runs", 1),
    "To Hit A Single": ("player_singles", 1),
    "To Hit A Double": ("player_doubles", 1),
    "To Hit A Triple": ("player_triples", 1),
    "To Record An RBI": ("player_rbis", 1),
    "To Record A Run": ("player_runs", 1),
    "To Record A Stolen Base": ("player_stolen_bases", 1),
}
_SPORTSBET_MLB_PLAYER_PROP_LADDER_RE = {
    re.compile(r"^To Record (\d+)\+ Hits$"): "player_hits",
    re.compile(r"^To Hit (\d+)\+ Home Runs?$"): "player_home_runs",
    re.compile(r"^To Record (\d+)\+ RBIs$"): "player_rbis",
    re.compile(r"^To Record (\d+)\+ Runs$"): "player_runs",
    re.compile(r"^To Record (\d+)\+ Total Bases$"): "player_total_bases",
    re.compile(r"^To Record (\d+)\+ Stolen Bases$"): "player_stolen_bases",
    re.compile(r"^Player To Record (\d+)\+ Hits \+ Runs \+ RBIs$"): "player_hits_runs_rbis",
}


def sportsbet_mlb_player_prop(market_name: str) -> tuple[str, int] | None:
    """(align_key, threshold) for a bundled MLB player-prop market, or None
    if `market_name` isn't one -- see SPORTSBET_MLB_PLAYER_PROP_MARKETS /
    _SPORTSBET_MLB_PLAYER_PROP_LADDER_RE."""
    if pair := SPORTSBET_MLB_PLAYER_PROP_MARKETS.get(market_name):
        return pair
    for pattern, align_key in _SPORTSBET_MLB_PLAYER_PROP_LADDER_RE.items():
        if match := pattern.match(market_name):
            return align_key, int(match.group(1))
    return None
# "Chris Sale - Strikeouts" (primary line) / "Chris Sale - Alt Strikeouts"
# (extra ladder rungs) -- both already scoped to one pitcher's own
# Over/Under pair, selections self-labelled ("Chris Sale Over +7.5") by the
# existing _mlb_outcome_label path, so this only needs the align_key.
_SPORTSBET_PITCHER_STRIKEOUTS_RE = re.compile(r"^.+ - (?:Alt )?Strikeouts$")
# "Chris Sale Outs Recorded" -- same self-labelled per-pitcher Over/Under
# shape as the strikeouts market above, just no " - " separator.
_SPORTSBET_PITCHER_OUTS_RECORDED_RE = re.compile(r"^.+ Outs Recorded$")


def sportsbet_align_key(market_name: str) -> str:
    if match := _SPORTSBET_THREE_WAY_RE.match(market_name):
        return f"sportsbet_only:{match.group(1)}"
    if market_name == "Match Betting":
        return "match_winner"
    if market_name == "Set Betting":  # exact only -- "1st Set Score after N games" etc. are different markets
        return "match_set_betting"
    if market_name == "To Win 1st Set":  # Sportsbet names set 1 differently from every later set
        return "set1_winner"
    if match := _SPORTSBET_SCORE_AFTER_RE.match(market_name):  # "1st Set Score after 6 games"
        return f"set{match.group(1)}_score_after_{match.group(2)}"
    if match := _SPORTSBET_SET_CORRECT_SCORE_RE.match(market_name):
        return f"set{match.group(1)}_correct_score"
    if match := _SPORTSBET_SET_CORRECT_SCORE_ALT_RE.match(market_name):
        return f"set{match.group(1)}_correct_score"
    if match := _SPORTSBET_SET_WINNER_RE.match(market_name):
        return f"set{match.group(1)}_winner"
    if match := _SPORTSBET_SET_TOTAL_GAMES_RE.match(market_name):
        return f"set{match.group(1)}_total_games"
    if match := _SPORTSBET_SET_GAMES_HANDICAP_RE.match(market_name):
        return f"set{match.group(1)}_games_handicap"
    if market_name.startswith("Alternative Set Handicap") or market_name.startswith("Set Handicap"):
        return "match_set_handicap"
    if market_name.startswith("Total Sets"):
        return "match_total_sets"
    if market_name.startswith("Alternative Game Handicap") or market_name.startswith("Game Handicap"):
        return "match_games_handicap"
    # Three names for the one whole-match games total, all seen live on the
    # same schedule sweep: "Total Match Games 21.5" is the common one,
    # "Alternative Total Games 5 18.5" the extra ladder rungs, and "Match
    # Total Games" (bare, no line in the name -- its selections carry it, e.g.
    # "Over 20.5"/"Under 20.5") the wording a minority of events ship instead.
    # Missing that third spelling was what left Mazzola v Spiteri's Total
    # Games sitting alone under a sportsbet_only: key while six other bookies
    # priced the same market -- reported live, hence the anchored startswith
    # (a per-player "<name> Match Total Games" would not be this market).
    if (
        market_name.startswith("Total Match Games")
        or market_name.startswith("Alternative Total Games")
        or market_name.startswith("Match Total Games")
    ):
        return "match_total_games"
    if _SPORTSBET_PLAYER_TOTAL_GAMES_RE.search(market_name):  # e.g. "Daniel Merida Total Games 12.5"
        return "player_games_won"
    # -- MLB -- no market-name collisions with the tennis vocabulary above,
    # so these share this one function rather than needing a separate
    # sportsbet_mlb_align_key. Verified live against a full market-grouping
    # sweep (see docs/sportsbet_mlb.txt): "Run Line"/"Total Runs" and their
    # "Alternate ..." siblings share ONE align_key each (same market, extra
    # ladder rungs -- same pattern as tennis's Set Handicap/Alternative Set
    # Handicap already established two lines up); "1st Half ..." is
    # Sportsbet's own naming for the first-5-innings scope (confirmed by
    # "1st 5 Innings Total Runs" appearing in the SAME market grouping as
    # "1st Half Run Line" on a live sweep). "3 Innings"/"7 Innings" variants
    # have no confirmed equivalent and are deliberately excluded from the
    # team-total-runs regex below (see its own comment) rather than being
    # swallowed by it.
    if market_name == "Money Line":
        return "match_winner"
    if market_name in ("Run Line", "Alternate Run Lines"):
        return "game_run_line"
    if market_name in ("Total Runs", "Alternate Total Runs"):
        return "game_total_runs"
    if market_name in ("1st Half Run Line", "1st Half Alternate Run Lines"):
        return "first5_run_line"
    if market_name in ("1st 5 Innings Total Runs", "1st Half Alternate Total Runs"):
        return "first5_total_runs"
    if match := _SPORTSBET_TEAM_TOTAL_RUNS_RE.match(market_name):  # "San Diego Padres Total Runs"
        return "team_total_runs"
    if pair := sportsbet_mlb_player_prop(market_name):
        return pair[0]
    if _SPORTSBET_PITCHER_STRIKEOUTS_RE.match(market_name):
        return "pitcher_strikeouts"
    if _SPORTSBET_PITCHER_OUTS_RECORDED_RE.match(market_name):
        return "pitcher_outs_recorded"
    return f"sportsbet_only:{market_name}"


def n_plus_over_label(subject: str, threshold: int) -> str:
    """"N or more" -> the "{subject} Over {N-0.5}" shape build_outcome_rows'
    (subject, marker, point) clustering understands -- the AFL/NRL twin of
    mlb_player_over_label, for the many win-only "N+ Disposals" / "N+ Tries"
    / "to Score N+ Points" ladders those sports quote. "N or more" is exactly
    "Over N-0.5" (a player with 20+ disposals === Over 19.5), so a win-only
    rung lands on the same point value as another bookie's explicit
    Over/Under line for that player and clusters with it. Only ever the Over
    side; a bookie quoting the complementary Under supplies its own."""
    return f"{subject} Over {threshold - 0.5:.1f}"


# -- AFL / NRL (Sportsbet) -----------------------------------------------
# Sportsbet serves AFL (sportsId 50) and NRL (sportsId 23) from the same
# Events / SportsCardOrResultedEvent endpoints as tennis and baseball, but
# with their own market vocabulary. Verified live against a full market
# sweep of a real fixture each (see docs/sportsbet_afl.txt / _nrl.txt). The
# two sports get their own align_key functions (rather than folding into
# sportsbet_align_key) so a market name is never at risk of being read as
# another sport's -- and because the DataStore already routes each sport
# through its own fetch method.

# A per-player count-stat threshold ladder rung: "20+ Disposals", "1+ Goal",
# "3+ Tries". Group 1 is the threshold, group 2 the stat word(s).
_SB_NPLUS_RE = re.compile(r"^(\d+)\+ (.+)$")
# A per-player Over/Under market: "Tom Sparrow - Disposals" (its selections
# are "Tom Sparrow Over"/"Tom Sparrow Under", line in the handicap field).
_SB_PLAYER_OU_RE = re.compile(r"^(.+) - (.+)$")

# Stat word (lower-cased) -> AFL player-prop align_key. Both the "N+" ladder
# spelling ("Goals"/"Goal") and the "- {Stat}" O/U spelling route here, so a
# win-only rung and an explicit Over/Under line for the same player+stat land
# under one key and can arb against each other once the points line up.
_AFL_STAT_KEYS = {
    "disposals": "afl_player_disposals",
    "goal": "afl_player_goals",
    "goals": "afl_player_goals",
    "marks": "afl_player_marks",
    "tackles": "afl_player_tackles",
    "kicks": "afl_player_kicks",
    "handballs": "afl_player_handballs",
    "clearances": "afl_player_clearances",
    "fantasy points": "afl_player_fantasy",
    "afl fantasy points": "afl_player_fantasy",
}


def sportsbet_afl_align_key(market_name: str) -> str:
    if market_name == "Head to Head":
        return "match_winner"
    if market_name == "Line":
        return "afl_line"
    if market_name == "Total Game Points - Over/Under":
        return "afl_total_points"
    # A per-player Over/Under line ("Tom Sparrow - Disposals"). Checked before
    # the "N+" ladder since only this spelling carries the " - " separator.
    if match := _SB_PLAYER_OU_RE.match(market_name):
        if key := _AFL_STAT_KEYS.get(match.group(2).lower()):
            return key
    # A win-only threshold rung ("20+ Disposals", "1+ Goal"). Quarter/half- or
    # combo-scoped variants ("1+ Goal - 2nd Quarter") carry extra text after
    # the stat and so miss the exact stat-word lookup, staying namespaced --
    # deliberately, they're a different (narrower) proposition.
    if match := _SB_NPLUS_RE.match(market_name):
        if key := _AFL_STAT_KEYS.get(match.group(2).lower()):
            return key
    # Whole-match first/last only -- "1st Goal - Melbourne", "1st Goal - 2nd
    # Quarter", "1st Goal - Any Quarter", "Last Goal - 1st Quarter", "1st or 2nd
    # Goal", "2nd Goal", "First Goal Scorer Quaddie" are all scoped/other and
    # stay namespaced.
    if market_name == "1st Goal":
        return "afl_first_goal"
    if market_name == "Last Goal":
        return "afl_last_goal"
    # Winning margin: the plain "Winning Margin" is the 1-24/25+ cut, "Winning
    # Margin Spread" the 20pt bands. "Exact Winning Margin", "Super Margin",
    # "2-Point Winning Margin Spread", half/quarter margins are other partitions
    # and stay namespaced.
    if market_name == "Winning Margin":
        return "afl_margin_25"
    if market_name == "Winning Margin Spread":
        return "afl_margin_20band"
    if market_name == "Exact Winning Margin":  # per-point 1..59/60+ + Draw
        return "afl_margin_exact"
    # NB: Sportsbet's "Super Margin" caps at 90-99 (21 outcomes), a DIFFERENT
    # partition from Betright/Ladbrokes' 100+-capped 10pt bands -> stays namespaced.
    if market_name == "Total Goals - Over/Under":
        return "afl_total_goals"
    if market_name.endswith(" - Total Goals O/U"):  # "Carlton - Total Goals O/U" (whole-match, per team)
        return "afl_team_total_goals"
    return f"sportsbet_only:{market_name}"


def sportsbet_afl_nplus(market_name: str) -> int | None:
    """The threshold N of an AFL "N+ {stat}" win-only market that maps to a
    real player key, else None -- so the client knows to split that market's
    per-player selections into single-outcome "Over N-0.5" lines (see
    n_plus_over_label). Returns None for the Over/Under form and for anything
    namespaced."""
    if " - " in market_name:
        return None
    if (match := _SB_NPLUS_RE.match(market_name)) and match.group(2).lower() in _AFL_STAT_KEYS:
        return int(match.group(1))
    return None


def sportsbet_nrl_align_key(market_name: str) -> str:
    if market_name == "Head to Head":
        return "match_winner"
    if market_name == "Line":
        return "nrl_line"
    if market_name in ("Total Match Points", "Alternative Total Match Points"):
        return "nrl_total_points"
    if market_name in ("Total Tries", "Alternative Total Tries"):
        return "nrl_total_tries"
    if market_name == "1st Half Points":
        return "nrl_first_half_total_points"
    if market_name == "2nd Half Points":
        return "nrl_second_half_total_points"
    # Whole-match per-half total tries ("1st Half Tries"/"2nd Half Tries") and
    # per-(team, half) total points ("Canberra Raiders 1st Half Total Points").
    # All have bare Over/Under selections; sportsbet.py attaches the line (and,
    # for the team one, the team from the market name) via _footy_total_outcomes.
    if market_name == "1st Half Tries":
        return "nrl_first_half_total_tries"
    if market_name == "2nd Half Tries":
        return "nrl_second_half_total_tries"
    if "Alternative" not in market_name and "Exact" not in market_name:
        if market_name.endswith(" 1st Half Total Points"):
            return "nrl_team_first_half_total_points"
        if market_name.endswith(" 2nd Half Total Points"):
            return "nrl_team_second_half_total_points"
    # Team-scoped whole-match totals ("Newcastle Knights Total Points" /
    # "... Total Tries"). Half-scoped and "Alternative/Exact ..." team
    # variants carry different suffixes and stay namespaced (bounded scope).
    if "Half" not in market_name and "Alternative" not in market_name and "Exact" not in market_name:
        if market_name.endswith("Total Points"):
            return "nrl_team_total_points"
        if market_name.endswith("Total Tries"):
            return "nrl_team_total_tries"
    # Per-player win-only ladders: "{Player} Points Scored" (rungs "to Score
    # N+ Points") and "N+ Tries"/"1+ Try".
    if market_name.endswith("Points Scored"):
        return "nrl_player_points"
    if _SB_NPLUS_RE.match(market_name) and re.search(r"\bTr(?:y|ies)$", market_name):
        return "nrl_player_tries"
    # Coverage-sweep additions (display-only keys). All exact-string so the
    # scoped/combo siblings ("1st Try - 2nd Half", "1st Try - Canberra Raiders",
    # "1st Try (A, B or C)", "2-Way 2nd Half Handicap"'s combos, etc.) stay
    # namespaced. "1st Half Head to Head" here is the 3-way {home, Draw, away};
    # the handicaps carry bare-team labels (no line number in the outcome).
    if market_name == "1st Try":
        return "nrl_first_tryscorer"
    if market_name == "Last Try":
        return "nrl_last_tryscorer"
    # The full alternate-handicap ladder -- same proposition as "Line", just
    # every line value. sportsbet.py splits it per value into 2-leg PropLines so
    # each clusters with (and arbs against) the main Line at that value.
    if market_name == "Pick Your Own Line":
        return "nrl_line"
    if market_name == "1st Half Head to Head":
        return "nrl_first_half_result"
    if market_name == "1st Half 2-Way Handicap":
        return "nrl_first_half_line"
    if market_name == "2-Way 2nd Half Handicap":
        return "nrl_second_half_line"
    if market_name == "Team to Score First":
        return "nrl_first_to_score"
    # Deferred-category additions. "Winning Margin" (5pt bands), "Winning Margin
    # 2" (6pt) and "Alternate Winning Margin 1" (10pt) are band markets; "Exact
    # Winning Margin" is the per-point ladder. The margin combos/doubles ("Margin
    # Try Combo", "Half Time Margin/FullTime Margin", "Margin / Total Points
    # Double") and half margins keep their own distinct names and stay namespaced.
    if market_name == "Half Time/Full Time":
        return "nrl_half_time_full_time"
    if market_name in ("Winning Margin", "Winning Margin 2", "Alternate Winning Margin 1"):
        return "nrl_margin"
    if market_name == "Exact Winning Margin":
        return "nrl_margin_exact"
    if match := re.match(r"^Race to (\d+) Points$", market_name):
        return f"nrl_race_to_{match.group(1)}"
    return f"sportsbet_only:{market_name}"


_NFL_TO_NBA = {"nfl_line": "nba_line", "nfl_total_points": "nba_total_points"}
_NFL_TO_NBA.update({f"nfl_{suffix}": f"nba_{suffix}" for suffix in US_SUBMARKETS})


def as_nba_key(nfl_key: str) -> str:
    """Re-key an NFL align_key onto the NBA vocabulary. Used ONLY for books
    whose NBA market names were checked live to be the same strings, with the
    same two-way shapes, as their NFL ones (each caller's docstring says
    so) -- a namespaced fallback passes through unchanged."""
    return _NFL_TO_NBA.get(nfl_key, nfl_key)


# College leagues reuse the pro league's market vocabulary: ncaab is NBA-
# shaped (two halves, not four quarters, but the whole-game spread/total are
# the same proposition), ncaaf NFL-shaped.
COLLEGE_PRO_TWIN = {"ncaab": "nba", "ncaaf": "nfl"}


def as_sport_key(key: str, sport: str) -> str:
    """Re-key an NBA/NFL align_key onto `sport`'s own vocabulary
    (nba_line -> ncaab_line, nfl_total_points -> ncaaf_total_points).
    match_winner and namespaced `{bookie}_only:` keys pass through. For a pro
    sport, or a key of the other family, it's the identity."""
    pro = COLLEGE_PRO_TWIN.get(sport)
    if pro and key.startswith(f"{pro}_"):
        return f"{sport}_{key[len(pro) + 1:]}"
    return key


def rekey_categories(categories: list[PropCategory], sport: str) -> list[PropCategory]:
    """A book's college categories, built by running its NBA (ncaab) or NFL
    (ncaaf) parser against the college competition, moved onto the college
    vocabulary. Used ONLY where that book's college market names/shapes were
    checked live to match its pro-league ones (each client says so); the
    categories' lines are untouched, only align_key (and a vocabulary label)
    change."""
    out: list[PropCategory] = []
    for cat in categories:
        key = as_sport_key(cat.align_key, sport)
        if key == cat.align_key:
            out.append(cat)
        else:
            out.append(PropCategory(align_key=key, label=label_for(key, fallback=cat.label), lines=cat.lines))
    return out


def sportsbet_nba_align_key(market_name: str) -> str:
    """Sportsbet NBA (sportsId 16, competition "NBA"), verified live
    2026-11-03: "Match Betting" (2-way H2H incl. OT), "Handicap Betting"
    (signed displayHandicap per team) and "Total Points" (Over/Under, line in
    unformattedHandicap) -- the same names/shapes as NFL. "Big Win Little
    Win", margin bands, quarter odd/even, "Wire To Wire" (3-way), "Double
    Result" stay namespaced."""
    return as_nba_key(sportsbet_nfl_align_key(market_name))


def sportsbet_nfl_align_key(market_name: str) -> str:
    """Map a Sportsbet NFL market `name` to a canonical align_key. Only the
    whole-game two-way markets hand-verified live (2026-07-26, opening-week
    board weeks before kickoff) are mapped; everything else stays namespaced.

    Verified market shapes (see docs/sportsbet_nfl.txt):
      * "Match Betting" -> match_winner (2-way moneyline, team names + prices,
        no Tie -- the shared head-to-head key).
      * "Handicap Betting" AND "Handicap" -> nfl_line. Both are the clean 2-way
        point spread: each team its own signed displayHandicap ("+4.5"/"-4.5"),
        a complementary pair. Sportsbet lists both simultaneously (a "main" and
        an alternate) at the same or near lines with slightly different prices;
        both map here and cluster by line value, so best-price-per-line stays
        correct. The 3-way "Handicap Betting (Inc. Tie)" carries a Tie leg and
        is a DIFFERENT market -- it stays namespaced so it can never arb against
        the 2-way line.
      * "Total Match Points" AND "Total Points" -> nfl_total_points. Both are
        the whole-game Over/Under (bare "Over"/"Under", line in
        unformattedHandicap); Sportsbet lists two at nearby lines, clustered by
        value like the spread above.
      * "Big Win Little Win" (margin bands) and every other market stay
        namespaced until verified live -- the player-prop/scorer/half markets
        weren't open on the board this far out from the season.
    """
    if market_name == "Match Betting":
        return "match_winner"
    if market_name in ("Handicap Betting", "Handicap"):
        return "nfl_line"
    if market_name in ("Total Match Points", "Total Points"):
        return "nfl_total_points"
    if (sub := _SPORTSBET_US_SUBMARKETS.get(market_name)) is not None:
        return f"nfl_{sub}"
    return f"sportsbet_only:{market_name}"


# Sportsbet US sub-markets, verified live 2026-11-03 on NFL, NCAAF and NBA
# cards (selection shapes: handicaps carry the signed line in displayHandicap,
# totals the magnitude in unformattedHandicap, alternates bake it into the
# name -- "Ohio (+13.5)", "Over (27.5)" -- and are split one 2-way per rung by
# the client). Team totals ("BAL Ravens Total Points", "Ohio Alternate
# Total") are recognised by the client, which knows the teams. "Second Half"
# and 2nd-4th quarter markets, "Handicap Betting (Inc. Tie)" and every
# winner/three-way market stay namespaced.
_SPORTSBET_US_SUBMARKETS = {
    "Alternate Handicap": "line",
    "Alternate Total Points": "total_points",
    "First Half Handicap": "h1_line",
    "First Half Total": "h1_total_points",
    "1st Quarter Handicap": "q1_line",
    "1st Quarter Total": "q1_total_points",
    "Will there be Overtime?": "overtime",
    "Total Points Odd / Even": "total_odd_even",
}


# TAB's own market `name` field (internal, never shown to users) is the only
# place a per-set number appears for set-scoped markets, as a bare "S{n}"
# token -- its human-facing `betOption` field has no set number at all (e.g.
# betOption "Set Winner", name "...S1 SetWnr"). Verified against a live
# match's full 56-market sweep, see docs/tab.txt.
_TAB_SET_RE = re.compile(r"\bS(\d+)\b")

# TAB ships the per-set match-winner market under TWO different betOption
# spellings, and only one of them carries the set number in `name`:
#
#   betOption "Set Winner"      name "...S1 SetWnr"   -> _TAB_SET_RE finds S1
#   betOption "1st Set Winner"  name "...1stSetWn"    -> no S{n} token at all
#
# The second form names the set in the betOption itself instead. Missing it
# left every match on that spelling with its first-set winner sitting alone
# under a tab_only: key while up to nine other bookies priced the same market
# -- reported live on Kawahashi v Taguchi (ITF M15 Bali), and found on 36 of
# TAB's 166 fixtures in the sweep that followed. The two spellings are
# mutually exclusive per match (124 fixtures used "Set Winner", 36 used
# "1st Set Winner", none used both), so mapping this one cannot double up a
# category with two of TAB's own lines.
_TAB_ORDINAL_SET_RE = re.compile(r"^(\d+)(?:st|nd|rd|th) Set Winner$")


def tab_align_key(bet_option: str, market_name: str) -> str:
    if bet_option == "Head To Head":
        return "match_winner"
    if bet_option in ("Line", "Extra Line"):
        return "match_games_handicap"
    if bet_option == "Set Line":
        return "match_set_handicap"
    if bet_option == "Total Games Over/Under":
        return "match_total_games"
    if bet_option == "Total Sets Over/Under":
        return "match_total_sets"
    if bet_option == "Set Betting":  # "Mayar Sherif 2-0" -- whole-match set scoreline
        return "match_set_betting"
    if bet_option == "Set by Set":  # ordered per-set winner sequence (aligns with PlayUp "Set Exacta")
        return "match_set_exacta"
    if bet_option == "Player Total Games Over/Under":
        return "player_games_won"
    # "Set Correct Score" is deliberately NOT aligned to set{n}_correct_score,
    # unlike Betr/Ladbrokes/Sportsbet. TAB labels each scoreline with the
    # player in "Surname Initial" form ("Aguilar D 6-4"), the same lossy
    # abbreviation _attribute_player_total_games already fights (see tab.py).
    # For correct score it defeats cross-bookie clustering two ways at once:
    # the surname it keeps ("Aguilar") isn't the part the others show
    # ("Daniel Merida"), so the outcomes can't line up with them anyway; and
    # the lone initial ("D") spuriously token-matches a same-first-letter
    # opponent surname ("Dzumhur"), which would merge that player's rows into
    # the opponent's and overwrite the shown price. Left namespaced so TAB's
    # own correct-score rows still render intact under their own header.
    if match := _TAB_ORDINAL_SET_RE.match(bet_option):  # "1st Set Winner" -- see above
        return f"set{match.group(1)}_winner"
    if bet_option in ("Set Winner", "Set Total Games Over/Under", "Set Game Line"):
        if match := _TAB_SET_RE.search(market_name):
            set_n = match.group(1)
            if bet_option == "Set Winner":
                return f"set{set_n}_winner"
            if bet_option == "Set Total Games Over/Under":
                return f"set{set_n}_total_games"
            return f"set{set_n}_games_handicap"
    return f"tab_only:{bet_option}"


# MLB gets its own function rather than sharing tab_align_key: TAB reuses the
# bare betOption "Line" for baseball's run line, which tennis already maps to
# match_games_handicap above -- a real collision (unlike Sportsbet's baseball
# vocabulary, which shares nothing with its tennis one), so folding this into
# the same function would silently mislabel one sport's market as the
# other's. Verified live against a real match's full 43-market sweep (see
# docs/tab_mlb.txt): each betOption listed here is already a clean, complete
# 2-outcome market per market object (unlike Sportsbet's flattened alt-line
# ladders) -- "Line"/"Total Runs Over/Under"/"Team Total Runs Over/Under"
# each ship one market object per alt line, both outcomes already priced and
# correctly labelled, so no ladder-pairing logic is needed here the way
# sportsbet.py's _mlb_alt_spread_lines/_mlb_alt_total_lines were for
# Sportsbet. TAB doesn't offer a first-5-innings market for MLB at all on
# this sweep, so there's no first5_run_line/first5_total_runs mapping.
def tab_mlb_align_key(bet_option: str) -> str:
    if bet_option == "Head To Head":
        return "match_winner"
    if bet_option == "Line":
        return "game_run_line"
    if bet_option == "Total Runs Over/Under":
        return "game_total_runs"
    if bet_option == "Team Total Runs Over/Under":
        return "team_total_runs"
    return f"tab_only:{bet_option}"


# -- TAB AFL / NRL -------------------------------------------------------
# TAB serves AFL (sport "AFL Football", competition "AFL") and NRL (sport
# "Rugby League", competition "NRL") through the same no-tournament-tier,
# per-match-detail path as baseball -- and, like baseball, its betOption
# "Line" collides with tennis (match_games_handicap) and MLB (game_run_line),
# so each footy code needs its OWN align function keyed on betOption.
# Verified live 2026-07-24. Head To Head is a clean 2-way (no draw). Line and
# the O/U totals bake the value into the proposition name already priced
# 2-way (no ladder pairing), so the shared _build_categories handles them;
# only the win-only "N+" player ladders need the per-proposition split.

_TAB_AFL_NPLUS_RE = re.compile(r"^(\d+)\+ (Disposals|Marks|Tackles)$")
_TAB_AFL_GOALS_RE = re.compile(r"^To Kick (\d+)\+ Goals$")
_TAB_NRL_TRIES_RE = re.compile(r"^To Score (\d+)\+ Tries$")


def tab_afl_align_key(bet_option: str) -> str:
    if bet_option == "Head To Head":
        return "match_winner"
    if bet_option == "Line":
        return "afl_line"
    if bet_option == "Total Points Over/Under":
        return "afl_total_points"
    # Coverage-sweep addition (verified live 2026-07-30): "Home/Away Total
    # Points O/U", a clean 2-way per-team total ("Coll Over 85.5") -- same
    # abbreviated-team-code shape as NRL's team totals, which already reattach
    # the full name from `contestants` (see bookies/tab.py's team_total_keys).
    # NOT the multiway "Home/Away Total Points"/"... Alternate" band ladders,
    # which stay namespaced.
    if bet_option in ("Home Total Points O/U", "Away Total Points O/U"):
        return "afl_team_total_points"
    if bet_option == "To Kick A Goal" or _TAB_AFL_GOALS_RE.match(bet_option):
        return "afl_player_goals"
    if match := _TAB_AFL_NPLUS_RE.match(bet_option):
        return {"Disposals": "afl_player_disposals", "Marks": "afl_player_marks", "Tackles": "afl_player_tackles"}[match.group(2)]
    # Whole-match first/last only -- "Top Goal Scorer", "2nd/3rd Goalscorer",
    # "Home/Away Team 1st Goal Scorer", "Last Home/Away Team Goalscorer" and the
    # per-quarter "Nth Quarter 1st Goal Scorer" carry other betOptions and stay
    # namespaced.
    if bet_option == "First Goalscorer":
        return "afl_first_goal"
    if bet_option == "Last Goalscorer":
        return "afl_last_goal"
    # Winning margin: bare "Margin" is the 1-39/40+ cut, "Margin (1-24)" the
    # 1-24/25+ cut. "Super Margin", "Exact Winning Margin", "Winning Margin
    # (60pt)"/"(72pt)", the half/quarter margins and "* Total Double" combos are
    # other partitions (or unverified band sets) and stay namespaced.
    if bet_option == "Margin":
        return "afl_margin_40"
    if bet_option == "Margin (1-24)":
        return "afl_margin_25"
    if bet_option == "Total Goals Over/Under":  # self-describing "Over 24.5"/"Under 24.5"
        return "afl_total_goals"
    return f"tab_only:{bet_option}"


def tab_afl_player_threshold(bet_option: str) -> int | None:
    """The Over threshold behind a win-only AFL player betOption ("20+
    Disposals" -> 20, "To Kick A Goal" -> 1, "To Kick 3+ Goals" -> 3), else
    None. The client uses it to build the per-player Over N-0.5 rungs."""
    if bet_option == "To Kick A Goal":
        return 1
    for pattern in (_TAB_AFL_NPLUS_RE, _TAB_AFL_GOALS_RE):
        if match := pattern.match(bet_option):
            return int(match.group(1))
    return None


def tab_nrl_align_key(bet_option: str) -> str:
    if bet_option == "Head To Head":
        return "match_winner"
    if bet_option == "Line":
        return "nrl_line"
    if bet_option == "Total Points Over/Under":
        return "nrl_total_points"
    if bet_option == "Total Tries Over/Under":
        return "nrl_total_tries"
    if bet_option in ("Home Total Points O/U", "Away Total Points O/U"):
        return "nrl_team_total_points"
    if bet_option in ("Home Tries Over/Under", "Away Tries Over/Under"):
        return "nrl_team_total_tries"
    if bet_option == "1st Half Total Points Over/Under":
        return "nrl_first_half_total_points"
    if bet_option == "2nd Half Total Points Over/Under":
        return "nrl_second_half_total_points"
    if bet_option == "To Score a Try" or _TAB_NRL_TRIES_RE.match(bet_option):
        return "nrl_player_tries"
    # Coverage-sweep additions (display-only keys). "1st Half Result"/"2nd Half
    # Result" are the 3-way {home, Draw, away}; the 2-way "1st Half Head to
    # Head"/"2nd Half Head to Head" (draw-no-bet) stay namespaced. "1st Try
    # Scorer" is exact so "1st Try Scorer 2nd Half" and the per-team tryscorers
    # don't map.
    if bet_option == "1st Try Scorer":
        return "nrl_first_tryscorer"
    if bet_option == "Last Try Scorer":
        return "nrl_last_tryscorer"
    # Pick-your-own alternate ladders -> the main verified keys (tab.py splits
    # them per value into 2-leg PropLines so each clusters with, and arbs
    # against, the main Line/Total at that value).
    if bet_option == "Pick Your Own Line":
        return "nrl_line"
    if bet_option == "Pick Your Own Total":
        return "nrl_total_points"
    if bet_option == "1st Half Pick Your Own Line":
        return "nrl_first_half_line"
    if bet_option == "1st Half Result":
        return "nrl_first_half_result"
    if bet_option == "2nd Half Result":
        return "nrl_second_half_result"
    if bet_option == "1st Half Line":
        return "nrl_first_half_line"
    if bet_option == "2nd Half Line":
        return "nrl_second_half_line"
    if bet_option == "1st Team to Score":
        return "nrl_first_to_score"
    # Audit fixes: TAB's half totals are "1st/2nd Half Total Points O/U" and
    # "1st Half Total Tries Over/Under" (clean 2-way). The bands / 3-way / team-
    # scoped / exact half variants keep distinct betOptions and stay namespaced.
    if bet_option == "1st Half Total Points O/U":
        return "nrl_first_half_total_points"
    if bet_option == "2nd Half Total Points O/U":
        return "nrl_second_half_total_points"
    if bet_option == "1st Half Total Tries Over/Under":
        return "nrl_first_half_total_tries"
    # Per-(team, half) totals -- TAB spells the side in the outcome ("Canberra
    # Over 15.5"), so no reattach; the Home/Away betOption just picks the key.
    if bet_option in ("1st Half Home Points O/U", "1st Half Away Points O/U"):
        return "nrl_team_first_half_total_points"
    if bet_option in ("2nd Half Home Points O/U", "2nd Half Away Points O/U"):
        return "nrl_team_second_half_total_points"
    if bet_option in ("1st Half Home Tries Over/Under", "1st Half Away Tries Over/Under"):
        return "nrl_team_first_half_total_tries"
    if bet_option in ("2nd Half Home Tries Over/Under", "2nd Half Away Tries Over/Under"):
        return "nrl_team_second_half_total_tries"
    # Deferred-category additions. "Margin" (1-12/13+), "Winning Margin" (6pt)
    # and "Super Margin" (5pt) are band markets clustering by band; "Exact
    # Winning Margin" is the per-point ladder. Half margins, "Halftime/Fulltime
    # Margin" and "Margin Total Double" keep distinct names and stay namespaced.
    if bet_option == "Half/Full Double":
        return "nrl_half_time_full_time"
    if bet_option in ("Margin", "Winning Margin", "Super Margin"):
        return "nrl_margin"
    if bet_option == "Exact Winning Margin":
        return "nrl_margin_exact"
    if match := re.match(r"^Race to (\d+)$", bet_option):
        return f"nrl_race_to_{match.group(1)}"
    return f"tab_only:{bet_option}"


def tab_nrl_player_threshold(bet_option: str) -> int | None:
    """Over threshold behind a win-only NRL try betOption ("To Score a Try"
    -> 1, "To Score 2+ Tries" -> 2), else None."""
    if bet_option == "To Score a Try":
        return 1
    if match := _TAB_NRL_TRIES_RE.match(bet_option):
        return int(match.group(1))
    return None


# Ladbrokes' own market `name` strings work much like Sportsbet's (category,
# and for set-scoped markets the set number, embedded directly in the text)
# but with its own vocabulary and one extra wrinkle: a per-player, per-set
# total ("Andrea Pellegrino Set 3 Total Games 4.5", verified live against an
# in-play match) would otherwise false-match the generic "<player> Total
# Games <n>" whole-match pattern below it -- checked and excluded first so
# it doesn't get mislabeled as the whole-match player_games_won category.
# Verified against a live pre-match capture (docs/ladbrokes.txt) plus a
# separate live in-play match's full market sweep for the set-scoped forms.
_LADBROKES_SET_PREFIX_RE = re.compile(r"^Set (\d+) (.+)$")
_LADBROKES_SET_TOTAL_GAMES_REMAINDER_RE = re.compile(r"^Total Games \d")
_LADBROKES_SCORE_AFTER_REMAINDER_RE = re.compile(r"^score after (\d+) games?$", re.IGNORECASE)
_LADBROKES_PLAYER_SET_TOTAL_GAMES_RE = re.compile(r" Set \d+ Total Games \d")
_LADBROKES_PLAYER_TOTAL_GAMES_RE = re.compile(r"^(.+) Total Games \d")

# -- MLB player/pitcher props -- verified live 2026-07-23 (Braves v Padres).
# Two distinct shapes:
#
# 1. Clean per-player markets, one market = one player, entrants a bare
#    "Over"/"Under" needing the player's name reattached from the market's
#    own name (exactly _LADBROKES_PLAYER_TOTAL_GAMES_RE's tennis shape,
#    generalised past the one align_key it was written for -- see
#    LADBROKES_MLB_PLAYER_OU_NAME_RE / MLB_PLAYER_PROP_ALIGN_KEYS in
#    bookies/ladbrokes.py). Every one of these market names ends in the
#    identical " O/U - {Name}" shape regardless of stat, so the prefix
#    before " O/U" is all that needs mapping.
_LADBROKES_PLAYER_OU_PREFIX_MAP = {
    "Player Hits": "player_hits",
    "Player Runs": "player_runs",
    "Player Doubles": "player_doubles",
    "Player Singles": "player_singles",
    "Player Runs Batted In": "player_rbis",
    "Player Bases": "player_total_bases",
    "Player Batter Walks": "player_walks",
    "Player Stolen Bases": "player_stolen_bases",
    # The BATTER's own strikeout total ("Player Batter Strikeouts O/U - Jase
    # Bowen") -- a different subject and a different proposition from
    # pitcher_strikeouts (a PITCHER's strikeouts thrown, e.g. betr's "Player
    # batters struck out C. Sale"), so it gets its own key rather than
    # reusing that one just because both markets mention "strikeout".
    "Player Batter Strikeouts": "player_strikeouts",
    "Pitcher Strikeouts": "pitcher_strikeouts",
    "Player Pitcher Hits Allowed": "pitcher_hits_allowed",
}
LADBROKES_MLB_PLAYER_OU_NAME_RE = re.compile(r"^(.+) O/U - (.+)$")

# "Pitcher Strikeouts - Chris Sale" -- the alternate-lines ladder sibling of
# "Pitcher Strikeouts O/U - Chris Sale" above, already scoped to one pitcher
# but bundling that pitcher's whole "N+ Strikeouts" ladder as separate
# entrants ("Chris Sale 6+ Strikeouts", "Chris Sale 7+ Strikeouts", ...) --
# NOT mutually exclusive rungs, same shape and same fix as Sportsbet's "Alt
# Strikeouts"/PointsBet's "Alternate Pitcher Strikeouts". Threshold and
# player both live in each entrant's own name here (unlike the lumped
# ladders above, whose threshold is on the market only), read by
# bookies/ladbrokes.py's own regex.
LADBROKES_ALT_STRIKEOUTS_RE = re.compile(r"^Pitcher Strikeouts - .+$")

# 2. Lumped win-only ladders -- ALL of a match's players (or all pitchers,
# for the strikeout ladder) bundled as separate entrants of ONE market, the
# threshold spelled into the MARKET's own name rather than any one entrant's
# (each entrant is just the bare player name) -- see
# bookies/ladbrokes.py's _mlb_lumped_ladder_lines, which reads both the
# align_key and threshold from here rather than re-parsing market_name a
# second time.
_LADBROKES_MLB_LUMPED_LADDER_RE = {
    re.compile(r"^To Have (\d+)\+ Hits\+Runs\+RBIs$"): "player_hits_runs_rbis",
    re.compile(r"^To Have (\d+)\+ Hits$"): "player_hits",
    re.compile(r"^To Have (\d+)\+ Runs Batted In$"): "player_rbis",
    re.compile(r"^To Record (\d+)\+ Bases$"): "player_total_bases",
    re.compile(r"^To Hit (\d+)\+ Home Runs?$"): "player_home_runs",
    re.compile(r"^To Score (\d+)\+ Runs$"): "player_runs",
}


def ladbrokes_mlb_lumped_ladder(market_name: str) -> tuple[str, int] | None:
    """(align_key, threshold) for a lumped MLB ladder market, or None if
    `market_name` isn't one -- see _LADBROKES_MLB_LUMPED_LADDER_RE."""
    for pattern, align_key in _LADBROKES_MLB_LUMPED_LADDER_RE.items():
        if match := pattern.match(market_name):
            return align_key, int(match.group(1))
    return None


# -- Ladbrokes AFL / NRL -------------------------------------------------
# Ladbrokes serves AFL (category AUSTRALIAN_RULES, league "AFL") and NRL
# (RUGBY_LEAGUE, league "NRL") through the same GraphQL overview + EventCard
# detail path as tennis/MLB. They need their OWN align functions because the
# bare market name "Line" already maps to MLB's game_run_line in
# ladbrokes_align_key -- a real collision (same reason TAB/Pinnacle split
# their footy functions out). Verified live 2026-07-24 (see
# docs/ladbrokes_afl.txt / _nrl.txt). Moneyline market is "Match Betting"
# (2-way HOME/AWAY, no draw -- verified), the tennis default.

# Win-only player ladders, "To Have N+ {stat}" (stat -> AFL key).
_LADBROKES_AFL_TO_HAVE_RE = re.compile(r"^To Have \d+\+ (Disposals|Handballs|Kicks|Clearances|AFL Fantasy Points)$")
_LADBROKES_AFL_STAT_KEYS = {
    "Disposals": "afl_player_disposals",
    "Handballs": "afl_player_handballs",
    "Kicks": "afl_player_kicks",
    "Clearances": "afl_player_clearances",
    "AFL Fantasy Points": "afl_player_fantasy",
}
# Single-player goal ladder: the anytime kicker (threshold 1) and the "To Kick
# N+ Goals" rungs are the clean per-player win-only shape (one entrant per
# player, "Player (Team)"), split into per-player Over N-0.5 lines exactly like
# the disposals ladder above. Anchored so the many namespaced siblings never
# reach this key: quarter/half-scoped ("Player Goals - First Half Anytime Goal
# Kicker", "... First Quarter Anytime Goal Kicker"), spread-across-time combos
# ("... To Kick a Goal in Both Halves"/"... in Every Quarter"), multi-player
# combos ("To Kick N+ Goals Combined (Duos/Trios)", "Either Player to Kick
# ..."), "Most Goals" and first/last kicker all differ in string. The doc's
# original AFL notes (disposals-era) missed these -- the board carries the goal
# ladders live (verified 2026-07-24) with the same shape as NRL's try ladder.
_LADBROKES_AFL_TO_KICK_GOALS_RE = re.compile(r"^Player Goals - To Kick \d+\+ Goals$")
# A second, independent disposals product alongside the "To Have N+ Disposals"
# win-only ladder above: one clean 2-way Over/Under market per (star) player,
# "Player Disposals O/U - {Player}", line on the market's own handicap field
# (entrant names are bare "Over"/"Under") -- verified live 2026-07-30. Only
# Disposals seen offered this way; Marks/Tackles/Kicks/Handballs stay
# namespaced under this shape until seen live.
_LADBROKES_PLAYER_OU_RE = re.compile(r"^Player Disposals O/U - (.+)$")


def ladbrokes_afl_align_key(market_name: str) -> str:
    # The full-match head-to-head is named exactly "Match Betting" -- a clean
    # two-way [home, away] (verified across a whole live AFL slate). The
    # quarter/half-scoped variants are "1st Quarter Match Betting", "1st Half
    # Match Betting", ... so the exact-string test keeps them namespaced (a
    # scoped winner must never align with the full-match moneyline). Without
    # this the moneyline the Overview shows (from the events feed) had no
    # match_winner row on the detail sheet -- Ladbrokes silently dropped out of
    # the head-to-head arb even though it was priced.
    if market_name == "Match Betting":
        return "match_winner"
    if _LADBROKES_PLAYER_OU_RE.match(market_name):
        return "afl_player_disposals"
    if market_name == "Line":
        return "afl_line"
    if market_name == "Total Points":
        return "afl_total_points"
    # Alternate ladders bake the line into each entrant name ("Over 220.5"),
    # one side per market -- folded onto the same key (the client splits each
    # entrant into its own single-outcome line so no false multi-leg market
    # forms). "Total Points (Bands)"/"Exact ..."/quarter/half variants are
    # different (multiway or scoped) propositions and stay namespaced.
    if market_name in ("Alternate Total Points Over", "Alternate Total Points Under"):
        return "afl_total_points"
    if match := _LADBROKES_AFL_TO_HAVE_RE.match(market_name):
        return _LADBROKES_AFL_STAT_KEYS[match.group(1)]
    if market_name == "Player Goals - Anytime Goal Kicker" or _LADBROKES_AFL_TO_KICK_GOALS_RE.match(market_name):
        return "afl_player_goals"
    # Whole-match first/last only. Ladbrokes spells it "Goal Kicker"; the team-
    # scoped ("First Goal Kicker - Melbourne"), quarter-scoped ("First Goal
    # Kicker - 2nd Quarter", "First Goal Kicker in Any Quarter", "Last Goal
    # Kicker - 1st Quarter") and "1st, 2nd or 3rd Goal Kicker" variants all carry
    # extra text and stay namespaced.
    if market_name == "First Goal Kicker":
        return "afl_first_goal"
    if market_name == "Last Goal Kicker":
        return "afl_last_goal"
    # Winning margin cuts. Ladbrokes also lists finer schemes ("10 Point"/"20
    # Point Winning Margin" go to 100+, "Exact Winning Margin"/"... II") whose
    # band sets differ from any other book's, plus half/quarter-scoped variants
    # -- all stay namespaced.
    if market_name == "Winning Margin 1-24":
        return "afl_margin_25"
    if market_name == "Winning Margin 1-39":
        return "afl_margin_40"
    if market_name == "10 Point Winning Margin":  # 1-9..100+ 10pt bands + Draw
        return "afl_margin_10band"
    if market_name == "Exact Winning Margin":  # per-point 1..59/60+ + Draw (NOT "... II", 2pt bands)
        return "afl_margin_exact"
    if market_name == "Total Goals":
        return "afl_total_goals"
    # "Total Goals {Team}" O/U, but NOT the "(Bands)" multiway variants.
    if market_name.startswith("Total Goals ") and not market_name.endswith("(Bands)"):
        return "afl_team_total_goals"
    return f"ladbrokes_only:{market_name}"


def ladbrokes_nrl_align_key(market_name: str) -> str:
    # Full-match head-to-head is "Match Betting" (clean two-way [home, away],
    # verified live), same as AFL; the scoped "1st Half Match Betting" etc.
    # variants stay namespaced via the exact-string test. See
    # ladbrokes_afl_align_key for why the mapping matters.
    if market_name == "Match Betting":
        return "match_winner"
    if market_name == "Line":
        return "nrl_line"
    if market_name == "Total Points":
        return "nrl_total_points"
    if market_name == "Total Match Tries":
        return "nrl_total_tries"
    if market_name == "1st Half Total Points":
        return "nrl_first_half_total_points"
    if market_name == "2nd Half Total Points":
        return "nrl_second_half_total_points"
    # Per-(team, half) points total: "1st Half {Team} Total Points" (team in the
    # middle, line on the market's handicap, bare Over/Under selections). The
    # whole-half totals above are exact-matched first, so the team here is never
    # empty; the "(Bands)" variants carry a paren and stay namespaced.
    if (
        market_name.startswith(("1st Half ", "2nd Half "))
        and market_name.endswith(" Total Points")
        and "(" not in market_name
    ):
        return (
            "nrl_team_first_half_total_points"
            if market_name.startswith("1st Half ")
            else "nrl_team_second_half_total_points"
        )
    # Per-team whole-match points total: "Total Points Newcastle Knights"
    # (the team is the suffix, a clean Over/Under 2-way). Must exclude the
    # whole-game band/odd-even variants that ALSO start with "Total Points "
    # ("Total Points (Bands)", "Total Points (Bands) II", "Total Points - Odd
    # / Even") -- a real team name never contains a paren, a slash, or "Odd",
    # so those markers cleanly separate them. Half-scoped "1st Half {Team}
    # Total Points" starts with "1st Half" and never reaches here.
    if (
        market_name.startswith("Total Points ")
        and "(" not in market_name
        and "/" not in market_name
        and "Odd" not in market_name
    ):
        return "nrl_team_total_points"
    # Per-team whole-match tries total. Ladbrokes spells this one team-FIRST
    # ("Canberra Raiders Total Tries", handicap on the market) -- the mirror of
    # the team-suffix points naming above. Exclude the per-point "Exact Total
    # Tries", the half-scoped forms and the whole-match "Total Match Tries"
    # (already mapped) -- none of which end in a bare "{team} Total Tries".
    if (
        market_name.endswith(" Total Tries")
        and "Exact" not in market_name
        and "Half" not in market_name
        and "Match" not in market_name
    ):
        return "nrl_team_total_tries"
    # Win-only try ladders.
    if market_name == "Anytime Try Scorer":
        return "nrl_player_tries"
    if market_name == "To Score a Hat-Trick" or _re_to_score_tries(market_name) is not None:
        return "nrl_player_tries"
    # Coverage-sweep additions (display-only keys). "1st Half Betting" is the
    # 3-way {home, Draw, away}; the 2-way "1st Half Match Betting" (draw-no-bet)
    # stays namespaced via exact-string. "First Team To Score" is exact so the
    # "... H2"/"... A Try" siblings don't map. The half handicaps carry bare-team
    # labels (no line number).
    if market_name == "1st Half Betting":
        return "nrl_first_half_result"
    if market_name == "1st Half Handicap":
        return "nrl_first_half_line"
    if market_name == "2nd Half Handicap":
        return "nrl_second_half_line"
    if market_name == "First Team To Score":
        return "nrl_first_to_score"
    # Deferred-category additions. Four band schemes ("Winning Margin (Incl ET)"
    # 1-12/13+, "Winning Margin II" 6pt, "10 Point Winning Margin", "5 Point
    # Winning Margin") all cluster by band under nrl_margin; "Exact Winning
    # Margin" is the per-point ladder. The margin doubles ("First Try Scorer /
    # Margin Double", "Anytime Try Scorer / Winning Margin Double") and the half
    # margins keep distinct names and stay namespaced.
    if market_name == "Half-Time / Full-Time Double":
        return "nrl_half_time_full_time"
    if market_name in (
        "Winning Margin (Incl ET)",
        "Winning Margin II",
        "10 Point Winning Margin",
        "5 Point Winning Margin",
    ):
        return "nrl_margin"
    if market_name == "Exact Winning Margin":
        return "nrl_margin_exact"
    if match := re.match(r"^Race To (\d+) Points$", market_name):
        return f"nrl_race_to_{match.group(1)}"
    return f"ladbrokes_only:{market_name}"


_LADBROKES_TO_SCORE_TRIES_RE = re.compile(r"^To Score (\d+) or More Tries$")


def _re_to_score_tries(market_name: str) -> int | None:
    """Threshold N of a Ladbrokes NRL "To Score N or More Tries" market, else
    None -- shared by the align key (to recognise it) and the client (to build
    the "Over N-0.5" rungs)."""
    match = _LADBROKES_TO_SCORE_TRIES_RE.match(market_name)
    return int(match.group(1)) if match else None


def ladbrokes_align_key(market_name: str) -> str:
    if ladbrokes_mlb_lumped_ladder(market_name) is not None:
        return ladbrokes_mlb_lumped_ladder(market_name)[0]
    if match := LADBROKES_MLB_PLAYER_OU_NAME_RE.match(market_name):
        if align_key := _LADBROKES_PLAYER_OU_PREFIX_MAP.get(match.group(1)):
            return align_key
    if LADBROKES_ALT_STRIKEOUTS_RE.match(market_name):  # "Pitcher Strikeouts - Chris Sale"
        return "pitcher_strikeouts"
    # -- MLB -- no collision with the tennis vocabulary below (verified: none
    # of "Head To Head"/"Line"/"Total" appear there), so shared here rather
    # than in a separate function. "Line" carries the market-level signed
    # `handicap` scalar the same way tennis's Games/Set Handicap markets do
    # (see bookies/ladbrokes.py's _SIGNED_HANDICAP_KEYS -- game_run_line is
    # in that set for exactly this reason) -- verified live, same AWAY-
    # perspective sign convention, so _signed_handicap_label needed no
    # changes. Ladbrokes doesn't offer a first-5-innings or per-team total
    # MLB market on this sweep (checked across all 5 live games), so no
    # first5_*/team_total_runs mapping exists for it yet.
    if market_name == "Head To Head":
        return "match_winner"
    if market_name == "Line":
        return "game_run_line"
    if market_name == "Total":
        return "game_total_runs"
    if market_name == "Match Betting":
        return "match_winner"
    if market_name == "Set Betting":  # "Antonia Ruzic 2-0" -- whole-match set scoreline
        return "match_set_betting"
    if market_name == "Set Handicap":
        return "match_set_handicap"
    if market_name == "Games Handicap":
        return "match_games_handicap"
    if market_name == "Total Sets":
        return "match_total_sets"
    if market_name.startswith("Total Games"):
        return "match_total_games"
    if match := _LADBROKES_SET_PREFIX_RE.match(market_name):
        set_n, remainder = match.group(1), match.group(2)
        if remainder == "Result":
            return f"set{set_n}_winner"
        if remainder == "Handicap":
            return f"set{set_n}_games_handicap"
        if remainder == "Correct Score":  # per-player scoreline, e.g. "Barbora Krejcikova 6-4"
            return f"set{set_n}_correct_score"
        if _LADBROKES_SET_TOTAL_GAMES_REMAINDER_RE.match(remainder):
            return f"set{set_n}_total_games"
        if match := _LADBROKES_SCORE_AFTER_REMAINDER_RE.match(remainder):  # "score after 6 games"
            return f"set{set_n}_score_after_{match.group(1)}"
        return f"ladbrokes_only:{market_name}"
    if _LADBROKES_PLAYER_SET_TOTAL_GAMES_RE.search(market_name):
        return f"ladbrokes_only:{market_name}"
    if _LADBROKES_PLAYER_TOTAL_GAMES_RE.match(market_name):
        return "player_games_won"
    return f"ladbrokes_only:{market_name}"


# PointsBet resells two different upstream odds feeds and each brings its own
# market vocabulary, so the same market reaches us under two names depending on
# which feed priced the event (both confirmed live in a single sweep of the whole
# tennis schedule -- see docs/pointsbet.txt):
#
#   Betgenius-sourced events (`sportEventExternalId` "BG..."): eventClass ==
#     eventName, set number spelled into the name itself ("1st Set Winner",
#     "First Set Correct Score"), whole-match handicap called "Set Handicap".
#   OddsFactory-sourced events ("OF-..."): eventClass is a *template* with a
#     literal X in it ("Set X Winner") and only eventName carries the real set
#     number ("Set 1 Winner"); whole-match handicap called "Sets Handicap".
#
# Hence both names are consulted: eventClass for the match-level markets (stable
# across feeds, and the only place the Player A/B distinction survives), and
# eventName for the set-scoped ones (the only place the set number is real).
_POINTSBET_EVENT_CLASS_MAP = {
    "Match Result": "match_winner",
    "Set Betting": "match_set_betting",  # "Vit Kopriva 2-0" -- whole-match set scoreline
    "Set Handicap": "match_set_handicap",  # Betgenius wording
    "Sets Handicap": "match_set_handicap",  # OddsFactory wording -- same market, verified on both feeds
    "Total Sets Over/Under": "match_total_sets",
    "Games Handicap": "match_games_handicap",
    "Total Games": "match_total_games",
    # Per-player whole-match games total. The player is named only in the
    # market's eventName ("Vit Kopriva Match Total Games"); its outcomes are a
    # bare "Over 11.5"/"Under 11.5", so bookies/pointsbet.py re-attaches the
    # name the same way sportsbet.py and ladbrokes.py do for their equivalents.
    "Player A Total Games": "player_games_won",
    "Player B Total Games": "player_games_won",
}

# Anchored at the start of the name so a *per-player* per-set market (the shape
# Ladbrokes ships as "Andrea Pellegrino Set 3 Total Games 4.5") can never be
# mistaken for the plain set-scoped one -- same guard ladbrokes_align_key uses.
_POINTSBET_SET_RE = re.compile(
    r"^(?:Set (\d+)|(\d+)(?:st|nd|rd|th) Set|(First|Second|Third|Fourth|Fifth) Set)\s+(.+)$",
    re.IGNORECASE,
)
_POINTSBET_SET_WORDS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5}

# A THIRD naming convention, found live alongside the two above: the set number
# is neither spelled into the market's leading words nor templated as "Set X",
# but parenthesised at the end -- eventClass "Numbered Set Winner", eventName
# "Set Winner (Set 2)". The whole family looks like:
#
#   "Set Winner (Set 2)"                        -> set2_winner
#   "Set Correct Score (Set 2)"                 -> set2_correct_score
#   "Set Total Games Over / Under (Set 1) 8.5"  -> set1_total_games
#   "Set Game Handicap (Set 2) -1.5"            -> set2_games_handicap
#
# Anchored on a leading "Set " so the game-level siblings that parenthesise the
# same way ("Game Winner (Set 2, Game 6)", "Will Set Go To Tie Break? (Set 2)")
# can never reach it -- those are different markets and must stay namespaced,
# the same guard _POINTSBET_SET_RE applies at the other end of the name. The
# market words are matched exactly, and note the spaced "Over / Under" is
# PointsBet's own spelling on this feed.
_POINTSBET_PAREN_SET_RE = re.compile(r"^Set (.+?)\s*\(Set (\d+)\)")
_POINTSBET_PAREN_SET_MARKETS = {
    "winner": "winner",
    "correct score": "correct_score",
    "total games over / under": "total_games",
    "game handicap": "games_handicap",
}

# eventClass is namespaced on directly only when it actually identifies the
# market; these feeds instead ship a shared *template* class for a whole family
# of set- or game-scoped markets, where the real set/game number lives only in
# eventName. Keying an unmapped market on such a class collapses set 1's, set
# 2's and set 3's versions into ONE category, whose outcomes then cluster
# together and silently overwrite each other's prices (caught live: eventClass
# "Numbered Set Winner" carrying "Set Winner (Set 1)" and "Set Winner (Set 2)"
# as two lines of a single category, both naming the same two players).
# "Set X" was already known; "Numbered ..." and the "(Set Number...)" suffix
# forms are the same trap under different spellings.
_POINTSBET_TEMPLATE_MARKERS = ("Set X", "Numbered", "(Set Number")
_POINTSBET_SET_MARKETS = {
    "winner": "winner",
    "total games": "total_games",
    "game handicap": "games_handicap",
    "correct score": "correct_score",  # per-player scoreline, e.g. "Vit Kopriva 6-4"
}


# -- MLB -- verified zero collision in BOTH directions against the tennis
# map above (checked the full unique eventClass list off a live 96-market
# sweep, see docs/pointsbet_mlb.txt -- the "End Of Ninth Innings Result"-
# style trap betright_mlb_align_key had to be split out for doesn't recur
# here), so shared here rather than in a separate function. MLB's
# OddsFactory-fed classes mostly carry a trailing " OF" marker (tennis's
# OddsFactory classes never do, e.g. "Sets Handicap"), which is what keeps
# the two sports' vocabularies apart even where the underlying feed is the
# same. "Alternate Run Line"/"Alternate Total Runs OF" are the same
# flattened-ladder shape bookies/pointsbet.py's _split_lines already exists
# to take apart (verified live: Alternate Run Line is one market with 8 alt
# lines x 2 sides as 16 outcomes) -- sharing game_run_line/game_total_runs
# with their non-alternate siblings needed no new splitting logic at all.
# "Moneyline - First 5 Innings OF" (clean two-way, no Draw) is deliberately
# left unmapped, same reasoning as Betr/Betright's identical MLB market.
_POINTSBET_MLB_EVENT_CLASS_MAP = {
    "Moneyline OF": "match_winner",
    "Run Line": "game_run_line",
    "Alternate Run Line": "game_run_line",
    "Total Runs OF": "game_total_runs",
    "Alternate Total Runs OF": "game_total_runs",
    "Total Runs - HOMETEAM OF": "team_total_runs",
    "Total Runs - AWAYTEAM OF": "team_total_runs",
    "Run Line - First 5 Innings OF": "first5_run_line",
    "Total Runs - First 5 Innings OF": "first5_total_runs",
    # -- MLB player/pitcher props -- verified live 2026-07-23 (Braves v
    # Padres). Every one of these is a SINGLE market document bundling every
    # player's own outcomes together (e.g. "Player Hits OF" carries all 14
    # batters' Over/Under pairs in one 28-outcome array) -- see
    # POINTSBET_MLB_PLAYER_PROP_EVENT_CLASSES and bookies/pointsbet.py's
    # _mlb_player_prop_lines, which splits this into one PropLine per
    # (player, point) rather than trusting the generic `_split_lines` (tuned
    # for tennis's two-subject handicap pairing, where the two subjects
    # sharing a line are exactly what makes it one bet -- the opposite of
    # what's true here). "Pitcher To Record The Win OF" (a single win-only
    # "C. Sale To Record The Win" outcome, a starting-pitcher-matchup
    # proposition rather than a count-stat threshold) is deliberately left
    # unmapped -- a different shape, no confirmed equivalent vocabulary yet.
    "Player Hits OF": "player_hits",
    "Player Hits Single": "player_singles",
    "Player Hits Double": "player_doubles",
    "Player Hits Triple": "player_triples",
    "Player Runs Batted In OF": "player_rbis",
    "Player Stolen Bases OF": "player_stolen_bases",
    "Player home runs OF": "player_home_runs",
    "Player 2+ Home Runs": "player_home_runs",
    "Player Hits + Runs + RBIs": "player_hits_runs_rbis",
    "Pitcher Strikeouts OF": "pitcher_strikeouts",
    "Alternate Pitcher Strikeouts": "pitcher_strikeouts",
}

# The subset of _POINTSBET_MLB_EVENT_CLASS_MAP whose market document bundles
# every player together (see that dict's own comment) -- bookies/pointsbet.py
# checks this to route into _mlb_player_prop_lines instead of _split_lines.
POINTSBET_MLB_PLAYER_PROP_EVENT_CLASSES = frozenset(
    {
        "Player Hits OF",
        "Player Hits Single",
        "Player Hits Double",
        "Player Hits Triple",
        "Player Runs Batted In OF",
        "Player Stolen Bases OF",
        "Player home runs OF",
        "Player 2+ Home Runs",
        "Player Hits + Runs + RBIs",
        "Pitcher Strikeouts OF",
        "Alternate Pitcher Strikeouts",
    }
)


# -- PointsBet AFL / NRL -------------------------------------------------
# PointsBet serves AFL (sport slug "aussie-rules", competition "AFL") and NRL
# ("rugby-league", "NRL") through the same per-event detail path as baseball.
# Keyed on eventClass. CRITICAL: on the NRL feed every outcome's `points`
# field is 0.0 -- the line value lives ONLY in the outcome name ("Newcastle
# Knights +6.5", "Over 45.5") -- so the client derives the line from the label
# for BOTH codes, not the points field. Verified live 2026-07-24. Moneyline
# eventClass is "Match Result" (2-way, no draw).
_POINTSBET_AFL_CLASS_MAP = {
    "Match Result": "match_winner",
    "Line": "afl_line",
    "Total Points Over/Under": "afl_total_points",
    "Player Disposals Over/Under": "afl_player_disposals",
    "To Get Disposals": "afl_player_disposals",
    "Pick Your Own Tackles": "afl_player_tackles",
    "Pick Your Own Clearances": "afl_player_clearances",
    "Pick Your Own Mark": "afl_player_marks",
    "To Kick Goals": "afl_player_goals",
    "To Get Fantasy Points": "afl_player_fantasy",
    # Whole-match first/last only -- the "First Goalscorer - Home/Away/Nth
    # Quarter" and "First goalscorer and team to win" eventClasses are scoped/
    # combined propositions that stay namespaced.
    "1st Goal Scorer": "afl_first_goal",
    "Last Goalscorer": "afl_last_goal",
}
_POINTSBET_NRL_CLASS_MAP = {
    "Match Result": "match_winner",
    "Line": "nrl_line",
    "Total Match Points Over/Under": "nrl_total_points",
    "Team Points Over/Under": "nrl_team_total_points",
    "Total Match Tries Over/Under": "nrl_total_tries",
    # Audit fix: the live eventClass is "1st/2nd Half Total Points Over/Under"
    # (no "Match"); the earlier "... Total Match Points ..." strings never
    # matched, leaving PointsBet's half totals namespaced.
    "1st Half Total Points Over/Under": "nrl_first_half_total_points",
    "2nd Half Total Points Over/Under": "nrl_second_half_total_points",
    "Total 1st Half Tries Over/Under": "nrl_first_half_total_tries",
    "Team to Score 1st": "nrl_first_to_score",  # 2-way [home, away] (verified live)
    # Per-team whole-match tries -- PointsBet ships one market per side ("Home/
    # Away Team Tries Over/Under") with bare Over/Under; the team is reattached
    # from the payload's homeTeam/awayTeam in _build_footy_categories.
    "Home Team Tries Over/Under": "nrl_team_total_tries",
    "Away Team Tries Over/Under": "nrl_team_total_tries",
    "Anytime Tryscorer": "nrl_player_tries",
    "To Score 2+ Tries": "nrl_player_tries",
    "To Score 3+ Tries": "nrl_player_tries",
    # Coverage-sweep additions (display-only keys). "1st Half Line" outcomes
    # carry the signed line; PointsBet's half result is only the 2-way "1st Half
    # Head To Head" (draw-no-bet), so no nrl_first_half_result mapping here.
    "First Tryscorer": "nrl_first_tryscorer",
    "1st Half Line": "nrl_first_half_line",
    # Deferred-category additions. The two "Team Win Margin Bands (...)" and
    # "Margins 12.5" are band markets; "Team Exact Win Margins" is the per-point
    # ladder. "Either Team Margins 12.5" (a 2-way either-team bet) is a different
    # class and stays namespaced.
    "Half-Time/Full-Time": "nrl_half_time_full_time",  # audit fix: was "Half-time/Full-time"
    "Margins 12.5": "nrl_margin",
    "Team Win Margin Bands (6 Point Bands)": "nrl_margin",
    "Team Win Margin Bands (10 Point Bands)": "nrl_margin",
    "Team Exact Win Margins": "nrl_margin_exact",
    # Alternate-ladder line/total markets -> the main verified keys. PointsBet's
    # _build_footy_categories routes any *_line / *_total_* align_key through
    # _footy_by_point, which splits the ladder into per-value 2-leg PropLines --
    # so these cluster with (and arb against) the main Line/Total at each value
    # without the flat multi-leg PropLine that would poison the main market.
    # The "Line/Total Doubles" combos keep their own name and stay namespaced.
    "Pick Your Own Line": "nrl_line",
    "Alternate Total Match Points": "nrl_total_points",
    "2nd Half Line": "nrl_second_half_line",
    "Last Tryscorer": "nrl_last_tryscorer",
}
# Win-only try markets whose outcome names are BARE player names (no "N+"),
# so the threshold has to come from the eventClass.
_POINTSBET_NRL_TRIES_THRESHOLD = {
    "Anytime Tryscorer": 1,
    "To Score 2+ Tries": 2,
    "To Score 3+ Tries": 3,
}


def pointsbet_afl_align_key(event_class: str) -> str:
    return _POINTSBET_AFL_CLASS_MAP.get(event_class, f"pointsbet_only:{event_class}")


def pointsbet_nrl_align_key(event_class: str) -> str:
    if event_class in _POINTSBET_NRL_CLASS_MAP:
        return _POINTSBET_NRL_CLASS_MAP[event_class]
    # "Race To N Points" / "Race to N Points" -> per-threshold family.
    if match := re.match(r"^Race [Tt]o (\d+) Points$", event_class):
        return f"nrl_race_to_{match.group(1)}"
    return f"pointsbet_only:{event_class}"


def pointsbet_footy_player_threshold(event_class: str) -> int | None:
    """The implicit Over threshold for a win-only footy player market whose
    outcome names are bare players (NRL "Anytime Tryscorer" -> 1). None means
    the outcome names carry their own line -- either an explicit "{Player} N+"
    rung (AFL "Pick Your Own Tackles") or an Over/Under pair (AFL "Player
    Disposals Over/Under") -- which the client reads off the label directly."""
    return _POINTSBET_NRL_TRIES_THRESHOLD.get(event_class)


def pointsbet_align_key(event_class: str, event_name: str) -> str:
    if event_class in _POINTSBET_EVENT_CLASS_MAP:
        return _POINTSBET_EVENT_CLASS_MAP[event_class]
    if event_class in _POINTSBET_MLB_EVENT_CLASS_MAP:
        return _POINTSBET_MLB_EVENT_CLASS_MAP[event_class]
    if match := _POINTSBET_SET_RE.match(event_name):
        digits, ordinal, word, remainder = match.groups()
        set_n = int(digits or ordinal) if (digits or ordinal) else _POINTSBET_SET_WORDS[word.lower()]
        if suffix := _POINTSBET_SET_MARKETS.get(remainder.strip().lower()):
            return f"set{set_n}_{suffix}"
    if match := _POINTSBET_PAREN_SET_RE.match(event_name):  # "Set Winner (Set 2)" -- see above
        if suffix := _POINTSBET_PAREN_SET_MARKETS.get(match.group(1).strip().lower()):
            return f"set{match.group(2)}_{suffix}"
    # Unmapped markets namespace on eventClass, which is stable -- except where
    # that class is a shared template for a whole set-/game-scoped family, in
    # which case only eventName carries the real number (see
    # _POINTSBET_TEMPLATE_MARKERS for what that costs).
    is_template = any(marker in event_class for marker in _POINTSBET_TEMPLATE_MARKERS)
    return f"pointsbet_only:{event_name if is_template else event_class}"


# Unibet is a Kambi white-label, and Kambi names every market in one field --
# the bet offer's `criterion.englishLabel`. Set-scoped markets append the set
# as a " - Set {n}" suffix ("Total Games - Set 1"); the per-set match-winner
# market is the bare "Set {n}". Verified against a full live sweep of the
# tennis schedule (118 events, 1811 bet offers -- see docs/unibet.txt).
#
# Both patterns below are anchored *exactly*, which is the whole point: deep
# in-play, Kambi prices individual games and points using the same vocabulary
# one level further down, and those are entirely different markets:
#
#   "Set 1"                      -- set 1 winner      (aligned)
#   "Set 1 - Game 5"             -- game 5 winner     (must NOT align)
#   "Correct Score - Set 2"      -- set scoreline     (aligned)
#   "Correct Score - Set 2, Game 9" -- game scoreline (must NOT align)
#
# The ", Game {n}" tail is what separates them, so the anchors leave those
# under their own namespaced key rather than letting a game-level market
# render inside -- and price arbs against -- a set-level one.
_UNIBET_CRITERION_MAP = {
    "Match Odds": "match_winner",
    "Set Handicap": "match_set_handicap",
    "Set Betting": "match_set_betting",  # "2-1"/"0-2" -- whole-match set scoreline, named in unibet.py
    "Total Sets": "match_total_sets",
    "Game Handicap": "match_games_handicap",
    "Total Games": "match_total_games",
}
# Set-scoped markets, keyed on the part before the " - Set {n}" suffix.
# Anything not listed here (Kambi also ships "Total Break Points - Set 1",
# "Total number of Service breaks - Set 2") has no confirmed equivalent in
# the shared vocabulary and stays namespaced.
_UNIBET_SET_SCOPED_MAP = {
    "Total Games": "total_games",
    "Game Handicap": "games_handicap",
    "Correct Score": "correct_score",  # per-player scoreline once unibet.py names the winner
}
_UNIBET_SET_WINNER_RE = re.compile(r"^Set (\d+)$")
_UNIBET_SET_SCOPED_RE = re.compile(r"^(.+) - Set (\d+)$")
# "Total games won by Paula Badosa" -- the per-player whole-match games total.
# Its outcomes are a bare Over/Under; unibet.py re-attaches the player name.
_UNIBET_PLAYER_GAMES_RE = re.compile(r"^Total games won by .+$")


def unibet_align_key(criterion_label: str) -> str:
    if criterion_label in _UNIBET_CRITERION_MAP:
        return _UNIBET_CRITERION_MAP[criterion_label]
    if _UNIBET_PLAYER_GAMES_RE.match(criterion_label):
        return "player_games_won"
    if match := _UNIBET_SET_WINNER_RE.match(criterion_label):
        return f"set{match.group(1)}_winner"
    if match := _UNIBET_SET_SCOPED_RE.match(criterion_label):
        if suffix := _UNIBET_SET_SCOPED_MAP.get(match.group(1)):
            return f"set{match.group(2)}_{suffix}"
    # Namespaced on the full criterion label, which for Kambi's per-player
    # propositions ("Tiago Torres to win at least one set") already names the
    # player -- so the two players' versions stay separate categories rather
    # than merging into one pair of indistinguishable "Yes"/"No" rows.
    return f"unibet_only:{criterion_label}"


# Kambi's MLB criterion vocabulary, verified live against TabTouch's own
# board (see docs/tabtouch_mlb.txt) -- shared between TabTouch and Unibet
# the same way the tennis map above is (same white-label platform, same
# criterion.englishLabel strings), via the two thin per-bookie wrappers
# below. No collision with the tennis map's keys (that map has no
# "Moneyline"/"Run Line"/"Total Runs" entries), but kept as a separate map
# and separate wrapper functions anyway -- same reasoning as Polymarket/
# Kalshi/TAB's MLB functions: a shared function is a bet that today's
# zero-collision snapshot never changes, and a second sport's vocabulary
# growing into an unnoticed collision with the first is exactly the
# silent-mislabelling failure this codebase refuses to risk.
#
# "Lead After 5 Innings" (3-way: home/tie/away) and "Draw No Bet - First 5
# Innings" (2-way but no run line -- a push-on-tie winner market, a
# different settlement convention from a handicap) are both deliberately
# left unmapped: neither is a first5_run_line/first5_total_runs shape, and
# no other bookie in this rollout ships a directly comparable market yet.
_KAMBI_MLB_CRITERION_MAP = {
    "Moneyline": "match_winner",
    "Run Line": "game_run_line",
    "Total Runs": "game_total_runs",
    "Total Runs - First 5 Innings": "first5_total_runs",
    # Confirmed live on Unibet (missed on the original TabTouch sweep --
    # same criterion exists there too, same Kambi platform): the
    # first-5-innings run line is worded "Handicap - First 5 Innings", not
    # "Run Line - First 5 Innings" the way the whole-game version's naming
    # might suggest. Same signed-line-per-outcome shape as "Run Line".
    "Handicap - First 5 Innings": "first5_run_line",
    # -- MLB player/pitcher props -- verified live on Unibet 2026-07-23
    # (Braves/Padres) and confirmed identical on TabTouch (same Kambi
    # platform, same criterion strings and betOfferType "Player Occurrence
    # Line"). Kambi ships each of these as a genuine Over/Under pair, one
    # betOffer per player, with the player's name on a STRUCTURED
    # `participant` field on every outcome -- no text-parsing needed at all
    # (see MLB_PLAYER_PROP_ALIGN_KEYS / bookies/unibet.py's `_build_categories`).
    # Kambi also separately ships a redundant win-only "N+ Hits by the
    # Player"/"N+ RBIs..."/"N+ Bases Recorded..."/"N+ Strikeouts thrown..."
    # ladder alongside each of these four -- same player, same thresholds,
    # just missing the Under leg -- which is deliberately left unmapped
    # (falls to the bookie's own `_only:` key) rather than aligned here too:
    # aligning both would give this one bookie two different criteria
    # landing on the same (player, point) cell, silently clobbering one
    # price with the other. The four stats with NO Over/Under form at all
    # (home runs, doubles, runs scored, the hits+runs+rbis combo) are only
    # ever available via that ladder, so those four are matched by regex
    # below instead.
    "Total Hits by the Player - Including Extra Innings (Listed player must be in starting lineup for bets to stand)": "player_hits",
    "Total RBI by the Player - Including Extra Innings (Listed player must be in starting lineup for bets to stand)": "player_rbis",
    "Total Bases Recorded by the Player - Including Extra Innings (Listed player must be in starting lineup for bets to stand)": "player_total_bases",
    "Total Stolen Bases by the Player - Including Extra Innings (Listed player must be in starting lineup for bets to stand)": "player_stolen_bases",
    "Strikeouts thrown by the Player - Including Extra Innings (Listed player must be in starting lineup for bets to stand)": "pitcher_strikeouts",
    "Total Outs Recorded by the Player - Including Extra Innings (Listed player must be in starting lineup for bets to stand)": "pitcher_outs_recorded",
    # "Player to Hit a Home Run" is the N=1 rung of the home-run ladder below
    # (no leading digit, unlike its "2 or more"/"3 or more" siblings), so it
    # gets its own literal entry rather than a regex with an optional digit.
    "Player to Hit a Home Run - Including Extra Innings (Listed player must be in starting lineup for bets to stand)": "player_home_runs",
}
# "Total Runs by Atlanta Braves" -- the per-team whole-match total; outcomes
# are a bare Over/Under, team re-attached by the caller the same way
# _UNIBET_PLAYER_GAMES_RE's tennis equivalent already is.
_KAMBI_MLB_TEAM_TOTAL_RE = re.compile(r"^Total Runs by (.+)$")
# The four MLB player-prop stats Kambi only ever ships as a win-only "N+"
# ladder (OT_YES/OT_NO, no Over/Under form) -- see the criterion map above.
# Each entry pairs the criterion-text regex with its align_key; the digit
# itself is read off the outcome's own `line` field at label-building time
# (see bookies/unibet.py), not parsed out of this text, so the regex only
# needs to recognise the shape.
_KAMBI_MLB_LADDER_ONLY_RE = {
    re.compile(r"^Player to hit \d+ or more Home Runs - Including Extra Innings \(Listed player must be in starting lineup for bets to stand\)$"): "player_home_runs",
    re.compile(r"^\d+\+ Doubles by the Player - Including Extra Innings \(Listed player must be in starting lineup for bets to stand\)$"): "player_doubles",
    re.compile(r"^\d+\+ Runs Scored by the Player - Including Extra Innings \(Listed player must be in starting lineup for bets to stand\)$"): "player_runs",
    re.compile(r"^\d+\+ Hits, Runs & RBIs Recorded by the Player - Including Extra Innings \(Listed player must be in starting lineup for bets to stand\)$"): "player_hits_runs_rbis",
}
# Every MLB player/pitcher count-stat align_key -- the full set is_verified_market
# (see its own docstring) trusts as a clean per-player Over/Under-on-a-count
# proposition. Two different things read this frozenset:
#
#   * bookies/unibet.py and bookies/tabtouch.py (the shared Kambi platform) use
#     it to decide whether an outcome's player name comes off a STRUCTURED
#     `participant` field rather than the criterion text, instead of the
#     single-regex `prefix_align_key`/`prefix_re` mechanism player_games_won/
#     team_total_runs rely on.
#   * Every other bookie that carries any of these props (betr/betright/
#     crownbet/picklebet/playup/pointsbet/sportsbet/tab/ladbrokes/palmerbet)
#     uses it to gate its own one-PropLine-per-(player, threshold) restructuring
#     -- these bookies' raw responses bundle a whole match's players (or a whole
#     ladder of unrelated thresholds) as separate outcomes/selections on ONE
#     market, so a shared PropLine there would make unrelated players' bets (or
#     unrelated thresholds of the same player's bet) look like complementary
#     legs of one market to build_outcome_rows' clustering. See each bookie's
#     own module for its specific raw shape.
MLB_PLAYER_PROP_ALIGN_KEYS = frozenset(
    {
        "player_hits",
        "player_home_runs",
        "player_rbis",
        "player_runs",
        "player_total_bases",
        "player_doubles",
        "player_singles",
        "player_triples",
        "player_stolen_bases",
        "player_walks",
        "player_strikeouts",
        "player_hits_runs_rbis",
        "pitcher_strikeouts",
        "pitcher_outs_recorded",
        "pitcher_hits_allowed",
        "pitcher_walks_allowed",
    }
)


def _kambi_mlb_align_key(criterion_label: str, only_prefix: str) -> str:
    if criterion_label in _KAMBI_MLB_CRITERION_MAP:
        return _KAMBI_MLB_CRITERION_MAP[criterion_label]
    # Whole-match per-team total only ("Total Runs by Atlanta Braves"). The ".+"
    # is loose enough to also swallow an inning/period-scoped sibling ("Total
    # Runs by Atlanta Braves - 1st Inning", a per-team first-5 total, ...), which
    # would mislabel onto the whole-game team-total key exactly the way
    # Palmerbet's did (see palmerbet_align_key). Guard it the same way -- no such
    # Kambi market was seen on the live sweep, but an unaligned row is always
    # cheaper than a mislabelled one, and a real whole-match team total never
    # carries "inning", so this can only ever exclude the scoped variant.
    if _KAMBI_MLB_TEAM_TOTAL_RE.match(criterion_label) and "inning" not in criterion_label.lower():
        return "team_total_runs"
    for pattern, align_key in _KAMBI_MLB_LADDER_ONLY_RE.items():
        if pattern.match(criterion_label):
            return align_key
    return f"{only_prefix}_only:{criterion_label}"


def tabtouch_mlb_align_key(criterion_label: str) -> str:
    return _kambi_mlb_align_key(criterion_label, "tabtouch")


def unibet_mlb_align_key(criterion_label: str) -> str:
    return _kambi_mlb_align_key(criterion_label, "unibet")


# -- Kambi AFL / NRL (unibet + tabtouch, one shared map per sport) --------
# Both brands are the identical Kambi platform, so one align function per
# sport serves both (thin {book}_ wrappers below). Verified live 2026-07-24.
# AFL moneyline criterion "Regular Time", NRL "Including Overtime" -- both the
# clean 2-way (the 3-way siblings are named "... (3-way)"/"Half Time (3-way)").
# Kambi's own _label already renders the signed handicap and Over/Under totals,
# and AFL player props ride the existing Yes/No-ladder machinery (one offer per
# (player, threshold), OT_YES line=threshold*1000 -- each its own PropLine).
_KAMBI_AFL_CRITERION_MAP = {
    "Regular Time": "match_winner",
    "Handicap": "afl_line",  # bare only -- the scoped "Handicap - Quarter N"/"- 1st Half" stay namespaced
    "Total Points": "afl_total_points",
    # Bare (whole-match) first/last only; "First Goal Scorer - Geelong",
    # "First Field Goal Scorer" and "Most Goals" carry other criteria and stay
    # namespaced. Unlike NRL "Try Scorer" (see _kambi_nrl_align_key), a first/
    # last goalscorer IS a genuine pick-one market, so its one-offer-all-players
    # PropLine is the real market, not a forged one -- and it's display-only
    # (not arb-verified) regardless.
    "First Goal Scorer": "afl_first_goal",
    "Last Goal Scorer": "afl_last_goal",
    # Coarse margin cuts (+Draw). The finer Kambi schemes ("Winning Margin 16/25/
    # 30/40/60+", "... 10pt/20pt bands (60+/100+)", "Exact Winning Margin", and
    # every quarter/half "Margin 1-N & M+") are other partitions -> namespaced.
    "Margin 1-24 & 25+": "afl_margin_25",
    "Margin 1-39 & 40+": "afl_margin_40",
    "Exact Winning Margin": "afl_margin_exact",  # per-point 1..59/60+ + Draw
    "Total Goals": "afl_total_goals",  # whole-match O/U (self-labelled Over/Under)
}
# Per-team total goals ("Total Goals by {Team}") -- bare Over/Under, team
# reattached from the criterion via static_prefixes, same mechanism as the NRL
# team totals. Excludes the trailing hyphen so the "- Quarter N"/"- 1st Half"
# scoped variants (verified live on the Points sibling below, same criterion
# family -- no AFL team-goals scoped variant has been seen live yet, but this
# is the same mapping, defensively anchored the same way rather than risk it)
# don't match and get their scoped outcomes wrongly merged into the
# whole-match category.
_KAMBI_AFL_TEAM_GOALS_RE = re.compile(r"^Total Goals by ([^-]+)$")
# Per-team total points ("Total Points by {Team}") -- same shape and same
# reason for the hyphen exclusion, this time verified live 2026-07-30: bare
# "Total Points by Collingwood" is the whole-match total, but "Total Points by
# Collingwood - Quarter 1"/"- 1st Half"/"- 2nd Half" are live, real, scoped
# siblings on the same board -- an unanchored ".+" would swallow the whole
# suffix as part of the "team" and merge scoped data into the whole-match key.
_KAMBI_AFL_TEAM_POINTS_RE = re.compile(r"^Total Points by ([^-]+)$")
KAMBI_AFL_TEAM_TOTAL_PREFIXES = {
    "afl_team_total_goals": _KAMBI_AFL_TEAM_GOALS_RE,
    "afl_team_total_points": _KAMBI_AFL_TEAM_POINTS_RE,
}
# AFL player props: "Player to get at least 20 Disposals" etc. -> the stat key.
# One offer per (player, threshold); OT_YES with line=threshold*1000, so they
# reuse the same yes/no-ladder path the MLB player props do.
_KAMBI_AFL_PLAYER_RE = {
    re.compile(r"^Player to get at least \d+ Disposals$"): "afl_player_disposals",
    re.compile(r"^Player to make at least \d+ Tackles$"): "afl_player_tackles",
    re.compile(r"^Player to take at least \d+ Marks$"): "afl_player_marks",
    re.compile(r"^Player to score at least \d+ Goals$"): "afl_player_goals",
}
KAMBI_AFL_PLAYER_KEYS = frozenset(_KAMBI_AFL_PLAYER_RE.values())

_KAMBI_NRL_CRITERION_MAP = {
    "Including Overtime": "match_winner",
    "Handicap - Including Overtime": "nrl_line",
    "Total Points - Including Overtime": "nrl_total_points",
    "Total Points - 1st Half": "nrl_first_half_total_points",
    "Total Points - 2nd Half": "nrl_second_half_total_points",
    "Total Tries - Including Overtime": "nrl_total_tries",
    "Total Tries - 1st Half": "nrl_first_half_total_tries",
    "Total Tries - 2nd Half": "nrl_second_half_total_tries",
    # Coverage-sweep additions (display-only keys). "Half Time (3-way)"/"2nd
    # Half (3-way)" are the {home, Draw, away} results -- the bare 2-way "Half
    # Time"/"2nd Half" stay namespaced. "Line - 1st Half"/"Line - 2nd Half" are
    # the 2-way handicaps with signed labels; the 3-way "3-Way Line - 1st Half"
    # (Draw leg at the same line) is a different market and is NOT mapped. These
    # are all normal multi-outcome offers (self-labelled), unlike Kambi's
    # single-offer "Try Scorer" trap, so mapping them is safe.
    "Half Time (3-way)": "nrl_first_half_result",
    "2nd Half (3-way)": "nrl_second_half_result",
    # Audit fix: the Kambi criterion (align input) for the 2-way half handicap
    # is "Handicap - 1st Half"/"Handicap - 2nd Half" (the "Line - 1st Half" the
    # sheet DISPLAYS is a different label field, so the old key never matched).
    # The 3-way "3-Way Handicap - 1st Half" (Draw leg at the same line) stays
    # namespaced.
    "Handicap - 1st Half": "nrl_first_half_line",
    "Handicap - 2nd Half": "nrl_second_half_line",
    "First Team to Score - Including Overtime": "nrl_first_to_score",
}
# Per-team whole-match totals ("Total Points by {Team} - Including Overtime").
# The "- Including Overtime" suffix is required so team HALF totals ("... by
# {Team} - 2nd Half") stay namespaced (bounded scope).
_KAMBI_NRL_TEAM_POINTS_RE = re.compile(r"^Total Points by (.+) - Including Overtime$")
_KAMBI_NRL_TEAM_TRIES_RE = re.compile(r"^Total Tries by (.+) - Including Overtime$")
# Per-(team, half) totals, same "Total Points/Tries by {Team} - Nst Half" shape.
_KAMBI_NRL_TEAM_POINTS_1H_RE = re.compile(r"^Total Points by (.+) - 1st Half$")
_KAMBI_NRL_TEAM_POINTS_2H_RE = re.compile(r"^Total Points by (.+) - 2nd Half$")
_KAMBI_NRL_TEAM_TRIES_1H_RE = re.compile(r"^Total Tries by (.+) - 1st Half$")
_KAMBI_NRL_TEAM_TRIES_2H_RE = re.compile(r"^Total Tries by (.+) - 2nd Half$")
# The align_key -> criterion-name-reattach regex map the client threads through
# for team totals (bare Over/Under outcomes need the team from the criterion).
KAMBI_NRL_TEAM_TOTAL_PREFIXES = {
    "nrl_team_total_points": _KAMBI_NRL_TEAM_POINTS_RE,
    "nrl_team_total_tries": _KAMBI_NRL_TEAM_TRIES_RE,
    "nrl_team_first_half_total_points": _KAMBI_NRL_TEAM_POINTS_1H_RE,
    "nrl_team_second_half_total_points": _KAMBI_NRL_TEAM_POINTS_2H_RE,
    "nrl_team_first_half_total_tries": _KAMBI_NRL_TEAM_TRIES_1H_RE,
    "nrl_team_second_half_total_tries": _KAMBI_NRL_TEAM_TRIES_2H_RE,
}


def _kambi_afl_align_key(criterion_label: str, only_prefix: str) -> str:
    if criterion_label in _KAMBI_AFL_CRITERION_MAP:
        return _KAMBI_AFL_CRITERION_MAP[criterion_label]
    if _KAMBI_AFL_TEAM_GOALS_RE.match(criterion_label):  # "Total Goals by {Team}"
        return "afl_team_total_goals"
    if _KAMBI_AFL_TEAM_POINTS_RE.match(criterion_label):  # "Total Points by {Team}"
        return "afl_team_total_points"
    for pattern, align_key in _KAMBI_AFL_PLAYER_RE.items():
        if pattern.match(criterion_label):
            return align_key
    return f"{only_prefix}_only:{criterion_label}"


def _kambi_nrl_align_key(criterion_label: str, only_prefix: str) -> str:
    if criterion_label in _KAMBI_NRL_CRITERION_MAP:
        return _KAMBI_NRL_CRITERION_MAP[criterion_label]
    if _KAMBI_NRL_TEAM_POINTS_RE.match(criterion_label):
        return "nrl_team_total_points"
    if _KAMBI_NRL_TEAM_TRIES_RE.match(criterion_label):
        return "nrl_team_total_tries"
    if _KAMBI_NRL_TEAM_POINTS_1H_RE.match(criterion_label):
        return "nrl_team_first_half_total_points"
    if _KAMBI_NRL_TEAM_POINTS_2H_RE.match(criterion_label):
        return "nrl_team_second_half_total_points"
    if _KAMBI_NRL_TEAM_TRIES_1H_RE.match(criterion_label):
        return "nrl_team_first_half_total_tries"
    if _KAMBI_NRL_TEAM_TRIES_2H_RE.match(criterion_label):
        return "nrl_team_second_half_total_tries"
    # "Try Scorer" is deliberately NOT mapped to nrl_player_tries: it's a
    # single offer listing every player (OT_UNTYPED, no per-player line), which
    # the client's one-offer-one-PropLine rule would forge into a false
    # many-leg market. Five other bookies already cover nrl_player_tries, so
    # leaving Kambi's namespaced costs no coverage and avoids the trap.
    #
    # Deferred-category additions (display-only). Whole-match band winning
    # margins: "Winning Margin - Regular Time" (6pt), "Winning Margin Npt -
    # Regular Time" (5pt/10pt) and "Margin 1-12 & 13+ - Regular Time". The
    # "Win N+ Margin - Regular Time" family is a 3-way tri-bet (win by N+ / win
    # by N+ / either by less incl. draw), a different market, and stays
    # namespaced; so do the "1st Half ... Margin" scoped ones.
    if re.match(r"^Winning Margin( \d+pt)? - Regular Time$", criterion_label):
        return "nrl_margin"
    if criterion_label == "Margin 1-12 & 13+ - Regular Time":
        return "nrl_margin"
    # Race-to-N points, whole match only: "First to N Points (Draw: Neither
    # Team to Reach N) – Including Overtime". The "- 1st Half"/"- 2nd Half"
    # variants sit before the "(Draw" and so never match this.
    if match := re.match(r"^First to (\d+) Points \(Draw:.*Including Overtime$", criterion_label):
        return f"nrl_race_to_{match.group(1)}"
    return f"{only_prefix}_only:{criterion_label}"


def unibet_afl_align_key(criterion_label: str) -> str:
    return _kambi_afl_align_key(criterion_label, "unibet")


def tabtouch_afl_align_key(criterion_label: str) -> str:
    return _kambi_afl_align_key(criterion_label, "tabtouch")


def unibet_nrl_align_key(criterion_label: str) -> str:
    return _kambi_nrl_align_key(criterion_label, "unibet")


def tabtouch_nrl_align_key(criterion_label: str) -> str:
    return _kambi_nrl_align_key(criterion_label, "tabtouch")


# TabTouch (RWWA) runs no odds API of its own -- it's the same Kambi
# white-label "offering" platform as Unibet, just under the `rwwawa` brand
# key instead of `ubau` (see docs/tabtouch.txt section 1: confirmed
# identical host, same criterion.englishLabel/betOfferType fields, same
# odds/line x1000 scaling, same outcome-type codes). A full live sweep of
# TabTouch's own board (182 match events, 1468 bet offers, zero fetch
# failures -- docs/tabtouch.txt section 5) found every observed market shape
# is a strict subset of Unibet's already-verified vocabulary, spelled
# identically, so this reuses the same mapping table rather than a
# coincidentally-similar one built from scratch. The one Unibet entry not
# independently re-observed on TabTouch's own sweep (Game Handicap - Set
# {n}) is kept anyway on the strength of that platform-identity finding --
# see docs/tabtouch.txt section 5 for why that's a deliberate choice, not an
# oversight.
_TABTOUCH_CRITERION_MAP = _UNIBET_CRITERION_MAP
_TABTOUCH_SET_SCOPED_MAP = _UNIBET_SET_SCOPED_MAP
_TABTOUCH_SET_WINNER_RE = _UNIBET_SET_WINNER_RE
_TABTOUCH_SET_SCOPED_RE = _UNIBET_SET_SCOPED_RE
_TABTOUCH_PLAYER_GAMES_RE = _UNIBET_PLAYER_GAMES_RE


def tabtouch_align_key(criterion_label: str) -> str:
    if criterion_label in _TABTOUCH_CRITERION_MAP:
        return _TABTOUCH_CRITERION_MAP[criterion_label]
    if _TABTOUCH_PLAYER_GAMES_RE.match(criterion_label):
        return "player_games_won"
    if match := _TABTOUCH_SET_WINNER_RE.match(criterion_label):
        return f"set{match.group(1)}_winner"
    if match := _TABTOUCH_SET_SCOPED_RE.match(criterion_label):
        if suffix := _TABTOUCH_SET_SCOPED_MAP.get(match.group(1)):
            return f"set{match.group(2)}_{suffix}"
    return f"tabtouch_only:{criterion_label}"


# Tradiebet's straight (singly-backable) tennis board is a short, fixed
# vocabulary -- verified by sweeping every market of all 116 open fixtures on
# the live board: 26 distinct market names, every one of them a rung of one of
# the six forms below and nothing else.
# Each ladder rung is its own market with its own line spelled into the name
# ("Handicap Games -2.5", "Total Games Over/Under +21.5", "Set Handicap +1.5"),
# so the prefix rules here cover a whole ladder while the line value stays on
# the market -- and on its outcomes, which carry it too ("Rocha, H +2.5").
#
# "Total Games Odd Or Even" is deliberately left namespaced: it is a different
# proposition from the Over/Under ladder it shares a prefix with, and the
# anchored "Total Games Over/Under" prefix is what keeps the two apart.
#
# NOT mapped, and not reachable from here at all: the far richer market
# vocabulary tradiebet ships alongside this one ("Match Winner", "Sets Correct
# Score", "Set 1 Games Over Under", "Playera Games Won Over Under", "Match
# Handicap Points", ...). Every one of those was observed *only* as a
# same-game-multi leg -- priced to be combined into a multi, not backed on its
# own -- and bookies/tradiebet.py drops SGM markets before an align key is ever
# asked for. If a straight market ever appears under one of those names (an
# in-play board is the plausible case; none was captured), it falls back to a
# tradiebet_only: key and still renders, unpaired, rather than being guessed
# into the shared vocabulary off SGM-only evidence. See docs/tradiebet.txt
# section 5 for the full observed shape of each.
_TRADIEBET_DESCRIPTION_MAP = {
    "Match Result": "match_winner",
    "Set Betting": "match_set_betting",  # "Rocha, H 2-0" -- whole-match set scoreline
}
_TRADIEBET_LADDER_PREFIXES = (
    ("Set Handicap", "match_set_handicap"),  # "Set Handicap -1.5"
    ("Handicap Games", "match_games_handicap"),  # "Handicap Games +3.5"
    ("Total Games Over/Under", "match_total_games"),  # "Total Games Over/Under +21.5"
)


def tradiebet_align_key(description: str) -> str:
    if description in _TRADIEBET_DESCRIPTION_MAP:
        return _TRADIEBET_DESCRIPTION_MAP[description]
    for prefix, align_key in _TRADIEBET_LADDER_PREFIXES:
        if description.startswith(prefix):
            return align_key
    return f"tradiebet_only:{description}"


# MLB gets its own function, NOT shared with tradiebet_align_key -- caught
# live, the same trap betright_mlb_align_key had to be split out for (see
# docs/betright_mlb.txt section 4): MLB's own "Match Result" market is a
# THREE-way (team/Draw/team, a real end-of-regulation draw before extra
# innings), a completely different proposition from tennis's two-way "Match
# Result" that _TRADIEBET_DESCRIPTION_MAP already maps to match_winner.
# MLB's actual two-way moneyline is a differently-named market, "Money
# Line". Sharing the function would have silently corrupted match_winner's
# two-way guarantee with a Draw outcome the moment a real MLB "Match
# Result" market went live, exactly as it did for Betright before that was
# caught.
#
# Every mapped market's description already bakes its own line into the
# text ("Run Line +1.5", "Total Runs Over/Under +7.5") the same way
# tennis's ladder markets do, so the same startswith-prefix approach
# applies. "1st Innings Result" (3-way, team/Draw/team) and "Game Total
# Runs (Odd/Even)" have no confirmed equivalent and stay namespaced.
_TRADIEBET_MLB_DESCRIPTION_MAP = {
    "Money Line": "match_winner",
}
_TRADIEBET_MLB_LADDER_PREFIXES = (
    ("Run Line - After 5 Innings", "first5_run_line"),  # checked BEFORE the bare "Run Line" prefix
    ("Run Line", "game_run_line"),
    ("Total Runs - After 5 Innings Over/Under", "first5_total_runs"),
    ("Total Runs Over/Under", "game_total_runs"),
)


def tradiebet_mlb_align_key(description: str) -> str:
    if description in _TRADIEBET_MLB_DESCRIPTION_MAP:
        return _TRADIEBET_MLB_DESCRIPTION_MAP[description]
    for prefix, align_key in _TRADIEBET_MLB_LADDER_PREFIXES:
        if description.startswith(prefix):
            return align_key
    return f"tradiebet_only:{description}"


# Tradiebet AFL/NRL, verified live 2026-07-24. Each ladder rung is its own
# `straight` market whose Description bakes the line ("Match Handicap +1.5",
# "Total Match Points Over/Under 176.5"), so alignment is a prefix match, same
# shape as tradiebet_mlb_align_key. CRITICAL 2-way moneyline: AFL "Match Result",
# NRL "Match Winner (2 Way Including Overtime)"; both codes ALSO carry 3-way
# results ("Half-time Result (With Draw)", "1st Half Result (3 Way)", ...) that
# must never reach match_winner -- they fall through to tradiebet_only.
def tradiebet_afl_align_key(description: str) -> str:
    low = description.strip().lower()
    if low == "match result":
        return "match_winner"
    if low.startswith("match handicap"):
        return "afl_line"
    if low.startswith("total match points over/under"):
        return "afl_total_points"
    if low == "first goalscorer":
        return "afl_first_goal"
    # Coverage-sweep addition (verified live 2026-07-30): "Anytime Goalscorer"
    # is a win-only ladder (bare player names, implied threshold 1) -- same
    # shape as NRL's Anytime Tryscorer, which already gets the ladder-split
    # treatment via tradiebet_nrl_tries_threshold below. Unlike "First
    # Goalscorer" above (genuinely mutually exclusive -> one shared PropLine
    # is correct), players here can EACH score, so this needs the same
    # per-player single-outcome split as NRL's tries -- see
    # tradiebet_afl_goals_threshold and _build_footy_categories.
    if low == "anytime goalscorer":
        return "afl_player_goals"
    return f"tradiebet_only:{description}"


def tradiebet_afl_goals_threshold(description: str) -> int | None:
    """The win-only goalscorer threshold a Tradiebet AFL market names
    (Anytime Goalscorer -> 1), or None if it isn't one -- AFL twin of
    tradiebet_nrl_tries_threshold."""
    if description.strip().lower() == "anytime goalscorer":
        return 1
    return None


def tradiebet_nrl_tries_threshold(description: str) -> int | None:
    """The win-only tryscorer threshold a Tradiebet NRL market names (Anytime
    Tryscorer -> 1, "Player to Score N Tries" -> N), or None if it isn't one --
    bookies/tradiebet.py splits these markets per player."""
    low = description.strip().lower()
    if low.startswith("anytime tryscorer"):
        return 1
    if match := re.match(r"player to score (\d+) tries", low):
        return int(match.group(1))
    return None


def tradiebet_nrl_team_side(description: str) -> str | None:
    """"home"/"away" for a Tradiebet NRL per-team total market (whose outcomes
    are a bare "Over N.5" -- bookies/tradiebet.py reattaches the team), else
    None."""
    low = description.strip().lower()
    if low.startswith("home team"):
        return "home"
    if low.startswith("away team"):
        return "away"
    return None


def tradiebet_nrl_align_key(description: str) -> str:
    low = description.strip().lower()
    if low == "match winner (2 way including overtime)":
        return "match_winner"
    if low.startswith("match handicap"):
        return "nrl_line"
    # Per-team and tries markets are checked before the generic "Total Match
    # Points Over/Under" prefix, which would otherwise swallow "Home Team Total
    # Match Points ...".
    if low.startswith("home team total tries") or low.startswith("away team total tries"):
        return "nrl_team_total_tries"
    if low.startswith("home team total match points") or low.startswith("away team total match points"):
        return "nrl_team_total_points"
    if low.startswith("total match tries over/under"):
        return "nrl_total_tries"
    if low.startswith("1st half total points over/under"):
        return "nrl_first_half_total_points"
    if low.startswith("2nd half total points over/under"):
        return "nrl_second_half_total_points"
    if low.startswith("total match points over/under"):
        return "nrl_total_points"
    if tradiebet_nrl_tries_threshold(description) is not None:
        return "nrl_player_tries"
    # Coverage-sweep additions (display-only keys). "1st half result (3 way)" is
    # the 3-way {home, Draw, away}; "half-time result (with draw)" siblings for
    # 2nd half come as "2nd half result". "first tryscorer"/"first team to
    # score" are exact so the team-scoped and 2nd-half variants stay namespaced.
    # The half handicap bakes the line in ("1st Half Handicap +7.5").
    if low == "first tryscorer":
        return "nrl_first_tryscorer"
    if low == "last tryscorer":
        return "nrl_last_tryscorer"
    if low == "1st half result (3 way)":
        return "nrl_first_half_result"
    if low == "2nd half result":
        return "nrl_second_half_result"
    if low.startswith("1st half handicap"):
        return "nrl_first_half_line"
    if low == "first team to score":
        return "nrl_first_to_score"
    if low == "half-time/full-time":
        return "nrl_half_time_full_time"
    return f"tradiebet_only:{description}"


# Picklebet (Skrilla's Firestore backend) keys every market by a stable
# machine `marketType` string, so alignment reads that rather than the
# human `name` -- verified by sweeping the singly-backable markets of many
# live fixtures (see docs/picklebet.txt). The load-bearing filter lives in
# bookies/picklebet.py, not here: picklebet ships every market TWICE, once
# as a singly-backable bet (allowedSelectionTypes SingleOutcome/Exotic) and
# once as a same-event-multi *leg* under a different marketType
# ("HANDICAPGAMESMATCH", "GAMESOVERUNDERMATCH", "SET_WINNER",
# "PLAYER_GAMES_OVER_UNDER_MATCH", ...). Only the singly-backable copy is
# ever passed to this function; the SGM vocabulary is dropped before an
# align key is asked for, the same way tradiebet.py drops its SGM legs --
# pricing an arb on a leg you can only combine into a multi would be an arb
# on a bet nobody can place. That is why the SGM-family names never appear
# below.
#
# The match moneyline is NOT in this map: it is the event doc's own
# `mainMarket` (a WINNER market, the only singly-backable moneyline), tagged
# "match_winner" directly in the client -- the subcollection's MATCH_WINNER
# is SGM-only. Its absence here also means an unexpected singly-backable
# MATCH_WINNER would namespace rather than double up the mainMarket's row.
_PICKLEBET_MATCH_MAP = {
    "TOTAL_GAMES": "match_total_games",  # one market per line, attrs.threshold
    "GAME_HANDICAP": "match_games_handicap",  # one market per line, attrs.handicap
    "SET_HANDICAP": "match_set_handicap",  # sets handicap, attrs.handicap
    "TOTAL_SETS": "match_total_sets",  # attrs.threshold; "Over/Under 2.5"
    # A second, redundant total-sets market ("Match sets - Over 2.5"). Mapped
    # to the same key, but bookies/picklebet.py dedupes it against TOTAL_SETS
    # per threshold (preferring TOTAL_SETS) so the two copies -- both
    # singly-backable, and both present on a handful of fixtures -- can't land
    # two identical "Over 2.5" rows or double-count the arb. Kept mapped
    # rather than namespaced so a match that ships ONLY this copy (the shape
    # seen right at the tape) still aligns its total sets.
    "SETS_OVER_UNDER_MATCH": "match_total_sets",
    # -- MLB -- no collision with any tennis marketType above, shared here.
    # Every outcome is already fully self-labelled (e.g. "Detroit Tigers
    # (-2.5)") EXCEPT HOME_TOTAL_INC_EI/AWAY_TOTAL_INC_EI, whose outcomes
    # are bare "Over 4.5"/"Under 4.5" -- the team name lives in the
    # market's own `name` field instead ("Detroit Tigers total (incl.
    # extra innings)"), which bookies/picklebet.py's
    # _MLB_TEAM_TOTAL_NAME_RE recovers. No first-5-innings market was found
    # on the live sweep this was built from (Picklebet ships per-single-
    # inning markets, "1st inning - total"/"1st inning - 1x2", instead --
    # different scope, no equivalent), so no first5_* mapping exists.
    "HANDICAP_INC_EI": "game_run_line",
    "TOTAL_INC_EI": "game_total_runs",
    "HOME_TOTAL_INC_EI": "team_total_runs",
    "AWAY_TOTAL_INC_EI": "team_total_runs",
    "WILL_THERE_BE_EI": "extra_innings",  # "Will there be an extra inning" -- Yes/No
    # Whole-match set scoreline ("2:1"/"0:2"). Its outcomes are a bare
    # home:away scoreline, but each carries the winning competitor's id, so
    # bookies/picklebet.py rebuilds the winner-named "<player> 2-1" form the
    # other bookies' set-betting clusters on (see _scoreline_label there,
    # same job unibet.py does for Kambi's bare scorelines). Aligned for
    # side-by-side display only -- match_set_betting isn't arb-verified.
    "CORRECT_SCORE": "match_set_betting",
    # -- MLB player/pitcher props -- verified live 2026-07-23 (Atlanta Braves
    # v San Diego Padres). Every one of these markets bundles ALL of a
    # match's players' win-only "N+" thresholds as separate outcomes on the
    # ONE market document (e.g. "Player Hits" carries every batter's 1+/2+/3+
    # rows at once) -- bookies/picklebet.py splits that into one PropLine per
    # (player, threshold) before this align_key ever reaches build_outcome_rows,
    # since a single shared PropLine here would make unrelated players' bets
    # look like complementary legs of one market. The player name and
    # threshold are read off each outcome's own `abbreviation` field ("Jim
    # Jarvis 1+"), not text-parsed from the market's `name` -- see
    # _PICKLEBET_PLAYER_PROP_RE. PLAYER_NUMBEROFEVENTSRUN is Picklebet's own
    # marketType for HOME RUNS specifically (its outcome names read "Player
    # home-runs - ..."), not runs scored -- Picklebet carries no separate
    # runs-scored or batter-walks player prop on this board, so player_runs/
    # player_walks are left unmapped here rather than guessed.
    "PLAYER_NUMBEROFEVENTS_HIT": "player_hits",
    "PLAYER_NUMBEROFEVENTSRUN": "player_home_runs",
    "PLAYER_NUMBEROFEVENTS_RUNBATTEDIN": "player_rbis",
    "PLAYER_NUMBEROFEVENTS_TOTALBASES": "player_total_bases",
    "PLAYER_NUMBEROFEVENTS_DOUBLE": "player_doubles",
    "PLAYER_NUMBEROFEVENTS_SINGLE": "player_singles",
    "PLAYER_NUMBEROFEVENTS_STOLENBASE": "player_stolen_bases",
    "PLAYER_NUMBEROFEVENTS_BATTERSTRUCKOUT": "pitcher_strikeouts",  # "Pitcher Strikeouts" -- subject is the pitcher, not the batter
    "PLAYER_NUMBEROFEVENTS_HITALLOWED": "pitcher_hits_allowed",
    "PLAYER_NUMBEROFEVENTS_WALKALLOWED": "pitcher_walks_allowed",
    # Per-player whole-match games total: outcomes are a bare "Over 8.5"/
    # "Under 8.5", so bookies/picklebet.py re-attaches the player named in
    # the market's own `name` ("<player> total games"), same as sportsbet/
    # ladbrokes/pointsbet do for their equivalents.
    "HOME_TOTAL_GAMES": "player_games_won",
    "AWAY_TOTAL_GAMES": "player_games_won",
}
# Set-scoped markets ("SETN_..."), keyed on the suffix; the set number comes
# from the market's attributes (see _set_number in bookies/picklebet.py).
# SETN_CORRECT_SCORE is the per-set game scoreline as a bare "6:2" tagged
# with the winning competitor's id -- rebuilt to the winner-named "<player>
# 6-2" form in bookies/picklebet.py exactly like CORRECT_SCORE above, so it
# lines up with the other bookies' set{n}_correct_score (aligned for display;
# that key isn't arb-verified either).
_PICKLEBET_SET_MAP = {
    "SETN_WINNER": "winner",
    "SETN_TOTAL_GAMES": "total_games",
    "SETN_GAME_HANDICAP": "games_handicap",
    "SETN_CORRECT_SCORE": "correct_score",
}


def picklebet_align_key(market_type: str, set_number: int | None) -> str:
    if market_type in _PICKLEBET_MATCH_MAP:
        return _PICKLEBET_MATCH_MAP[market_type]
    if market_type in _PICKLEBET_SET_MAP and set_number is not None and 1 <= set_number <= 5:
        return f"set{set_number}_{_PICKLEBET_SET_MAP[market_type]}"
    return f"picklebet_only:{market_type}"


# Picklebet (Skrilla Firestore) AFL/NRL, verified live 2026-07-24. Keyed on the
# machine `marketType`, like tennis/MLB. The moneyline is NOT here (it's the
# event doc's mainMarket, a clean 2-way WINNER/DRAW_NO_BET* -- see picklebet.py).
# CRITICAL: the 3-way WIN_LOSE_DRAW / *_1X2 markets are absent from these maps,
# so a Draw-bearing market never becomes match_winner.
#
# Two market shapes need special handling in bookies/picklebet.py, not just an
# align key: HANDICAP_TOTALPOINTS and MATCH_OVERUNDER_TOTALPOINTS are each ONE
# market carrying a whole ladder (~46 signed line outcomes / ~22 Over-Under
# outcomes, the line only in each outcome's `abbreviation`, no attributes) --
# emitting one PropLine would fabricate false arbs, so they're split into
# per-line MECE pairs there (like palmerbet's alt-ladder splitters). The
# PLAYER_NUMBEROFEVENTS_* markets are win-only ladders bundling every player as
# a separate outcome -- split per player.
_PICKLEBET_AFL_MAP = {
    "HANDICAP_TOTALPOINTS": "afl_line",
    "MATCH_OVERUNDER_TOTALPOINTS": "afl_total_points",
    "PLAYER_NUMBEROFEVENTS_DISPOSAL": "afl_player_disposals",
    "PLAYER_NUMBEROFEVENTS_GOAL": "afl_player_goals",
    # Whole-match first goalscorer only. The generic "PLAYER_PARTICULARSCORE_GOAL"
    # bucket (nth-goalscorer, ambiguous) and every "PERIOD_..." / "PLAYER_SCORELAST*"
    # (half/quarter-scoped, last) stay namespaced -- only this ordinal-1 type is the
    # match first goalscorer.
    "PLAYER_PARTICULARSCORE_1_GOAL": "afl_first_goal",
    # Coverage-sweep addition (verified live 2026-07-30): same shape as NRL's
    # HOME_TOTAL/AWAY_TOTAL below -- one market per side, bare Over/Under
    # already self-labelled with the full team name and line by picklebet.py,
    # just missing from this map. FIRST_HALF_HOME_TOTAL/FIRST_HALF_AWAY_TOTAL
    # are also live and clean, but there's no afl_team_first_half_total_points
    # canonical key yet (unlike NRL) -- left namespaced pending that decision.
    "HOME_TOTAL": "afl_team_total_points",
    "AWAY_TOTAL": "afl_team_total_points",
}
_PICKLEBET_NRL_MAP = {
    "HANDICAP_TOTALPOINTS": "nrl_line",
    "MATCH_OVERUNDER_TOTALPOINTS": "nrl_total_points",
    "FIRST_HALF_TOTAL": "nrl_first_half_total_points",
    # Coverage-sweep addition (display-only key). The 3-way {home, Draw, away}
    # first-half result ("1st half - 1x2"); the whole-match 3-way WIN_LOSE_DRAW
    # and the 2-way "1st half - draw no bet" are deliberately not mapped.
    "FIRST_HALF_WIN_LOSE_DRAW": "nrl_first_half_result",
    "HALF_TIME_FULL_TIME": "nrl_half_time_full_time",
    # 1st-half handicap ("1st half - handicap"), a single signed 2-way
    # ("{Team} (+2.5)") -- clusters with the other books' 1st-half lines.
    "FIRST_HALF_HANDICAP": "nrl_first_half_line",
    # Per-team totals: one market per side (HOME/AWAY), bare Over/Under with the
    # team reattached from the moneyline's home/away name in picklebet.py.
    "HOME_TOTAL": "nrl_team_total_points",
    "AWAY_TOTAL": "nrl_team_total_points",
    "FIRST_HALF_HOME_TOTAL": "nrl_team_first_half_total_points",
    "FIRST_HALF_AWAY_TOTAL": "nrl_team_first_half_total_points",
    "PLAYER_NUMBEROFEVENTS_TRY_1": "nrl_player_tries",
    "PLAYER_NUMBEROFEVENTS_TRY_2": "nrl_player_tries",
    "PLAYER_NUMBEROFEVENTS_TRY_3": "nrl_player_tries",
}
# The player-prop keys whose one market bundles many players' win-only rungs.
PICKLEBET_FOOTY_PLAYER_KEYS = frozenset(
    {"afl_player_disposals", "afl_player_goals", "nrl_player_tries"}
)


def picklebet_afl_align_key(market_type: str) -> str:
    return _PICKLEBET_AFL_MAP.get(market_type, f"picklebet_only:{market_type}")


def picklebet_nrl_align_key(market_type: str) -> str:
    return _PICKLEBET_NRL_MAP.get(market_type, f"picklebet_only:{market_type}")


# BetRight (next-api.betright.com.au) tags every market ("event") with a stable
# `eventClass` and a display `eventName`. The class alone identifies the market;
# every line value already lives inside the outcome labels ("Hugo Gaston +4.5",
# "Over 20.5", "Hugo Gaston 2-0"), so unlike PointsBet there's no per-line
# fragmentation to manage and nothing to re-attach -- the outcome labels are
# already the self-describing shape the other bookies' clusters use, and
# bookies/betright.py passes them straight through.
#
# Verified by sweeping every market of all 75 open fixtures on the live board
# (see docs/betright.txt): exactly 13 distinct eventClass values. Notably
# BetRight currently ships NO whole-match Set Handicap, NO Total Sets market and
# NO per-set games handicap anywhere on the board, so those canonical keys never
# arise here -- they're left out rather than guessed at a name that was never
# observed (mislabelling one market as another is worse than leaving it
# unpaired). If one appears later it namespaces and renders unpaired.
#
# Set-scoped markets spell the set as an ordinal WORD into the class ("First Set
# Winner", "Second Set Total Games Over/Under", "First Set Correct Score") --
# parsed by _BETRIGHT_SET_RE. "First Set Score Double Chance" matches that
# prefix too but its remainder isn't a mapped market, so it falls through to the
# namespaced fallback, same as every other unrecognised market.
#
# Unmapped markets namespace on `eventName`, not `eventClass`: "Player To Win A
# Set" shares one class across both players' Yes/No markets and is distinguished
# only by the name ("Ignacio Buse To Win A Set"), so keying on the class would
# merge the two players into a single category of indistinguishable Yes/No rows.
# The name keeps them apart, and no observed unmapped market carries a line in
# its name (the laddered markets are all mapped), so there's nothing for the
# name to fragment.
_BETRIGHT_CLASS_MAP = {
    "Match Result": "match_winner",
    "Set Betting": "match_set_betting",  # "Hugo Gaston 2-0" -- whole-match set scoreline
    "Handicap Games": "match_games_handicap",  # outcomes "Hugo Gaston +4.5"/"Titouan Droguet -4.5"
    "Total Games Over/Under": "match_total_games",  # outcomes "Over 20.5"/"Under 20.5"
}
_BETRIGHT_SET_WORDS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5}
_BETRIGHT_SET_RE = re.compile(r"^(First|Second|Third|Fourth|Fifth) Set (.+)$")
_BETRIGHT_SET_MARKETS = {
    "Winner": "winner",
    "Total Games Over/Under": "total_games",
    "Correct Score": "correct_score",  # per-player scoreline, e.g. "Hugo Gaston 6-0"
}


def betright_align_key(event_class: str, event_name: str) -> str:
    if event_class in _BETRIGHT_CLASS_MAP:
        return _BETRIGHT_CLASS_MAP[event_class]
    if match := _BETRIGHT_SET_RE.match(event_class):
        set_n = _BETRIGHT_SET_WORDS[match.group(1).lower()]
        if suffix := _BETRIGHT_SET_MARKETS.get(match.group(2)):
            return f"set{set_n}_{suffix}"
    return f"betright_only:{event_name}"


# MLB gets its own function, NOT folded into betright_align_key -- caught
# live: MLB's "End Of Ninth Innings Result" market (a 3-way home/draw/away
# scoreline-after-9-innings proposition) carries eventClass "Match Result",
# the EXACT string tennis's moneyline uses. Sharing one function the way
# ladbrokes.py's does would have silently inherited tennis's "Match Result"
# -> match_winner mapping for it, corrupting match_winner's two-way
# guarantee with a 3-way market's outcomes -- caught only by inspecting the
# actual built categories (a Draw outcome appearing in "Match Winner"), not
# by the mapping logic itself. This is exactly the reason Polymarket/Kalshi/
# TAB's MLB support already uses separate functions rather than assuming a
# clean-looking string diff is enough; Ladbrokes/Sportsbet/Betr's sharing
# was verified safe by checking BOTH directions (no new key collides with
# an old one, AND no already-used eventClass reappears with a different
# meaning) -- this one wasn't, until it broke.
#
# Every outcome is already fully self-labelled (e.g. "Atlanta Braves +1.5",
# "Over 6.5") EXCEPT "Home/Away Team Total Runs Over/Under", whose outcomes
# are bare "Over 3.5"/"Under 3.5" -- the team name lives in the EVENT's own
# eventName instead ("Atlanta Braves Total Runs Over/Under 3.5"), which
# bookies/betright.py's _MLB_TEAM_PREFIX_RE strips the trailing "Total Runs
# Over/Under N.N" off of to recover. "1st 5 Innings Money Line" (clean
# two-way, no Tie outcome) is deliberately left unmapped for the same
# reason as Betr's identical-shaped market (see docs/betr_mlb.txt) -- no
# other bookie ships a directly comparable 2-way first-5-innings winner yet.
_BETRIGHT_MLB_CLASS_MAP = {
    "Money Line": "match_winner",
    "Run Line": "game_run_line",
    "Total Runs Over/Under": "game_total_runs",
    "Run Line - After 5 Innings": "first5_run_line",
    "Total Runs - After 5 Innings Over/Under": "first5_total_runs",
    "Home Team Total Runs Over/Under": "team_total_runs",
    "Away Team Total Runs Over/Under": "team_total_runs",
    # -- MLB player/pitcher props -- verified live 2026-07-23. Each of these
    # eventClasses is one player's own event already (eventName "Player Hits
    # - Ozzie Albies (ATL)"), whose outcomes bundle that player's whole "N+"
    # ladder together and get split into one PropLine per rung in
    # bookies/betright.py (same shape and same fix as betr.py's identical
    # market family -- see _MLB_PLAYER_PROP_OUTCOME_RE there).
    "Player Hits": "player_hits",
    "Player Home-Runs": "player_home_runs",
    "Player Runs Batted In": "player_rbis",
    "Player Doubles": "player_doubles",
    "Player Singles": "player_singles",
    "Player Total Bases": "player_total_bases",
    "Player Stolen Bases": "player_stolen_bases",
    "Player Batters Struck Out": "pitcher_strikeouts",
    "Player Hits Allowed": "pitcher_hits_allowed",
    "Player Walks Allowed": "pitcher_walks_allowed",
}


def betright_mlb_align_key(event_class: str, event_name: str) -> str:
    if event_class in _BETRIGHT_MLB_CLASS_MAP:
        return _BETRIGHT_MLB_CLASS_MAP[event_class]
    return f"betright_only:{event_name}"


# -- BetRight AFL / NRL --------------------------------------------------
# BetRight serves AFL (eventTypeId 101, category "AFL") and NRL (102, "NRL")
# through the same MasterEventEvents shape as baseball (eventClass keyed,
# outcomes self-describing). Verified live 2026-07-24. Moneyline is the 2-way
# "Draw No Bet" (AFL) / "Match Result (Draw No Bet Inc. Overtime)" (NRL) -- no
# whole-match point-spread line is offered (only period handicaps, left
# namespaced), so there is no afl_line/nrl_line here. Player props are win-only
# "{Player} N+" ladders (bundled per player-market) EXCEPT the NRL try markets,
# whose outcomes are bare player names with the threshold in the event class.
# The moneyline event class is not name-mapped through the class maps below
# (see BETRIGHT_FOOTY_MONEYLINE_CLASSES) because on MasterEventEvents that one
# event flattens the clean 2-way win market together with every handicap /
# margin / pick-your-own-line side into a single 200+ outcome blob. It IS
# still readable as a clean 2-way, though: the two straight-win outcomes are
# exactly the ones with no `groupByHeader` (every ladder side carries one), so
# bookies/betright.py::_build_categories lifts that header-less pair out as
# match_winner. This is what puts BetRight on the detail sheet's head-to-head
# row (and into its arb) -- the Category feed's 2-way (fetch_afl/nrl_events ->
# _to_normalized_footy) still feeds the overview independently. Verified live
# 2026-07-24 against a real AFL card (Melbourne v Geelong: header-less
# Melbourne 1.92 / Geelong 1.88, alongside 199 groupByHeader ladder outcomes).
BETRIGHT_FOOTY_MONEYLINE_CLASSES = frozenset(
    {"Draw No Bet", "Match Result (Draw No Bet Inc. Overtime)"}
)
_BETRIGHT_AFL_CLASS_MAP = {
    "Total Match Points Over/Under": "afl_total_points",
    "Player Disposals": "afl_player_disposals",
    "Player Marks": "afl_player_marks",
    "Player Tackles": "afl_player_tackles",
    "Player Goals": "afl_player_goals",
    # Coverage-sweep addition (verified live 2026-07-30): one "Player Fantasy
    # Points" event per player (eventName "Fantasy Points - {Player}"), each a
    # clean bare "N+ Fantasy Points" ladder -- unlike the four keys above, the
    # player isn't in the outcome name, so betright.py reattaches it from
    # eventName via a dedicated player_from_event_name regex.
    "Player Fantasy Points": "afl_player_fantasy",
    # Whole-match first/last only -- the team-scoped "First Goalscorer For Team",
    # the two-player "Double Chance First Goal Scorer" and every "Player Goals
    # First Quarter/Half ..." class carry different eventClass strings and stay
    # namespaced (a scoped/combined scorer must never align with the match one).
    "First Goalscorer": "afl_first_goal",
    "Last Goalscorer": "afl_last_goal",
    # 1-24/25+ cut and the 20pt bands (60pt cap). "Super Margin" (10pt bands),
    # "Winning Margin (72pt)" (12pt bands) are other partitions -> namespaced.
    "Margin 1-24": "afl_margin_25",
    "Winning Margin (60pt)": "afl_margin_20band",
    "Super Margin": "afl_margin_10band",  # 1-9..100+ 10pt bands + Draw (matches Ladbrokes "10 Point")
}
_BETRIGHT_NRL_CLASS_MAP = {
    "Total Match Points Over/Under": "nrl_total_points",
    "Total Match Tries Over/Under": "nrl_total_tries",
    "Home Team Total Match Points Over/Under": "nrl_team_total_points",
    "Away Team Total Match Points Over/Under": "nrl_team_total_points",
    "Home Team Total Tries Over/Under": "nrl_team_total_tries",
    "Away Team Total Tries Over/Under": "nrl_team_total_tries",
    "Match Player Points": "nrl_player_points",
    "Anytime Tryscorer": "nrl_player_tries",
    "Player To Score 2 Tries": "nrl_player_tries",
    "Hat-trick (Players)": "nrl_player_tries",
    # Coverage-sweep additions (display-only keys). "First Tryscorer" is exact
    # so team-scoped ("Canberra Raiders First Tryscorer") and "Second Half First
    # Tryscorer" stay namespaced. The half handicaps bake the line into the
    # class ("First Half Handicap -7.5"), so they're matched by prefix in
    # betright_nrl_align_key below rather than enumerated here.
    "First Half Result": "nrl_first_half_result",
    "First Team To Score": "nrl_first_to_score",
    "First Tryscorer": "nrl_first_tryscorer",
    # Deferred-category additions. "Winning Margin" (1-12/13+), "Alternate
    # Margin" (6pt bands) and "Super Margin" (5pt bands) all cluster by band
    # under the one display-only key.
    "Half-Time/Full-Time": "nrl_half_time_full_time",
    "Winning Margin": "nrl_margin",
    "Alternate Margin": "nrl_margin",
    "Super Margin": "nrl_margin",
    "Last Tryscorer": "nrl_last_tryscorer",
    # Audit fixes: BetRight spells the half handicap eventClass as "1st Half
    # Handicap"/"2nd Half Handicap (No Draw)" (NOT "First/Second Half Handicap"
    # -- the eventNAME carried the line, so the prefix test below never fired),
    # and half totals/half tries are their own clean 2-way Over/Under markets.
    "1st Half Handicap": "nrl_first_half_line",
    "2nd Half Handicap (No Draw)": "nrl_second_half_line",
    "1st Half Total Points Over/Under": "nrl_first_half_total_points",
    "2nd Half Total Points Over/Under": "nrl_second_half_total_points",
    "First Half Total Tries Under/Over": "nrl_first_half_total_tries",
    "Second Half Total Tries Under/Over": "nrl_second_half_total_tries",
}
_BETRIGHT_NRL_TRIES_THRESHOLD = {
    "Anytime Tryscorer": 1,
    "Player To Score 2 Tries": 2,
    "Hat-trick (Players)": 3,
}
# The align_keys whose betright footy outcomes are win-only player ladders.
BETRIGHT_AFL_PLAYER_KEYS = frozenset(
    {
        "afl_player_disposals",
        "afl_player_marks",
        "afl_player_tackles",
        "afl_player_goals",
        "afl_player_fantasy",
    }
)
BETRIGHT_NRL_PLAYER_KEYS = frozenset({"nrl_player_tries", "nrl_player_points"})
BETRIGHT_NRL_TEAM_TOTAL_KEYS = frozenset({"nrl_team_total_points", "nrl_team_total_tries"})


def betright_afl_align_key(event_class: str) -> str:
    return _BETRIGHT_AFL_CLASS_MAP.get(event_class, f"betright_only:{event_class}")


def betright_nrl_align_key(event_class: str) -> str:
    if event_class in _BETRIGHT_NRL_CLASS_MAP:
        return _BETRIGHT_NRL_CLASS_MAP[event_class]
    # Belt-and-braces prefix fallbacks for any line-in-the-class handicap
    # spelling ("First/Second Half Handicap -7.5") the exact map above doesn't
    # already cover; the observed classes ("1st Half Handicap" / "2nd Half
    # Handicap (No Draw)") are in the map. Second-half first so prefixes can't
    # overlap.
    if event_class.startswith(("Second Half Handicap", "2nd Half Handicap")):
        return "nrl_second_half_line"
    if event_class.startswith(("First Half Handicap", "1st Half Handicap")):
        return "nrl_first_half_line"
    # "Race To N Points" -> per-threshold family (case-insensitive "to"; the
    # live class is "Race To 10 Points"). "Race To N Tries" is a different
    # quantity and stays namespaced.
    if match := re.match(r"^Race [Tt]o (\d+) Points$", event_class):
        return f"nrl_race_to_{match.group(1)}"
    return f"betright_only:{event_class}"


def betright_nrl_tries_threshold(event_class: str) -> int | None:
    """Over threshold for a betright NRL bare-player try class (Anytime
    Tryscorer -> 1), else None (the market's outcome names carry their own
    "{Player} N+")."""
    return _BETRIGHT_NRL_TRIES_THRESHOLD.get(event_class)


# Palmerbet (fixture.palmerbet.online) names every market in one human `title`
# field; its machine `type` is "UNKNOWN" for all but a few markets (Match Result
# is "Win", Games/Total Games carry their own type) so alignment reads the title.
# Verified by sweeping every market of a live ATP/WTA singles board (see
# docs/palmerbet.txt).
#
# Where a line applies it is spelled into the title ("Set Handicap +1.5", "Total
# Sets Over/Under +2.5", "First Set Total Games Over/Under +9.5"). The outcome
# labels split two ways: the whole-match Games Handicap / Set Handicap / Total
# Games outcomes already carry the line ("Yi Zhou -2.5", "Zhou, Y -1.50", "Over
# 22.5") and pass straight through, while the Total Sets and per-set Total Games
# outcomes are a bare "Over"/"Under" that bookies/palmerbet.py re-attaches the
# market's line to before clustering (the same job betfair/unibet do).
#
# Set-scoped markets spell the set as an ordinal WORD into the title ("First Set
# Winner", "Second Set Total Games Over/Under +8.5", "First Set Correct Score"),
# parsed by _PALMERBET_SET_RE -- the same word-ordinal shape betright uses. A set
# remainder that isn't a mapped market ("First Set Score Double Chance" would be
# the shape) falls through to the namespaced fallback rather than being forced
# into a set{n}_ key.
#
# "Total Games Odd Or Even" shares the "Total Games" words with the whole-match
# total but is a different proposition, so it (and the set-scoped forms) are
# tested before the bare "Total Games" prefix that would otherwise swallow it.
#
# Both scoreline markets carry Palmerbet's abbreviated "Surname, Initial" player
# form ("Zhou, Y 2-0", "Zhou, Y 6-3"). They still map (Set Betting ->
# match_set_betting, per-set -> set{n}_correct_score) because the real surname is
# retained -- so they cluster on it and the scoreline point, unlike TAB's
# correct-score where the kept surname differs from the name other bookies show.
# Both keys are aligned-for-display only (not arb-verified), so a stray initial
# match can at worst misplace a reference price, never fabricate an edge.
_PALMERBET_SET_WORDS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5}
_PALMERBET_SET_RE = re.compile(r"^(First|Second|Third|Fourth|Fifth) Set (.+)$")
# Unlike every other Palmerbet set market (word ordinal, "First Set Winner"),
# the score-after checkpoints spell the set as a DIGIT ordinal ("1st Set Score
# after 6 games", outcomes "Zhou, Y 4-2" plus a bare "3-3"), so they miss the
# word-based regex above and need their own -- checked before it can't hurt
# since the two forms are disjoint.
_PALMERBET_SCORE_AFTER_RE = re.compile(r"^(\d+)(?:st|nd|rd|th) Set Score after (\d+) games?$", re.IGNORECASE)


# MLB player/pitcher props -- verified live 2026-07-23 (Atlanta Braves v San
# Diego Padres): each threshold rung is its OWN market, titled with the count
# spelled directly into the words ("To Record A Hit" == 1+, "To Record 2+
# Hits", "To Hit A Home Run" == 1+, "Player To Record 2+ Hits + Runs + RBIs"),
# rather than one market per stat with an internal ladder. Confirmed live for
# "To Record A Hit": every outcome is a bare player name (`title` field, no
# threshold suffix -- the threshold is the market's, not the outcome's), same
# construction bookies/palmerbet.py already uses for a self-labelled outcome.
# The sibling thresholds/stats below share the same "Player Markets" tag and
# naming family; spot-checked individually across 4 different stat families
# ("To Record 2+ Hits", "To Hit A Home Run", "To Record 2+ Total Bases",
# "Player To Record 1+ Hits + Runs + RBIs") via the cheap markets-listing
# call plus a handful of paced (8s apart) single-market price fetches to
# stay under Palmerbet's tight per-market rate limit (~2 req/60s) -- every
# one confirmed the same bare-player-name-outcome, threshold-on-the-market
# shape "To Record A Hit" already established, so the whole family is
# trusted rather than only the one directly-swept entry.
#
# "Player to Hit a Home Run in First Plate Appearance" is a narrower, distinct
# proposition (not the whole-match home run ladder) and is deliberately left
# unmapped. Pitcher strikeouts ("{Pitcher} - Strikeouts"/"{Pitcher} - Alt
# Strikeouts") are also left unmapped for now -- their outcome shape (bare
# Over/Under needing the market's own line/player reattached, like the
# tennis Total Games markets, or already self-labelled) wasn't confirmed live
# before the rate limit cut the sweep short. No batter-walks-drawn market was
# found on this board at all -- left unmapped rather than guessed.
# Only the N=1 rung of each ladder is a literal entry (its wording is
# irregular -- "To Record A Hit"/"An RBI"/"A Run"/"A Stolen Base", not
# "1+"); every higher rung is matched by _PALMERBET_MLB_PLAYER_PROP_LADDER_RE
# instead of enumerated here, since sportsbet.py's identical-shaped board
# turned out to keep adding higher rungs (3+, 4+ for Hits/RBIs/Runs) as a
# match approached that an earlier, narrower fixed dict there missed --
# same risk applies here, so the pattern is generalised on the digit rather
# than repeating that gap.
PALMERBET_MLB_PLAYER_PROP_TITLES = {
    "To Record A Hit": ("player_hits", 1),
    "To Hit A Home Run": ("player_home_runs", 1),
    "To Record An RBI": ("player_rbis", 1),
    "To Record A Run": ("player_runs", 1),
    "To Hit A Double": ("player_doubles", 1),
    "To Hit A Single": ("player_singles", 1),
    "To Hit A Triple": ("player_triples", 1),
    "To Record A Stolen Base": ("player_stolen_bases", 1),
}
_PALMERBET_MLB_PLAYER_PROP_LADDER_RE = {
    re.compile(r"^To Record (\d+)\+ Hits$"): "player_hits",
    re.compile(r"^To Hit (\d+)\+ Home Runs?$"): "player_home_runs",
    re.compile(r"^To Record (\d+)\+ RBIs$"): "player_rbis",
    re.compile(r"^To Record (\d+)\+ Runs$"): "player_runs",
    re.compile(r"^To Record (\d+)\+ Total Bases$"): "player_total_bases",
    re.compile(r"^To Record (\d+)\+ Stolen Bases$"): "player_stolen_bases",
    re.compile(r"^Player To Record (\d+)\+ Hits \+ Runs \+ RBIs$"): "player_hits_runs_rbis",
}


def palmerbet_mlb_player_prop(title: str) -> tuple[str, int] | None:
    """(align_key, threshold) for a Palmerbet MLB player-prop market title,
    or None if `title` isn't one -- see PALMERBET_MLB_PLAYER_PROP_TITLES /
    _PALMERBET_MLB_PLAYER_PROP_LADDER_RE."""
    if pair := PALMERBET_MLB_PLAYER_PROP_TITLES.get(title):
        return pair
    for pattern, align_key in _PALMERBET_MLB_PLAYER_PROP_LADDER_RE.items():
        if match := pattern.match(title):
            return align_key, int(match.group(1))
    return None


# Palmerbet AFL/NRL, verified live 2026-07-24. "Line"/"Total Score" collide
# with the MLB names above (there they mean run line / total runs), so footy
# gets its own align functions. Outcomes use a paren-plus line notation
# ("Over (+21.5)") normalised in bookies/palmerbet.py. Three player-prop shapes:
#   * 2-way Over/Under "{Player} - Disposals" (outcome already names the player,
#     "Tanner Bruhn Over (+21.5)") -- paren-normalise only.
#   * win-only "To Get 20 or More Disposals" / "Player To Get 15+ Kicks" (bare
#     player-name outcomes, threshold in the TITLE) -- split per player.
#   * NRL "{Player} Points Scored" (cumulative "{Player} to Score 4+ Points"
#     outcomes) -- split per outcome.
# Per-team totals ("{Team} Total Points", "{Team} - Total Points") ship bare
# Over/Under outcomes needing the team reattached.
_FOOTY_N_OR_MORE_RE = re.compile(r"(\d+)\s+or\s+more", re.IGNORECASE)
_FOOTY_NPLUS_TITLE_RE = re.compile(r"(\d+)\s*\+")


def palmerbet_footy_nplus_threshold(title: str) -> int | None:
    """The win-only threshold a Palmerbet footy market names in its TITLE ("To
    Get 20 or More Disposals" -> 20, "Player To Get 15+ Kicks" -> 15), else
    None -- the flag that a player market's outcomes are bare player names to
    split per player rather than a 2-way Over/Under."""
    if match := _FOOTY_N_OR_MORE_RE.search(title):
        return int(match.group(1))
    if match := _FOOTY_NPLUS_TITLE_RE.search(title):
        return int(match.group(1))
    return None


_PALMERBET_NRL_POINTS_OUTCOME_RE = re.compile(r"^(.+?)\s+to score\s+(\d+)\+\s*points?", re.IGNORECASE)


def palmerbet_nrl_points_outcome(label: str) -> tuple[str, int] | None:
    """(player, threshold) off an NRL "{Player} Points Scored" OUTCOME label
    ("Reece Walsh to Score 4+ Points" -> ("Reece Walsh", 4)), else None."""
    if match := _PALMERBET_NRL_POINTS_OUTCOME_RE.match(label.strip()):
        return match.group(1).strip(), int(match.group(2))
    return None


def palmerbet_footy_team_total_subject(title: str, align_key: str) -> str | None:
    """The team a Palmerbet per-team total market names, whose bare Over/Under
    outcomes need it reattached ("Melbourne - Total Points" / "Brisbane Broncos
    Total Points"), else None."""
    if align_key in ("afl_team_total_points", "afl_team_total_goals"):
        return title.partition(" - ")[0].strip()
    if align_key in ("nrl_team_total_points", "nrl_team_total_tries"):
        return re.sub(r"\s+Total\s+(Points|Tries)$", "", title, flags=re.IGNORECASE).strip()
    return None


# The footy player-prop align keys whose win-only ("N+") form ships bare
# player-name outcomes -- bookies/palmerbet.py splits those per player.
PALMERBET_FOOTY_NPLUS_KEYS = frozenset(
    {
        "afl_player_disposals",
        "afl_player_goals",
        "afl_player_marks",
        "afl_player_tackles",
        "afl_player_kicks",
        "afl_player_handballs",
        "afl_player_clearances",
        "afl_player_fantasy",
        "nrl_player_tries",
    }
)


def palmerbet_afl_align_key(title: str) -> str:
    low = title.strip().lower()
    if low == "match result":
        return "match_winner"
    if low == "line":
        return "afl_line"
    if low == "total score":
        return "afl_total_points"
    # Whole-match last goalscorer + margin cuts (verified live 2026-07-24). Palmerbet
    # has no clean whole-match FIRST goalscorer market (only "1st Goal Scorer - Any
    # Quarter" and "1st or 2nd Goal Scorer", both scoped/other -> namespaced). Its
    # "Super Margin" band count wasn't stably confirmed -> left namespaced.
    if low == "last goal scorer":
        return "afl_last_goal"
    if low == "winning margin":  # Team 1-24 / 25+ + Draw
        return "afl_margin_25"
    # Coverage-sweep addition (verified live 2026-07-30): Palmerbet's OTHER
    # margin market is titled bare "Margin" (not "Winning Margin"), and is the
    # 1-39/40+ + Draw partition -- afl_margin_40's shape (same as
    # Ladbrokes/Crownbet/TAB/TabTouch/Unibet), not afl_margin_25's.
    if low == "margin":
        return "afl_margin_40"
    if low == "exact winning margin":  # per-point 1..59/60+ + Draw
        return "afl_margin_exact"
    if low == "total goals - over/under":  # whole-match O/U (self-labelled "Over 25.5")
        return "afl_total_goals"
    if " - " in title:  # "{Team} - Total Points" or 2-way "{Player} - Disposals"
        stat_low = title.partition(" - ")[2].strip().lower()
        if stat_low == "total points":
            return "afl_team_total_points"
        if stat_low == "total goals o/u":  # "{Team} - Total Goals O/U"
            return "afl_team_total_goals"
        if key := _AFL_STAT_KEYS.get(stat_low):
            return key
        return f"palmerbet_only:{title}"
    # Win-only ladder ("To Get 20 or More Disposals", "20+ Fantasy Points"):
    # threshold in the title, stat spelled somewhere in it. "Total Match Points"
    # (multi-way bands) and "N+ Hitouts" (no hitouts key) carry no mapped stat
    # word, so they fall through to a namespaced key.
    if palmerbet_footy_nplus_threshold(title) is not None:
        for keyword, key in _AFL_STAT_KEYS.items():
            if keyword in low:
                return key
    return f"palmerbet_only:{title}"


def palmerbet_nrl_align_key(title: str) -> str:
    low = title.strip().lower()
    if low == "match result":
        return "match_winner"
    if low == "line":
        return "nrl_line"
    if low == "total score":
        return "nrl_total_points"
    if low == "total tries":
        return "nrl_total_tries"
    if low == "1st half points":
        return "nrl_first_half_total_points"
    if low == "2nd half points":
        return "nrl_second_half_total_points"
    if low.startswith("anytime tryscorer") or re.search(r"to score \d+ or more tries", low):
        return "nrl_player_tries"
    if low.endswith("points scored"):  # "{Player} Points Scored" cumulative ladder
        return "nrl_player_points"
    # Per-team totals -- excluded when "half" appears, since "{Team} 1st Half
    # Total Points" has no canonical team+half key and must stay namespaced.
    if "half" not in low:
        if low.endswith(" total tries"):
            return "nrl_team_total_tries"
        if low.endswith(" total points"):
            return "nrl_team_total_points"
    return f"palmerbet_only:{title}"


def palmerbet_align_key(title: str) -> str:
    if pair := palmerbet_mlb_player_prop(title):
        return pair[0]
    # -- MLB -- "Match Result" was verified live to be the SAME clean
    # two-way moneyline market for baseball too (same market id as the
    # board-level homeTeam/awayTeam.win, confirmed against a real game --
    # unlike Betright's/Tradiebet's identically-named traps, this one
    # really is safe to share). No other MLB title collides with the
    # tennis map below either. Every outcome is already fully self-labelled
    # (including "{Team} Total Runs"' outcomes, e.g. "Atlanta Braves Over
    # (+4.5)" -- unlike most other bookies' team-total markets, no
    # reattachment is needed here at all). "Alternate Run Lines"/"1st Half
    # Alternate Run Lines"/"Alternate Total Runs"/"1st Half Alternate Total
    # Runs" flatten a whole ladder into one market's outcomes, same shape
    # Sportsbet's/PointsBet's alt-line markets have -- split by
    # bookies/palmerbet.py's _mlb_alt_spread_lines/_mlb_alt_total_lines,
    # not here. Each alt ladder maps to the SAME align_key as its whole-game
    # or first-5-innings counterpart, not lumped together -- caught live: an
    # earlier version of this mapping put "1st Half Alternate Run Lines"
    # under game_run_line, which would have merged first-5-innings spread
    # lines into the whole-game run line category. "1st Half Money Line"
    # (clean two-way, no Tie) is deliberately unmapped, same reasoning as
    # Betr/Betright's identical MLB market; "1st Half Match Betting" (a real
    # 3-way with Tie) has no two-way equivalent either.
    if title in ("Line", "Alternate Run Lines"):
        return "game_run_line"
    if title in ("Total Score", "Alternate Total Runs"):
        return "game_total_runs"
    if title in ("1st Half Run Line", "1st Half Alternate Run Lines"):
        return "first5_run_line"
    if title in ("1st 5 Innings Total Runs", "1st Half Alternate Total Runs"):
        return "first5_total_runs"
    # Whole-match per-team total only ("Atlanta Braves Total Runs"). Exclude any
    # inning-scoped sibling that ALSO ends " Total Runs" -- caught live
    # 2026-07-27: Palmerbet ships a "{Team} 1st Innings Total Runs"-style market
    # whose outcomes are a 0 / 1 / "2 Or More" runs BUCKET, not an Over/Under,
    # and the bare endswith mislabelled it as the whole-game team total (a "2 Or
    # More" top bucket is impossible across a whole game -- it can only be one
    # inning). That put a non-two-way bucket onto team_total_runs, an
    # arb-verified key. Same class Sportsbet's _SPORTSBET_TEAM_TOTAL_RUNS_RE
    # already guards with its leading "N Inning" lookahead; Palmerbet's team name
    # leads instead so the inning word sits mid-title, hence a substring test.
    # A per-team first-5-innings total (also "... Innings ...") has no shared key
    # either, so namespacing it here rather than merging it into the whole-game
    # key is the same call pinnacle_align_key makes for its own first-5 team total.
    if title.endswith(" Total Runs") and "inning" not in title.lower():
        return "team_total_runs"
    if title == "Match Result":
        return "match_winner"
    if title == "Set Betting":  # "Zhou, Y 2-0" -- whole-match set scoreline
        return "match_set_betting"
    if match := _PALMERBET_SCORE_AFTER_RE.match(title):  # "1st Set Score after 6 games"
        return f"set{match.group(1)}_score_after_{match.group(2)}"
    if match := _PALMERBET_SET_RE.match(title):
        set_n = _PALMERBET_SET_WORDS[match.group(1).lower()]
        remainder = match.group(2)
        if remainder == "Winner":
            return f"set{set_n}_winner"
        if remainder.startswith("Total Games"):  # "Total Games Over/Under +9.5"
            return f"set{set_n}_total_games"
        if remainder == "Correct Score":  # per-player scoreline, e.g. "Zhou, Y 6-3"
            return f"set{set_n}_correct_score"
        return f"palmerbet_only:{title}"
    if title.startswith("Total Games Odd"):  # Odd/Even -- a different bet from the O/U total
        return f"palmerbet_only:{title}"
    if title.startswith("Set Handicap"):  # "Set Handicap +1.5" / "Set Handicap -1.5"
        return "match_set_handicap"
    if title.startswith("Total Sets"):  # "Total Sets Over/Under +2.5"
        return "match_total_sets"
    if title.startswith("Games Handicap"):  # outcomes "Yi Zhou -2.5"/"Luka Pavlovic 2.5"
        return "match_games_handicap"
    if title.startswith("Total Games"):  # whole-match, outcomes carry the line ("Over 22.5")
        return "match_total_games"
    return f"palmerbet_only:{title}"


# PlayUp (wagering.playup.com.au, served by the wg-api.nextbet.com.au JSON:API
# backend) tags every market with a stable numeric `type.id` plus a display
# `name`. The type id alone identifies the *kind* of market; for set-scoped
# markets the set number lives only in the name ("1st Set Winner", "2nd Set
# Total Games", "1st Set Correct Score"), the same set-number-in-the-name shape
# PointsBet/BetRight have -- so those are keyed on the type id and the ordinal is
# parsed out of the name. Verified against a live "Jennifer Ruggeri v Lola
# Radivojevic" (WTA Palermo) market sweep -- see docs/playup.txt.
#
# Only what was actually observed is mapped. This board ships NO whole-match Set
# Handicap, NO whole-match Games Handicap and NO whole-match Total Games market
# anywhere (only a per-set "1st Set Total Games"), so those canonical keys never
# arise -- left out rather than guessed at a type id that was never seen, the
# same call betright makes. An unmapped market namespaces on its `name` (which,
# for the per-player propositions like "Jennifer Ruggeri To Win A Set", already
# names the player, so the two players' Yes/No markets stay separate categories
# rather than merging into one indistinguishable pair) and renders unpaired.
_PLAYUP_MATCH_TYPE_MAP = {
    919: "match_winner",       # "Head To Head" -- the moneyline
    920: "match_set_betting",  # "Set Betting" -- whole-match set scoreline ("Ruggeri 2-1")
    922: "match_total_sets",   # "Total Sets 2.5" -- Over/Under 2.5 (one market per line)
    959: "match_set_exacta",   # "Set Exacta" -- ordered per-set winners (aligns with TAB "Set by Set")
}
# Per-set market type ids, mapped to a set{n}_ suffix; the set number is parsed
# from the market name ("1st Set Winner" -> set1).
_PLAYUP_SET_TYPE_MAP = {
    929: "winner",         # "1st Set Winner"
    930: "total_games",    # "1st Set Total Games 2-way" -- Over/Under, line on the market
    935: "correct_score",  # "1st Set Correct Score" -- per-player scoreline ("Ruggeri 6-0")
}
_PLAYUP_SET_RE = re.compile(r"^(\d+)(?:st|nd|rd|th) Set\b", re.IGNORECASE)
# The score-after checkpoints ship one type.id PER CHECKPOINT (938/940/941 for
# after 2/4/6 games, live-verified) rather than a single shared kind, and the
# set number lives only in the name ("Set 1 Score after 6 Games") -- so unlike
# the type-id-keyed markets above, both the set and the checkpoint are read out
# of the name, which is the authoritative source for both. Keyed off the name
# so a set-2 checkpoint (unseen in the capture, its type.id unknown) still maps.
_PLAYUP_SCORE_AFTER_RE = re.compile(r"^Set (\d+) Score after (\d+) games?$", re.IGNORECASE)

# -- MLB -- verified live (Atlanta Braves v San Diego Padres, sport id 6,
# competition id 82): market `type.id` is a single numeric space shared
# across every sport on this backend, NOT reused per-sport the way string
# market names are on other bookies -- baseball's Head To Head is id 646,
# nothing like tennis's 919, and every id below was checked against
# _PLAYUP_MATCH_TYPE_MAP/_PLAYUP_SET_TYPE_MAP's tennis range (919-961) for
# overlap and found none. That means playup_align_key can key both sports
# off one flat numeric map with none of the "same label, different shape"
# collision risk that bit Betright's/Tradiebet's string-keyed "Match Result"
# -- the id itself is already sport-specific, nothing to hand-verify beyond
# the id-to-key mapping itself.
_PLAYUP_MLB_TYPE_MAP = {
    646: "match_winner",       # "Head To Head"
    647: "game_run_line",      # "Line" -- whole-game handicap, self-labelled ("Atlanta Braves -1.5")
    670: "game_total_runs",    # "Total Runs Over/Under" -- whole-game total
    663: "first5_run_line",    # "1st Five Innings Line"
    671: "first5_total_runs",  # "1st Five Innings Total Runs O/U"
}
# "San Diego Padres Runs U/O 2.5" -- the per-team total -- has no dedicated
# entry in the map above; bookies/playup.py checks for this id directly
# (_MLB_TEAM_TOTAL_TYPE_ID) since its OUTCOME labels need the team name
# reattached from the market's own name before rendering, unlike every id
# above whose outcomes are already fully self-describing.
_PLAYUP_MLB_TEAM_TOTAL_TYPE_ID = 653
# 1st/2nd Seven Innings variants (654/655/680/722) and every 3-way handicap
# (655/682) are deliberately left unmapped: seven-innings has no equivalent
# in the shared vocabulary at all (this app's first5_* keys are specifically
# FIVE innings), and a 3-way handicap has no two-way counterpart to align
# against either.
#
# MLB player props -- verified live 2026-07-23 (Atlanta Braves v San Diego
# Padres): PlayUp's "Player Markets" group carries exactly these five
# per-player stats, one market per player per stat (e.g. "Player hits Jackson
# Merrill"), each market's selections a win-only "N+" ladder ("Jackson
# Merrill 1+"/"2+"/"3+"). No RBI, stolen-base, walk or pitcher-strikeout
# player prop was found on this board -- left unmapped rather than guessed.
# bookies/playup.py reads the player name and threshold off each SELECTION's
# own name (not the market name), same shape as picklebet.py's abbreviation
# field, and splits them into one PropLine per (player, threshold).
_PLAYUP_MLB_PLAYER_PROP_TYPE_MAP = {
    3141: "player_home_runs",
    3145: "player_hits",
    3146: "player_total_bases",
    3147: "player_singles",
    3148: "player_doubles",
}


def playup_align_key(type_id: int, market_name: str) -> str:
    if type_id in _PLAYUP_MATCH_TYPE_MAP:
        return _PLAYUP_MATCH_TYPE_MAP[type_id]
    if type_id in _PLAYUP_MLB_TYPE_MAP:
        return _PLAYUP_MLB_TYPE_MAP[type_id]
    if type_id in _PLAYUP_MLB_PLAYER_PROP_TYPE_MAP:
        return _PLAYUP_MLB_PLAYER_PROP_TYPE_MAP[type_id]
    if type_id == _PLAYUP_MLB_TEAM_TOTAL_TYPE_ID:
        return "team_total_runs"
    if type_id in _PLAYUP_SET_TYPE_MAP:
        if match := _PLAYUP_SET_RE.match(market_name):
            return f"set{match.group(1)}_{_PLAYUP_SET_TYPE_MAP[type_id]}"
    if match := _PLAYUP_SCORE_AFTER_RE.match(market_name):  # "Set 1 Score after 6 Games"
        return f"set{match.group(1)}_score_after_{match.group(2)}"
    return f"playup_only:{market_name}"


# PlayUp AFL/NRL. UNLIKE tennis/MLB, footy is aligned by market NAME, not
# type.id: PlayUp assigns a DIFFERENT type.id to every rung of its Line/Total
# ladders (verified live 2026-07-24), so there's no stable per-market-kind id.
# The market names are stable and descriptive. Four outcome shapes, handled in
# bookies/playup.py:
#   * Line ("Match Line"/"Alternate Line"): bare team-name selections, the
#     signed handicap on the market's `line` (the HOME side's) -- reattached
#     per side (home gets +line, away -line).
#   * Total O/U ("Total Points Over/Under", per-team/half variants): bare
#     "Over"/"Under" selections, line on the market -- rebuilt (and the team
#     reattached for the per-team totals).
#   * win-only, threshold in the NAME ("To Have 20+ Disposals", "Any Time Goal
#     Scorer", "To Score 2+ Tries"): bare player selections -> split per player.
#   * win-only, threshold in the SELECTION ("Player kicks {Player}" -> sels
#     "{Player} 15+ Kicks"; "Player Points Scored" -> "{Player} 4+ Points"):
#     split per selection.
_PLAYUP_FOOTY_ORMORE_RE = re.compile(r"(\d+)\s+or\s+more", re.IGNORECASE)
_PLAYUP_FOOTY_NPLUS_RE = re.compile(r"(\d+)\s*\+")
_PLAYUP_FOOTY_SEL_RE = re.compile(r"^(.+?)\s+(\d+)\s*\+")
# AFL spells the per-team total "Total {Team} Points Over/Under"; NRL spells it
# team-first "{Team} Total Points O/U" / "{Team} Total Tries O/U". Both recover
# the team. The whole-match "Alternate/1st Half/..." totals are matched by
# playup_nrl_align_key BEFORE the team-total check, so a leading "Alternate" that
# this second alternative would also capture never routes here.
_PLAYUP_FOOTY_TEAM_TOTAL_RE = re.compile(
    r"^(?:Total\s+(.+?)\s+(?:Points|Tries)\s+Over/Under"
    r"|(.+?)\s+Total\s+(?:Points|Tries)\s+O/U"
    r"|(?:1st|2nd)\s+Half\s+(.+?)\s+Total\s+Points)$",
    re.IGNORECASE,
)


def playup_footy_name_threshold(name: str) -> int | None:
    """The win-only threshold a PlayUp footy market names in its market NAME
    ("To Have 20+ Disposals" -> 20, "Any Time Goal Scorer" -> 1), else None --
    the flag that a player market's selections are bare player names to split
    per player. None also routes the "threshold in the selection" markets
    ("Player kicks {Player}", "Player Points Scored") to the per-selection
    split path in the client."""
    low = name.lower()
    if "anytime" in low or "any time" in low:
        return 1
    if match := _PLAYUP_FOOTY_ORMORE_RE.search(name):
        return int(match.group(1))
    if match := _PLAYUP_FOOTY_NPLUS_RE.search(name):
        return int(match.group(1))
    return None


def playup_footy_selection_split(selection_name: str) -> tuple[str, int] | None:
    """(player, threshold) off a PlayUp footy SELECTION name whose threshold is
    in the selection ("Nathan Fyfe 15+ Kicks" -> ("Nathan Fyfe", 15)), else
    None."""
    if match := _PLAYUP_FOOTY_SEL_RE.match(selection_name.strip()):
        return match.group(1).strip(), int(match.group(2))
    return None


def playup_footy_team_total_subject(name: str) -> str | None:
    """The team a PlayUp per-team total market names ("Total Brisbane Broncos
    Points Over/Under" -> "Brisbane Broncos"), whose bare Over/Under selections
    need it reattached, else None."""
    if match := _PLAYUP_FOOTY_TEAM_TOTAL_RE.match(name.strip()):
        return (match.group(1) or match.group(2) or match.group(3)).strip()
    return None


def _playup_footy_player_key(low: str) -> str | None:
    if "disposals" in low:
        return "afl_player_disposals"
    if "kicks" in low:
        return "afl_player_kicks"
    if "handballs" in low:
        return "afl_player_handballs"
    if "tackles" in low:
        return "afl_player_tackles"
    if "marks" in low:
        return "afl_player_marks"
    if "fantasy" in low:
        return "afl_player_fantasy"
    if "goal" in low:  # "Any Time Goal Scorer"/"To Score N+ Goals"
        return "afl_player_goals"
    return None


def playup_afl_align_key(name: str) -> str:
    low = name.strip().lower()
    if low == "head to head":
        return "match_winner"
    if low in ("match line", "alternate line"):
        return "afl_line"
    if low in ("total points over/under", "alternate total points over/under"):
        return "afl_total_points"
    # Whole-match first/last only -- "First Goalscorer Insurance", "First,
    # Second or Third Goalscorer", "Second Goal Scorer", "Second Half - First
    # Goal Scorer" are scoped/other and stay namespaced. Checked before the
    # player gate below (which would otherwise never fire on these -- no "player"
    # prefix, no threshold -- but keep them explicit and unambiguous).
    if low == "first goal scorer":
        return "afl_first_goal"
    if low == "last goalscorer":
        return "afl_last_goal"
    # NB: PlayUp's "Total Goals Over/Under" selections are named "Total Goals
    # Over"/"Total Goals Under" (no bare Over/Under, no line on the market the way
    # its points totals carry one), so the shared O/U builder can't attach a line
    # -- left namespaced rather than emit a lineless, non-clustering total.
    # Player props only when it's clearly a per-player threshold/O-U market
    # (name has a threshold, or is a "Player {stat} {Player}" market) -- NOT a
    # pick-the-player exotic ("Most Disposals"), which stays namespaced.
    if low.startswith("player ") or playup_footy_name_threshold(name) is not None:
        if key := _playup_footy_player_key(low):
            return key
    return f"playup_only:{name}"


def playup_nrl_align_key(name: str) -> str:
    low = name.strip().lower()
    if low == "head to head":
        return "match_winner"
    if low in ("match line", "alternate line") or low.startswith(("home team handicap", "away team handicap")):
        return "nrl_line"
    # Audit fix: PlayUp's NRL feed uses the "O/U" spelling for these totals
    # ("Total Tries O/U", "Alternate Total Points O/U", "1st Half Total Points",
    # "{Team} Total Points O/U"); the Over/Under-only strings left them
    # namespaced. Whole-match / half totals are checked before the per-team one
    # so a leading "Alternate" is never read as a team.
    if low in ("total points over/under", "total points o/u",
               "alternate total points over/under", "alternate total points o/u"):
        return "nrl_total_points"
    if low in ("total tries over/under", "total tries o/u"):
        return "nrl_total_tries"
    if low in ("1st half total points over/under", "1st half total points"):
        return "nrl_first_half_total_points"
    if low in ("2nd half total points over/under", "2nd half total points"):
        return "nrl_second_half_total_points"
    # Per-(team, half) points ("1st Half {Team} Total Points"); the whole-half
    # totals are matched above so the team here is never empty.
    if low.startswith("1st half ") and low.endswith("total points"):
        return "nrl_team_first_half_total_points"
    if low.startswith("2nd half ") and low.endswith("total points"):
        return "nrl_team_second_half_total_points"
    if playup_footy_team_total_subject(name) is not None:
        return "nrl_team_total_tries" if "tries" in low else "nrl_team_total_points"
    if ("anytime" in low or "any time" in low) and "try" in low:
        return "nrl_player_tries"
    if "to score" in low and "tries" in low:
        return "nrl_player_tries"
    if low == "player points scored":
        return "nrl_player_points"
    # Coverage-sweep additions (display-only keys). Exact-string so the combo/
    # scoped siblings ("First Try Scorer Insurance", "First Try Scorer in Both
    # Halves", "First Try Scorer Canberra Raiders", "1st Half Winner / Total
    # Points Double") stay namespaced. "1st Half Winner"/"2nd Half Winner" are
    # the 3-way {home, away, Draw}; "1st Half Line" carries bare-team labels.
    if low == "first try scorer":
        return "nrl_first_tryscorer"
    if low == "last try scorer":
        return "nrl_last_tryscorer"
    if low == "1st half winner":
        return "nrl_first_half_result"
    if low == "2nd half winner":
        return "nrl_second_half_result"
    if low == "1st half line":
        return "nrl_first_half_line"
    # Deferred-category additions. "Winning Margin" (1-12/13+), "... II" (10pt)
    # and "... III" (5pt) cluster by band; "Winning Margin Exact" is the ladder.
    # "1st Half Winning Margin" is half-scoped and stays namespaced.
    if low == "half time/full time double":
        return "nrl_half_time_full_time"
    if low in ("winning margin", "winning margin ii", "winning margin iii"):
        return "nrl_margin"
    if low == "winning margin exact":
        return "nrl_margin_exact"
    return f"playup_only:{name}"


# CrownBet (sports.crownbet.bmapollo.com) names every market in one lowercase-ish
# `name` field with the line value spelled directly into it, one market per rung
# of a ladder ("set handicap -1.5", "Match Total Games 2way 23.5"); the outcome
# labels already carry the line too ("Carle, Maria Lourdes +1.5", "Over +23.5"),
# so nothing needs re-attaching -- bookies/crownbet.py passes them straight
# through. Verified by sweeping every market of all 92 open fixtures on the live
# tennis board (see docs/crownbet.txt): 9 distinct market shapes, and CrownBet
# ships NO whole-match Total Sets, NO per-set handicap and NO per-set correct
# score anywhere on that board, so those canonical keys never arise here --
# left out rather than guessed at a name that was never observed. If one appears
# later it namespaces on `crownbet_only:` and renders unpaired.
#
# The set number, where present, is a leading "set {n}" ("set 1 winner", "set 1
# total games 2way 8.5"), parsed by _CROWNBET_SET_RE and checked BEFORE the
# match-level prefixes -- otherwise "set 1 total games ..." would be swallowed by
# the whole-match "match total games" rule. The whole-match "set handicap ..."
# (the sets handicap, no set number) has no digit after "set" so it never
# reaches that regex and falls to its own prefix rule.
#
# "match total games odd/even" shares the "match total games" words with the
# whole-match Over/Under total but is a different proposition, so it is left
# namespaced and tested before the bare "match total games" prefix that would
# otherwise swallow it -- the same guard palmerbet/tradiebet apply to their
# Odd/Even siblings. "match correct score" (whole-match set scoreline, outcomes
# "Carle, Maria Lourdes 2-0") maps to match_set_betting: aligned for side-by-side
# display, not arb-verified (see is_verified_market).
_CROWNBET_SET_RE = re.compile(r"^set (\d+) (.+)$")


# MLB per-player props, one market per player per stat -- verified live
# 2026-07-23 across the 5 nearest fixtures: "player runs batted in {Player}"
# on every fixture, "player hits {Player}" occasionally (only one player,
# Tigers v Royals) -- no other per-player stat observed on this board, left
# unmapped rather than guessed. Each market's selections are a win-only "N+"
# ladder ("Player runs batted in - Michael Harris 1+ (Match)"); bookies/
# crownbet.py splits them into one PropLine per (player, threshold) -- see
# _CROWNBET_MLB_PLAYER_PROP_SELECTION_RE.
_CROWNBET_MLB_PLAYER_PROP_PREFIXES = {
    "player runs batted in ": "player_rbis",
    "player hits ": "player_hits",
}


def crownbet_align_key(market_name: str) -> str:
    # -- MLB -- verified live (Atlanta Braves v San Diego Padres and 4 other
    # fixtures): CrownBet's MLB board is spartan -- "head to head" (shared with
    # tennis, confirmed genuinely two-way for baseball too, no Draw), "handicap
    # +1.5"/"handicap -1.5" (game_run_line) and "total runs 7.5"/"total runs
    # 8.5" (game_total_runs), all already self-labelled (outcomes carry the
    # sign/O-U word AND the line themselves, e.g. "Atlanta Braves -1.5",
    # "Over +7.5") -- nothing needs re-attaching, same as this bookie's tennis
    # markets. No first-5-innings, per-team-total, NRFI or extra-innings market
    # exists on this board at all (a full sweep of all 5 live fixtures found
    # none) -- left unmapped rather than guessed at a shape never observed, per
    # the same discipline picklebet.py's MLB rollout applied. Neither new
    # prefix ("handicap ", "total runs") collides with tennis's own "set
    # handicap"/"match handicap games"/"match total games" prefixes below --
    # checked both directions.
    name = market_name.strip().lower()
    if name == "head to head":
        return "match_winner"
    if name.startswith("handicap "):  # MLB whole-game run line, "handicap +1.5"
        return "game_run_line"
    if name.startswith("total runs"):  # MLB whole-game total, "total runs 7.5"
        return "game_total_runs"
    for prefix, align_key in _CROWNBET_MLB_PLAYER_PROP_PREFIXES.items():
        if name.startswith(prefix):
            return align_key
    if name == "match correct score":  # "Carle, Maria Lourdes 2-0" -- whole-match set scoreline
        return "match_set_betting"
    if match := _CROWNBET_SET_RE.match(name):  # "set 1 winner", "set 2 total games 2way 8.5"
        set_n, remainder = match.group(1), match.group(2)
        if remainder.startswith("winner"):
            return f"set{set_n}_winner"
        if remainder.startswith("total games"):
            return f"set{set_n}_total_games"
        return f"crownbet_only:{market_name}"
    if name.startswith("match total games odd"):  # Odd/Even -- a different bet from the O/U total
        return f"crownbet_only:{market_name}"
    if name.startswith("match total games"):  # "Match Total Games 2way 23.5"
        return "match_total_games"
    if name.startswith("match handicap games"):  # "match handicap games 2way -2.5"
        return "match_games_handicap"
    if name.startswith("set handicap"):  # whole-match sets handicap, "set handicap -1.5"
        return "match_set_handicap"
    return f"crownbet_only:{market_name}"


# CrownBet's footy (AFL/NRL) markets can't share crownbet_align_key: its MLB
# branch maps a bare "handicap ..." market to game_run_line, but for AFL/NRL
# the same "handicap {N}" market is the points line (afl_line/nrl_line). So
# footy gets its own per-sport align functions, routed by sport in
# bookies/crownbet.py. Verified live 2026-07-24 (AFL Melbourne v Geelong Cats,
# NRL Newcastle Knights v Sydney Roosters). Market names arrive lowercased and
# line-suffixed ("total score 176.5", "handicap 7.5"); totals/handicap outcomes
# self-label (sign/O-U word + line, e.g. "Over +176.5", "Newcastle Knights
# +7.5"), and the leading "+" parses identically to the unsigned form under
# extract_point -- so nothing needs re-attaching, same as this bookie's other
# sports. Anything not hand-verified as a clean two-way stays namespaced.
#
# The moneyline market name differs by code (AFL "head to head", NRL "match
# winner"), both 2-way with no Draw. The one real collision guard: NRL also
# offers a 3-way "handicap 3-way {N}" (with a "Handicap Tie" leg) alongside the
# 2-way "handicap {N}" -- the "-way"/"way" token distinguishes them and is
# checked first so the 3-way never reaches nrl_line.
def crownbet_afl_align_key(market_name: str) -> str:
    name = market_name.strip().lower()
    if name == "head to head":
        return "match_winner"
    if name.startswith("total score"):  # whole-match total, "total score 176.5"
        return "afl_total_points"
    if name.startswith("handicap") and "way" not in name:  # points line, "handicap 7.5"
        return "afl_line"
    if name.startswith("player goals"):  # win-only anytime/N+ ladder, one market per player
        return "afl_player_goals"
    if name == "first goal scorer":  # whole-match first goalscorer (bare players)
        return "afl_first_goal"
    # Coarse margin cuts. Note the "25+ bands" market omits a Draw outcome (the
    # "40+ bands" one carries "Head To Head - Draw") -- harmless for display
    # (these keys are never arbed), the Draw row just stays blank for crownbet.
    if name == "match winning margin range 25+ bands":
        return "afl_margin_25"
    if name == "match winning margin range 40+ bands":
        return "afl_margin_40"
    return f"crownbet_only:{market_name}"


def crownbet_nrl_align_key(market_name: str) -> str:
    name = market_name.strip().lower()
    if name == "match winner":
        return "match_winner"
    if name.startswith("total points"):  # "total points 40.5"
        return "nrl_total_points"
    if name.startswith("total tries"):  # "total tries 5.5"
        return "nrl_total_tries"
    if name.startswith("handicap") and "way" not in name:  # 2-way points line
        return "nrl_line"
    # "match player try anytime" (threshold 1) and "match player tries 2+/3+"
    # -- all the whole-match anytime/N+ tryscorer ladders, split per player.
    if name.startswith("match player tr"):
        return "nrl_player_tries"
    # Coverage-sweep addition (display-only key). Exact so the team-scoped and
    # both-halves siblings ("first tryscorer - home team", "first tryscorer for
    # home team - both halves") stay namespaced. It's a single pick-one market
    # (all players as bare-name outcomes), NOT one of CROWNBET_FOOTY_PLAYER_PROP_
    # KEYS, so the client passes it through as one many-outcome PropLine (like
    # afl_first_goal) rather than splitting it per player.
    if name == "first tryscorer":
        return "nrl_first_tryscorer"
    if name == "half-time/full-time":
        return "nrl_half_time_full_time"
    # "match winning margin range N bands" -- all three band schemes cluster by
    # band. The one-sided "home/away team winning margin" N+ ladders start with
    # the team side instead and stay namespaced (different shape).
    if name.startswith("match winning margin range"):
        return "nrl_margin"
    return f"crownbet_only:{market_name}"


# CrownBet's footy player-prop keys, whose one market bundles many players'
# overlapping win-only thresholds (Anytime/2+/3+ aren't mutually exclusive, and
# different players are never related bets) -- bookies/crownbet.py splits each
# selection into its own single-outcome PropLine (see crownbet_footy_player_split).
CROWNBET_FOOTY_PLAYER_PROP_KEYS = frozenset({"afl_player_goals", "nrl_player_tries"})

_CROWNBET_FOOTY_TRY_PREFIX_RE = re.compile(r"^player tries\s*-\s*", re.IGNORECASE)
_CROWNBET_FOOTY_MATCH_SUFFIX_RE = re.compile(r"\s*\(match\)\s*$", re.IGNORECASE)
_CROWNBET_FOOTY_NPLUS_RE = re.compile(r"^(.*?)\s+(\d+)\+(?:\s+\w+)?$", re.IGNORECASE)
_CROWNBET_FOOTY_ANYTIME_RE = re.compile(r"^(.*?)\s+\(?(?:score\s+)?anytime\)?$", re.IGNORECASE)


def crownbet_footy_player_split(selection_name: str) -> tuple[str, int] | None:
    """(player, threshold) off a CrownBet footy player-prop SELECTION name, or
    None when it doesn't parse (dropped rather than guessed). Five live shapes
    across AFL goals and NRL tries, all reducing to a player and a win-only "N+"
    threshold (Anytime -> 1):
      "{Player} (Anytime)", "{Player} N+ Goals",
      "{Player} Anytime (Match)", "{Player} N+ (Match)",
      "Player tries - {Player} score anytime (Match)", "Player tries - {Player} N+ (Match)".
    The player is read off the SELECTION (the market name's casing differs, e.g.
    market "player goals Nathan O'Driscoll" vs selection "Nathan O'driscoll")."""
    text = _CROWNBET_FOOTY_TRY_PREFIX_RE.sub("", selection_name.strip())
    text = _CROWNBET_FOOTY_MATCH_SUFFIX_RE.sub("", text).strip()
    if match := _CROWNBET_FOOTY_NPLUS_RE.match(text):
        player, threshold = match.group(1).strip(), int(match.group(2))
        if player:
            return player, threshold
    if match := _CROWNBET_FOOTY_ANYTIME_RE.match(text):
        player = match.group(1).strip()
        if player:
            return player, 1
    return None


_GOLDENBET_SET_RE = re.compile(r"set\s*(\d+)", re.IGNORECASE)


def goldenbet_align_key(market_type: str, event_part: str) -> str:
    """Map a GoldenBet888 (BetCloud white-label) market to a canonical align
    key, from its BC_-prefixed `market_type` plus `market_info.event_part`
    ("Whole Match" / "Set 1" / ...). Mirrors crownbet_align_key -- GoldenBet is
    the same BetCloud stack, but its market shape lives in typed fields rather
    than one free-text name, so both inputs are read.

    HAR-DERIVED, NOT LIVE-VERIFIED. Unlike every other bookie's mapping here,
    this was read off a single captured board, never confirmed against a live
    feed -- the endpoint is unreachable by any HTTP client (Cloudflare Bot
    Management; see docs/goldenbet.txt). Now that the browser-extension
    transport (bookies/goldenbet.py) can carry real data, re-verify each key
    against what actually flows through before trusting an arb flagged on it.
    An unrecognised market falls back to a namespaced goldenbet_only:<type> key
    -- shown under its own label, never aligned or arbed against another book,
    the same deliberate asymmetry the module docstring describes."""
    mtype = (market_type or "").strip()
    part = (event_part or "").strip()
    set_match = _GOLDENBET_SET_RE.match(part)
    set_n = set_match.group(1) if set_match else None

    if mtype == "BC_Head_to_Head":
        if part.lower() in ("", "whole match", "match"):
            return "match_winner"
        if set_n:
            return f"set{set_n}_winner"
    if mtype == "BC_Set_Winner" and set_n:
        return f"set{set_n}_winner"
    if mtype == "BC_Handicap_TotalSets":
        return "match_set_handicap"
    if mtype == "BC_OverUnder_Sets":
        return "match_total_sets"
    if mtype == "BC_Handicap_Games":
        return "match_games_handicap"
    if mtype == "BC_OverUnder_Games":
        return "match_total_games"
    if mtype == "BC_OverUnder_Games_Set" and set_n:
        return f"set{set_n}_total_games"
    if mtype == "BC_Player_OverUnder_Games":
        return "player_games_won"
    if mtype == "BC_Player_OverUnder_Sets":
        return "player_sets_won"
    return f"goldenbet_only:{market_type or 'unknown'}"


# bet365 exposes each market as a named UI tab rather than a machine market
# type code (a per-tour "matchmarketscontentapi/upcomingmatches" call keyed
# by the tab's own G{id} coordinate -- see bookies/bet365.py and
# docs/bet365.txt sections 5-6 and 11-12). bookies/bet365.py only ever
# fetches the tabs verified live and listed here; anything else falls back
# to the standard namespaced key, same contract as every other bookie.
# "Total Sets" maps straight to match_total_sets like every other bookie's
# equivalent -- its "2 Sets"/"3 Sets" outcomes are translated to an
# Over/Under threshold by sets_count_threshold_labels in bookies/bet365.py
# itself, the same split responsibility betfair.py/ladbrokes.py/
# sportsbet.py use for their own set-count markets.
_BET365_TAB_MAP = {
    "To Win Match": "match_winner",
    "Set Betting": "match_set_betting",  # "Hugo Gaston 2-0" -- whole-match set scoreline
    "1st Set Winner": "set1_winner",
    "1st Set Total Games": "set1_total_games",
    "Total Sets": "match_total_sets",
    "Handicap - Games Won": "match_games_handicap",
    "Total Games": "match_total_games",
}


def bet365_align_key(tab_name: str) -> str:
    return _BET365_TAB_MAP.get(tab_name, f"bet365_only:{tab_name}")


# -- outcome-row building: one row per specific outcome ---------------------------


@dataclass(frozen=True)
class OutcomeRow:
    label: str  # e.g. "Sofia Costoulas -1.5", "Over 20.5", "Sofia Costoulas"
    cells: dict[str, str]  # bookie name -> formatted price, "" if not offered
    # bookie name -> that bookie's tradeable decimal odds (PropOutcome.executable_price,
    # falling back to .price), only present where the bookie offers this outcome.
    # This is what "best odds" highlighting compares on -- not the displayed
    # text, since Polymarket's headline number can be a non-tradeable midpoint.
    prices: dict[str, float]
    # bookie name -> size available at that bookie's `prices[bookie]` right
    # now (PropOutcome.available_size) -- only present for a bookie that
    # reports a known liquidity ceiling on this outcome (currently Betfair).
    # A bookie missing here has no known ceiling, not zero available. Read by
    # web/app.py::api_arb_plan to cap a stake plan at what's actually
    # fillable (see arb_plan.plan_from_legs' sizes_per_leg).
    sizes: dict[str, float]
    # bookie name -> (condition_id, token_id) for the order-book exchanges
    # whose per-outcome book/tape can be opened from this cell (see
    # PropOutcome.book_condition_id). Only present for a bookie that both
    # offers this outcome and exposes a live book -- i.e. Polymarket. Lets
    # the detail tab open the right market's viewer from a double-click.
    book_refs: dict[str, tuple[str, str]]
    # True if this outcome is one leg of a market where backing every leg
    # at its best cross-bookie price locks in a profit -- see the
    # line-membership clustering in build_outcome_rows for how legs are
    # paired up.
    arb: bool = False
    # Guaranteed profit as a fraction of stake if `arb` is True, reported at
    # the same colour tier `arb_tier` names -- so the number shown next to a
    # yellow/red row is the edge for that tier, not an all-books figure the
    # displayed colour contradicts. Red = the all-books pre-fee edge; yellow =
    # the edge across usable books before Polymarket's taker fee; green = that
    # usable edge net of the fee. None when not an arb. e.g. 0.023 = 2.3%.
    arb_edge: float | None = None
    # The colour tier this row's arb is shown at, matching the Overview
    # exactly (see arb.best_moneyline_arb, arb_scan.ArbCounts):
    #   "green"  arbs on books the user can bet with and survives Polymarket's
    #            taker fee -- genuinely takeable;
    #   "yellow" arbs on those books before the fee, but the fee erases it;
    #   "red"    an arb, but it needs an offshore book you can't bet on.
    # None when `arb` is False. `arb` stays True for every tier (a red arb is
    # still an arb) -- the tier only decides how the sheet colours it, the same
    # green/yellow/red split the Overview cell paints, so a market can no longer
    # read yellow in the grid yet paint green on the detail row it points at.
    arb_tier: str | None = None
    # Which arbing market this row is a leg of: every leg of one market
    # shares an id, and legs of two different markets never do. None when
    # `arb` is False. Only unique *within* one build_outcome_rows call --
    # it's derived from that call's own clustering, so ids from two
    # different categories say nothing about each other and must be
    # qualified by align_key before being compared or counted.
    #
    # Without this a caller can only see "this row arbs", never which rows
    # arb *together*, which makes it impossible to count the arbs in a
    # market or to re-price one against a restricted set of bookies.
    arb_market_id: int | None = None
    # This outcome's approximate fair-value decimal odds, and which tier
    # produced them (see arb.fair_market) -- the detail sheet's Fair column,
    # shown just left of Polymarket. Both None when the row's market isn't
    # one of the hand-verified two-way (or per-leg two-way) shapes
    # is_verified_market trusts, or when some leg of it has no price at all
    # to compute from (see build_outcome_rows' confirmed_markets).
    fair_price: float | None = None
    fair_source: str | None = None
    # bookie -> (headline price, executable price or None) -- the mid/exec pair
    # an exchange's spread is judged from (see ev.py). Same membership as
    # `prices`.
    quotes: dict[str, tuple[float, float | None]] = field(default_factory=dict)
    # The canonical team code this row is about (US leagues only, see
    # us_teams), its signed line / total, and its Over/Under marker -- the
    # identity ev.py pairs complementary rows on.
    team: str | None = None
    point: float | None = None
    marker: str | None = None
    # The representative outcome's normalised subject name ("derrick henry"
    # for "Derrick Henry Over 69.5", "" for a bare "Over 44.5") -- what ev.py
    # pairs a player prop's Over row with its Under row on.
    subject: str = ""
    # bookie -> PropOutcome.via, only where set (4codds' quoting book).
    vias: dict[str, str] = field(default_factory=dict)
    # bookie -> PropOutcome.via_books, only where set (bestbook's every book).
    via_books: dict[str, tuple] = field(default_factory=dict)
    # bookie -> {"l": PropOutcome.levels, "max": PropOutcome.max_stake}, only
    # where the book reported either (ev.row_depth turns it into dollars).
    depth: dict[str, dict] = field(default_factory=dict)


def _own_selection_classes(tagged: list[dict], indices: list[int], uf: UnionFind[int]) -> list[list[int]]:
    """One bookie's outcomes in one (marker, point) bucket, grouped into its
    distinct selections -- and unioned, since they are the same bet.

    A bookie routinely quotes the same selection on more than one of its own
    lines in a category: an alternative-handicap ladder re-offers "Gonzalo
    Villanueva +1.5" alongside the main line, and a doubles Set Betting board
    repeats "Dietrich/Huesler 2-1" across several markets. Those repeats are
    not competing candidates, and letting them count as such made the
    cross-bookie uniqueness test below reject the pairing outright -- it saw
    two candidates and refused, dropping 26 genuine Set Betting pairings and 4
    Set Handicap ones in a live sweep.

    Grouping here demands the subject names be *identical*, not merely a name
    match, which is the whole difference between a repeat and two players. A
    bookie re-offering its own selection spells it the same way every time, so
    exact equality costs nothing real; whereas the permissive comparison used
    across bookies would fold one player into the other inside a single
    bookie's own board. Betfair truncates runner names, so on a Daniel Merida
    Aguilar v Taro Daniel fixture its games-handicap ladder carries both
    "Daniel Merida +0.5" and a bare "Daniel +0.5" (Taro Daniel, off the
    opposite rung) -- two different players that `names_match` calls the same
    person, and that merging collapsed 40 of Betfair's outcomes into 23 rows.

    Two outcomes of the SAME line are never merged regardless: one line is one
    bookie's own market, so its legs are different bets by definition.
    """
    classes: list[list[int]] = []
    for i in indices:
        for members in classes:
            if tagged[i]["line_id"] != tagged[members[0]]["line_id"] and (
                tagged[i]["subject_name"] == tagged[members[0]]["subject_name"]
            ):
                uf.union(i, members[0])
                members.append(i)
                break
        else:
            classes.append([i])
    return classes


def _unique_subject_pairs(
    tagged: list[dict], classes_a: list[list[int]], classes_b: list[list[int]]
) -> list[tuple[int, int]]:
    """Selections of two bookies, within one (marker, point) bucket, paired by
    subject -- but only where each is the *other's sole* candidate.

    Same mutual-uniqueness rule matching.py applies to fixtures, and it is
    here for the same reason: name comparison is deliberately permissive, so
    the only safe response to an ambiguous name is to refuse rather than pick.

    A name that is a subset of BOTH players is the case that forces this.
    Polymarket labels set-winner outcomes with a bare surname and Betfair
    truncates its runners, so a match between "Daniel Merida Aguilar" and
    "Taro Daniel" produces the outcome label "Daniel" -- which legitimately
    matches both players. The old rule unioned it with each in turn, and
    union-find then collapsed every bookie's two outcomes into ONE row:
    the sheet showed a single row carrying one arbitrary price per bookie and
    dropped the other player's row entirely (verified live across that
    fixture's Match Winner, 1st/2nd Set Winner, Set Betting and Set Correct
    Score). Refusing the ambiguous pair leaves "Daniel" as its own unmatched
    row -- visibly unpaired, which is the honest answer and the same trade
    this codebase makes everywhere else: an unpaired outcome costs one price
    comparison, a wrongly paired one shows a price for a bet nobody placed.

    Pairs are only ever formed *across* two bookies. Two outcomes of one
    bookie's own market are, by that bookie's own definition, different bets
    and must never land in the same row.
    """
    candidates = [
        (a, b)
        for a, members_a in enumerate(classes_a)
        for b, members_b in enumerate(classes_b)
        if _subjects_match(tagged[members_a[0]], tagged[members_b[0]])
    ]
    # Plain dict counting rather than collections.Counter: this runs once per
    # bookie *pair* per (marker, point) bucket, so it's called hundreds of
    # times per match, almost always over just one or two candidates. Counter's
    # per-construction overhead (abc/isinstance checks, _count_elements) dwarfs
    # the actual counting at that size and was ~a quarter of the whole count
    # sweep's runtime in profiling; get()-counting is identical in result.
    count_a: dict[int, int] = {}
    count_b: dict[int, int] = {}
    for a, b in candidates:
        count_a[a] = count_a.get(a, 0) + 1
        count_b[b] = count_b.get(b, 0) + 1
    return [
        (classes_a[a][0], classes_b[b][0])
        for a, b in candidates
        if count_a[a] == 1 and count_b[b] == 1
    ]


_NON_TEAM_SUBJECTS = frozenset({"tie", "neither"})


def _subjects_match(a: dict, b: dict) -> bool:
    """Whether two outcomes in the same (marker, point) bucket are about the
    same subject. Outcomes naming nobody ("Over 20.5") share a subject by
    definition -- the line value already identifies the bet."""
    if not a["subject_name"] and not b["subject_name"]:
        return True
    if a.get("team_sport") or b.get("team_sport"):
        # US league: both must resolve to the same canonical team. An
        # unresolved team name pairs with nothing (unpaired beats mispaired).
        # The one non-team leg a team-keyed US market carries -- a three-way's
        # "Tie", a race-to / tri-bet's "Neither" (us_player_props spells every
        # book's Draw/Tie/Neither/"Any Other Result" one of these) -- pairs by
        # its exact word.
        if a["subject_name"] in _NON_TEAM_SUBJECTS or b["subject_name"] in _NON_TEAM_SUBJECTS:
            return a["subject_name"] == b["subject_name"]
        return a.get("team") is not None and a.get("team") == b.get("team")
    return names_match(a["subject_name"], b["subject_name"])


def has_any_real_book(lines_by_bookie: dict[str, list[PropLine]]) -> bool:
    """Whether anything in this category is backed by real orders.

    False means every price in it came from an empty order book -- in
    practice a category only Polymarket "offers", via the zero-liquidity
    placeholder markets its Gamma API reports as active and its own site
    hides (see PropOutcome.has_book). Rendering those produces whole
    categories of greyed 1@99 rows for markets nobody is actually making,
    so callers drop the category outright.

    Every non-exchange bookie leaves has_book at its True default, so a
    category any other bookie prices at all is always kept -- Polymarket's
    greyed cell then still shows alongside them, which is informative: it
    says the exchange lists this market but nobody's quoting it."""
    return any(
        outcome.has_book
        for lines in lines_by_bookie.values()
        for line in lines
        for outcome in line.outcomes
    )


def format_price_number(bookie: str, price: float, as_percentage: bool = False) -> str:
    """A bare decimal price -> the app's standard display string (decimal
    with its implied percentage in brackets, or the reverse) -- the core of
    _format_price, usable wherever there's no PropOutcome to hang the
    display/display_percent overrides off (e.g. arb_plan's per-bookie price
    list, which only has raw floats)."""
    # Pinnacle quotes to 3dp natively; every other bookie's native
    # precision is 2dp -- keep each at the precision it actually offers
    # rather than rounding Pinnacle down to match the rest.
    decimal = f"{price:.3f}" if bookie == "pinnacle" else f"{price:.2f}"
    percent = f"{implied_probability(price) * 100:.1f}%"
    return f"{percent} ({decimal})" if as_percentage else f"{decimal} ({percent})"


def _format_price(outcome: PropOutcome, as_percentage: bool, bookie: str) -> str:
    if as_percentage:
        # display/display_percent overrides (e.g. Polymarket's bid@offer
        # fallback) already carry their own bracketed detail -- leave those
        # untouched rather than stacking another bracket on top.
        if outcome.display_percent is not None:
            return outcome.display_percent
        return format_price_number(bookie, outcome.price, True)
    if outcome.display is not None:
        return outcome.display
    return format_price_number(bookie, outcome.price, False)


def _arb_tier_and_edge(
    price_dicts: list[dict[str, float]],
    sport: str | None = None,
) -> tuple[str | None, float | None]:
    """The colour tier and reported edge for a market whose legs price at
    `price_dicts` (one {bookie: executable decimal odds} per leg), computed the
    same way the Overview tiers a moneyline arb (arb.best_moneyline_arb):

      green  arbs across USABLE_BOOKIES and still arbs once Polymarket's taker
             fee and Betfair's per-`sport` commission are netted out --
             reported edge is that after-fee edge;
      yellow arbs across USABLE_BOOKIES pre-fee, but the fee/commission erases
             it -- reported edge is the pre-fee usable edge (positive, like the
             Overview's yellow cell, which also quotes the pre-fee number);
      red    doesn't arb on usable books at all but does across every book --
             reported edge is that all-books pre-fee edge;
      None   doesn't arb anywhere.

    The tiers nest (usable is a subset of all books, and the fee only worsens a
    price), so a non-None tier means an all-books arb exists -- i.e. exactly the
    old `arb` condition, which is why folding this in doesn't change which rows
    flag as arbs, only how they're coloured and which edge they cite."""
    usable = [{b: p for b, p in d.items() if b in USABLE_BOOKIES} for d in price_dicts]
    edge_fee = arb_edge(usable, after_fees=True, sport=sport)
    if edge_fee is not None:
        return "green", edge_fee
    edge_pre = arb_edge(usable)
    if edge_pre is not None:
        return "yellow", edge_pre
    edge_all = arb_edge(price_dicts)
    if edge_all is not None:
        return "red", edge_all
    return None, None


@lru_cache(maxsize=1 << 18)
def _label_tag(eff_label: str, sport: str | None, team_sport: bool) -> tuple:
    """(subject tokens, subject name, O/U marker, point, team code) of one
    outcome label -- a pure function of the label (and sport / whether the
    market is team-keyed), so cached: it was every outcome's tagging cost on
    every EV pass (~100k outcomes a pass, 2026-11-06).

    _subject_tokens is derived from _subject_name (see its body), so the name
    is computed once and split here. US leagues: a named subject is a team,
    resolved to its canonical code (us_teams) so "Pelicans -2.5", "New Orleans
    Pelicans -2.5" and "NO Pelicans -2.5" are one row, and Kalshi's "Los
    Angeles C" can never cluster with the Lakers."""
    subject_name = _subject_name(eff_label)
    team = (
        us_teams.resolve(sport, _team_subject_raw(eff_label))
        if team_sport and subject_name and subject_name not in _NON_TEAM_SUBJECTS else None
    )
    if team is not None:
        subject_name = us_teams.full_name(sport, team).lower()
    return (frozenset(subject_name.replace("/", " ").split()), subject_name,
            _ou_marker(eff_label), extract_point(eff_label), team)


def _cluster(tagged: list[dict]) -> tuple[int, ...]:
    """build_outcome_rows' clustering: each tagged outcome's group root
    (an index into `tagged`). Reads only each tag's bookie, subject_name,
    marker, point, line_id (which outcomes share a line), team and
    team_sport -- the structural key _cluster_roots caches on."""
    # No need to pre-register every node: UnionFind.find auto-creates a node as
    # its own root on first touch, and the group-assembly pass below find()s
    # every index regardless, so an outcome that never clusters still lands in
    # its own group. Pre-seeding it here was a third find() per outcome for no
    # effect on the result.
    uf: UnionFind[int] = UnionFind()
    # Two outcomes can only cluster if they share the *exact* (marker, point)
    # -- that equality is a hard gate on every pair below. Bucket by it first
    # so the remaining O(k^2) name comparison runs only within a bucket (the
    # handful of same-line outcomes across bookies) instead of over every pair
    # in a long handicap/total ladder, which for a deep ladder is the dominant
    # cost of rebuilding the detail sheet. Pairs in different buckets differ in
    # (marker, point) and were never candidates.
    #
    # Within a bucket, clustering is a two-step: collapse each bookie's own
    # repeats of a selection, then pair selections ACROSS bookies, accepting
    # only mutually-unique matches. Both steps exist because a permissive name
    # comparison, applied as a plain all-pairs union, merged two different
    # players whenever one bookie's label was a subset of both -- see
    # _own_selection_classes and _unique_subject_pairs for the live cases.
    buckets: dict[tuple[str | None, float | None], list[int]] = {}
    for i, tag in enumerate(tagged):
        buckets.setdefault((tag["marker"], tag["point"]), []).append(i)
    for indices in buckets.values():
        by_bookie: dict[str, list[int]] = {}
        for i in indices:
            by_bookie.setdefault(tagged[i]["bookie"], []).append(i)
        # One class per bookie per distinct selection first (see
        # _own_selection_classes), so the cross-bookie uniqueness test below
        # counts selections rather than however many ladder rungs a bookie
        # happened to repeat one on.
        classes: dict[str, list[list[int]]] = {
            bookie: _own_selection_classes(tagged, idxs, uf) for bookie, idxs in by_bookie.items()
        }
        for bookie_a, bookie_b in combinations(classes, 2):
            for i, j in _unique_subject_pairs(tagged, classes[bookie_a], classes[bookie_b]):
                uf.union(i, j)
    return tuple(uf.find(i) for i in range(len(tagged)))


# _cluster's results on the market's STRUCTURE (who quotes which label on
# which of their lines), not its prices. Prices churn every cycle on the
# streaming books while the structure almost never does, and the
# cross-bookie subject pairing is O(selections^2) per bookie pair per bucket
# -- 2.4M _subjects_match calls, 71% of an NFL EV pass (2026-11-06). The key
# holds every field _cluster reads (line_id as its first-seen ordinal, which
# keeps exactly the shares-a-line pattern), so a hit returns precisely what
# _cluster would compute.
_CLUSTER_CACHE: "OrderedDict[tuple, tuple[int, ...]]" = OrderedDict()
_CLUSTER_CACHE_MAX = 20000
_CLUSTER_LOCK = threading.Lock()


def _cluster_roots(tagged: list[dict]) -> tuple[int, ...]:
    line_ord: dict[int, int] = {}
    key = tuple(
        (t["bookie"], t["subject_name"], t["marker"], t["point"],
         line_ord.setdefault(t["line_id"], len(line_ord)), t.get("team"), t.get("team_sport"))
        for t in tagged
    )
    with _CLUSTER_LOCK:
        hit = _CLUSTER_CACHE.get(key)
        if hit is not None:
            _CLUSTER_CACHE.move_to_end(key)
            return hit
    roots = _cluster(tagged)
    with _CLUSTER_LOCK:
        _CLUSTER_CACHE[key] = roots
        while len(_CLUSTER_CACHE) > _CLUSTER_CACHE_MAX:
            _CLUSTER_CACHE.popitem(last=False)
    return roots


def build_outcome_rows(
    lines_by_bookie: dict[str, list[PropLine]],
    bookie_order: list[str],
    align_key: str,
    as_percentage: bool = False,
    format_cells: bool = True,
    removed_cells: frozenset[tuple[str, str]] | None = None,
    canonical_subjects: list[str] | None = None,
    sport: str | None = None,
) -> list[OutcomeRow]:
    """Flatten every bookie's lines in one category into individual
    outcomes, then cluster outcomes that represent the same specific bet
    across bookies into one row each.

    `canonical_subjects` (the match's moneyline side names -- see
    canonical_subject_names) renames each handicap/total row's subject onto the
    one canonical spelling it uniquely matches, so every market spells a side
    the same way the Overview and the moneyline do. It changes only the
    displayed `label`; clustering, prices and arb math are untouched. It must be
    passed identically wherever removed_cells is (the sheet render AND the swept
    count), because the rewritten label is the row identity removed_cells is
    matched against -- see the note on removed_cells below. None (the default,
    used by the label-free count path) leaves each row with its representative
    bookie's own spelling.

    `removed_cells` is a set of (row_label, bookie) the user has dismissed on
    the detail sheet (double-clicking a stale price they judge has moved --
    see web/datastore.py's _removed_cells). A dismissed cell is dropped from
    the row's `prices` *and* its displayed text before any arb math runs, so
    both the sheet and the arb count stop trusting that price. The identity is
    the same (row label, bookie) the sheet renders and posts back: matched here
    against each group's own representative label, which is exactly that row
    label. Default None = nothing dismissed (every existing caller unchanged).

    `format_cells=False` skips building each row's displayed price strings
    (`cells` stays empty) -- for the swept arb counter (arb_scan.count_and_describe),
    which reads `prices`/`arb_market_id` and never the formatted text. The
    clustering and arb math are identical either way, so the count still comes
    from this one code path and can't drift from the sheet; only the per-cell
    string formatting (`_format_price`, ~a third of the per-outcome cost on a
    full-board sweep) is elided. The detail tab keeps the default and renders
    cells as before.

    `sport` selects Betfair's commission rate when tiering each row's arb (see
    _arb_tier_and_edge / arb.after_fee_price). It only affects the green/yellow
    split and the reported edge, never which rows flag as arbs, so the count
    paths (which recompute the edge from `prices` themselves) can leave it None;
    pass it on the display path so the sheet's colours net Betfair correctly.

    `align_key` gates arb detection via `is_verified_market` -- see that
    function for why an unrecognised market's outcomes can't be trusted to
    be mutually exclusive and exhaustive just because a bookie happened to
    price exactly two of them.

    Two outcomes cluster together if they have the same Over/Under marker
    (or lack of one), the same signed line value (or both lack a line --
    moneyline), and the same subject (the named player, if any -- resolved
    by text_normalize.names_match, so a compound surname on one bookie still
    matches a shorter form on another, exactly as the match-level matcher
    does it). A signed line value on its own already disambiguates a
    handicap's two outcomes (-1.5 vs +1.5), so subject-matching only has
    real work to do for per-player markets like Player Games Won, where two
    different players can otherwise share the same (marker, point).

    Subject matching is deliberately permissive, so -- again as in
    matching.py -- a pairing is only accepted when the two outcomes are each
    other's *sole* candidate. An outcome whose name genuinely fits both
    players is left unpaired rather than assigned to one of them.
    """
    removed_cells = removed_cells or frozenset()
    tagged = []
    # Team resolution only on the verified team-keyed markets; player props,
    # bands etc. keep the generic name comparison (their subjects aren't teams).
    team_sport = sport in us_teams.TEAM_SPORTS and (
        align_key == _MONEYLINE_ALIGN_KEY
        or align_key in (f"{sport}_line", f"{sport}_total_points")
        or align_key in {f"{sport}_{suffix}" for suffix in US_TEAM_SUBJECT_SUFFIXES}
        or (sport in FOOTBALL_SPORTS and align_key in {f"{sport}_{suffix}" for suffix in NFL_GAME_TEAM_SUFFIXES})
        or (sport in BASKETBALL_SPORTS and align_key in {f"{sport}_{suffix}" for suffix in BASKETBALL_GAME_TEAM_SUFFIXES})
    )
    is_afl_margin = align_key in _AFL_MARGIN_KEYS
    # NFL/NCAAF winning margins and HT/FT ride the NRL machinery unchanged: the
    # same "{team} {band}" canonicalisation with a band-encoded point, and the
    # same ordered "{HT} / {FT}" pair against the match's two sides.
    is_nrl_margin = align_key in _NRL_MARGIN_KEYS or align_key in _FOOTBALL_MARGIN_KEYS
    is_htft = align_key == "nrl_half_time_full_time" or align_key in _FOOTBALL_HTFT_KEYS
    for bookie in bookie_order:
        for line in lines_by_bookie.get(bookie, []):
            for outcome in line.outcomes:
                # Half-Time/Full-Time is an ORDERED pair of results ("HT / FT"),
                # so it can't ride the token-frozenset clustering the way a
                # single-subject outcome does -- "A/B" and "B/A" share the same
                # tokens. Normalise it to "{HT} / {FT}" and give each of the nine
                # combos its own synthetic point (home=0/Draw=1/away=2, HT*3+FT)
                # so the (marker, point) bucket keeps the ordered pairs distinct
                # while identical pairs across books still cluster. An
                # unparseable label (or no canonical sides to resolve against)
                # falls back to the normal single-subject path -- it just won't
                # cluster cross-book, never wrong.
                if is_htft:
                    eff_label, order_idx = normalize_nrl_htft_label(
                        outcome.label, canonical_subjects or []
                    )
                    if order_idx is not None:
                        tagged.append(
                            {
                                "bookie": bookie,
                                "subject": frozenset({"htft"}),
                                "subject_name": "htft",
                                "marker": None,
                                "point": float(order_idx),
                                "outcome": outcome,
                                "label": eff_label,
                                "line_id": id(line),
                            }
                        )
                        continue
                # Winning-margin bands cluster on a canonicalised label ("{team}
                # {band}") so each book's own phrasing lines up; every other
                # market uses the outcome's own label verbatim. `eff_label` is
                # that clustering-and-display label, stored so the row shows it.
                # NRL margins additionally take a band-encoded point + team
                # subject (see _nrl_margin_subject_point) so "1-12" never merges
                # with "7-12"; AFL margins are one-key-per-partition so their
                # bands already have distinct trailing numbers and use the
                # generic path.
                if is_nrl_margin:
                    eff_label = normalize_nrl_margin_label(outcome.label)
                    subject_name, margin_point = _nrl_margin_subject_point(eff_label)
                    tagged.append(
                        {
                            "bookie": bookie,
                            "subject": frozenset(subject_name.replace("/", " ").split()),
                            "subject_name": subject_name,
                            "marker": None,
                            "point": margin_point,
                            "outcome": outcome,
                            "label": eff_label,
                            "line_id": id(line),
                        }
                    )
                    continue
                elif is_afl_margin:
                    eff_label = normalize_afl_margin_label(outcome.label)
                else:
                    eff_label = outcome.label
                subject, subject_name, marker, point, team = _label_tag(eff_label, sport, team_sport)
                tagged.append(
                    {
                        "bookie": bookie,
                        "subject": subject,
                        "subject_name": subject_name,
                        "marker": marker,
                        "point": point,
                        "outcome": outcome,
                        "label": eff_label,
                        "line_id": id(line),
                        "team": team,
                        "team_sport": team_sport,
                    }
                )

    # The clustering (see _cluster) depends only on the outcomes' structure,
    # never on prices: cached on it (_cluster_roots).
    roots = _cluster_roots(tagged)

    groups: dict[int, list[dict]] = {}
    for i, tag in enumerate(tagged):
        groups.setdefault(roots[i], []).append(tag)

    # A group's uf-root is just the index one of its tags happened to land on
    # in *this* call's freshly-rebuilt `tagged` list -- it carries no meaning
    # across calls. A live refetch parses brand-new PropOutcome objects, and
    # if a bookie's API hands them back in even a slightly different order
    # (or a category momentarily drops a bookie's line), the same real-world
    # group can land on a different root next time. arb_market_id (below)
    # has to survive exactly that gap -- /api/arb_plan re-derives it a few
    # seconds after the sheet rendered it, from a fresh merge_detail_props
    # read, and needs to land on the same id for the same market or the
    # lookup 404s as "moved off" even though nothing priced actually moved.
    # So key each group by what it *is* (marker/point/subject of its
    # bookie_order[0]-priority representative -- the same convention `rep`
    # uses below for the row's own label) rather than where it landed.
    def _group_identity(group: list[dict]) -> tuple:
        rep = next((t for t in group if t["bookie"] == bookie_order[0]), group[0])
        return (rep["marker"], rep["point"], rep["subject_name"])

    group_identity: dict[int, tuple] = {root: _group_identity(g) for root, g in groups.items()}

    # A set of outcome-groups only counts as one mutually-exclusive,
    # exhaustive market if some single bookie's own PropLine bundled
    # exactly that set of outcomes as one bet -- that bookie's own market
    # definition is the only thing that can vouch for "these outcomes
    # cover every possible result and no more." That vouching is only
    # trustworthy for the hand-verified market types in is_verified_market
    # -- an unrecognised market's two priced selections can look exactly
    # like a moneyline's two complementary outcomes to this clustering
    # (one PropLine, one selection per player, no line/point) while
    # actually leaving a real chunk of the outcome space uncovered by
    # either selection (see is_verified_market's docstring). For anything
    # not on that verified list, no candidate market is ever formed, so no
    # row from it can end up flagged as an arb no matter how the raw price
    # math on its selections happens to work out.
    #
    # Deliberately NOT a transitive union-find over shared line membership:
    # if line L1 bundles {A, B} and a separate line L2 bundles {B, C}, that
    # does not make {A, B, C} one market, let alone establish that A and C
    # are complementary -- B might be a mid-ladder threshold that happens
    # to appear on both lines while A and C never appear together on any
    # single bookie's own line. Each candidate market is therefore exactly
    # one line's own leg set.
    #
    # If two lines disagree about what some outcome-group's complement is
    # (group_root maps to two different candidate markets below), neither
    # of those candidate markets can be trusted -- not just for that one
    # group, but for *every* group in either set, since the disagreement
    # means we can no longer vouch that either set is truly exhaustive.
    # `confirmed_markets` below drops both sets entirely rather than
    # letting the unaffected-looking leg of either one still arb.
    line_leg_sets: dict[int, set[int]] = {}
    for i, tag in enumerate(tagged):
        line_leg_sets.setdefault(tag["line_id"], set()).add(roots[i])

    candidate_markets = (
        {frozenset(legs) for legs in line_leg_sets.values() if len(legs) >= 2}
        if is_verified_market(align_key)
        else set()
    )

    market_by_group: dict[int, frozenset[int] | None] = {}
    for market in candidate_markets:
        for group_root in market:
            if group_root not in market_by_group:
                market_by_group[group_root] = market
            elif market_by_group[group_root] != market:
                market_by_group[group_root] = None  # bookies disagree on this outcome's complement

    confirmed_markets = {
        market for market in candidate_markets if all(market_by_group.get(g) == market for g in market)
    }

    # A category "ladders" per subject (e.g. Player Games Won: two players,
    # each with several point values) when more than one subject shows up
    # with more than one distinct (point, marker) -- group those rows by
    # subject first so one player's ladder isn't interleaved with another's.
    subject_variety: dict[str, set] = {}
    for group in groups.values():
        rep = group[0]
        subject_label = " ".join(sorted(rep["subject"]))
        if subject_label:
            subject_variety.setdefault(subject_label, set()).add((rep["point"], rep["marker"]))
    ladder_style = len(subject_variety) > 1 and any(len(v) > 1 for v in subject_variety.values())

    is_handicap = _is_handicap_key(align_key)
    is_total = _is_total_key(align_key)
    canonical_subjects = canonical_subjects or []
    rows = []
    group_prices: dict[int, dict[str, float]] = {}
    # bookie -> (mid price, executable price) per group, the fuller shape
    # arb.fair_market needs (the plain executable-or-mid scalar in
    # group_prices loses the midpoint once an executable price exists, which
    # fair_market needs separately to judge an exchange's spread).
    group_full_prices: dict[int, dict[str, tuple[float, float | None]]] = {}
    for root, group in groups.items():
        rep = next((t for t in group if t["bookie"] == bookie_order[0]), group[0])
        subject_label = " ".join(sorted(rep["subject"]))
        point = rep["point"] if rep["point"] is not None else 0.0
        marker = rep["marker"] or ""
        row_label = rep["label"]
        if is_handicap:
            # Pair the two complementary sides of each line (Team A -1.5 sits
            # next to Team B +1.5) and order the lines by magnitude, biggest
            # first. The subject deliberately drops OUT of the primary sort --
            # the opposite of the ladder_style grouping below -- so the two
            # sides stay adjacent instead of splitting into two separate
            # per-side ladders once alternate lines exist. Within one magnitude
            # the raw (signed) point orders the give-points side (-X) before the
            # receive side (+X); marker/subject only break genuine ties.
            sort_key = (-abs(point), point, marker, subject_label)
            canon = (
                us_teams.full_name(sport, rep["team"]) if rep.get("team")
                else _canonical_subject(rep["subject_name"], canonical_subjects)
            )
            if canon is not None:
                row_label = f"{canon} {_line_value_str(point, signed=True)}"
            else:
                row_label = _canonical_line_label(row_label, point, signed=True)
        elif is_total:
            # Over/Under of the same line kept adjacent (over sorts before
            # under), lines ordered biggest first. Grouped by subject first so a
            # per-team total (a team's Over/Under) isn't interleaved with the
            # other team's; a whole-game total has an empty subject, so the one
            # group just orders by line descending.
            sort_key = (subject_label, -point, marker)
            # A US team total names its team canonically ("Jacksonville
            # Jaguars Over 26.5" whether the representative book said "JAX
            # Jaguars" or "Jaguars"), same as the spread rows above.
            canon = (
                us_teams.full_name(sport, rep["team"]) if rep.get("team")
                else _canonical_subject(rep["subject_name"], canonical_subjects)
            )
            if canon is not None and marker:  # a per-team total: "Yankees Over 4.5"
                row_label = f"{canon} {marker.capitalize()} {_line_value_str(point, signed=False)}"
            else:  # whole-game total (no subject) -- just normalise the number
                row_label = _canonical_line_label(row_label, point, signed=False)
        elif rep.get("team") and rep["point"] is None and not marker:
            # US-league moneyline: one canonical full team name whatever the
            # representative book calls it ("Spurs", "San Antonio").
            sort_key = (point, marker, subject_label)
            row_label = us_teams.full_name(sport, rep["team"])
        elif ladder_style:
            sort_key = (subject_label, point, marker)
        else:
            sort_key = (point, marker, subject_label)
        cells = {bookie: "" for bookie in bookie_order}
        prices: dict[str, float] = {}
        full_prices: dict[str, tuple[float, float | None]] = {}
        book_refs: dict[str, tuple[str, str]] = {}
        sizes: dict[str, float] = {}
        vias: dict[str, str] = {}
        via_books: dict[str, tuple] = {}
        depth: dict[str, dict] = {}
        for tag in group:
            # A cell the user dismissed on the sheet leaves no price and no
            # displayed text, so it drops out of the best-odds pick, the arb
            # math below, and the rendered row alike -- keyed on this group's
            # own representative label, the same (row_label, bookie) the sheet
            # posted back.
            if (row_label, tag["bookie"]) in removed_cells:
                continue
            outcome = tag["outcome"]
            if format_cells:
                cells[tag["bookie"]] = _format_price(outcome, as_percentage, tag["bookie"])
            prices[tag["bookie"]] = (
                outcome.executable_price if outcome.executable_price is not None else outcome.price
            )
            full_prices[tag["bookie"]] = (outcome.price, outcome.executable_price)
            if outcome.book_condition_id is not None and outcome.book_token_id is not None:
                book_refs[tag["bookie"]] = (outcome.book_condition_id, outcome.book_token_id)
            if outcome.available_size is not None:
                sizes[tag["bookie"]] = outcome.available_size
            if outcome.via:
                vias[tag["bookie"]] = outcome.via
            if outcome.via_books:
                via_books[tag["bookie"]] = outcome.via_books
            if outcome.levels or outcome.max_stake is not None:
                depth[tag["bookie"]] = {"l": outcome.levels, "max": outcome.max_stake}
        group_prices[root] = prices
        group_full_prices[root] = full_prices
        rows.append((sort_key, row_label, cells, prices, book_refs, sizes, root, full_prices, rep, vias, depth, via_books))

    # Materialised once per market so the same leg order can be zipped back
    # against both the arb tier/edge and the fair-value results below --
    # iterating the same frozenset object twice in one process yields the
    # same order each time, but two different comprehensions each looping
    # `for g in market` would otherwise have no guaranteed relationship to
    # each other's position-by-position result.
    market_order: dict[frozenset, list[int]] = {market: list(market) for market in confirmed_markets}
    tier_edge_by_market = {
        market: _arb_tier_and_edge([group_prices[g] for g in order], sport)
        for market, order in market_order.items()
    }
    fair_by_market = {
        market: fair_market([group_full_prices[g] for g in order])
        for market, order in market_order.items()
    }
    tier_by_group: dict[int, str | None] = {}
    edge_by_group: dict[int, float | None] = {}
    fair_by_group: dict[int, FairLeg | None] = {}
    # Identifies the market each arbing leg belongs to (see
    # OutcomeRow.arb_market_id). Hashed off each leg's content identity
    # (group_identity above), not the uf roots themselves -- confirmed_markets
    # are disjoint over their legs (a group whose complement two lines
    # disagreed on was dropped from both by market_by_group above), and
    # distinct real bet-selections always have distinct (marker, point,
    # subject_name) within one align_key's clustering, so this stays unique
    # per market the same way min(root) was, but -- unlike a root -- it comes
    # out the same across two separate build_outcome_rows calls for the same
    # market, which is what lets /api/arb_plan re-find "the market that was
    # open" a refresh cycle later.
    #
    # Masked into JS's safe-integer range (2**53 - 1): this id round-trips
    # through JSON to the browser and back on every /api/arb_plan poll (see
    # arb_modal.js), and a raw 64-bit Python hash() overflows what a JS
    # `Number` can hold exactly -- it gets silently rounded in transit, so
    # the id the client sends back on the next poll almost never matches
    # what the server computes, and every plan request 404s as "moved off"
    # (caught live: happened on literally every poll, not just an occasional
    # one -- see conversation history).
    market_id_by_group: dict[int, int] = {}
    for market, (tier, edge) in tier_edge_by_market.items():
        for group_root in market:
            tier_by_group[group_root] = tier
            edge_by_group[group_root] = edge
            if tier is not None:  # non-None tier == an all-books arb exists (old `arb` gate)
                market_id_by_group[group_root] = (
                    hash(frozenset(group_identity[g] for g in market)) & 0x1FFFFFFFFFFFFF
                )
    for market, order in market_order.items():
        for group_root, fair_leg in zip(order, fair_by_market[market]):
            fair_by_group[group_root] = fair_leg

    rows.sort(key=lambda r: r[0])
    return [
        OutcomeRow(
            label=label,
            cells=cells,
            prices=prices,
            book_refs=book_refs,
            sizes=sizes,
            arb=tier_by_group.get(root) is not None,
            arb_edge=edge_by_group.get(root),
            arb_tier=tier_by_group.get(root),
            arb_market_id=market_id_by_group.get(root),
            fair_price=(fair_by_group.get(root).price if fair_by_group.get(root) else None),
            fair_source=(fair_by_group.get(root).source if fair_by_group.get(root) else None),
            quotes=full_prices,
            team=rep.get("team"),
            point=rep["point"],
            marker=rep["marker"],
            subject=rep["subject_name"],
            vias=vias,
            via_books=via_books,
            depth=depth,
        )
        for _sort_key, label, cells, prices, book_refs, sizes, root, full_prices, rep, vias, depth, via_books in rows
    ]


# ===========================================================================
# NFL (American football) align_key functions -- one per bookie, hand-verified
# against live boards on 2026-07-26 (or, for books whose NFL board hadn't opened
# yet -- betfair/palmerbet/polymarket/crownbet/tradiebet -- verified structurally
# against the book's own MLB/AFL/NRL naming and, where possible, its live CFL
# board, which shares the American-football market vocabulary). Grouped here as
# one cross-cutting section rather than scattered beside each bookie's other
# align functions, since the whole NFL vocabulary landed together.
#
# Every function maps ONLY the whole-game two-way markets confirmed clean:
# match_winner (moneyline, no Tie leg), nfl_line (2-way point spread), and
# nfl_total_points (2-way Over/Under total). A 3-way handicap/total carrying a
# Tie/push leg, and everything player-prop / scorer / half / quarter /
# team-total / margin, stays namespaced ({bookie}_only:) until hand-verified
# live nearer the season -- the same conservative, incremental policy the
# MLB/AFL/NRL vocab used. Each needs its OWN function (not a branch in the
# bookie's MLB align_key) because the American-football spread/total collide
# with that book's baseball "Regular"/"Line"/"Total" strings -- the same
# collision that forced separate AFL/NRL align functions.
# ===========================================================================


def betfair_nfl_align_key(market_type: str, market_name: str = "") -> str:
    """Betfair NFL: MATCH_ODDS -> match_winner, HANDICAP -> nfl_line,
    COMBINED_TOTAL -> nfl_total_points (same marketType codes as MLB/AFL/NRL, so
    it needs its own function -- HANDICAP/COMBINED_TOTAL also name tennis's games
    handicap/total). Verified structurally via the live CFL board (shares
    Betfair eventTypeId 6423); NFL per-game markets open ~September."""
    if market_type == "MATCH_ODDS":
        return "match_winner"
    if market_type == "HANDICAP":
        return "nfl_line"
    if market_type == "COMBINED_TOTAL":
        return "nfl_total_points"
    if market_type == "TO_SCORE_A_TOUCHDOWN":
        # Anytime touchdown scorer: runners are bare player names (seen live
        # 2026-11-04, Jaguars @ Ravens) -- split one "{Player} Over 0.5" line
        # per runner by betfair.py, the NRL anytime-tryscorer treatment.
        return "nfl_player_touchdowns"
    return f"betfair_only:nfl:{market_type}"


def betfair_nba_align_key(market_type: str, market_name: str = "") -> str:
    """Betfair NBA (eventTypeId 7522, competition "NBA"), verified live
    2026-11-03: every game carries exactly MATCH_ODDS ("Moneyline"), HANDICAP
    ("Handicap" -- the alternate-line ladder) and COMBINED_TOTAL ("Total
    Points"), the same codes NFL uses."""
    if market_type == "MATCH_ODDS":
        return "match_winner"
    if market_type == "HANDICAP":
        return "nba_line"
    if market_type == "COMBINED_TOTAL":
        return "nba_total_points"
    return f"betfair_only:nba:{market_type}"


def tab_nba_align_key(bet_option: str) -> str:
    """TAB NBA (sport "Basketball", competition "NBA"), verified live
    2026-11-03. "Head To Head" (2-way incl. OT), "Line" (main spread; can be a
    whole number, e.g. "Detroit -2.0"), "Total Points Over/Under". The two
    ladder markets "Pick Your Own Line"/"Pick Your Own Total" bundle every
    alternate rung into one market; they map to the same keys and the client
    splits them one 2-way PropLine per rung (split_line_total_ladder), so each
    rung clusters with the same line elsewhere and never forms a many-leg
    pseudo-market. Margins, Tri Bets, doubles, team totals, "Total Match
    Points" (banded, NOT an over/under) stay namespaced."""
    if bet_option == "Head To Head":
        return "match_winner"
    if bet_option in ("Line", "Pick Your Own Line"):
        return "nba_line"
    if bet_option in ("Total Points Over/Under", "Pick Your Own Total"):
        return "nba_total_points"
    if (sub := _TAB_US_SUBMARKETS.get(bet_option)) is not None:
        return f"nba_{sub}"
    return f"tab_only:{bet_option}"


# TAB US sub-markets (same betOption names on NBA, NFL and college cards),
# verified live 2026-11-03: "1st Half Line" ("Baltimore +6.0") / "1st Half
# Total Points O/U" ("Over 21.5"), "Home/Away Total Points O/U" (the team
# total -- NBA labels it "Detroit Over 109.5", NFL just "Over 16.5", so the
# client prefixes the HOME/AWAY contestant), "Overtime" (Yes/No) and "Total
# Points Odd/Even". The banded "Home/Away Total Points" (no "O/U") and
# "...Alternate" (point bands), half/quarter H2H and Result markets stay
# namespaced.
_TAB_US_SUBMARKETS = {
    "1st Half Line": "h1_line",
    "1st Half Total Points O/U": "h1_total_points",
    "Home Total Points O/U": "team_total_points",
    "Away Total Points O/U": "team_total_points",
    "Overtime": "overtime",
    "Total Points Odd/Even": "total_odd_even",
}


def tab_nfl_align_key(bet_option: str) -> str:
    """TAB NFL (verified live): the three core betOptions. "Total Points
    Over/Under" outcomes are spelled "Over 43.5 Points" -- the client's
    _TRAILING_UNIT_RE strips the "Points" so the line clusters."""
    if bet_option == "Head To Head":
        return "match_winner"
    if bet_option in ("Line", "Pick Your Own Line"):
        return "nfl_line"
    if bet_option in ("Total Points Over/Under", "Pick Your Own Total"):
        return "nfl_total_points"
    if (sub := _TAB_US_SUBMARKETS.get(bet_option)) is not None:
        return f"nfl_{sub}"
    return f"tab_only:{bet_option}"


def betr_nba_align_key(event_class: str) -> str:
    """Betr NBA (EventTypeId 107, category "NBA"), verified live 2026-11-03:
    "Money Line" (2-way, same prices as every book's H2H -- OT included),
    "Point Spread" (self-labelled "Detroit Pistons -1.5" ladder) and "Total
    Points Over/Under" ("Over 215.5" ladder). Quarter spreads, HT/FT, odd/even
    and "Will There Be Overtime?" stay namespaced."""
    if event_class == "Money Line":
        return "match_winner"
    if event_class == "Point Spread":
        return "nba_line"
    if event_class == "Total Points Over/Under":
        return "nba_total_points"
    if (key := _bluebet_us_sub(event_class, "nba")) is not None:
        return key
    return f"betr_only:{event_class}"


def betr_nfl_align_key(event_class: str) -> str:
    """Betr NFL (verified live): moneyline is the OT-inclusive class; spread and
    total are the same self-labelled shapes as the footy path."""
    if event_class == "Win Match Including Overtime":
        return "match_winner"
    if event_class == "Handicap Betting":
        return "nfl_line"
    if event_class == "Total Points Over/Under":
        return "nfl_total_points"
    if (key := _bluebet_us_sub(event_class, "nfl")) is not None:
        return key
    return f"betr_only:{event_class}"

# BlueBet-platform (Betr / BetRight) US sub-market eventClasses, verified live
# 2026-11-03 on NBA, NFL, NCAAB and NCAAF cards -- one event per line, every
# outcome self-labelled ("Baltimore Ravens +5.5", "Over 21.5", "Yes"), except
# BetRight's team totals (bare "Over 109.5"; the client re-attaches the team
# from the event name "Detroit Pistons Total Points Over/Under 109.5"). The
# half/quarter "Money Line"/"Result", 2nd-half and 2nd-4th-quarter markets and
# the half odd/even stay namespaced.
_BLUEBET_US_SUBMARKETS = {
    "1st Half Handicap": "h1_line",
    "1st Half Point Spread": "h1_line",
    "First Half Point Spread": "h1_line",
    "1st Half Totals Over/Under": "h1_total_points",
    "1st Half Total Points Over/Under": "h1_total_points",
    "1st Quarter Handicap": "q1_line",
    "Home Team Total Points": "team_total_points",
    "Away Team Total Points": "team_total_points",
    "Odd or Even Total Points": "total_odd_even",
    "Odd Or Even Total Points": "total_odd_even",
    "Will There Be Overtime?": "overtime",
    "Overtime": "overtime",
}


def _bluebet_us_sub(event_class: str, pro: str) -> str | None:
    sub = _BLUEBET_US_SUBMARKETS.get(event_class)
    return f"{pro}_{sub}" if sub else None



def betright_nba_align_key(event_class: str) -> str:
    """BetRight NBA (eventTypeId 107, category "NBA"), verified live
    2026-11-03: the same eventClass vocabulary as Betr -- "Money Line",
    "Point Spread" (self-labelled), "Total Points Over/Under". "Home/Away Team
    Total Points" carry bare "Over 109.5" labels and MUST stay namespaced (as
    nba_total_points they'd cluster with the game total)."""
    if event_class == "Money Line":
        return "match_winner"
    if event_class == "Point Spread":
        return "nba_line"
    if event_class == "Total Points Over/Under":
        return "nba_total_points"
    if (key := _bluebet_us_sub(event_class, "nba")) is not None:
        return key
    return f"betright_only:{event_class}"


def betright_nfl_align_key(event_class: str) -> str:
    """BetRight NFL / college football. Keyed on eventClass; the moneyline is
    a clean 2-way (unlike AFL/NRL's bundled Draw-No-Bet blob), so it maps
    straight to match_winner, NOT via the footy moneyline-class extraction.

    Verified live 2026-11-03 (in season): the whole-game total is "Total
    Points Over/Under" -- one event per line, bare "Over 42.5"/"Under 42.5"
    (it used to be absent, so this rollout left it namespaced: every NFL total
    on BetRight was sitting unaligned). The spread is "Point Spread" on NFL
    cards and "Handicap Betting" on college cards, both self-labelled two-ways
    ("Akron Zips +13.5"/"Ohio Bobcats -13.5"). Half/quarter spreads and totals
    ("1st Half Handicap", "1st Half Totals Over/Under") stay namespaced."""
    if event_class == "Win Match Including Overtime":
        return "match_winner"
    if event_class in ("Point Spread", "Handicap Betting"):
        return "nfl_line"
    if event_class == "Total Points Over/Under":
        return "nfl_total_points"
    if (key := _bluebet_us_sub(event_class, "nfl")) is not None:
        return key
    return f"betright_only:{event_class}"


def ladbrokes_nfl_align_key(market_name: str) -> str:
    """Ladbrokes NFL (verified live): moneyline is "Head To Head" (MLB-style),
    not "Match Betting". "Total" (its MLB spelling) -> nfl_total_points."""
    if market_name == "Head To Head":
        return "match_winner"
    if market_name == "Line":
        return "nfl_line"
    if market_name == "Total":
        return "nfl_total_points"
    return f"ladbrokes_only:{market_name}"


# Ladbrokes US sub-markets, verified live 2026-11-03 on NBA, NFL, NCAAB and
# NCAAF EventCards (one market per line, line on the market's `handicap`):
# "1st Half Line"/"1st Half Total", "1st Quarter Line"/"1st Quarter Total",
# overtime Yes/No (spelled two ways), the full-game "Odd / Even", and each
# team's full-game "{Team} Total" (bare Over/Under entrants -- the client
# re-attaches the team). Per-team odd/even ("Odd / Even - Detroit Pistons"),
# half/quarter Head To Head, "Total Bands (OT not incl)" and "Highest Scoring
# ..." stay namespaced.
_LADBROKES_US_SUBMARKETS = {
    "1st Half Line": "h1_line",
    "1st Half Total": "h1_total_points",
    "1st Quarter Line": "q1_line",
    "1st Quarter Total": "q1_total_points",
    "Will Game Go Into Overtime": "overtime",
    "Game to go into overtime": "overtime",
    "Odd / Even": "total_odd_even",
}
_US_PERIOD_WORD_RE = re.compile(r"(?i)\b(?:1st|2nd|3rd|4th|first|second|third|fourth|half|quarter|qtr)\b")


def ladbrokes_us_align_key(market_name: str, sport: str) -> str:
    """Ladbrokes NBA/NFL/NCAAB/NCAAF market -> `sport`'s key. The core
    markets are ladbrokes_nfl_align_key's (same names on every US card); a
    team total is "{Team} Total" where {Team} resolves to a team of the sport
    and isn't a period ("1st Half Total" is the half's game total)."""
    base = ladbrokes_nfl_align_key(market_name)
    if base.startswith("nfl_"):
        return f"{sport}_{base[4:]}"
    if not base.startswith("ladbrokes_only:"):
        return base
    if (sub := _LADBROKES_US_SUBMARKETS.get(market_name)) is not None:
        return f"{sport}_{sub}"
    if market_name.endswith(" Total"):
        team = market_name[: -len(" Total")]
        if not _US_PERIOD_WORD_RE.search(team) and us_teams.resolve(sport, team):
            return f"{sport}_team_total_points"
    return base


def ladbrokes_nba_align_key(market_name: str) -> str:
    """Ladbrokes NBA (category BASKETBALL, league "NBA"), verified live
    2026-11-03: "Head To Head" (2-way), "Line" (an 11-rung ladder of signed
    2-way lines) and "Total" (Over/Under ladder) -- the NFL names and shapes.
    "Three Way Head to Head" (has a Draw leg), "<Team> Total" team totals,
    margins and "Will Game Go Into Overtime" stay namespaced."""
    return as_nba_key(ladbrokes_nfl_align_key(market_name))


def pointsbet_nba_align_key(event_class: str) -> str:
    """PointsBet NBA (sport "basketball", competition "NBA"), verified live
    2026-11-03: eventClasses "Moneyline", "Point Spread" (self-labelled
    "Detroit Pistons -1.5") and "Total" (Over/Under) -- the NFL names. Margin
    bands, Tribet (3-way), points bands, 1st-half/quarter markets stay
    namespaced."""
    return as_nba_key(pointsbet_nfl_align_key(event_class))


def pointsbet_nfl_align_key(event_class: str) -> str:
    """PointsBet NFL (verified live): moneyline eventClass is "Moneyline" (NOT
    "Match Result" -- the client must pass that as the money-line class or the
    overview odds blank)."""
    if event_class == "Moneyline":
        return "match_winner"
    if event_class == "Point Spread":
        return "nfl_line"
    if event_class == "Total":
        return "nfl_total_points"
    if (sub := _POINTSBET_US_SUBMARKETS.get(event_class)) is not None:
        return f"nfl_{sub}"
    return f"pointsbet_only:{event_class}"


# PointsBet US sub-markets (NFL/NBA feed eventClasses), verified live
# 2026-11-03. The ladders ("Pick Your Own Line" 64 legs, "Alternate Totals",
# "Point Spread 1st Half", "Total 1st Half", "Point Spread 1st Quarter") are
# self-labelled ("Baltimore Ravens -5.5", "Over 29.5") and split one 2-way per
# rung by the client (_footy_by_point). Team totals ("HOMETEAM Total" /
# "AWAYTEAM Total") are bare Over/Under ladders the client prefixes with the
# home/away team. Odd/even is "Odd or Even Total" on NFL cards, "Game -
# Odd/Evens" on NBA ones. Half/quarter moneylines, team half totals, the
# 1st-half/quarter odd/even and "Highest Scoring ..." stay namespaced.
_POINTSBET_US_SUBMARKETS = {
    "Pick Your Own Line": "line",
    "Alternate Totals": "total_points",
    "Point Spread 1st Half": "h1_line",
    "Total 1st Half": "h1_total_points",
    "Point Spread 1st Quarter": "q1_line",
    "HOMETEAM Total": "team_total_points",
    "AWAYTEAM Total": "team_total_points",
    "Odd or Even Total": "total_odd_even",
    "Game - Odd/Evens": "total_odd_even",
    "Will There Be Overtime?": "overtime",
}


def pointsbet_ncaaf_align_key(event_class: str) -> str:
    """PointsBet college football, verified live 2026-11-03 ("NCAAF", "NCAAF
    MAC", "NCAA Division I ..." competitions). Its cards use a DIFFERENT feed
    from the NFL's: "Win Match Including Overtime" (2-way H2H, outcome keys
    1=home/2=away), "Handicap Betting" (self-labelled "UTSA Roadrunners -7")
    and "Total Points Over/Under" ("Over +73"/"Under +73"). "Win Match Normal
    Time" is the 3-way regulation result (a Draw leg) and must never be the
    moneyline. The NFL class names are accepted too, in case a game is fed
    that way."""
    if event_class == "Win Match Including Overtime":
        return "match_winner"
    if event_class == "Handicap Betting":
        return "ncaaf_line"
    if event_class == "Total Points Over/Under":
        return "ncaaf_total_points"
    # The same feed's half/quarter spreads and half total (self-labelled
    # "UTSA Roadrunners -3.5" / "Over +38.5"), verified live 2026-11-03.
    if event_class == "1st Half Handicap":
        return "ncaaf_h1_line"
    if event_class == "1st Half Totals Over/Under":
        return "ncaaf_h1_total_points"
    if event_class == "1st Quarter Handicap":
        return "ncaaf_q1_line"
    return as_sport_key(pointsbet_nfl_align_key(event_class), "ncaaf")


def picklebet_nba_align_key(market_type: str) -> str:
    """Picklebet NBA: UNVERIFIED, so nothing is mapped (the moneyline is built
    from the event's mainMarket in the client). Picklebet's Firestore started
    answering 403 PERMISSION_DENIED to anonymous reads for every sport before
    the NBA rollout (2026-11-03), so no live NBA market could be read. Map
    spread/total here only once seen live (NFL's HANDICAP_INC_OT/TOTAL_INC_OT
    are the likely candidates)."""
    return f"picklebet_only:{market_type}"


def picklebet_nfl_align_key(market_type: str) -> str:
    """Picklebet NFL (verified live): the MLB-shaped one-doc-per-line markets.
    WINNER_INC_OT (moneyline) is handled as match_winner directly in the client
    (event mainMarket), so only spread/total are mapped here."""
    if market_type == "HANDICAP_INC_OT":
        return "nfl_line"
    if market_type == "TOTAL_INC_OT":
        return "nfl_total_points"
    return f"picklebet_only:{market_type}"


def playup_nba_align_key(name: str) -> str:
    """PlayUp NBA -- same market NAMES as NFL (verified live 2026-11-03 on the
    NBA primary market group: "Head To Head", "Line", "Total Points
    Over/Under"); alternates/3-way variants follow playup_nfl_align_key's
    rules."""
    return as_nba_key(playup_nfl_align_key(name))


def playup_nfl_align_key(name: str) -> str:
    """PlayUp NFL (verified live): aligned by market NAME (each alt rung has its
    own type id, the footy pattern). The 3-way "Handicap 3-Way"/"Total Points
    3-Way" (Tie/push leg) lack the exact "line"/"total points over/under" strings
    and so stay namespaced -- must never reach nfl_line/nfl_total_points."""
    low = name.strip().lower()
    if low == "head to head":
        return "match_winner"
    if low in ("line", "alternate line"):
        return "nfl_line"
    if low in ("total points over/under", "alternate total points over/under"):
        return "nfl_total_points"
    return f"playup_only:{name}"


# PlayUp US sub-markets, verified live 2026-11-03 on NFL, NCAAF and NBA
# event_market_groups (the "Handicap Markets"/"Total Markets" groups the
# client already fetches): the 1st-half and 1st-quarter line ("1st Half
# Line": bare team selections signed by their own `line`, possibly several
# rungs) and total ("... Total Points O/U": bare Over/Under, line on the
# market), plus each team's full-game total -- "{Team} Total Points O/U"
# (NFL/NCAAF) or "Total {Team} Points Over/Under" (NBA), team re-attached by
# the client. Half team totals ("1st Half Ohio Total Points O/U"), 2nd-half
# and 2nd-4th-quarter markets stay namespaced.
_PLAYUP_US_SUBMARKETS = {
    "1st half line": "h1_line",
    "1st half total points o/u": "h1_total_points",
    "1st quarter line": "q1_line",
    "1st quarter total points o/u": "q1_total_points",
}


def playup_us_align_key(name: str, sport: str) -> str:
    """PlayUp NBA/NFL/NCAAB/NCAAF market -> `sport`'s key (core markets as
    playup_nfl_align_key; the names are shared across the US cards)."""
    base = playup_nfl_align_key(name)
    if base.startswith("nfl_"):
        return f"{sport}_{base[4:]}"
    if not base.startswith("playup_only:"):
        return base
    low = name.strip().lower()
    if (sub := _PLAYUP_US_SUBMARKETS.get(low)) is not None:
        return f"{sport}_{sub}"
    team = playup_footy_team_total_subject(name)
    if team and not _US_PERIOD_WORD_RE.search(team) and us_teams.resolve(sport, team):
        return f"{sport}_team_total_points"
    return base


def tradiebet_nba_align_key(description: str) -> str:
    """Tradiebet NBA, verified live 2026-11-03: "Money Line", "Point Spread
    +1.5", "Total Points Over/Under +219.5" -- the NFL prefixes exactly
    ("4th Quarter Point Spread"/"4th Quarter Money Line" don't start with
    them, so stay namespaced)."""
    return as_nba_key(tradiebet_nfl_align_key(description))


def tradiebet_nfl_align_key(description: str) -> str:
    """Tradiebet NFL: the OT-inclusive names (verified structurally via the live
    CFL board, same American-football vocabulary; NFL fixtures open ~Sept).
    Anchored on prefixes so "1st Half Money Line" / "Total Points Odd/Even"
    can't be swallowed."""
    low = description.strip().lower()
    if low.startswith("money line"):
        return "match_winner"
    if low.startswith("point spread") and _plain_two_way(low):
        return "nfl_line"
    if low.startswith("total points over/under") and _plain_two_way(low):
        return "nfl_total_points"
    # US sub-markets, verified live 2026-11-03 (NFL, NBA, NCAAB cards; the
    # description carries the line: "1st Half Point Spread +16.5", "1st Half
    # Total Points Over/Under +21.5", "1st Quarter Point Spread -2.5"; outcomes
    # self-labelled). Half/quarter "Money Line"/"Result", 2nd-4th quarters and
    # the half odd/even stay namespaced.
    if low.startswith("1st half point spread") and _plain_two_way(low):
        return "nfl_h1_line"
    if low.startswith("1st half total points over/under") and _plain_two_way(low):
        return "nfl_h1_total_points"
    if low.startswith("1st quarter point spread") and _plain_two_way(low):
        return "nfl_q1_line"
    if low.startswith("1st quarter total points over/under") and _plain_two_way(low):
        return "nfl_q1_total_points"
    if low == "odd or even total points":
        return "nfl_total_odd_even"
    return f"tradiebet_only:{description}"


def palmerbet_nba_align_key(title: str) -> str:
    """Palmerbet NBA ("Basketball" root, "NBA" event group), verified live
    2026-11-03: "Match Result" / "Line" / "Total Score", the same titles
    palmerbet_nfl_align_key keys on (also confirmed live for NFL the same
    day). Margins, "Wire To Wire" (3-way), quarter odd/even, doubles stay
    namespaced."""
    return as_nba_key(palmerbet_nfl_align_key(title))


def palmerbet_nfl_align_key(title: str) -> str:
    """Palmerbet NFL (structural -- its NFL board hadn't opened at rollout; uses
    palmerbet's consistent footy market naming). Re-verify the exact titles when
    NFL games list."""
    low = title.strip().lower()
    if low == "match result":
        return "match_winner"
    if low == "line":
        return "nfl_line"
    if low == "total score":
        return "nfl_total_points"
    return f"palmerbet_only:{title}"


_NOT_TWO_WAY_WORDS = ("way", "odd", "even", "band", "double", "/total", "& ")


def _plain_two_way(name_lower: str) -> bool:
    """Guard for PREFIX-matched line/total rules: a 3-way (tie/push leg),
    odd/even, banded or combo market sharing the prefix must stay namespaced
    -- under a verified key it would sit beside (and arb against) the clean
    2-way. Swept across every book's US rules 2026-11-03."""
    return not any(w in name_lower for w in _NOT_TWO_WAY_WORDS)


def crownbet_nba_align_key(market_name: str) -> str:
    """CrownBet NBA, read off a live priced game 2026-11-03: the moneyline
    (NFL-verified names) and "handicap +1.5" -> nba_line. Its board carried NO
    plain game total -- only "match winner / total points 219.5" (a combo)
    and "total points odd/even" -- so there is no nba_total_points arm until a
    real Over/Under total is seen live."""
    name = market_name.strip().lower()
    if name in ("win match inc overtime", "match winner", "head to head"):
        return "match_winner"
    # Live 2026-11-03: "handicap +1.5", a self-labelled 2-way ("Detroit
    # Pistons -1.5"/"Philadelphia 76ers +1.5"). "way" excludes a 3-way tie line.
    if name.startswith("handicap") and _plain_two_way(name):
        return "nba_line"
    # The full-game odd/even ("Even"/"Odd"), live on NBA and NCAAB cards.
    if name == "total points odd/even":
        return "nba_total_odd_even"
    return f"crownbet_only:{market_name}"


def crownbet_nfl_align_key(market_name: str) -> str:
    """CrownBet NFL. The moneyline name is live-verified: "win match inc
    overtime", read off an in-progress NFL fixture 2026-08-07 (the rollout had
    guessed crownbet's footy spellings "match winner"/"head to head", which
    appear nowhere on the NFL board -- they're kept here only because an
    exact-match arm that never fires is harmless).

    The total/line arms below remain STRUCTURAL guesses from crownbet's footy
    naming (incl. the 2-way handicap guard "way" not in name, so a 3-way tie
    handicap stays namespaced). They could not be verified: CrownBet's API
    returns no markets at all for prematch American Football (see
    CrownbetClient.fetch_nfl_events' caveat), and the one in-progress fixture
    available carried only live markets (quarter/half winners, odd-or-even,
    first/last team to score) -- no full-game handicap or total. Re-verify when
    a prematch NFL board actually lists."""
    name = market_name.strip().lower()
    if name in ("win match inc overtime", "match winner", "head to head"):
        return "match_winner"
    # The full-game odd/even (Even/Odd), verified live 2026-11-03 on NBA and
    # NCAAB cards.
    if name == "total points odd/even":
        return "nfl_total_odd_even"
    # "total points odd/even" also starts "total points" (live on CrownBet's
    # NBA board 2026-11-03) -- an Odd/Even market must never reach the
    # verified Over/Under key.
    if name.startswith("total points") and _plain_two_way(name):
        return "nfl_total_points"
    if name.startswith("handicap") and _plain_two_way(name):
        return "nfl_line"
    return f"crownbet_only:{market_name}"


def polymarket_nfl_align_key(sports_market_type: str) -> str:
    """Polymarket NFL. Verified live 2026-08-07 against a real Week 1 board.

    The rollout concluded "moneyline only, no spread/total per game" -- but that
    was read off an offseason board that had no per-game markets of ANY kind, so
    the absence proved nothing. In season each game carries the same three
    sportsMarketType values MLB does: a `moneyline`, a `spreads` ladder (4 rungs
    on the game checked, each market its own `line`, signed from outcomes[0]'s
    perspective) and a `totals` ladder (5 rungs, bare Over/Under + `line`).

    nfl_line is load-bearing in polymarket.py's _HANDICAP_ALIGN_KEYS: every rung
    of the spreads ladder labels its outcomes with the bare team alias
    ("Seahawks"/"Patriots") and carries the handicap only in the market's own
    `line` field. Without that membership all four rungs would render identical
    labels, collapse into ONE row, and cluster a -1.5 leg against another
    bookie's -6.5 -- a fabricated arb across two different lines. totals needs no
    such entry: its bare "Over"/"Under" names already pick up the line through
    _BARE_OU_RE."""
    if sports_market_type == "moneyline":
        return "match_winner"
    if sports_market_type == "spreads":
        return "nfl_line"
    if sports_market_type == "totals":
        return "nfl_total_points"
    if (sub := POLYMARKET_US_SUBMARKETS.get(sports_market_type)) is not None:
        return f"nfl_{sub}"
    return f"polymarket_only:{sports_market_type}"


# Polymarket US sub-market sportsMarketTypes, verified live 2026-11-03. Every
# "*_spreads" rung (4,930 NFL, 7,913 CFB checked, incl. 1H/1Q) carries `line`
# signed from outcomes[0]'s side, so the period spreads join
# _HANDICAP_ALIGN_KEYS; period totals are bare Over/Under + line; team totals
# are bare Over/Under under "{Team} Team Total: O/U 10.5" (the client prefixes
# the team from the question); the NBA's odd/even ("Odd"/"Even") and
# overtime ("Yes"/"No") are plain two-ways. 2nd-half and Q2-Q4 markets, half
# team totals, race-to and exact-margin stay namespaced.
POLYMARKET_US_SUBMARKETS = {
    "first_half_spreads": "h1_line",
    "first_half_totals": "h1_total_points",
    "q1_spreads": "q1_line",
    "q1_totals": "q1_total_points",
    "team_totals": "team_total_points",
    "basketball_odd_even": "total_odd_even",
    "basketball_game_overtime": "overtime",
}


def polymarket_nba_align_key(sports_market_type: str) -> str:
    """Polymarket NBA, verified live 2026-11-03 on the "nba-2026" season series:
    each game event carries `moneyline` (outcomes = the two team aliases),
    a `spreads` ladder ("Spread: Pistons (-2.5)", line signed from outcomes[0]'s
    view -- outcomes order flips per rung, so the label MUST come from the
    index/line convention, see _HANDICAP_ALIGN_KEYS) and a `totals` ladder
    (bare Over/Under + line). Halves/quarters (first_half_*, q1_*...),
    team_totals, race-to, odd/even and player props stay namespaced."""
    if sports_market_type == "moneyline":
        return "match_winner"
    if sports_market_type == "spreads":
        return "nba_line"
    if sports_market_type == "totals":
        return "nba_total_points"
    if (sub := POLYMARKET_US_SUBMARKETS.get(sports_market_type)) is not None:
        return f"nba_{sub}"
    return f"polymarket_only:{sports_market_type}"


def polymarket_college_align_key(sports_market_type: str, sport: str) -> str:
    """Polymarket college (ncaab: series "ncaa-cbb"; ncaaf: season series
    "cfb-{year}"), verified live 2026-11-03: the same `moneyline` / `spreads`
    / `totals` sportsMarketTypes as the NBA/NFL. Every CFB spreads rung
    (5,603 checked) carries `line` signed from outcomes[0]'s side, matching
    its question ("Spread: Wake Forest (-8.5)", outcomes ["Wake Forest",
    "Louisville"], line -8.5) -- the convention _HANDICAP_ALIGN_KEYS relies
    on. CBB games currently list only the moneyline."""
    if sports_market_type == "moneyline":
        return "match_winner"
    if sports_market_type == "spreads":
        return f"{sport}_line"
    if sports_market_type == "totals":
        return f"{sport}_total_points"
    if (sub := POLYMARKET_US_SUBMARKETS.get(sports_market_type)) is not None:
        return f"{sport}_{sub}"
    return f"polymarket_only:{sports_market_type}"


def kalshi_nfl_align_key(series_ticker: str) -> str:
    """Kalshi NFL. KXNFLGAME is the moneyline; KXNFLSPREAD/KXNFLTOTAL are
    ladders of independent Yes/No rungs ("Baltimore wins by over 3.5 points" /
    "Over 44.5 points"), each a clean half-point two-way -- verified live
    2026-11-03 (KXNFLTOTAL open; KXNFLSPREAD same wording as KXNBASPREAD)."""
    if series_ticker == "KXNFLGAME":
        return "match_winner"
    if series_ticker == "KXNFLSPREAD":
        return "nfl_line"
    if series_ticker == "KXNFLTOTAL":
        return "nfl_total_points"
    return f"kalshi_only:{series_ticker}"


def kalshi_nba_align_key(series_ticker: str) -> str:
    """Kalshi NBA, verified live 2026-11-03: KXNBAGAME (mutually-exclusive
    team-per-market moneyline), KXNBASPREAD ("Los Angeles C wins by over 22.5
    points" rungs) and KXNBATOTAL ("Over 191.5 points" rungs, floor_strike)."""
    if series_ticker == "KXNBAGAME":
        return "match_winner"
    if series_ticker == "KXNBASPREAD":
        return "nba_line"
    if series_ticker == "KXNBATOTAL":
        return "nba_total_points"
    return f"kalshi_only:{series_ticker}"


# Kalshi college series, verified live 2026-11-03: KXNCAAMBGAME/KXNCAAFGAME
# are the same mutually-exclusive team-per-market moneyline as KXNBAGAME, and
# the SPREAD/TOTAL series the same rung wording ("Tennessee wins by over 49.5
# points", "Over 131.5 points" with floor_strike) as KXNBASPREAD/KXNBATOTAL.
_KALSHI_COLLEGE_SERIES = {
    "KXNCAAMBGAME": "match_winner",
    "KXNCAAMBSPREAD": "ncaab_line",
    "KXNCAAMBTOTAL": "ncaab_total_points",
    "KXNCAAFGAME": "match_winner",
    "KXNCAAFSPREAD": "ncaaf_line",
    "KXNCAAFTOTAL": "ncaaf_total_points",
}


def kalshi_college_align_key(series_ticker: str) -> str:
    return _KALSHI_COLLEGE_SERIES.get(series_ticker, f"kalshi_only:{series_ticker}")


_KAMBI_NFL_CRITERION_MAP = {
    "Moneyline - Including Overtime": "match_winner",
    "Point Spread - Including Overtime": "nfl_line",
    "Total Points - Including Overtime": "nfl_total_points",
}


def _kambi_nfl_align_key(criterion_label: str, only_prefix: str) -> str:
    """Shared Kambi (unibet/tabtouch) NFL mapping (verified live). All three core
    markets carry the "- Including Overtime" suffix (like NRL, not MLB). A future
    3-way "(3-way)"/tie variant is unmapped -> namespaced, so it can't arb the
    clean 2-way nfl_line."""
    if (key := _KAMBI_NFL_CRITERION_MAP.get(criterion_label)) is not None:
        return key
    if (sub := _kambi_us_submarket(criterion_label)) is not None:
        return f"nfl_{sub}"
    return f"{only_prefix}_only:{criterion_label}"


# Kambi US sub-markets (englishLabel), verified live 2026-11-03 on NFL and
# NCAAF event pages (same strings both books): the 1st-half / 1st-quarter
# handicap and total (2-way OT_ONE/OT_TWO, outcomes carry their own `line`, so labels come out
# "Jacksonville Jaguars -5.5" / "Over 21.5"), "To go into Overtime" (Yes/No),
# the full-game odd/even, and each team's full-game total "Total Points by
# {Team} - Including Overtime" (bare Over/Under outcomes -- the client
# re-attaches the team via KAMBI_US_TEAM_TOTAL_PREFIXES). "Draw No Bet" /
# 3-way quarter results, the 2nd-half markets and the half team totals stay
# namespaced.
_KAMBI_US_SUBMARKETS = {
    # englishLabel; the AU-localised label reads "Line - 1st Half" etc.
    "Handicap - 1st Half": "h1_line",
    "Total Points - 1st Half": "h1_total_points",
    "Handicap - Quarter 1": "q1_line",
    "Total Points - Quarter 1": "q1_total_points",
    "To go into Overtime": "overtime",
    "Total Points Odd/Even - Including Overtime": "total_odd_even",
}
_KAMBI_US_TEAM_TOTAL_RE = re.compile(r"^Total Points by (.+?) - Including Overtime$")


def _kambi_us_submarket(criterion_label: str) -> str | None:
    if (sub := _KAMBI_US_SUBMARKETS.get(criterion_label)) is not None:
        return sub
    if _KAMBI_US_TEAM_TOTAL_RE.match(criterion_label):
        return "team_total_points"
    return None


KAMBI_US_TEAM_TOTAL_PREFIXES = {
    f"{sport}_team_total_points": _KAMBI_US_TEAM_TOTAL_RE for sport in ("nba", "nfl")
}


_KAMBI_NBA_CRITERION_MAP = {
    # englishLabel (what the clients key on); the AU-localised `label` reads
    # "Head To Head"/"Line" for the first two.
    "Moneyline - Including Overtime": "match_winner",
    "Point Spread - Including Overtime": "nba_line",
    "Total Points - Including Overtime": "nba_total_points",
}


def _kambi_nba_align_key(criterion_label: str, only_prefix: str) -> str:
    """Shared Kambi (unibet/tabtouch) NBA mapping, verified live 2026-11-03 on
    both books' ["Basketball","NBA"] listing: the three core criteria, each a
    clean 2-way including overtime (the Line's handicap rides each outcome's
    `line` field, not its label), plus the US sub-markets Kambi names the same
    way across sports (see _KAMBI_US_SUBMARKETS)."""
    if (key := _KAMBI_NBA_CRITERION_MAP.get(criterion_label)) is not None:
        return key
    if (sub := _kambi_us_submarket(criterion_label)) is not None:
        return f"nba_{sub}"
    return f"{only_prefix}_only:{criterion_label}"


def unibet_nba_align_key(criterion_label: str) -> str:
    return _kambi_nba_align_key(criterion_label, "unibet")


def tabtouch_nba_align_key(criterion_label: str) -> str:
    return _kambi_nba_align_key(criterion_label, "tabtouch")


def unibet_nfl_align_key(criterion_label: str) -> str:
    return _kambi_nfl_align_key(criterion_label, "unibet")


def tabtouch_nfl_align_key(criterion_label: str) -> str:
    return _kambi_nfl_align_key(criterion_label, "tabtouch")

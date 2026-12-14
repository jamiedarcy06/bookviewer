"""+EV detection for the US leagues: a sharp, vig-free fair price per outcome,
and every bettable price that beats it.

Scope (deliberate): the whole-game two-way markets every book was
hand-verified on -- the moneyline (match_winner), the point spread
({sport}_line) and the total ({sport}_total_points), every line/rung any book
offers -- plus the two-way player props. The rows come from
props.build_outcome_rows -- the same clustering the detail sheet and the arb
counter use, team-resolved for US leagues (us_teams) -- so an EV row can never
pair two different bets.

Fair value: the predictfun app's model (since 2026-11-04)
----------------------------------------------------------
The fair is a port of the predictfun app's `app/fair.py::blend_fair` (and its
`devig.py`, copied verbatim as bookviewer/devig.py), by the user's choice, so
the two apps price a leg the same way. For each complementary PAIR of rows
(the two teams' moneylines; "X -p" with "Y +p"; "Over p" with "Under p"; a
player's Over p with that player's Under p), EACH LEG is blended on its own
from every reference venue, then the pair is devigged:

  * pinnacle -- a bookmaker, one price a leg with the margin inside. Its pair
    is devigged by the POWER method (predictfun's default), and its margin
    (overround - 1) stands in for a spread: weight = 1 / max(margin, 1c). A 3%
    Pinnacle market earns the trust of a 3c-wide book. predictfun never caps
    it; here it is out above the user's fair hold cutoff (default 10c, see
    below), the user's call 2026-11-04.
  * fourcodds -- 4codds' best-of-books price per side (each side tagged with
    the exact book it came from; sides from a book streamed here directly are
    dropped -- bookies/fourcodds.py), turned into a
    synthetic bid/ask exactly as predictfun does: ask(side) = that side's own
    implied probability, bid(side) = 1 - the OTHER side's. Mid = their midpoint,
    spread = the pair's overround. A pair summing under 1 (two books
    disagreeing by more than their vig) is "self-crossed" and left out.
    bestbook (bookies/bestbook.py, a live best-of-US-books screen) is the
    same shape and gets the same treatment.
  * exchanges (betfair, polymarket, kalshi, novig, pascal, fourcasters --
    4casters' own exchange, streamed) -- each leg's
    bid/ask midpoint, weight = 1 / max(spread, the venue's own tick)
    (SOURCE_TICKS; Betfair's odds ladder has no probability tick, so it keeps
    the 1c floor). A leg with no bid, or a crossed book, says nothing.
    predictfun is listed but weighted 0 (SOURCE_WEIGHTS) because the user's
    predictfun app rests quotes there -- its
    book partly IS that app's fair, which would make this one self-referential.

Any two-sided book (exchange or 4casters) wider than the fair hold cutoff on a
leg contributes nothing to that leg, and Pinnacle sits out a pair whose margin
is above it. The cutoff defaults to FAIR_MAX_SPREAD (10c, predictfun's) and is
the +EV page's "Fair hold <=" setting (set_fair_max_spread, saved in
settings.json). Two books in the blend crossing each other
by VENUE_CROSS_MAX (5c) or more, on either leg, are pricing different things (a wrong match or
a dead quote): the pair gets NO fair, and the explanation names the cross.
Each leg's fair is the weight-averaged mid; the two legs are then devigged
together (power), as predictfun's `devig_group` does.

Not ported, because bookviewer doesn't carry the inputs: predictfun's
microprice (needs both touch sizes), depth weighting (needs the ladders) and the
size gate on the venue-cross check ($100 behind each touch -- here any 5c cross
blanks the fair, the safe direction). Nor its offer-theo fallback (a quoting
tool's concern, not a fair one).

bookviewer's own guards on top (each one a way a fake edge would otherwise
appear): a fair is trusted (`confident`) only when Pinnacle or 4casters is in
it or >= 2 exchanges are; a Pinnacle pair overrounding outside 0-12% and an
exchange whose two legs' mids don't sum to ~1 are taken as mis-keyed and left
out. No reference venue => no fair => no EV row (the soft books' own consensus
is deliberately NOT used: averaging the books you're trying to beat finds
nothing).

EV
--
For every book in BETTABLE (arb.USABLE_BOOKIES -- what the user can actually
place) quoting a leg: EV = net_odds * p_fair - 1, net_odds being the
executable price after Polymarket's fee / Betfair's commission
(arb.after_fee_price). A row is reported when EV >= the caller's threshold.

  * a price whose implied probability is more than MAX_DISAGREEMENT away from
    fair is treated as a stale/mis-keyed quote, not an edge, and skipped;
  * whole-number lines (which push) are skipped: the two sides aren't
    exhaustive and the devig is off by the push probability;
  * the book's own quote never counts toward the fair it's measured against
    (an exchange is excluded from its own fair);
  * prices at or below MIN_PRICE (placeholder 1.01 books) are ignored.

`explain` lays all of this out for one outcome (every source's input, weight
and share; every book's price, hold and EV) -- the click-through on the +EV
board and on a US match sheet.

Depth and Kelly (click-through only)
-----------------------------------
Each book's `depth` is the DOLLARS you can stake at its executable price right
now: top of book only, from PropOutcome.available_size. Share-sized venues
(SHARE_SIZED: a share pays $1) report shares, so stake = shares x ask =
shares / executable odds; Betfair reports stake already. Soft books and Kalshi
carry no size (None = unknown, not zero). Polymarket's board carries none
either, so the click-through fetches its live ladder on demand
(`ladder_depth`: stake at each ask level and how much stays +EV walking it).
`kelly` is full Kelly on KELLY_BANKROLL: f = EV / (net odds - 1), net odds
after fee/commission, the fair as the true probability.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Callable

from . import devig as devig_lib
from .arb import USABLE_BOOKIES, after_fee_price
from .props import PLAYER_DISPLAY_ONLY, PLAYER_PROP_KEYS, PropCategory, PropLine, build_outcome_rows, label_for
from .text_normalize import names_match

PINNACLE = "pinnacle"
# 4codds.com, 4casters' odds screen: each side is the best price across the
# US books it shops (DraftKings, FanDuel, Circa, ...) -- a market-consensus
# price, trusted on its own (the user's call, 2026-11-04). Never bettable.
# Bookie key "fourcodds" since 2026-11-04 ("fourcasters" before that, until
# the 4casters exchange got its own client -- old ev_history rows keep it).
FOURCODDS = "fourcodds"
# bestbook.app: the same kind of screen (best-of-US-books per side, the book
# named; bookies/bestbook.py), streamed live rather than delayed. Treated
# exactly like 4codds (added 2026-11-05). Both shop largely the same books, so
# where both quote a leg that consensus carries two votes against Pinnacle's
# and the exchanges' one each.
BESTBOOK = "bestbook"
DEVIG_SOURCES = (PINNACLE, FOURCODDS, BESTBOOK)
# fourcasters = 4casters' own exchange (bookies/fourcasters.py): bettable.
EXCHANGES = ("betfair", "polymarket", "polymarket_us", "kalshi", "novig", "pascal", "predictfun", "fourcasters")
FAIR_SOURCES = (*DEVIG_SOURCES, *EXCHANGES)

# predictfun's QuoteParams defaults (`*_weight`), which its board runs on.
SOURCE_WEIGHTS = {
    PINNACLE: 1.0, FOURCODDS: 1.0, BESTBOOK: 1.0, "fourcasters": 1.0, "betfair": 1.0, "polymarket": 1.0, "polymarket_us": 1.0,
    "kalshi": 1.0, "novig": 1.0, "pascal": 1.0,
    "predictfun": 0.0,
}
_ZERO_WEIGHT_WHY = {
    "predictfun": "weight 0: your predictfun app quotes there, so its book partly is that fair",
}
# Each book's probability grid: a spread can't be narrower than one tick, so
# that is where inverse-spread weighting stops meaning anything (predictfun
# floors each venue on its own tick). Unlisted (Betfair's odds ladder,
# 4casters' American odds, Pinnacle's margin) -> TICK.
TICK = 0.01
SOURCE_TICKS = {"polymarket": 0.01, "polymarket_us": 0.01, "kalshi": 0.01, "novig": 0.005, "pascal": 0.001, "predictfun": 0.01}
FAIR_MAX_SPREAD = 0.10  # predictfun fair_max_spread -- the default cutoff
# The live hold/spread cutoff (the +EV page's "Fair hold <=" setting, saved in
# settings.json, loaded by create_app). Applies to every reference venue: an
# exchange/4codds leg's bid-ask spread AND Pinnacle's margin above it -> out.
_fair_max_spread = FAIR_MAX_SPREAD


def fair_max_spread() -> float:
    return _fair_max_spread


def set_fair_max_spread(value: float) -> float:
    """Set the cutoff (probability units, 0.05 = 5c), clamped to 0.5c-50c."""
    global _fair_max_spread
    _fair_max_spread = min(max(float(value), 0.005), 0.5)
    return _fair_max_spread


VENUE_CROSS_MAX = 0.05  # predictfun venue_cross_max
DEVIG_METHOD = devig_lib.DEFAULT_METHOD  # "power"
PINNACLE_MAX_OVERROUND = 1.12
EXCHANGE_PAIR_SUM = (0.94, 1.06)
MAX_DISAGREEMENT = 0.12
MIN_PRICE = 1.02
BETTABLE = frozenset(USABLE_BOOKIES)
# Venues whose order books the tape polls over REST (rest_depth.py): their
# feeds carry at most a top size and no websocket we can use anonymously.
REST_DEPTH_BOOKS = ("kalshi", "polymarket_us")
# Venues whose available_size is in $1-payout shares, not dollars staked.
SHARE_SIZED = frozenset({"polymarket", "polymarket_us", "kalshi", "novig", "pascal", "predictfun"})
KELLY_BANKROLL = 1000.0


# Player props (us_player_props): every two-way Over/Under player key per
# sport. Scorer-order keys (first TD / first basket ...) are many-way and
# display-only.
PLAYER_EV_KEYS = {
    sport: tuple(sorted(k for k in PLAYER_PROP_KEYS - PLAYER_DISPLAY_ONLY if k.startswith(f"{sport}_")))
    for sport in ("nfl", "nba", "ncaaf", "ncaab")
}


def ev_align_keys(sport: str) -> tuple[str, ...]:
    return ("match_winner", f"{sport}_line", f"{sport}_total_points", *PLAYER_EV_KEYS.get(sport, ()))


@dataclass(frozen=True)
class SourceInput:
    """One reference venue's say in one pair's fair, both legs (a = the row
    being priced, b = its complement). Probabilities throughout."""
    bookie: str
    kind: str  # "devig" (Pinnacle: one price a leg, margin inside) or "book" (bid/ask)
    mid_a: float | None  # its estimate of each leg (devigged prob / bid-ask mid)
    mid_b: float | None
    width_a: float | None  # margin (devig) or bid-ask spread (book)
    width_b: float | None
    weight_a: float  # 0 = left out of that leg
    weight_b: float
    bid_a: float | None = None
    ask_a: float | None = None
    bid_b: float | None = None
    ask_b: float | None = None
    note: str | None = None  # why it's out, for the explanation


@dataclass(frozen=True)
class FairPair:
    prob_a: float
    prob_b: float
    sources: tuple[str, ...]  # bookies that contributed
    inputs: tuple[SourceInput, ...] = ()
    raw_a: float | None = None  # the leg's blended mid before the pair devig
    raw_b: float | None = None


@dataclass
class EvRow:
    align_key: str
    market: str  # "Moneyline" / "Line" / "Total Points"
    outcome: str  # row label, e.g. "Detroit Pistons -1.5"
    bookie: str
    price: float  # raw executable price on the book
    net_price: float  # after fee/commission
    fair_price: float
    fair_prob: float
    ev: float  # fraction, 0.031 = +3.1%
    sources: tuple[str, ...]
    other_prices: dict[str, float] = field(default_factory=dict)
    # Every book's liquidity on this outcome (row_depth): {bookie: {"l":
    # [[odds, $], ...] best first, "max": declared max stake}} -- recorded
    # with the spell so a backtest can size against what was really there.
    depth: dict[str, dict] = field(default_factory=dict)
    # Every book's executable price on the COMPLEMENTARY outcome (raw, before
    # fee) -- recorded with the spell so a backtest can tell whether an arb
    # existed when the bet was taken (2026-11-05: the history had only the
    # same outcome's prices).
    opp_prices: dict[str, float] = field(default_factory=dict)
    # Polymarket's outcome token for this row (its CLOB book is fetched by
    # the recorder, the board carries no sizes), when the row is Polymarket's.
    poly_token: str | None = None
    # The fair this row was measured on, inputs and all (its own quote
    # excluded for a fair-source book). Shared with every row of the pair, so
    # it costs nothing; the recorder serialises it (fair_calc) only when a
    # spell opens or a traced spell's closing fair moves. Never sent to the
    # board's JSON (app.api_ev strips it).
    fair_pair: "FairPair | None" = field(default=None, repr=False, compare=False)
    # Builds this outcome's `explain` dict on demand (the click-through) --
    # deferred because the board computes thousands of rows and opens one.
    explain: Callable[[], dict] | None = field(default=None, repr=False, compare=False)


def confident(sources: tuple[str, ...]) -> bool:
    """A fair price is trusted when Pinnacle or 4casters is in it, or at least
    two independent exchanges agree on it. A single exchange's alt-line book is
    too often one stale resting order to call an edge off."""
    return any(s in DEVIG_SOURCES for s in sources) or len(sources) >= 2


@lru_cache(maxsize=65536)
def _devig_pair(ia: float, ib: float) -> tuple[float, float]:
    """devig.devig([ia, ib], DEVIG_METHOD) for the two-leg case, fast: every
    EV compute runs this tens of thousands of times, and the general power
    solver's bisection made a full board ~10x slower than the blend itself.
    Power on two legs is a^k + b^k = 1, convex and decreasing in k, so Newton
    from k=1 converges monotonically in a handful of steps to the same root
    (tests pin the two to agree). Anything else defers to devig_lib."""
    total = ia + ib
    if DEVIG_METHOD != "power" or total <= 1.0 or not (0.0 < ia < 1.0 and 0.0 < ib < 1.0):
        pa, pb = devig_lib.devig([ia, ib], DEVIG_METHOD)
        return pa, pb
    la, lb = math.log(ia), math.log(ib)
    k = 1.0
    for _ in range(50):
        xa, xb = ia ** k, ib ** k
        f = xa + xb - 1.0
        if abs(f) < 1e-12:
            break
        k -= f / (xa * la + xb * lb)
    else:
        pa, pb = devig_lib.devig([ia, ib], DEVIG_METHOD)
        return pa, pb
    xa, xb = ia ** k, ib ** k
    return xa / (xa + xb), xb / (xa + xb)


def _book_leg(quote) -> tuple[float | None, float | None, str | None]:
    """(bid, ask, problem) of one exchange leg from its (mid odds, executable
    odds) quote. The executable price is 1/ask; the mid sits halfway to the
    bid, so bid = 2*mid - ask."""
    mid_odds, exe_odds = quote
    if not mid_odds or mid_odds <= 1.0:
        return None, None, "no price"
    if exe_odds is None or exe_odds <= 1.0:
        return None, None, "no two-sided book"
    ask, mid = 1.0 / exe_odds, 1.0 / mid_odds
    if abs(ask - mid) < 1e-12:
        return None, ask, "no bid"  # ask-only side: price == executable
    if ask < mid:
        return None, None, "crossed book"
    return 2.0 * mid - ask, ask, None


def _weight(spread: float | None, base: float, floor: float) -> float:
    """predictfun `_weight_for_spread`: inverse spread, floored at the venue's
    tick, nothing past the cap."""
    if spread is None or base <= 0 or spread > _fair_max_spread + 1e-9:
        return 0.0
    return base / max(spread, floor)


def _source_inputs(quotes_a: dict, quotes_b: dict, exclude: str | None = None) -> list[SourceInput]:
    """Every reference venue quoting either leg, with its mids, widths and
    weights (0 + a `note` when it's out)."""
    out: list[SourceInput] = []
    for bookie in FAIR_SOURCES:
        qa, qb = quotes_a.get(bookie), quotes_b.get(bookie)
        if qa is None and qb is None:
            continue
        base = SOURCE_WEIGHTS.get(bookie, 1.0)
        own = "own price (excluded from its own fair)" if bookie == exclude else None
        if bookie in DEVIG_SOURCES:
            kind = "devig" if bookie == PINNACLE else "book"
            pa_odds = qa[0] if qa else None
            pb_odds = qb[0] if qb else None
            if not pa_odds or not pb_odds or pa_odds <= 1.0 or pb_odds <= 1.0:
                out.append(SourceInput(bookie, kind, None, None, None, None, 0.0, 0.0,
                                       note="prices only one side"))
                continue
            ia, ib = 1.0 / pa_odds, 1.0 / pb_odds
            total = ia + ib
            if bookie == PINNACLE:
                bad = None
                if not (1.0 <= total <= PINNACLE_MAX_OVERROUND):
                    bad = f"overround {(total - 1) * 100:+.1f}% -- mis-keyed pair?"
                elif total - 1.0 > _fair_max_spread + 1e-9:
                    bad = f"hold {(total - 1) * 100:.1f}% over the {_fair_max_spread * 100:g}c cutoff"
                pa, pb = _devig_pair(ia, ib)
                margin = max(total - 1.0, 0.0)
                w = 0.0 if bad or own else base / max(margin, TICK)
                out.append(SourceInput(bookie, kind, pa, pb, margin, margin, w, w,
                                       ask_a=ia, ask_b=ib, note=bad or own))
                continue
            # 4casters: a synthetic bid/ask off two best-of-books prices.
            bid_a, bid_b = 1.0 - ib, 1.0 - ia
            spread = total - 1.0
            bad = None
            if spread < 0:
                bad = "self-crossed (its two sides' books disagree)"
            elif spread > _fair_max_spread + 1e-9:
                bad = f"too wide ({spread * 100:.1f}c)"
            mid_a = (ia + bid_a) / 2.0 if spread >= 0 else None
            mid_b = (ib + bid_b) / 2.0 if spread >= 0 else None
            w = 0.0 if bad or own else _weight(spread, base, TICK)
            out.append(SourceInput(bookie, kind, mid_a, mid_b, spread, spread, w, w,
                                   bid_a, ia, bid_b, ib, note=bad or own))
            continue
        # Exchange: each leg on its own book.
        tick = SOURCE_TICKS.get(bookie, TICK)
        legs = []
        problems = []
        for q in (qa, qb):
            if q is None:
                legs.append((None, None, None, None, 0.0))
                continue
            bid, ask, problem = _book_leg(q)
            if problem:
                problems.append(problem)
                legs.append((bid, ask, None, None, 0.0))
                continue
            spread = ask - bid
            if spread > _fair_max_spread + 1e-9:
                problems.append(f"too wide ({spread * 100:.1f}c)")
            legs.append((bid, ask, (bid + ask) / 2.0, spread, _weight(spread, base, tick)))
        (bid_a, ask_a, mid_a, sp_a, w_a), (bid_b, ask_b, mid_b, sp_b, w_b) = legs
        note = "; ".join(dict.fromkeys(problems)) or None
        if mid_a is not None and mid_b is not None and not (
            EXCHANGE_PAIR_SUM[0] <= mid_a + mid_b <= EXCHANGE_PAIR_SUM[1]
        ):
            note = f"legs sum to {(mid_a + mid_b) * 100:.0f}% -- mis-keyed?"
            w_a = w_b = 0.0
        if base <= 0:
            note = _ZERO_WEIGHT_WHY.get(bookie, "weight 0")
        if own:
            note, w_a, w_b = own, 0.0, 0.0
        out.append(SourceInput(bookie, "book", mid_a, mid_b, sp_a, sp_b, w_a, w_b,
                               bid_a, ask_a, bid_b, ask_b, note))
    return out


def _crosses(inputs: list[SourceInput]) -> list[tuple[str, float, str, float]]:
    """predictfun `_venue_crosses` over the two-sided books in the blend: every
    (bid venue, bid, ask venue, ask) where one bids >= VENUE_CROSS_MAX over
    another's ask. No size gate -- sizes aren't carried.

    Both legs are checked, as predictfun does by running blend_fair per leg.
    On a binary venue (Kalshi, Polymarket) the complement's book mirrors the
    row's, so a leg-b cross repeats a leg-a one; Betfair's runners and the
    soft-book screens price each side on its own book, so a cross can exist on
    the complement alone. A leg-b cross is reported with its probabilities as
    quoted on that leg, venues tagged "(other side)", and is dropped when it
    only mirrors a leg-a cross already listed."""
    out: list[tuple[str, float, str, float]] = []
    mirrored: set[tuple[str, str]] = set()
    for leg in ("a", "b"):
        books = [
            (s.bookie, getattr(s, f"bid_{leg}"), getattr(s, f"ask_{leg}"))
            for s in inputs
            if s.kind == "book" and getattr(s, f"weight_{leg}") > 0
            and getattr(s, f"bid_{leg}") is not None and getattr(s, f"ask_{leg}") is not None
        ]
        for xb, xbid, _ in books:
            for yb, _, yask in books:
                if xb == yb or xbid - yask < VENUE_CROSS_MAX - 1e-9:
                    continue
                if leg == "a":
                    out.append((xb, xbid, yb, yask))
                    # x bidding over y's ask on a = y bidding over x's ask on b.
                    mirrored.add((yb, xb))
                elif (xb, yb) not in mirrored:
                    out.append((f"{xb} (other side)", xbid, f"{yb} (other side)", yask))
    return out


def _blend(inputs: list[SourceInput]) -> tuple[FairPair | None, list]:
    """(fair or None, venue crosses that blanked it)."""
    crossed = _crosses(inputs)
    if crossed:
        return None, crossed
    wa = sum(s.weight_a for s in inputs if s.mid_a is not None)
    wb = sum(s.weight_b for s in inputs if s.mid_b is not None)
    if wa <= 0 or wb <= 0:
        return None, []
    fa = sum(s.mid_a * s.weight_a for s in inputs if s.mid_a is not None) / wa
    fb = sum(s.mid_b * s.weight_b for s in inputs if s.mid_b is not None) / wb
    if fa <= 0 or fb <= 0:
        return None, []
    pa, pb = _devig_pair(fa, fb)
    used = tuple(s.bookie for s in inputs if s.weight_a > 0 or s.weight_b > 0)
    return FairPair(pa, pb, used, tuple(inputs), fa, fb), []


def _source_probs(quotes_a: dict, quotes_b: dict, exclude: str | None = None) -> FairPair | None:
    return _blend(_source_inputs(quotes_a, quotes_b, exclude))[0]


def _pairs(rows: list, align_key: str) -> list[tuple[object, object]]:
    """Complementary row pairs. Moneyline: the two team rows. Line: team X at
    p with the OTHER team at -p. Total: Over p with Under p (no team)."""
    out = []
    if align_key == "match_winner":
        team_rows = [r for r in rows if r.team and r.point is None and not r.marker]
        if len(team_rows) == 2 and team_rows[0].team != team_rows[1].team:
            out.append((team_rows[0], team_rows[1]))
        return out
    if align_key in PLAYER_PROP_KEYS:
        # A player's Over p with that same player's Under p. Each row's
        # subject is its representative book's spelling, so the two sides are
        # compared with names_match -- and only a UNIQUE match pairs (two
        # candidate Unders, e.g. a "J Hill" that fits two players, pair none).
        overs = [r for r in rows if r.marker == "over" and r.point is not None and r.subject]
        unders = [r for r in rows if r.marker == "under" and r.point is not None and r.subject]
        # Bucketed by line (and its neighbours, so a sub-1e-9 float wobble
        # still meets): the same pairs, in the same order, as comparing every
        # Over with every Under -- which was O(n^2) per market (2026-11-06).
        def buckets(xs):
            out_b: dict[int, list] = {}
            for x in xs:
                out_b.setdefault(round(x.point * 1e6), []).append(x)
            return out_b

        def near(b, point):
            # Order is irrelevant: a pair is only taken when exactly one matches.
            k = round(point * 1e6)
            return [x for kk in (k - 1, k, k + 1) for x in b.get(kk, ())]

        ub, ob = buckets(unders), buckets(overs)
        for r in overs:
            if abs((r.point % 1.0) - 0.5) > 1e-9:
                continue
            hits = [u for u in near(ub, r.point) if abs(u.point - r.point) < 1e-9 and names_match(r.subject, u.subject)]
            if len(hits) == 1:
                back = [o for o in near(ob, r.point) if abs(o.point - r.point) < 1e-9
                        and names_match(o.subject, hits[0].subject)]
                if len(back) == 1:
                    out.append((r, hits[0]))
        return out
    if align_key.endswith("_total_points"):
        overs = {r.point: r for r in rows if r.marker == "over" and r.point is not None and not r.team}
        unders = {r.point: r for r in rows if r.marker == "under" and r.point is not None and not r.team}
        for p, r in overs.items():
            if p in unders and abs((p % 1.0) - 0.5) < 1e-9:
                out.append((r, unders[p]))
        return out
    # spread
    by_key = {}
    for r in rows:
        if r.team and r.point is not None and not r.marker:
            by_key.setdefault((r.team, round(r.point, 2)), r)
    seen = set()
    for (team, p), r in by_key.items():
        if abs((abs(p) % 1.0) - 0.5) > 1e-9:
            continue  # whole line: can push
        for (team2, p2), r2 in by_key.items():
            if team2 != team and abs(p2 + p) < 1e-9:
                key = frozenset(((team, p), (team2, p2)))
                if key not in seen:
                    seen.add(key)
                    out.append((r, r2))
    return out


def _market_label(align_key: str) -> str:
    return label_for(align_key, fallback=align_key)


def find_ev(
    lines_by_category: dict[str, dict[str, list[PropLine]]],
    bookie_order: list[str],
    sport: str,
    min_ev: float = 0.0,
    bettable: frozenset[str] = BETTABLE,
    require_confident: bool = True,
    tape: list | None = None,
) -> list[EvRow]:
    """Every bettable price at or above `min_ev` across one match's
    verified two-way markets. `lines_by_category` is {align_key: {bookie:
    [PropLine]}} for the match (see DataStore.ev_snapshot). With `tape` a
    list, (align_key, tape_records(...)) is appended per market: the raw
    model input, for ev_tape."""
    found: list[EvRow] = []
    for align_key in ev_align_keys(sport):
        lines_by_bookie = lines_by_category.get(align_key)
        if not lines_by_bookie:
            continue
        rows = build_outcome_rows(lines_by_bookie, bookie_order, align_key, format_cells=False, sport=sport)
        if tape is not None:
            tape.append((align_key, tape_records(rows, align_key)))
        for ev_rows in evaluate_rows(rows, align_key, sport, min_ev, bettable, require_confident)[0].values():
            found.extend(ev_rows)
    found.sort(key=lambda r: -r.ev)
    return found


def tape_records(rows: list, align_key: str) -> tuple[tuple[str, str], ...]:
    """One market's OutcomeRows as the market tape stores them (ev_tape):
    ((label, json), ...), one per outcome, json = everything the fair/EV
    maths reads off the row, so a backtest can rebuild the row and re-run
    any model on it: its pairing identity (team/point/marker/subject), the
    complement `_pairs` gave it ("pair", null when unpaired), and per book
    [executable price, headline/mid odds, executable odds or null, depth
    ({"l": levels, "max": max stake} or null), top size or null, via or
    null] -- `quotes` is exactly what _source_inputs reads -- and
    Polymarket's CLOB token ("poly_token") where it quotes. Pure; the
    strings are compared by the tape to write only outcomes that moved."""
    import json

    partner: dict[int, str] = {}
    for a, b in _pairs(rows, align_key):
        partner[id(a)], partner[id(b)] = b.label, a.label
    out = []
    for r in rows:
        books = {}
        depth = getattr(r, "depth", None) or {}
        sizes = getattr(r, "sizes", None) or {}
        vias = getattr(r, "vias", None) or {}
        for b, price in r.prices.items():
            mid, exe = r.quotes.get(b, (None, None))
            books[b] = [price, mid, exe, depth.get(b), sizes.get(b), vias.get(b)]
        rec = {
            "team": r.team, "point": r.point, "marker": r.marker, "subject": r.subject,
            "pair": partner.get(id(r)), "b": books,
        }
        refs = getattr(r, "book_refs", None) or {}
        if "polymarket" in refs:
            # Its CLOB token: ev_tape streams the book (polymarket_ws) and
            # logs its depth against this outcome.
            rec["poly_token"] = refs["polymarket"][1]
        rest = {b: f"{refs[b][0]}|{refs[b][1]}" for b in REST_DEPTH_BOOKS if b in refs}
        if rest:
            # "{market}|{side}" per REST-polled venue (rest_depth.py): Kalshi
            # "TICKER|yes", Poly US "slug|long" -- ev_tape logs those books'
            # ladders against this outcome.
            rec["refs"] = rest
        out.append((r.label, json.dumps(rec, separators=(",", ":"), sort_keys=True, default=list)))
    return tuple(out)


def evaluate_rows(
    rows: list,
    align_key: str,
    sport: str,
    min_ev: float = 0.0,
    bettable: frozenset[str] = BETTABLE,
    require_confident: bool = True,
) -> tuple[dict[int, list[EvRow]], dict[int, FairPair]]:
    """The EV pass over one market's already-built OutcomeRows (find_ev's
    core, also run by the detail sheet on the exact rows it renders, so the
    sheet and the +EV board can't disagree). Returns ({id(row): EvRows at or
    above min_ev, best first}, {id(row): the pair's fair with no book
    excluded, for the sheet's Fair column}). Only ev_align_keys markets."""
    by_row: dict[int, list[EvRow]] = {}
    fairs: dict[int, FairPair] = {}
    if align_key not in ev_align_keys(sport):
        return by_row, fairs
    market = _market_label(align_key)
    for row_a, row_b in _pairs(rows, align_key):
        for row, other in ((row_a, row_b), (row_b, row_a)):
            whole = _source_probs(row.quotes, other.quotes)
            if whole is not None and (not require_confident or confident(whole.sources)):
                fairs[id(row)] = whole

            def _explain(row=row, other=other):
                return explain(row, other, align_key, sport, bettable)

            depth = None  # row_depth(row), built once on the row's first EV row
            for bookie, price in row.prices.items():
                if bookie not in bettable or price is None or price <= MIN_PRICE:
                    continue
                fair = whole if bookie not in FAIR_SOURCES else _source_probs(row.quotes, other.quotes, exclude=bookie)
                if fair is None or (require_confident and not confident(fair.sources)):
                    continue
                p = fair.prob_a
                if abs(1.0 / price - p) > MAX_DISAGREEMENT:
                    continue  # stale or mis-keyed, not an edge
                net = after_fee_price(bookie, price, sport)
                ev = net * p - 1.0
                if ev < min_ev:
                    continue
                if depth is None:
                    depth = row_depth(row)
                by_row.setdefault(id(row), []).append(EvRow(
                    align_key=align_key,
                    market=market,
                    outcome=row.label,
                    bookie=bookie,
                    price=price,
                    net_price=net,
                    fair_price=1.0 / p,
                    fair_prob=p,
                    ev=ev,
                    sources=fair.sources,
                    other_prices={b: v for b, v in row.prices.items() if b != bookie},
                    depth=depth,
                    opp_prices=other.prices,
                    poly_token=(getattr(row, "book_refs", None) or {}).get(bookie, (None, None))[1]
                    if bookie == "polymarket" else None,
                    fair_pair=fair,
                    explain=_explain,
                ))
    for ev_rows in by_row.values():
        ev_rows.sort(key=lambda r: -r.ev)
    return by_row, fairs


def _r(x: float | None, nd: int = 4) -> float | None:
    return None if x is None else round(x, nd)


def depth_stake(bookie: str, size: float | None, price: float | None) -> float | None:
    """Dollars stakeable at `price` (executable decimal odds) given the book's
    reported top-of-book size (shares for SHARE_SIZED venues, stake otherwise)."""
    if size is None or size <= 0 or not price or price <= 1.0:
        return None
    return size / price if bookie in SHARE_SIZED else size


def row_depth(row) -> dict[str, dict]:
    """{bookie: {"l": [[odds, $ stakeable], ...] (<= 3, best first), "max":
    declared max stake}} for every book on an OutcomeRow that reported any
    liquidity: its own ladder (PropOutcome.levels), else one level from its
    top-of-book size (depth_stake), plus Pinnacle-style declared limits."""
    out: dict[str, dict] = {}
    prices = row.prices
    for bookie, d in (getattr(row, "depth", None) or {}).items():
        lv = d.get("l")
        out[bookie] = {
            "l": [[round(o, 4), round(st, 2)] for o, st in lv[:3]] if lv else None,
            "max": d.get("max"),
        }
    for bookie, size in (getattr(row, "sizes", None) or {}).items():
        if bookie in out and out[bookie]["l"]:
            continue
        st = depth_stake(bookie, size, prices.get(bookie))
        if st is not None:
            out.setdefault(bookie, {"l": None, "max": None})["l"] = [[round(prices[bookie], 4), round(st, 2)]]
    return out


def kelly_fraction(net_price: float | None, prob: float | None) -> float | None:
    """Full-Kelly bankroll fraction for backing at `net_price` (after fees)
    with true win probability `prob`; None when there's no edge."""
    if not net_price or net_price <= 1.0 or prob is None:
        return None
    f = (prob * net_price - 1.0) / (net_price - 1.0)
    return f if f > 0 else None


def ladder_depth(asks: list[tuple[float, float]], bookie: str, fair_prob: float | None,
                 sport: str | None = None, max_levels: int = 8) -> dict:
    """A share-priced ask ladder [(price per $1 share, shares)], best first,
    as stakeable dollars: each level's stake, odds, after-fee EV against
    `fair_prob`, and `plus_ev` = the total stake you could take walking the
    book before a level stops being +EV (stops at the first that isn't)."""
    levels, plus_ev, still_plus = [], 0.0, fair_prob is not None
    for px, shares in asks:
        if not (0.0 < px < 1.0) or shares <= 0:
            continue
        odds = 1.0 / px
        stake = shares * px
        ev = after_fee_price(bookie, odds, sport) * fair_prob - 1.0 if fair_prob is not None else None
        if still_plus and ev is not None and ev > 0:
            plus_ev += stake
        else:
            still_plus = False
        if len(levels) < max_levels:
            levels.append({"price": _r(odds, 3), "stake": round(stake, 2), "ev": _r(ev)})
    return {
        "top": levels[0]["stake"] if levels else None,
        "plus_ev": round(plus_ev, 2) if fair_prob is not None else None,
        "levels": levels,
    }


def explain(row, other, align_key: str, sport: str, bettable: frozenset[str] = BETTABLE) -> dict:
    """Everything behind one outcome's fair and EV, as a JSON-ready dict: each
    reference venue's input (mid / bid-ask / margin, weight and share of the
    blend, or why it's out), and every book quoting the outcome (its price,
    its price on the other side, its hold, and EV against the fair it'd be
    measured against -- its own quote excluded, as in evaluate_rows)."""
    inputs = _source_inputs(row.quotes, other.quotes)
    vias = getattr(row, "vias", None) or {}
    opp_vias = getattr(other, "vias", None) or {}
    via_books = getattr(row, "via_books", None) or {}
    opp_via_books = getattr(other, "via_books", None) or {}

    def _books_list(v):
        return [[name, _r(odds, 3), age] for name, odds, age in v] if v else None

    fair, crossed = _blend(inputs)
    total_w = sum(s.weight_a for s in inputs if s.mid_a is not None)
    sources = [
        {
            "bookie": s.bookie,
            "kind": s.kind,
            "prob": _r(s.mid_a),
            "opp_prob": _r(s.mid_b),
            "bid": _r(s.bid_a),
            "ask": _r(s.ask_a),
            "width": _r(s.width_a),
            "weight": _r(s.weight_a, 2),
            "share": _r(s.weight_a / total_w if total_w > 0 and s.mid_a is not None else 0.0, 4),
            "note": s.note,
            "via": vias.get(s.bookie),
            "opp_via": opp_vias.get(s.bookie),
        }
        for s in inputs
    ]
    sources.sort(key=lambda s: (-(s["share"] or 0.0), s["bookie"]))

    books = []
    for bookie in dict.fromkeys([*row.prices, *other.prices]):
        price = row.prices.get(bookie)
        opp = other.prices.get(bookie)
        quote = row.quotes.get(bookie)
        entry = {
            "bookie": bookie,
            "price": _r(price, 3),
            "mid": _r(quote[0], 3) if quote and quote[1] is not None and quote[0] != price else None,
            "opp_price": _r(opp, 3),
            "hold": _r(1.0 / price + 1.0 / opp - 1.0) if price and opp else None,
            "bettable": bookie in bettable,
            "source": bool(fair and bookie in fair.sources),
            "net_price": None,
            "ev": None,
            "fair_prob": None,
            "depth": _r(depth_stake(bookie, (getattr(row, "sizes", None) or {}).get(bookie), price), 2),
            "kelly": None,
            "kelly_stake": None,
            "opp_depth": _r(depth_stake(bookie, (getattr(other, "sizes", None) or {}).get(bookie), opp), 2),
            "poly_token": None,
            "opp_poly_token": None,
            "poly_venue": bookie if bookie in ("polymarket", "polymarket_us") else None,
            "via": vias.get(bookie),
            "opp_via": opp_vias.get(bookie),
            # Aggregator screens listing every book (bestbook): [[book, odds,
            # age], ...] best first, each side. Display-only.
            "via_books": _books_list(via_books.get(bookie)),
            "opp_via_books": _books_list(opp_via_books.get(bookie)),
        }
        if bookie in ("polymarket", "polymarket_us"):
            # Live ladder fetched on demand (/api/ev/poly_depth): Polymarket's
            # outcome token, or Poly US's "{market slug}|{long|short}".
            refs = getattr(row, "book_refs", None) or {}
            opp_refs = getattr(other, "book_refs", None) or {}
            tok = (lambda r: r[1]) if bookie == "polymarket" else (lambda r: f"{r[0]}|{r[1]}")
            if price and refs.get(bookie):
                entry["poly_token"] = tok(refs[bookie])
            if opp and opp_refs.get(bookie):
                entry["opp_poly_token"] = tok(opp_refs[bookie])
        if price:
            own_fair = fair if bookie not in FAIR_SOURCES else _source_probs(row.quotes, other.quotes, exclude=bookie)
            if own_fair is not None:
                net = after_fee_price(bookie, price, sport)
                entry["net_price"] = _r(net, 3) if abs(net - price) > 1e-9 else None
                entry["fair_prob"] = _r(own_fair.prob_a)
                entry["ev"] = _r(net * own_fair.prob_a - 1.0)
                f = kelly_fraction(net, own_fair.prob_a)
                if f is not None and bookie in bettable:
                    entry["kelly"] = _r(f)
                    entry["kelly_stake"] = round(f * KELLY_BANKROLL, 2)
        books.append(entry)
    # Arb %: each book's price on this outcome against the best after-fee
    # price anyone (bettable or not -- Novig/Kalshi count) has on the other
    # side, as guaranteed profit 1/(1/a + 1/b) - 1 (negative = no arb).
    opp_net = {
        b: after_fee_price(b, p, sport) for b, p in other.prices.items() if p and p > MIN_PRICE
    }
    best_opp = max(opp_net.items(), key=lambda kv: kv[1]) if opp_net else None
    for entry in books:
        price = entry["price"]
        entry["arb"] = entry["arb_with"] = None
        if best_opp and price and price > MIN_PRICE:
            net = after_fee_price(entry["bookie"], row.prices[entry["bookie"]], sport)
            entry["arb"] = _r(1.0 / (1.0 / net + 1.0 / best_opp[1]) - 1.0)
            entry["arb_with"] = best_opp[0]
    books.sort(key=lambda b: -(b["price"] or 0.0))

    return {
        "outcome": row.label,
        "opposite": other.label,
        "market": _market_label(align_key),
        "fair_prob": _r(fair.prob_a) if fair else None,
        "fair_price": _r(1.0 / fair.prob_a, 3) if fair else None,
        "raw_prob": _r(fair.raw_a) if fair else None,
        "raw_opp_prob": _r(fair.raw_b) if fair else None,
        "confident": bool(fair and confident(fair.sources)),
        "crossed": [[a, _r(b), c, _r(d)] for a, b, c, d in crossed],
        "devig": DEVIG_METHOD,
        "bankroll": KELLY_BANKROLL,
        "sport": sport,
        "max_spread": _fair_max_spread,
        "sources": sources,
        "books": books,
    }


def fair_calc(pair: "FairPair | None", inputs=None, crossed=None, approx: str | None = None) -> dict | None:
    """One fair's whole calculation, JSON-ready and compact, for the +EV
    archive to show how a bet's opening / closing fair was reached: every
    venue's quote on both legs (bid/ask or price), its mid, width, weight and
    share of each leg's blend (0 + why when it sat out), the two blended
    legs before the pair devig, and the devigged result. `pair` None with
    `crossed` = the fair was blanked by a venue cross. `approx` says why a
    rebuilt calculation (reconstruct_fair_calc) may not be exactly what ran."""
    inputs = list(pair.inputs) if pair is not None else list(inputs or ())
    if pair is None and not inputs:
        return None
    wa = sum(s.weight_a for s in inputs if s.mid_a is not None)
    wb = sum(s.weight_b for s in inputs if s.mid_b is not None)
    src = [
        {
            "b": s.bookie, "k": s.kind,
            "bid": _r(s.bid_a), "ask": _r(s.ask_a), "obid": _r(s.bid_b), "oask": _r(s.ask_b),
            "mid": _r(s.mid_a), "omid": _r(s.mid_b), "w": _r(s.width_a), "ow": _r(s.width_b),
            "wt": _r(s.weight_a, 3), "owt": _r(s.weight_b, 3),
            "sh": _r(s.weight_a / wa, 4) if wa > 0 and s.mid_a is not None else 0.0,
            "osh": _r(s.weight_b / wb, 4) if wb > 0 and s.mid_b is not None else 0.0,
            "note": s.note,
        }
        for s in inputs
    ]
    src.sort(key=lambda x: (-(x["sh"] or 0.0), x["b"]))
    out = {
        "src": src,
        "raw": [_r(pair.raw_a), _r(pair.raw_b)] if pair is not None else None,
        "fair": [_r(pair.prob_a), _r(pair.prob_b)] if pair is not None else None,
        "devig": DEVIG_METHOD,
        "max_spread": _fair_max_spread,
    }
    if crossed:
        out["crossed"] = [[a, _r(b), c, _r(d)] for a, b, c, d in crossed]
    if approx:
        out["approx"] = approx
    return out


def reconstruct_fair_calc(prices_a: dict, prices_b: dict, exclude: str | None = None) -> dict | None:
    """A fair's calculation rebuilt from recorded EXECUTABLE prices on the two
    legs ({bookie: decimal odds}) -- for archived bets opened before the
    recorder kept the calculation itself (2026-11-05). Pinnacle and the
    best-of-books screens price exactly as they did (their quote is one price
    a side). An exchange's mid needs its bid, which was never recorded: it's
    taken as 1 - its own ask on the other leg (exact on a binary book --
    Kalshi, Polymarket, Novig, 4casters -- close on Betfair's), so the result
    is flagged approximate when an exchange is in it."""
    quotes_a: dict = {}
    quotes_b: dict = {}
    exch = False
    for bookie in FAIR_SOURCES:
        pa, pb = prices_a.get(bookie), prices_b.get(bookie)
        if bookie in DEVIG_SOURCES:
            if pa:
                quotes_a[bookie] = (pa, None)
            if pb:
                quotes_b[bookie] = (pb, None)
            continue
        for mine, theirs, quotes in ((pa, pb, quotes_a), (pb, pa, quotes_b)):
            if not mine or mine <= 1.0:
                continue
            ask = 1.0 / mine
            if theirs and theirs > 1.0:
                bid = 1.0 - 1.0 / theirs
                mid = (ask + bid) / 2.0
                quotes[bookie] = (1.0 / mid if 0.0 < mid < 1.0 else mine, mine)
                exch = True
            else:
                quotes[bookie] = (mine, mine)  # ask only: no bid known
    if not quotes_a and not quotes_b:
        return None
    inputs = _source_inputs(quotes_a, quotes_b, exclude=exclude)
    pair, crossed = _blend(inputs)
    approx = ("rebuilt from recorded prices; each exchange's bid taken as 1 - its ask on the other side"
              if exch else "rebuilt from recorded prices")
    return fair_calc(pair, inputs, crossed, approx=approx)


def lines_by_category_for_match(
    props_by_bookie: dict[str, list[PropCategory]],
) -> dict[str, dict[str, list[PropLine]]]:
    out: dict[str, dict[str, list[PropLine]]] = {}
    for bookie, cats in props_by_bookie.items():
        for cat in cats:
            out.setdefault(cat.align_key, {}).setdefault(bookie, []).extend(cat.lines)
    return out

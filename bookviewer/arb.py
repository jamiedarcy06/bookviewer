"""Arbitrage detection: does backing every outcome of a market, each at its
best available cross-bookie price, guarantee a profit regardless of result?

A market arbs when the sum of (1 / best executable price) across its
outcomes is under 1. Polymarket's tradeable price for backing a side is
its ask/offer, never the bid/ask midpoint (see
NormalizedEvent.executable_odds_a/b and PropOutcome.executable_price,
which this reads through) -- per the user's own trading rule: buy at the
offer, sell at the bid.
"""
from __future__ import annotations

from dataclasses import dataclass

from .matching import MatchedEvent
from .models import NormalizedEvent
from .text_normalize import names_match

# Books this user can actually place bets on and collect from: the onshore
# Australian corporate bookmakers, Polymarket (offshore, but the user can bet
# on it), and Betfair (the user has an account there -- its exchange back
# prices are takeable, with commission netted out per sport, see
# after_fee_price). An arb is only "realisable" when every one of its legs
# lands on these. An arb that needs a book outside this set (Pinnacle, Kalshi)
# still shows, flagged as one the user can't take.
#
# Lives here rather than in the UI because both the display layer (web/render.py)
# and the background arb scanner have to agree on it, and the scanner is core
# logic that shouldn't depend on the presentation layer.
USABLE_BOOKIES = {
    "polymarket",
    "betfair",
    "sportsbet",
    "tab",
    "tabtouch",
    "ladbrokes",
    "betr",
    "betright",
    "pointsbet",
    "unibet",
    "tradiebet",
    "picklebet",
    "palmerbet",
    "playup",
    "crownbet",
    "fourcasters",
}

# Smallest edge that still counts as a *green* (takeable) arb. The UI prints
# every edge as `{edge*100:+.1f}%` (see web/render, arb_modal.js), so any
# positive edge under 0.05% rounds to a displayed "+0.0%". An arb that reads
# "0.0% profit" is a breakeven in all but the reciprocal's trailing digits --
# not worth calling out as green even when every leg lands on a usable book.
# It still arbs, so it stays a yellow arb (realisable, but no real edge) rather
# than being dropped. Threshold is 0.05 percentage points = 0.0005 as a
# fraction, the boundary at which +.1f stops rounding to 0.0.
MIN_GREEN_EDGE = 0.0005


def is_worthwhile_edge(edge: float | None) -> bool:
    """True when `edge` is a realisable arb whose return doesn't round away to
    a displayed "0.0%" -- the gate between a green (takeable) arb and a yellow
    one. None (no arb at all) is never worthwhile. See MIN_GREEN_EDGE."""
    return edge is not None and edge >= MIN_GREEN_EDGE


POLYMARKET = "polymarket"
# Polymarket's sports taker fee. A fill of C shares at share-price p (= 1 /
# decimal-odds) is charged C * RATE * p * (1 - p) USDC at trade time -- the
# symmetric-around-50c schedule from docs.polymarket.com/trading/fees ("Fee
# Structure V2"). Backing a side of an arb is always a taker fill (we buy at
# the ask), so it always applies. RATE is the sports-category rate; other
# categories carry their own. Makers pay nothing, but an arb leg can't wait
# to be a maker, so we always price it as a taker.
POLYMARKET_SPORTS_FEE_RATE = 0.05

POLYMARKET_US = "polymarket_us"
# Polymarket US (the CFTC-regulated US exchange, a separate venue) charges a
# taker fee of THETA * C * p * (1 - p) on C contracts at price p -- the same
# shape as Polymarket's, with THETA = 0.0695 (docs.polymarket.us/fees,
# effective 2026-10-19; Table Tennis alone is 0.10). Backing at the ask is
# always a taker fill. Not a USABLE_BOOKIES book (US KYC), but its after-fee
# price is what the EV breakdown shows for it.
POLYMARKET_US_TAKER_FEE_RATE = 0.0695
_SHARE_FEE_RATES = {POLYMARKET: POLYMARKET_SPORTS_FEE_RATE, POLYMARKET_US: POLYMARKET_US_TAKER_FEE_RATE}

BETFAIR = "betfair"
# 4casters' exchange: taker commission on winnings (docs.4casters.io fills:
# win 99 vs winWithoutCommission 100), sport-independent.
FOURCASTERS = "fourcasters"
FOURCASTERS_COMMISSION = 0.01
# Betfair (the exchange) charges commission on net market winnings, at a
# "Market Base Rate" set per sport -- not a per-trade cost like Polymarket's,
# but it lands on the same after-fee footing here. A back bet at decimal odds
# O returns a profit of (O - 1) per unit staked when it wins, so commission c
# reduces the effective decimal odds to 1 + (O - 1) * (1 - c) (the net payout
# per unit staked). Because an arb pays out on exactly one leg, pricing every
# Betfair leg at these commission-adjusted odds captures the worst case -- the
# side backed on Betfair is the one that wins, so the commission is actually
# charged; if the arb still clears there, it clears whichever side wins.
#
# Rates confirmed with the user (2026-07-25): Betfair AU's sport Market Base
# Rate is 6% (tennis, baseball/MLB, AFL -- and international racing, not carried
# here), except NRL at 10%. A sport not in this map has no known rate, so its
# Betfair legs are left at their raw price (see after_fee_price) -- callers are
# expected to pass the sport, so this is a safety fallback, not a normal path.
#
# NFL (American football) uses 6% here: Betfair AU groups the US/international
# sports (tennis, baseball, American football) at the 6% base rate, with NRL
# the local 10% outlier. Left at 6% pending the same explicit user confirmation
# the others got -- if it turns out different, only this one number changes.
#
# Tennis 6% confirmed live against the account statement (getAccountStatement,
# 2026-07-26): two settled tennis wins were charged 6% and 5.98% commission,
# the sub-6% leg a points/rounding artifact (discountRate was 0). The 6% model
# reconciled the Betfair wallet to the cent.
BETFAIR_COMMISSION_BY_SPORT = {
    "tennis": 0.06,
    "mlb": 0.06,
    "afl": 0.06,
    "nrl": 0.10,
    "nfl": 0.06,
    # NBA: assumed 6% like the other US sports (unconfirmed against the
    # account statement, same caveat as NFL).
    "nba": 0.06,
    # College basketball / football: same assumed 6% US-sports base rate.
    "ncaab": 0.06,
    "ncaaf": 0.06,
    # Racing's Betfair commission is actually PER STATE where the race is run
    # (thoroughbred 10% NSW/ACT, 8% elsewhere; harness 8%) -- see
    # racing.betfair_racing_commission, which the displayed back/lay arb uses.
    # This flat entry only feeds the legacy whole-field dutch (race_win_dutch,
    # no longer shown in the UI) via after_fee_price, which takes a sport not a
    # state; it's pinned at the conservative 10% max so that path can't overstate
    # a Betfair-backed dutch edge.
    "racing": 0.10,
}

# Books that accept an arbitrary (fractional) stake, so a stake plan never
# snaps their leg to the $5 grid every corporate book needs -- Polymarket
# (USDC, any size) and the Betfair exchange (stake to the cent). A leg on one
# of these is instead used as the balancing leg that soaks up the corporate
# legs' rounding, so a thin edge isn't lost to a $5 nudge (see
# arb_plan._round_stakes / _rebalance_free_legs). Kalshi is also fractional but
# isn't a USABLE_BOOKIES book, so it never ends up a backed leg to size.
FRACTIONAL_STAKE_BOOKIES = frozenset({POLYMARKET, BETFAIR})


def after_fee_price(bookie: str, price: float, sport: str | None = None) -> float:
    """`price` (best executable decimal odds for backing one side) reduced to
    what that book actually pays once its fee/commission is taken out. Only
    Polymarket and Polymarket US (taker fees), Betfair (commission on winnings, per `sport`)
    and 4casters (1% taker commission on winnings, the Betfair formula) charge one; every other book returns `price` unchanged ("the displayed
    price is itself takeable").

    Polymarket: the fee raises a share's effective cost from p = 1/price to
    p * (1 + RATE * (1 - p)) USDC, so the odds you really collect are the
    reciprocal of that. Worked: p=0.50 (odds 2.00), rate 0.05 -> effective
    cost 0.5*(1+0.05*0.5)=0.5125, odds 1/0.5125 = 1.951.

    Betfair: commission c (from BETFAIR_COMMISSION_BY_SPORT[sport]) is charged
    on the (O - 1) profit of a winning back, so the net decimal odds are
    1 + (O - 1) * (1 - c). Worked: O=2.00, c=0.06 -> 1 + 1.00*0.94 = 1.94.
    With no known rate for `sport` (or sport None), the raw price is returned
    unchanged -- every production caller passes the sport."""
    if price <= 0.0:
        return price
    if (rate := _SHARE_FEE_RATES.get(bookie)) is not None:
        p = 1.0 / price
        return 1.0 / (p * (1.0 + rate * (1.0 - p)))
    if bookie == BETFAIR:
        rate = BETFAIR_COMMISSION_BY_SPORT.get(sport)
        if rate is None:
            return price
        return 1.0 + (price - 1.0) * (1.0 - rate)
    if bookie == FOURCASTERS:
        return 1.0 + (price - 1.0) * (1.0 - FOURCASTERS_COMMISSION)
    return price


def apply_fees(
    prices_per_outcome: list[dict[str, float]], sport: str | None = None
) -> list[dict[str, float]]:
    """Each outcome's {bookie: price} with every price dropped to its after-fee
    value (see after_fee_price) -- the prices an arb actually executes at.
    `sport` selects Betfair's commission rate (Polymarket's fee is
    sport-independent)."""
    return [
        {bookie: after_fee_price(bookie, price, sport) for bookie, price in prices.items()}
        for prices in prices_per_outcome
    ]


def raw_price_for_net_price(bookie: str, net_price: float, sport: str | None = None) -> float:
    """Inverse of after_fee_price: the raw decimal odds on `bookie` that net
    down to exactly `net_price` once its fee/commission is applied. Used to
    turn a target net (after-fee) payout back into "what price do I need to
    actually see on the book" -- e.g. arb_plan.leg_breakeven_price's "take >=
    X to stay in profit" hint for a not-yet-placed Betfair/Polymarket leg,
    where the naive total/stake figure understates what the book must
    actually quote once its cut is taken out. Every non-fee book (and
    Betfair with no known rate for `sport`) is its own inverse, matching
    after_fee_price's identity fallback there.

    Betfair: net = 1 + (raw-1)*(1-c) inverts in closed form to
    raw = 1 + (net-1)/(1-c).

    Polymarket: after_fee_price's fee formula has no closed-form inverse
    worth deriving by hand for a UI hint, so it's solved by bisection --
    after_fee_price is monotonic increasing in raw price over the whole real
    odds range (> 1.0), so a plain binary search on raw price converges
    exactly to the price whose after-fee value is net_price."""
    if net_price <= 0.0:
        return net_price
    if bookie == BETFAIR:
        rate = BETFAIR_COMMISSION_BY_SPORT.get(sport)
        if rate is None or rate >= 1.0:
            return net_price
        return 1.0 + (net_price - 1.0) / (1.0 - rate)
    if bookie in _SHARE_FEE_RATES:
        lo, hi = 1.0000001, max(net_price * 1.5, 1000.0)
        for _ in range(100):
            mid = (lo + hi) / 2.0
            if after_fee_price(bookie, mid, sport) < net_price:
                lo = mid
            else:
                hi = mid
        return hi
    return net_price


@dataclass(frozen=True)
class ArbLeg:
    bookie: str
    price: float  # best executable decimal odds for backing this side


@dataclass(frozen=True)
class MoneylineArb:
    """A realised moneyline arb: where to back each side, and the guaranteed
    edge. `leg_a` backs the representative event's side_a, `leg_b` its side_b
    -- so a caller that displays "side_a v side_b" from the same
    representative can line the two legs up with the two names directly."""

    edge: float
    leg_a: ArbLeg
    leg_b: ArbLeg


def _implied_total(prices_per_outcome: list[dict[str, float]]) -> float | None:
    """Sum of 1/best-price across outcomes. None if any outcome has no
    price at all -- a partial market isn't a real market."""
    total = 0.0
    for prices in prices_per_outcome:
        if not prices:
            return None
        total += 1.0 / max(prices.values())
    return total


def is_arb(
    prices_per_outcome: list[dict[str, float]], after_fees: bool = False, sport: str | None = None
) -> bool:
    """`prices_per_outcome`: one dict per outcome of a single market, each
    mapping bookie -> that bookie's executable decimal odds for backing
    that outcome. True if backing every outcome at the best price on offer
    for it (possibly a different bookie per outcome) implies a combined
    probability under 100%.

    With `after_fees`, every price is first dropped to what the book pays
    net of its fee/commission (see apply_fees; `sport` selects Betfair's
    commission rate) -- so a market that only arbs on a Polymarket or Betfair
    headline price, but not once its fee/commission is charged, reads as no
    arb."""
    if len(prices_per_outcome) < 2:
        return False
    if after_fees:
        prices_per_outcome = apply_fees(prices_per_outcome, sport)
    total = _implied_total(prices_per_outcome)
    return total is not None and total < 1.0


def arb_edge(
    prices_per_outcome: list[dict[str, float]], after_fees: bool = False, sport: str | None = None
) -> float | None:
    """Guaranteed profit as a fraction of total stake when backing every
    outcome at its best available price, staked in proportion to each
    outcome's implied probability so every outcome pays out the same
    amount -- e.g. 0.023 means a 2.3% return no matter which outcome wins.
    None if `prices_per_outcome` doesn't arb. `after_fees` nets Polymarket's
    taker fee and Betfair's per-`sport` commission out of the edge first (see
    is_arb)."""
    if after_fees:
        prices_per_outcome = apply_fees(prices_per_outcome, sport)
    if not is_arb(prices_per_outcome):
        return None
    return 1.0 / _implied_total(prices_per_outcome) - 1.0


def _aligned_with(rep: NormalizedEvent, event: NormalizedEvent) -> bool | None:
    """True if `event`'s side_a lines up with rep's side_a, False if this
    bookie lists the same match in swapped order, None if neither
    orientation can be established.

    matching.py accepts both orientations (see its own forward/reverse
    check), so odds still need aligning before comparing side-for-side
    across bookies. The None case is why this checks the swapped
    orientation explicitly instead of treating "not forward" as "must be
    reversed": inferring a swap from a failed forward test means any pair
    the name comparison can't resolve gets its two prices silently
    exchanged, which turns one bookie's true 1.20/4.50 into a 4.50/1.20 and
    manufactures an arb out of nothing. Deciding orientation with the same
    `names_match` the matcher used to build the group keeps the two in step;
    anything still unresolved is dropped by the caller rather than guessed.
    """
    if event is rep:
        return True
    if names_match(rep.side_a, event.side_a) and names_match(rep.side_b, event.side_b):
        return True
    if names_match(rep.side_a, event.side_b) and names_match(rep.side_b, event.side_a):
        return False
    return None


def moneyline_alignment(
    group: MatchedEvent, rep: NormalizedEvent | None = None
) -> tuple[
    NormalizedEvent,
    dict[str, tuple[float, float | None, float | None]],
    dict[str, tuple[float, float | None, float | None]],
] | None:
    """`group`'s events aligned onto a fixed side_a/side_b, keyed by bookie:
    each value is that bookie's own (display price, executable price or
    None -- None meaning the display price is itself executable, per
    NormalizedEvent.executable_odds_a/b -- available size or None, per
    NormalizedEvent.available_size_a/b, None meaning no known liquidity
    ceiling). `rep` fixes which side is side_a (defaults to the group's first
    event, as moneyline_arb's own default does). An event whose orientation
    can't be established (see _aligned_with) is simply omitted from both
    dicts, never guessed -- same rule as moneyline_arb, because guessing a
    swap fabricates an arb out of nothing. None only if the group has fewer
    than 2 events.

    The shared orientation step behind both moneyline_arb (which reduces
    each pair down to one tradeable price -- and ignores the size, since
    detecting/pricing an arb doesn't need it) and the arb-plan endpoint
    (which needs the raw price/executable/size split arb.fair_market and
    arb_plan.plan_from_legs want) -- factored out so both read the same
    alignment decision rather than each re-deriving it."""
    events = list(group.events.values())
    if len(events) < 2:
        return None
    if rep is None:
        rep = events[0]
    side_a: dict[str, tuple[float, float | None, float | None]] = {}
    side_b: dict[str, tuple[float, float | None, float | None]] = {}
    for event in events:
        aligned = _aligned_with(rep, event)
        if aligned is None:
            continue  # orientation unknown -- see _aligned_with; guessing fabricates arbs
        if aligned:
            side_a[event.bookie] = (event.odds_a, event.executable_odds_a, event.available_size_a)
            side_b[event.bookie] = (event.odds_b, event.executable_odds_b, event.available_size_b)
        else:
            side_a[event.bookie] = (event.odds_b, event.executable_odds_b, event.available_size_b)
            side_b[event.bookie] = (event.odds_a, event.executable_odds_a, event.available_size_a)
    return rep, side_a, side_b


def moneyline_arb(
    group: MatchedEvent,
    allowed_bookies: set[str] | None = None,
    rep: NormalizedEvent | None = None,
    after_fees: bool = False,
    removed_sides: set[tuple[str, str]] | None = None,
    sport: str | None = None,
) -> MoneylineArb | None:
    """Best executable moneyline arb for `group`, or None if backing both
    sides at their best available price doesn't lock in a profit.

    `allowed_bookies` restricts which bookies a leg may be placed with (a
    None default means every bookie in the group is fair game); pass the set
    of books you can actually bet on to get only realisable arbs. `rep` fixes
    which side is side_a for the returned legs -- pass the same
    representative event the caller displays the match name from, so the two
    legs align with the two shown names; it defaults to the group's first
    event and need not itself be an allowed bookie (it's only an orientation
    reference, never necessarily one of the priced legs).

    With `after_fees`, whether it arbs, the reported edge, and which book
    wins each leg are all judged on prices net of Polymarket's taker fee and
    Betfair's per-`sport` commission (a fee/commission-reduced price can lose
    the best-price slot to a book that charges nothing). The leg *price* stays
    the raw, executable number the user will see and enter on the book -- the
    fee/commission is charged separately, not baked into the quote -- while the
    edge reflects paying it.

    `removed_sides` is a set of (side_label, bookie) the user dismissed on the
    detail sheet's moneyline market -- the same double-click-to-remove that
    drops a stale price from every other market (see props.build_outcome_rows).
    A dismissed cell drops out of that side's best-price pool here too, so the
    Overview's live moneyline arb stops trusting it exactly as the swept
    markets do. The side is matched to rep's two names by names_match (the
    sheet's row label is a team/player name, not a fixed 'a'/'b'), so it lands
    on the correct leg regardless of each book's own listing order."""
    aligned = moneyline_alignment(group, rep)
    if aligned is None:
        return None
    rep, side_a, side_b = aligned

    # Resolve each dismissed (side_label, bookie) onto rep's two legs once, so
    # the per-side loop below is a cheap set membership test. A label matching
    # neither side (e.g. a stale row label from a since-changed rep) simply
    # drops nothing.
    removed_a_bookies: set[str] = set()
    removed_b_bookies: set[str] = set()
    for label, bookie in removed_sides or ():
        if names_match(label, rep.side_a):
            removed_a_bookies.add(bookie)
        elif names_match(label, rep.side_b):
            removed_b_bookies.add(bookie)

    # Raw = the price shown/placed on the book; net = that price after this
    # book's taker fee, which is what arb math and best-price picks read.
    raw_a: dict[str, float] = {}
    raw_b: dict[str, float] = {}
    net_a: dict[str, float] = {}
    net_b: dict[str, float] = {}
    # Size is ignored here -- moneyline_arb only decides whether an arb
    # exists and at what price, never how much to stake (that's
    # arb_plan.plan_from_legs' job, via api_arb_plan's own read of side_a/
    # side_b's third element).
    for bookie, (price, executable, _size) in side_a.items():
        if allowed_bookies is not None and bookie not in allowed_bookies:
            continue
        if bookie in removed_a_bookies:
            continue
        a_price = executable if executable is not None else price
        if a_price is not None:
            raw_a[bookie] = a_price
            net_a[bookie] = after_fee_price(bookie, a_price, sport) if after_fees else a_price
    for bookie, (price, executable, _size) in side_b.items():
        if allowed_bookies is not None and bookie not in allowed_bookies:
            continue
        if bookie in removed_b_bookies:
            continue
        b_price = executable if executable is not None else price
        if b_price is not None:
            raw_b[bookie] = b_price
            net_b[bookie] = after_fee_price(bookie, b_price, sport) if after_fees else b_price

    edge = arb_edge([net_a, net_b])
    if edge is None:
        return None
    best_a = max(net_a, key=net_a.get)
    best_b = max(net_b, key=net_b.get)
    return MoneylineArb(
        edge=edge,
        leg_a=ArbLeg(best_a, raw_a[best_a]),
        leg_b=ArbLeg(best_b, raw_b[best_b]),
    )


# Order-book exchanges eligible as a Fair-value reference (see fair_market):
# peer-to-peer markets whose own bid/ask midpoint is a genuine multi-way
# consensus price, not a bookmaker's own priced line. Deliberately separate
# from USABLE_BOOKIES (that set is "books the user can bet on"; this one is
# "books whose quote can stand in for a fair price").
EXCHANGE_BOOKIES = ("polymarket", "kalshi", "betfair")

# The books an SNR ("stake not returned") bonus bet can actually sit on:
# USABLE_BOOKIES minus the exchange/prediction-market venues. A bonus bet is a
# corporate-bookmaker promo product -- Betfair (the exchange) and Polymarket
# (a prediction market) have no such thing to convert, so a leg can only be
# marked SNR when a genuine corporate book prices that outcome. Used by
# arb_plan.plan_bonus_conversion to pick which book holds the bonus.
SNR_BONUS_BOOKIES = frozenset(USABLE_BOOKIES) - frozenset(EXCHANGE_BOOKIES)

# Spread, in percentage points of implied probability, under which an
# exchange's own bid/ask midpoint is trusted as a fair-value reference. A
# wider spread means the "midpoint" is really just the average of two
# thin/stale quotes with no real trading pressure keeping them near fair.
FAIR_MARKET_SPREAD_MAX_PP = 3.0


@dataclass(frozen=True)
class FairLeg:
    """One outcome's fair-value estimate within a market (see fair_market):
    its devigged/consensus decimal odds, plus which tier produced it -- for
    a hover tooltip on the detail sheet's Fair column."""

    price: float
    source: str  # "exchange" | "pinnacle" | "all_books"


def _spread_pp(mid: float | None, executable: float | None) -> float | None:
    """Bid-ask spread, in percentage points of implied probability, of one
    exchange's own quote for a single outcome. `mid` is that outcome's
    bid/ask midpoint price, `executable` its back/ask price (see
    PropOutcome.executable_price / NormalizedEvent.executable_odds_a/b).
    None if either is missing (no counter-side quoted, e.g. an empty lay
    ladder) -- there's no book to judge liquidity from."""
    if not mid or not executable or mid <= 0.0 or executable <= 0.0:
        return None
    return abs(1.0 / executable - 1.0 / mid) * 2.0 * 100.0


def devig_probs(prices: list[float]) -> list[float]:
    """Normalise each price's implied probability so they sum to 1 --
    stripping a bookmaker's overround out while keeping each outcome's share
    of the vig-inflated total. Public (not `_`-prefixed) because arb_plan.py
    reuses it to devig fair prices defensively before computing a plan's EV --
    fair_market's own outputs already sum to 1, but a caller that assembles
    fair_per_leg some other way might not."""
    implied = [1.0 / p for p in prices]
    total = sum(implied)
    return [p / total for p in implied]


def fair_market(legs: list[dict[str, tuple]]) -> list[FairLeg | None]:
    """Approximate fair value for a MECE market of two or more outcomes
    ("legs"), each a {bookie: (price, executable_price, ...)}, one dict per
    outcome, aligned 1:1 with the returned list. Only the first two tuple
    elements (price, executable) are read; any trailing element is ignored,
    so both the 2-tuples props.build_outcome_rows passes and the
    (price, executable, size) 3-tuples moneyline_alignment passes work. Every leg is priced off the
    same source (one exchange, Pinnacle, or the whole board), so the
    market's fair probabilities keep summing to 1 -- mixing sources leg by
    leg would not. Three tiers, tried in order:

      exchange   Polymarket/Kalshi/Betfair are peer-to-peer order books, so
                 one that prices *every* leg has its own bid/ask midpoints
                 already forming a vig-free consensus; no devig needed. Only
                 used when it prices the whole market -- an exchange missing
                 a leg can't have its own quotes summing to 1 across the legs
                 it does show. "Most liquid" is read off the *spread*, not
                 volume: Polymarket's is USD notional and Kalshi's is a
                 contract count (KalshiClient._event_volume calls the two not
                 comparable), while a spread is a unit-agnostic percentage of
                 probability across all three. An exchange only qualifies if
                 its worst-leg spread is at most FAIR_MARKET_SPREAD_MAX_PP --
                 wide means thin/stale quotes, not a real market. A tie for
                 tightest averages the tied exchanges' implied probabilities
                 (then renormalises) rather than picking arbitrarily.
      pinnacle   No exchange qualifies: if Pinnacle prices every leg, its own
                 price, devigged, is the next-best fair estimate.
      all_books  No Pinnacle either (or it doesn't price every leg): devig
                 the best executable price for each leg across every bookie
                 quoting it -- the same best-price-wins pool moneyline_arb
                 draws its legs from, just without requiring the legs to
                 actually arb.

    Every leg needs at least one price for the market to be priced at all --
    if any leg has none, every FairLeg in the returned list is None, so the
    caller shows blank Fair cells rather than fabricate a number for part of
    a market."""
    n = len(legs)
    if n < 2 or any(not leg for leg in legs):
        return [None] * n

    exchange_candidates: list[tuple[float, list[float]]] = []  # (worst spread pp, implied probs)
    for bookie in EXCHANGE_BOOKIES:
        if not all(bookie in leg for leg in legs):
            continue
        prices = [leg[bookie][0] for leg in legs]
        if any(price is None or price <= 0.0 for price in prices):
            continue
        spreads = [_spread_pp(leg[bookie][0], leg[bookie][1]) for leg in legs]
        if any(spread is None for spread in spreads):
            continue
        worst_spread = max(spreads)
        if worst_spread > FAIR_MARKET_SPREAD_MAX_PP:
            continue
        exchange_candidates.append((worst_spread, [1.0 / price for price in prices]))

    if exchange_candidates:
        min_spread = min(spread for spread, _ in exchange_candidates)
        tied = [probs for spread, probs in exchange_candidates if abs(spread - min_spread) < 1e-9]
        avg_probs = [sum(probs[i] for probs in tied) / len(tied) for i in range(n)]
        total = sum(avg_probs)
        return [FairLeg(total / prob, "exchange") for prob in avg_probs]

    if all("pinnacle" in leg for leg in legs):
        prices = [leg["pinnacle"][0] for leg in legs]
        if all(price is not None and price > 0.0 for price in prices):
            fair_probs = devig_probs(prices)
            return [FairLeg(1.0 / prob, "pinnacle") for prob in fair_probs]

    best_prices: list[float | None] = []
    for leg in legs:
        # Index [0]/[1] rather than unpack: like every other access in this
        # function, a value is (price, executable, ...) where any trailing
        # element (moneyline_alignment appends available size) is ignored here.
        candidates = [
            v[1] if v[1] is not None else v[0]
            for v in leg.values()
            if v[0] is not None and v[0] > 0.0
        ]
        best_prices.append(max(candidates) if candidates else None)
    if any(price is None for price in best_prices):
        return [None] * n
    fair_probs = devig_probs(best_prices)
    return [FairLeg(1.0 / prob, "all_books") for prob in fair_probs]


def best_moneyline_arb(
    group: MatchedEvent,
    rep: NormalizedEvent | None = None,
    removed_sides: set[tuple[str, str]] | None = None,
    sport: str | None = None,
) -> tuple[str | None, MoneylineArb | None]:
    """The match's best moneyline arb and the colour tier it belongs in, in
    one call -- the single live source both the overview cell and the
    [green/yellow/red] count read the moneyline from (the sweep deliberately
    no longer counts it; see arb_scan.MONEYLINE_ALIGN_KEY).

    Returns (tier, arb):
      "green"  realisable on usable books, still an arb once Polymarket's
               taker fee and Betfair's per-`sport` commission are charged (or
               no such leg), *and* its edge doesn't round to a displayed 0.0%
               (see is_worthwhile_edge);
      "yellow" realisable before the fee/commission, but it erases the edge --
               or it survives but only to a breakeven 0.0% edge;
      "red"    an arb, but it needs an offshore book you can't bet on
               (Pinnacle/Kalshi);
      None     (with arb None) no moneyline arb at all.

    Same best-tier-wins order the cell paints in, evaluated on the group's
    own live poll odds so the count can never lag the described arb -- which
    is exactly the disagreement folding the live moneyline in here removes."""
    after_fee = moneyline_arb(
        group, allowed_bookies=USABLE_BOOKIES, rep=rep, after_fees=True,
        removed_sides=removed_sides, sport=sport,
    )
    if after_fee is not None and is_worthwhile_edge(after_fee.edge):
        return "green", after_fee
    before_fee = moneyline_arb(
        group, allowed_bookies=USABLE_BOOKIES, rep=rep, removed_sides=removed_sides, sport=sport
    )
    if before_fee is not None:
        return "yellow", before_fee
    anywhere = moneyline_arb(group, rep=rep, removed_sides=removed_sides, sport=sport)
    if anywhere is not None:
        return "red", anywhere
    return None, None

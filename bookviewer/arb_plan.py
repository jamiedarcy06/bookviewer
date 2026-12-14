"""Turning an arbing market into an execution plan: which book to back each
leg on, how much to stake, and the fair-value edge you're taking -- the data
behind the double-click "arb window" (see web/app.py::api_arb_plan).

Deliberately downstream of arb.py rather than folded into it: arb.py answers
"does this market arb, and at what edge" for detection/counting (the
Overview cell, the sweep); this module answers "given that it does, what do
I actually type into each bet slip" for one specific market the user has
opened -- a different question, with its own vocabulary (stakes, payouts,
fair-value edge per leg) that detection has no use for.
"""
from __future__ import annotations

from dataclasses import dataclass

from .arb import (
    FRACTIONAL_STAKE_BOOKIES,
    SNR_BONUS_BOOKIES,
    USABLE_BOOKIES,
    after_fee_price,
    arb_edge,
    devig_probs,
    is_worthwhile_edge,
    raw_price_for_net_price,
)


@dataclass(frozen=True)
class PlannedLeg:
    """One outcome of a planned arb: which book to back it on, at what
    price, for how much -- plus enough of the fair-value picture (see
    arb.fair_market) to judge whether that price is actually good, not just
    profitable in combination with the other legs."""

    label: str
    bookie: str
    price: float  # raw, executable decimal odds -- what you enter on the book
    net_price: float  # price net of this book's taker fee (see arb.after_fee_price)
    fair_price: float | None
    fair_source: str | None  # "exchange" | "pinnacle" | "all_books" | None
    edge_vs_fair: float | None  # net_price / fair_price - 1
    stake: float  # rounded to round_to (if given) and capped -- what you actually type into the bet slip
    payout: float  # stake * price -- the raw payout this book actually pays
    # The same equal-payout proportional stake before `round_to` was applied
    # (still scaled down by `max_stake`, if that bound). round_to is never
    # dropped any more (see plan_from_legs) -- a thin edge can round into a
    # real loss -- so a caller shows this alongside `stake` (e.g. "$50
    # ($48.62)") rather than pretending the rounded number is the whole
    # story.
    stake_exact: float
    payout_exact: float  # stake_exact * price
    is_polymarket: bool
    condition_id: str | None
    token_id: str | None
    # True if `max_stake` clamped this leg's stake down from its proportional
    # target -- lets a caller flag "capped" next to the one leg it actually
    # affected, not just the plan as a whole (see ArbPlan.capped).
    capped: bool
    # Every bookie's raw price for this outcome, not just the one backed --
    # bookie -> executable decimal odds, unfiltered by USABLE_BOOKIES (so a
    # caller can show the wider market, offshore books included, for
    # context) -- straight passthrough of plan_from_legs' own
    # `prices_per_leg[i]` input.
    all_prices: dict[str, float]
    # True when this leg is being funded by an SNR ("stake not returned")
    # bonus bet rather than real cash (see plan_bonus_conversion). For an SNR
    # leg `price` is still the book's raw decimal odds, but `net_price` carries
    # the *effective* odds the bonus pays out at -- (price - 1), because the
    # stake isn't returned on a win -- `stake` is the bonus's face value (not
    # real money at risk), and `payout` is the in-hand winnings, stake *
    # (price - 1). Every other leg leaves this False and behaves exactly as
    # plan_from_legs always produced.
    is_snr: bool = False
    # True if this leg's OWN quoted price didn't have enough size behind it
    # (see plan_from_legs' sizes_per_leg) to fill its proportional target, so
    # the whole plan was scaled down to what's actually fillable -- distinct
    # from `capped` (a user-set max_stake ceiling): this is the market
    # itself, not a risk preference, refusing more money at this price.
    # `available_size` is the liquidity ceiling that bound it (None when this
    # is False, or when the bookie reports no known ceiling at all -- see
    # PropOutcome.available_size).
    liquidity_capped: bool = False
    available_size: float | None = None


@dataclass(frozen=True)
class ArbPlan:
    """A full execution plan for one arbing market: every leg (see
    PlannedLeg), ordered by `edge_vs_fair` descending -- the leg most worth
    taking first leads the list -- plus the plan's totals. `tier` mirrors
    arb.best_moneyline_arb's green/yellow ("realisable after Polymarket's
    fee" / "realisable only before it") -- a plan is never built for a "red"
    (offshore-only) arb; see plan_from_legs."""

    legs: tuple[PlannedLeg, ...]
    total_stake: float
    guaranteed_profit: float
    edge: float
    tier: str  # "green" | "yellow"
    # Sum of PlannedLeg.stake_exact / the guaranteed profit and edge computed
    # off THAT (unrounded) total -- the "what this would guarantee if you
    # could stake fractional cents" figures a caller shows in brackets next
    # to total_stake/guaranteed_profit/edge. Always present (round_to=None
    # makes stake == stake_exact for every leg, so these just match).
    total_stake_exact: float
    guaranteed_profit_exact: float
    edge_exact: float
    # True whenever `round_to` was given -- round_to is always honoured now
    # (never silently dropped for producing a loss; see plan_from_legs), so
    # this just says whether rounding was requested at all. A caller that
    # wants to know whether rounding actually cost anything should compare
    # guaranteed_profit against guaranteed_profit_exact instead.
    stakes_rounded: bool
    # True if `max_stake` clamped at least one leg below its proportional
    # target. Unlike stakes_rounded, capping is never undone -- it's a hard
    # user-set ceiling (e.g. "never more than $50 on one leg"), not a display
    # convenience -- so `guaranteed_profit` can legitimately be <= 0 when
    # this is True: capping breaks the equal-payout property the same way
    # rounding can, just deliberately rather than incidentally.
    capped: bool
    # Expected value of the plan's *actual* (rounded, capped) stakes, judged
    # against fair (devigged) probabilities rather than "does every outcome
    # pay out the same" -- meaningful even when guaranteed_profit <= 0, since
    # a forced-round loss on one outcome can still be +EV overall if that
    # outcome is unlikely. None if any leg has no fair price (arb.fair_market
    # returned None -- not enough of the board prices this market to judge
    # fair value at all). Fair prices are devigged again here (see
    # arb.devig_probs) even though arb.fair_market's own tiers already devig
    # -- cheap insurance against a caller assembling fair_per_leg some other
    # way whose implied probabilities don't already sum to 1.
    ev: float | None
    ev_pct: float | None  # ev / total_stake, or None alongside ev
    # True if at least one leg's PlannedLeg.liquidity_capped is True -- the
    # plan-level echo of that per-leg flag, same relationship `capped` has to
    # each leg's own `capped` (see plan_from_legs' sizes_per_leg).
    liquidity_capped: bool = False


def _edge_vs_fair(net_price: float, fair_price: float | None) -> float | None:
    if fair_price is None or fair_price <= 0.0:
        return None
    return net_price / fair_price - 1.0


def _stake_plan(
    net_prices: list[float],
    total_stake: float,
    max_stake: float | None = None,
    leg_caps: list[float | None] | None = None,
) -> tuple[list[float], list[bool], list[bool]]:
    """Stakes proportional to each leg's implied probability, so every
    outcome pays out the same amount (the standard equal-payout arb split).
    Exact -- no rounding; see _round_stakes for that, kept as a separate step
    so a caller can report both the exact split and the rounded one it
    actually stakes (see plan_from_legs).

    If the largest leg's proportional stake would exceed `max_stake`, OR any
    leg's proportional stake would exceed its own `leg_caps[i]` (the size
    actually available at that leg's quoted price -- see
    PropOutcome.available_size), the *entire* vector is scaled down by
    whichever single constraint binds tightest, so the leg it binds on lands
    exactly on its cap -- not each leg independently clamped. Independent
    per-leg clamping breaks the equal-payout ratio outright: e.g. 1.22/6.00
    wants roughly an 83/17 split, and clamping each leg to a $50 cap
    separately would stake $50 on *both* legs (the fully-uneven 1.22 leg no
    longer gets anywhere near 83% of the money), which isn't hedged at all.
    Scaling preserves the ratio, so every other leg's stake shrinks
    proportionally and stays under its own cap too -- only the tightest
    single constraint ever actually needs applying. `leg_caps[i]` of None
    means that leg's bookie reports no known liquidity ceiling (true for
    every bookie except an order-book exchange like Betfair) and never
    binds.

    Returns (stakes, user_capped, liquidity_capped) -- `user_capped[i]` is
    True iff leg i is the one pinned at `max_stake`, `liquidity_capped[i]`
    iff it's the one pinned at its own `leg_caps[i]` (the two are mutually
    exclusive per leg: only one constraint can be the binding one, and it
    binds identically across every leg since the whole vector is scaled by
    one factor)."""
    implied = [1.0 / p for p in net_prices]
    total_implied = sum(implied)
    stakes = [total_stake * p / total_implied for p in implied]

    max_stake_scale = 1.0
    if max_stake and stakes and max(stakes) > max_stake:
        max_stake_scale = max_stake / max(stakes)
    liquidity_scale = 1.0
    if leg_caps:
        for s, cap in zip(stakes, leg_caps):
            if cap is not None and s > cap:
                liquidity_scale = min(liquidity_scale, (cap / s) if s > 0 else 0.0)
    scale = min(max_stake_scale, liquidity_scale)
    if scale < 1.0:
        stakes = [s * scale for s in stakes]

    # Only the constraint that actually tied for tightest gets to claim a leg
    # as "capped" -- otherwise a leg whose stake merely happens to equal
    # max_stake/its own cap (no scaling ever applied, e.g. an even split that
    # lands exactly on the cap by coincidence) would be misreported as capped.
    user_capped = [False] * len(stakes)
    liquidity_capped = [False] * len(stakes)
    if scale < 1.0:
        if max_stake_scale <= liquidity_scale:
            user_capped = [max_stake is not None and abs(s - max_stake) < 1e-9 for s in stakes]
        if liquidity_scale <= max_stake_scale:
            liquidity_capped = [
                leg_caps is not None and leg_caps[i] is not None and abs(stakes[i] - leg_caps[i]) < 1e-9
                for i in range(len(stakes))
            ]
    return stakes, user_capped, liquidity_capped


def _round_stakes(
    stakes: list[float],
    round_to: float | None,
    max_stake: float | None,
    leg_caps: list[float | None] | None = None,
    no_round: list[bool] | None = None,
) -> list[float]:
    """Round each stake to the nearest `round_to` -- EXCEPT a leg whose exact
    stake already sits under `round_to` rounds to the nearest whole dollar
    instead (minimum $1 for a genuinely positive stake), not to a `round_to`
    multiple. `round_to` is normally $5: a $5 grid only has 0 or 5 near a leg
    that actually wants ~$2, and rounding it to one of those two is a much
    bigger relative distortion than rounding a leg in the tens/hundreds to
    the nearest 5 ever is -- $1, $2, $3, $4 are all fine amounts to actually
    stake, there's no reason to force them onto a 5-grid too. None/0
    `round_to` leaves every stake exact.

    `no_round[i]` True leaves leg i at its exact (fractional) stake -- for a
    book that accepts any amount (arb.FRACTIONAL_STAKE_BOOKIES: Polymarket,
    Betfair), which never needs the $5 grid and instead soaks up the corporate
    legs' rounding via _rebalance_free_legs, so a thin edge isn't lost to a
    nudge.

    Reclamped to `max_stake` and `leg_caps` afterwards -- rounding can nudge a
    capped leg's stake fractionally back over the cap (user-set or liquidity)
    it was scaled to sit exactly on; a liquidity cap in particular is a hard
    "nothing more is fillable at this price" ceiling, not a preference, so it's
    never rounded past."""
    if not round_to:
        return list(stakes)
    rounded = []
    for i, s in enumerate(stakes):
        if no_round is not None and no_round[i]:
            rounded.append(s)
            continue
        granularity = round_to if s >= round_to else 1.0
        r = round(s / granularity) * granularity
        if granularity == 1.0 and r <= 0.0 and s > 0.0:
            r = 1.0
        rounded.append(r)
    if max_stake:
        rounded = [min(s, max_stake) for s in rounded]
    if leg_caps:
        rounded = [min(s, cap) if cap is not None else s for s, cap in zip(rounded, leg_caps)]
    return rounded


def _rebalance_free_legs(
    stakes: list[float],
    net_prices: list[float],
    fixed_mask: list[bool],
    leg_caps: list[float | None] | None = None,
    max_stake: float | None = None,
) -> list[float]:
    """Re-solve each *free* leg's stake so the plan stays a clean equal-payout
    hedge after the fixed legs were snapped to their final stakes -- a
    fractional-stake book (Polymarket/Betfair) takes any size, so it absorbs
    the $5 rounding the corporate legs can't avoid instead of the arb eating a
    rounding loss. `fixed_mask[i]` True marks a leg that can't move: a corporate
    leg (rounded to the grid) or a fractional leg already pinned by a cap
    (liquidity or max_stake). The rest are free.

    Each free leg is set to pay the same as the *tightest* fixed leg --
    stake = min(fixed leg payout) / its net price -- so every free outcome
    pays at least what the lowest fixed outcome does, and the equal-payout
    hedge is restored around the rounded fixed legs. Payouts are read on NET
    (after-fee) prices, the same basis _plan_totals scores guaranteed_profit
    on: a free leg is always Polymarket or Betfair (FRACTIONAL_STAKE_BOOKIES),
    the two books that charge a fee/commission on it, so sizing against the
    RAW price would under-stake it -- it would hand back the target payout
    only before the book's own cut, never actually clearing it once the fee
    bites. A fixed (corporate) leg charges no fee, so its own net == raw
    price here regardless. No fixed legs at all (every leg fractional) means
    the exact split already hedges perfectly, so nothing is touched; likewise
    no free legs. Clamped to each free leg's own liquidity cap and
    `max_stake` defensively -- a free leg is uncapped by construction, so
    these don't normally bind."""
    free = [i for i in range(len(stakes)) if not fixed_mask[i]]
    fixed = [i for i in range(len(stakes)) if fixed_mask[i]]
    if not free or not fixed:
        return list(stakes)
    target_payout = min(stakes[i] * net_prices[i] for i in fixed)
    out = list(stakes)
    for i in free:
        if net_prices[i] <= 0.0:
            continue
        s = target_payout / net_prices[i]
        if leg_caps and leg_caps[i] is not None:
            s = min(s, leg_caps[i])
        if max_stake:
            s = min(s, max_stake)
        # To the cent -- a fractional-stake book still can't take sub-cent
        # amounts, and it keeps the stake a clean number to type (round down so
        # a cap is never nudged back over).
        out[i] = int(s * 100) / 100.0
    return out


def _plan_totals(
    stakes: list[float], raw_prices: list[float], net_prices: list[float]
) -> tuple[list[float], list[float], float, float, float]:
    """(payouts, net_payouts, total_stake, guaranteed_profit, edge) for one
    stake vector -- shared by the exact and rounded passes in plan_from_legs
    so the two never drift apart in how they're derived.

    `payouts` (raw price) is what a caller shows as the actual amount the
    book credits into your account -- CLAUDE.md's "reported leg prices stay
    raw" rule, same as PlannedLeg.price/payout. `guaranteed_profit`/`edge`
    are scored off `net_payouts` (net of Betfair's commission or
    Polymarket's fee) instead: a Betfair/Polymarket leg's raw payout
    overstates what you actually keep once its cut is taken out, so scoring
    the guarantee/edge on it would claim a bigger (or falsely positive)
    edge than the leg can really deliver -- the same after-fee basis
    arb.arb_edge(after_fees=True) already scores detection on."""
    payouts = [stakes[i] * raw_prices[i] for i in range(len(stakes))]
    net_payouts = [stakes[i] * net_prices[i] for i in range(len(stakes))]
    total = sum(stakes)
    profit = (min(net_payouts) - total) if total > 0 else 0.0
    edge = profit / total if total > 0 else 0.0
    return payouts, net_payouts, total, profit, edge


def _expected_value(
    fair_per_leg: list[tuple[float, str] | None],
    payouts: list[float],
    total_stake: float,
) -> tuple[float | None, float | None]:
    """(ev, ev_pct) of staking `payouts` against fair, devigged win
    probabilities -- None if any leg has no fair price to judge it against.
    Callers pass NET (after-fee) payouts here, not raw: a Betfair/Polymarket
    leg's true expected value is what it pays after its cut, same as
    guaranteed_profit/edge. Devigs `fair_per_leg`'s prices itself (see
    arb.devig_probs) rather than trusting they already sum to 1 -- true of
    arb.fair_market's own output, but not guaranteed of every caller's."""
    if any(f is None for f in fair_per_leg):
        return None, None
    fair_prices = [f[0] for f in fair_per_leg]
    if any(p is None or p <= 0.0 for p in fair_prices):
        return None, None
    fair_probs = devig_probs(fair_prices)
    ev = sum(prob * payout for prob, payout in zip(fair_probs, payouts)) - total_stake
    ev_pct = ev / total_stake if total_stake > 0 else None
    return ev, ev_pct


def plan_from_legs(
    labels: list[str],
    prices_per_leg: list[dict[str, float]],
    fair_per_leg: list[tuple[float, str] | None],
    book_refs_per_leg: list[dict[str, tuple[str, str]]],
    total_stake: float,
    round_to: float | None = 5.0,
    max_stake: float | None = None,
    sport: str | None = None,
    sizes_per_leg: list[dict[str, float]] | None = None,
    forced_bookie_per_leg: list[str | None] | None = None,
) -> ArbPlan | None:
    """The execution plan for one market: `labels[i]` / `prices_per_leg[i]`
    (bookie -> executable decimal odds) / `fair_per_leg[i]` (its (price,
    source) from arb.fair_market, or None) / `book_refs_per_leg[i]` (bookie
    -> (condition_id, token_id); read only for Polymarket -- Poly US's are its own (slug, side)) /
    `sizes_per_leg[i]` (bookie -> available size, only populated for a bookie
    that reports a known liquidity ceiling -- currently Betfair, see
    PropOutcome.available_size; None/omitted means no leg has a known
    ceiling) all line up 1:1, one entry per outcome of the market -- the same
    shape props.OutcomeRow already carries per leg, or the two-leg shape
    arb.moneyline_alignment produces for the moneyline.

    Every leg is restricted to arb.USABLE_BOOKIES first -- planning where to
    place money only makes sense on books the user can actually bet with, so
    an arb needing an offshore-only book (Pinnacle/Kalshi) has no plan at all
    (None), exactly the "red tier" the Overview cell already flags as
    non-realisable. Tries after-fee pricing first (tier "green"); if
    Polymarket's fee or Betfair's per-`sport` commission erases the edge -- or
    leaves only a breakeven edge that rounds to a displayed 0.0% (see
    arb.is_worthwhile_edge) -- it falls back to pre-fee (tier "yellow"), the
    same green/yellow cascade as arb.best_moneyline_arb, so a plan's tier
    always matches the colour the user clicked through from. None if it doesn't
    arb on usable books at all, in either tier.

    Each leg stakes proportional to its implied probability (equal payout
    across every outcome), scaled to `total_stake`, then rounded to
    `round_to`. Legs are returned ordered by `edge_vs_fair` descending (a leg
    with no fair value sorts last) -- the "most edge first" ordering the user
    asked for -- and `guaranteed_profit`/`edge` are computed off the
    *rounded* stakes, the real numbers this plan promises once you actually
    stake them; `guaranteed_profit_exact`/`edge_exact`/`total_stake_exact`
    are the same off the unrounded split, for a caller to show alongside.

    On a thin edge, `round_to` granularity can matter more than the edge
    itself -- e.g. a genuine 0.3% edge on $500 total stake is worth about
    $1.50, well inside what $5 rounding can move a leg's payout by, so the
    rounded stakes can guarantee a LOSS even though the unrounded split
    guarantees a profit. Unlike an earlier version of this function,
    `round_to` is now honoured unconditionally -- it used to silently fall
    back to the exact split whenever rounding produced a loss, which fought
    a caller who explicitly wants stakes in round numbers to actually place.
    The caller is expected to show `guaranteed_profit_exact` alongside so the
    rounding cost is visible, not hidden by swapping the numbers out. A leg
    whose exact stake is under `round_to` rounds to the nearest whole dollar
    instead of a `round_to` multiple (see _round_stakes) -- see
    find_clean_plan for retrying at a smaller `max_stake` when even that
    isn't enough to keep the rounded plan profitable.

    A leg backed on a fractional-stake book (Polymarket/Betfair, see
    arb.FRACTIONAL_STAKE_BOOKIES) is exempt from that rounding entirely: it
    takes any amount, so it keeps its exact stake and is instead re-solved to
    hedge the rounded corporate legs precisely (_rebalance_free_legs), letting
    a thin edge survive $5 rounding rather than eating a loss. When such a leg
    is itself capped (its own liquidity ran out, or `max_stake` bound it) it
    can't absorb anything, so it's pinned and the other legs hedge against its
    capped size -- the whole-vector scaling `_stake_plan` already does.

    `max_stake`, if given, hard-caps the plan (e.g. a per-bet risk limit) by
    scaling the whole proportional split down so its largest leg never
    exceeds it (see _stake_plan) -- NOT by clamping each leg to `max_stake`
    independently, which would stake the full cap on every leg regardless of
    how lopsided the odds are and stop hedging altogether. Like round_to,
    this is never dropped even if it leaves `guaranteed_profit <= 0` (see
    ArbPlan.capped); it's a deliberate constraint the caller asked for, not
    an incidental artefact.

    `sizes_per_leg`, if given, applies the same whole-vector scaling for
    liquidity: if the bookie a leg lands on (`best_bookie` below) reports a
    known available size smaller than that leg's proportional target, the
    whole plan is scaled down so that leg's stake never exceeds it (see
    ArbPlan.liquidity_capped) -- the market's own top-of-book depth refusing
    more money at the quoted price, not a risk preference like max_stake, but
    handled by the exact same scaling mechanism (_stake_plan) since both are
    just caps on how big the proportional vector can get.

    `forced_bookie_per_leg[i]`, if given and non-None, pins leg i onto that
    specific book instead of the highest-net-price one this function would
    otherwise pick -- the user clicked a different book's chip in the arb
    window to back that leg somewhere other than the automatic best (see
    web/app.py::api_arb_plan's `book_override`). Only honoured when that book
    is actually usable and still prices this leg (it's in `net_per_leg[i]`);
    otherwise the auto pick stands, so a forced book whose price has since
    dropped off the board silently falls back rather than breaking the plan.
    Whether the market is offered a plan at all still keys off the *best*
    books (arb_edge below reads best price per leg), so forcing a worse book
    never suppresses a genuine arb -- it just re-prices this leg's own stake
    and edge onto the chosen book, which can legitimately make
    guaranteed_profit <= 0 (the user's explicit choice to take a worse
    price)."""
    n = len(labels)
    usable_per_leg = [{b: p for b, p in prices.items() if b in USABLE_BOOKIES} for prices in prices_per_leg]

    for after_fees, tier in ((True, "green"), (False, "yellow")):
        net_per_leg = [
            {b: (after_fee_price(b, p, sport) if after_fees else p) for b, p in usable.items()}
            for usable in usable_per_leg
        ]
        net_edge = arb_edge(net_per_leg)
        if net_edge is None:
            continue
        # A green tier needs a real edge, not one that rounds to a displayed
        # 0.0% (see arb.is_worthwhile_edge) -- a breakeven after-fee arb falls
        # through to the pre-fee yellow pass, matching best_moneyline_arb's
        # own green/yellow split so the plan's tier tracks the cell's colour.
        if tier == "green" and not is_worthwhile_edge(net_edge):
            continue
        best_bookie = []
        for i in range(n):
            net = net_per_leg[i]
            forced = forced_bookie_per_leg[i] if forced_bookie_per_leg else None
            best_bookie.append(forced if forced is not None and forced in net else max(net, key=net.get))
        net_prices = [net_per_leg[i][best_bookie[i]] for i in range(n)]
        raw_prices = [usable_per_leg[i][best_bookie[i]] for i in range(n)]
        leg_caps = [
            sizes_per_leg[i].get(best_bookie[i]) if sizes_per_leg is not None else None for i in range(n)
        ]

        exact_stakes, user_capped_mask, liquidity_capped_mask = _stake_plan(
            net_prices, total_stake, max_stake, leg_caps
        )
        exact_payouts, _, exact_total, guaranteed_profit_exact, edge_exact = _plan_totals(
            exact_stakes, raw_prices, net_prices
        )

        # A leg on a fractional-stake book (Polymarket, Betfair) is "free": it
        # takes any amount, so it's never snapped to the $5 grid and is instead
        # re-solved to hedge the rounded corporate legs exactly, so a thin edge
        # survives rounding rather than eating a loss (see _round_stakes /
        # _rebalance_free_legs). This holds even when the leg's own liquidity
        # (or max_stake) capped it: _rebalance_free_legs re-clamps it to that
        # ceiling, so a capped Polymarket/Betfair leg still hedges the rounded
        # corporate legs as tightly as its cap allows -- pinning it flat would
        # instead leave the corporate leg's rounding un-absorbed, which is
        # exactly the "capped exchange leg fucks the arb" case. leg_caps/
        # max_stake stay the hard upper bound; the leg only ever moves DOWN
        # from its cap to hedge, never up.
        free_mask = [best_bookie[i] in FRACTIONAL_STAKE_BOOKIES for i in range(n)]
        fixed_mask = [not free for free in free_mask]

        stakes = _round_stakes(exact_stakes, round_to, max_stake, leg_caps, no_round=free_mask)
        # Only re-hedge when rounding actually happened -- with round_to unset
        # every leg keeps its exact proportional stake, so the split already
        # hedges perfectly and there's nothing for a free leg to absorb.
        if round_to:
            stakes = _rebalance_free_legs(stakes, net_prices, fixed_mask, leg_caps, max_stake)
        payouts, net_payouts, realized_total, guaranteed_profit, edge = _plan_totals(
            stakes, raw_prices, net_prices
        )
        stakes_rounded = bool(round_to)

        ev, ev_pct = _expected_value(fair_per_leg, net_payouts, realized_total)

        legs = []
        for i in range(n):
            bookie = best_bookie[i]
            fair = fair_per_leg[i]
            fair_price, fair_source = fair if fair is not None else (None, None)
            condition_id, token_id = book_refs_per_leg[i].get(bookie, (None, None)) if bookie == "polymarket" else (None, None)
            legs.append(
                PlannedLeg(
                    label=labels[i],
                    bookie=bookie,
                    price=raw_prices[i],
                    net_price=net_prices[i],
                    fair_price=fair_price,
                    fair_source=fair_source,
                    edge_vs_fair=_edge_vs_fair(net_prices[i], fair_price),
                    stake=stakes[i],
                    payout=payouts[i],
                    stake_exact=exact_stakes[i],
                    payout_exact=exact_payouts[i],
                    is_polymarket=bookie == "polymarket",
                    condition_id=condition_id,
                    token_id=token_id,
                    capped=user_capped_mask[i],
                    all_prices=dict(prices_per_leg[i]),
                    liquidity_capped=liquidity_capped_mask[i],
                    available_size=leg_caps[i],
                )
            )
        # A leg with no fair value (edge_vs_fair is None) sorts last, not
        # first -- (is None, -edge) puts every real edge (False, ...) ahead
        # of every None (True, ...), then ranks the real edges descending.
        legs.sort(key=lambda leg: (leg.edge_vs_fair is None, -(leg.edge_vs_fair or 0.0)))
        return ArbPlan(
            legs=tuple(legs),
            total_stake=realized_total,
            guaranteed_profit=guaranteed_profit,
            edge=edge,
            tier=tier,
            total_stake_exact=exact_total,
            guaranteed_profit_exact=guaranteed_profit_exact,
            edge_exact=edge_exact,
            stakes_rounded=stakes_rounded,
            capped=any(user_capped_mask),
            ev=ev,
            ev_pct=ev_pct,
            liquidity_capped=any(liquidity_capped_mask),
        )
    return None


def find_clean_plan(
    labels: list[str],
    prices_per_leg: list[dict[str, float]],
    fair_per_leg: list[tuple[float, str] | None],
    book_refs_per_leg: list[dict[str, tuple[str, str]]],
    total_stake: float,
    round_to: float | None = 5.0,
    max_stake: float | None = None,
    cap_step: float = 5.0,
    cap_search_limit: int = 9,
    sport: str | None = None,
    sizes_per_leg: list[dict[str, float]] | None = None,
    forced_bookie_per_leg: list[str | None] | None = None,
) -> tuple[ArbPlan | None, float | None]:
    """plan_from_legs, but when the plan at the requested `max_stake` doesn't
    round to a genuine profit, retries at `max_stake - cap_step`,
    `max_stake - 2*cap_step`, ... (up to `cap_search_limit` retries) and
    returns the first cap that DOES round clean instead -- e.g. a $50 cap
    that doesn't survive $5 rounding might still arb cleanly at $45 or $40,
    since a smaller cap shifts every leg's proportional stake onto a
    different point of the rounding grid. Returns (plan, max_stake_used) so
    a caller can tell the user their cap was adjusted (e.g. "capped at $40,
    not $50, for a clean arb") rather than silently ignoring what they typed.

    Only searches when there's something to search over: `max_stake` and
    `round_to` both need to be set (no cap, or no rounding, means there's no
    rounding-vs-cap interaction to route around), and only when the
    as-requested plan doesn't already round clean -- most plans do, and the
    first call below already produces that plan, so the common case costs
    nothing extra. Only ever searches DOWNWARD from the requested cap, never
    up -- the user asked for smaller values ("try $45, $40, $35"), never a
    bigger stake than they capped at. If nothing in the searched range rounds
    clean, falls back to the plan at the originally requested `max_stake`
    (identical to what plan_from_legs alone would have returned) rather than
    silently returning some other, unrequested-and-still-not-clean cap."""
    requested_plan = plan_from_legs(
        labels, prices_per_leg, fair_per_leg, book_refs_per_leg, total_stake, round_to, max_stake, sport,
        sizes_per_leg=sizes_per_leg, forced_bookie_per_leg=forced_bookie_per_leg,
    )
    if not max_stake or not round_to or requested_plan is None or requested_plan.guaranteed_profit > 0:
        return requested_plan, max_stake

    candidate = max_stake - cap_step
    for _ in range(cap_search_limit):
        if candidate <= 0:
            break
        candidate_plan = plan_from_legs(
            labels, prices_per_leg, fair_per_leg, book_refs_per_leg, total_stake, round_to, candidate, sport,
            sizes_per_leg=sizes_per_leg, forced_bookie_per_leg=forced_bookie_per_leg,
        )
        if candidate_plan is not None and candidate_plan.guaranteed_profit > 0:
            return candidate_plan, candidate
        candidate -= cap_step
    return requested_plan, max_stake


def plan_bonus_conversion(
    labels: list[str],
    prices_per_leg: list[dict[str, float]],
    fair_per_leg: list[tuple[float, str] | None],
    book_refs_per_leg: list[dict[str, tuple[str, str]]],
    snr_index: int,
    bonus_amount: float,
    round_to: float | None = 5.0,
    sport: str | None = None,
    sizes_per_leg: list[dict[str, float]] | None = None,
) -> ArbPlan | None:
    """Convert a fixed-value SNR ("stake not returned") bonus bet held on one
    leg into locked cash, sizing the OTHER (real-money) legs against it.

    Unlike plan_from_legs this is NOT an arb: a bonus bet is free credit, so
    laying off the other outcome(s) with real cash typically guarantees a
    profit even when the raw market doesn't arb at all. `snr_index` picks which
    leg holds the bonus; it must be priced by at least one corporate book (see
    arb.SNR_BONUS_BOOKIES) -- an exchange/prediction market has no bonus-bet
    product to convert -- and is backed on the highest-odds such book, valued
    at its effective `(price - 1)` odds, because the stake isn't returned when
    it wins.

    With the bonus staked at its fixed face value `bonus_amount` (B) on a leg
    of odds O, every outcome is made to pay the same in-hand amount
    `P = B * (O - 1)`: each real-cash leg i is staked `P / net_odds_i` (net of
    that book's fee/commission -- arb.after_fee_price). The guaranteed profit
    is P minus the real cash outlay (the cash legs' stakes only -- the bonus
    itself costs nothing, and a losing SNR bet forfeits bonus credit, not
    money). The returned plan's `total_stake` is that real outlay, NOT counting
    the bonus; `tier` is "bonus". Returns None if the SNR leg has no corporate
    book, its odds are <= 1.0 (a bonus that wins nothing), or some cash leg has
    no usable book to cover its outcome.

    `sizes_per_leg`, if given, caps each cash leg individually at its own
    bookie's available size (see PropOutcome.available_size) when that's
    smaller than the stake needed to hit `target_payout` -- unlike
    plan_from_legs' whole-vector scaling, each cash leg here is already sized
    independently (there's no shared proportional split to preserve), so a
    liquidity-short leg is simply clamped on its own; it just pays out less
    than `target_payout`, which `guaranteed_profit` (== min(inhand) - outlay)
    already accounts for correctly."""
    n = len(labels)
    if not 0 <= snr_index < n:
        return None
    snr_books = {b: p for b, p in prices_per_leg[snr_index].items() if b in SNR_BONUS_BOOKIES}
    if not snr_books:
        return None
    snr_bookie = max(snr_books, key=snr_books.get)
    snr_odds = snr_books[snr_bookie]
    if snr_odds <= 1.0:
        return None
    target_payout = bonus_amount * (snr_odds - 1.0)  # P: in-hand amount every outcome is made to pay

    usable_per_leg = [{b: p for b, p in prices.items() if b in USABLE_BOOKIES} for prices in prices_per_leg]
    cash_indices = [i for i in range(n) if i != snr_index]
    if any(not usable_per_leg[i] for i in cash_indices):
        return None  # a cash leg nobody usable prices -- can't cover that outcome
    cash_bookie: dict[int, str] = {}
    cash_net: dict[int, float] = {}
    cash_raw: dict[int, float] = {}
    for i in cash_indices:
        net = {b: after_fee_price(b, p, sport) for b, p in usable_per_leg[i].items()}
        best = max(net, key=net.get)
        cash_bookie[i] = best
        cash_net[i] = net[best]
        cash_raw[i] = usable_per_leg[i][best]

    exact_stakes = [0.0] * n
    cash_caps: dict[int, float | None] = {}
    liquidity_capped: dict[int, bool] = {i: False for i in cash_indices}
    for i in cash_indices:
        exact_stakes[i] = target_payout / cash_net[i]
        cap = sizes_per_leg[i].get(cash_bookie[i]) if sizes_per_leg is not None else None
        cash_caps[i] = cap
        if cap is not None and exact_stakes[i] > cap:
            exact_stakes[i] = cap
            liquidity_capped[i] = True
    exact_stakes[snr_index] = bonus_amount

    # Round only the cash legs -- the bonus stake is a fixed face value, never
    # something you round to a nicer number. Reclamped to each cash leg's own
    # liquidity cap afterwards, same reasoning as plan_from_legs' _round_stakes
    # call: rounding can nudge a capped leg fractionally back over a ceiling
    # that isn't a preference but "nothing more is fillable here."
    rounded_cash = _round_stakes(
        [exact_stakes[i] for i in cash_indices], round_to, None, [cash_caps[i] for i in cash_indices],
        no_round=[cash_bookie[i] in FRACTIONAL_STAKE_BOOKIES for i in cash_indices],
    )
    stakes = list(exact_stakes)
    for pos, i in enumerate(cash_indices):
        stakes[i] = rounded_cash[pos]

    # In-hand if each outcome wins, on RAW odds: a cash leg pays stake*raw_odds
    # (stake returned); the SNR leg pays only stake*(odds-1) (stake
    # forfeited, and never fee-charging -- see SNR_BONUS_BOOKIES). This is
    # what a caller shows as the actual amount credited (PlannedLeg.payout),
    # same "reported leg prices stay raw" rule as plan_from_legs.
    def _inhand(stk: list[float], cash_prices: dict[int, float]) -> list[float]:
        out = [0.0] * n
        for i in cash_indices:
            out[i] = stk[i] * cash_prices[i]
        out[snr_index] = stk[snr_index] * (snr_odds - 1.0)
        return out

    def _totals(stk: list[float]) -> tuple[list[float], list[float], float, float, float]:
        """(raw in-hand, net in-hand, outlay, guaranteed_profit, edge).
        guaranteed_profit/edge are scored off NET in-hand (cash legs at
        cash_net rather than cash_raw): each cash leg's stake was already
        solved against cash_net to hit `target_payout` net of fee/commission
        (see exact_stakes above), so scoring the guarantee on raw in-hand
        would claim a bigger edge than a fee-charging cash leg (Betfair,
        Polymarket) can actually deliver once its cut is taken out."""
        raw_inhand = _inhand(stk, cash_raw)
        net_inhand = _inhand(stk, cash_net)
        outlay = sum(stk[i] for i in cash_indices)  # bonus stake is free credit, not outlay
        profit = min(net_inhand) - outlay
        edge = profit / outlay if outlay > 0 else 0.0
        return raw_inhand, net_inhand, outlay, profit, edge

    exact_inhand, _, exact_outlay, guaranteed_profit_exact, edge_exact = _totals(exact_stakes)
    payouts, net_payouts, realized_outlay, guaranteed_profit, edge = _totals(stakes)
    ev, ev_pct = _expected_value(fair_per_leg, net_payouts, realized_outlay)

    legs = []
    for i in range(n):
        fair = fair_per_leg[i]
        fair_price, fair_source = fair if fair is not None else (None, None)
        if i == snr_index:
            bookie, raw, net = snr_bookie, snr_odds, snr_odds - 1.0  # net_price = effective "wins as" odds
            edge_vs_fair = None  # a free bonus has no meaningful edge-vs-fair
        else:
            bookie, raw, net = cash_bookie[i], cash_raw[i], cash_net[i]
            edge_vs_fair = _edge_vs_fair(net, fair_price)
        condition_id, token_id = book_refs_per_leg[i].get(bookie, (None, None)) if bookie == "polymarket" else (None, None)
        legs.append(
            PlannedLeg(
                label=labels[i],
                bookie=bookie,
                price=raw,
                net_price=net,
                fair_price=fair_price,
                fair_source=fair_source,
                edge_vs_fair=edge_vs_fair,
                stake=stakes[i],
                payout=payouts[i],
                stake_exact=exact_stakes[i],
                payout_exact=exact_inhand[i],
                is_polymarket=bookie == "polymarket",
                condition_id=condition_id,
                token_id=token_id,
                capped=False,
                all_prices=dict(prices_per_leg[i]),
                is_snr=i == snr_index,
                liquidity_capped=liquidity_capped.get(i, False),
                available_size=cash_caps.get(i),
            )
        )
    # The SNR leg (the anchor the whole plan is sized around) leads; the cash
    # legs follow by edge-vs-fair descending, a fair-less leg sorting last.
    legs.sort(key=lambda leg: (not leg.is_snr, leg.edge_vs_fair is None, -(leg.edge_vs_fair or 0.0)))
    return ArbPlan(
        legs=tuple(legs),
        total_stake=realized_outlay,
        guaranteed_profit=guaranteed_profit,
        edge=edge,
        tier="bonus",
        total_stake_exact=exact_outlay,
        guaranteed_profit_exact=guaranteed_profit_exact,
        edge_exact=edge_exact,
        stakes_rounded=bool(round_to),
        capped=False,
        ev=ev,
        ev_pct=ev_pct,
        liquidity_capped=any(liquidity_capped.values()),
    )


def leg_breakeven_price(
    total_stake_all_legs: float,
    leg_stake: float,
    bookie: str | None = None,
    sport: str | None = None,
) -> float:
    """The lowest decimal odds you can still accept on one remaining leg and
    break even overall, given every other leg's stake is fixed (placed or
    still just planned) -- `total_stake_all_legs` is the sum across every leg
    of the market, `leg_stake` this one leg's own stake. A NET payout below
    `total_stake_all_legs` on any outcome is a loss on that outcome, so the
    leg backing it must net-pay out at least the full total: net_price >=
    total_stake_all_legs / leg_stake.

    `bookie`/`sport` matter when this remaining leg is Betfair or Polymarket
    (see arb.after_fee_price): its fee/commission eats into the winnings
    before they cover the total, so the RAW price you actually need to see
    quoted on the book is higher than the naive total/stake -- that naive
    figure is only the NET price this leg must clear. `raw_price_for_net_price`
    inverts the fee to get back to the raw number you'd type into the bet
    slip. `bookie=None` (or a book with no fee, or an unknown sport) leaves
    the naive answer unchanged, matching after_fee_price's own identity
    fallback.

    Pure arithmetic -- the arb-plan modal also runs this client-side on
    every keystroke so its "take >= X on the next leg" banner updates live
    without a round trip; kept here, tested, as the canonical definition to
    mirror."""
    net_needed = total_stake_all_legs / leg_stake
    if bookie is None:
        return net_needed
    return raw_price_for_net_price(bookie, net_needed, sport)

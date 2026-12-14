"""Regression tests for arb_plan.py -- the arb-window's staking/leg-ordering
maths behind the double-click "arb window" (see web/app.py::api_arb_plan).

Covers: equal-payout stake sizing and $5 rounding, the green->yellow taker-fee
fallback, refusing to plan an arb that needs a book outside USABLE_BOOKIES,
edge-vs-fair leg ordering, and the leg-breakeven formula.
"""
import unittest

from bookviewer.arb import after_fee_price, devig_probs
from bookviewer.arb_plan import (
    find_clean_plan,
    leg_breakeven_price,
    plan_bonus_conversion,
    plan_from_legs,
)


class TestPlanFromLegs(unittest.TestCase):
    def test_equal_payout_stakes_round_to_five(self):
        plan = plan_from_legs(
            labels=["A", "B"],
            prices_per_leg=[{"sportsbet": 2.10}, {"tab": 2.10}],
            fair_per_leg=[None, None],
            book_refs_per_leg=[{}, {}],
            total_stake=1000.0,
        )
        self.assertIsNotNone(plan)
        self.assertEqual(plan.tier, "green")  # no Polymarket leg -> survives trivially
        stakes = {leg.bookie: leg.stake for leg in plan.legs}
        self.assertAlmostEqual(stakes["sportsbet"], 500.0)
        self.assertAlmostEqual(stakes["tab"], 500.0)
        self.assertAlmostEqual(plan.total_stake, 1000.0)
        # 500 * 2.10 - 1000 = 50 guaranteed profit -> 5% edge.
        self.assertAlmostEqual(plan.guaranteed_profit, 50.0)
        self.assertAlmostEqual(plan.edge, 0.05)

    def test_uneven_prices_still_round_to_five(self):
        plan = plan_from_legs(
            labels=["A", "B"],
            prices_per_leg=[{"sportsbet": 3.00}, {"tab": 1.60}],
            fair_per_leg=[None, None],
            book_refs_per_leg=[{}, {}],
            total_stake=1000.0,
        )
        self.assertIsNotNone(plan)
        for leg in plan.legs:
            self.assertEqual(leg.stake % 5, 0)
        self.assertAlmostEqual(sum(leg.stake for leg in plan.legs), plan.total_stake)

    def test_fractional_leg_absorbs_rounding_so_thin_edge_survives(self):
        # Reproduces a live case: TAB 3.80 / Polymarket 1.36986... at $500
        # total, edge ~0.7% -- naively $5-rounding BOTH legs flips this into a
        # guaranteed LOSS. But Polymarket takes any fractional stake, so its
        # leg is never forced onto the $5 grid: the TAB leg rounds and the
        # Polymarket leg is re-solved to hedge it exactly, keeping the arb
        # profitable rather than eating the rounding. This is a yellow tier
        # (Polymarket's 5% taker fee erases the after-fee edge).
        plan = plan_from_legs(
            labels=["A", "B"],
            prices_per_leg=[{"tab": 3.80}, {"polymarket": 1.36986301369863}],
            fair_per_leg=[None, None],
            book_refs_per_leg=[{}, {}],
            total_stake=500.0,
        )
        self.assertIsNotNone(plan)
        self.assertEqual(plan.tier, "yellow")
        self.assertTrue(plan.stakes_rounded)
        legs = {leg.bookie: leg for leg in plan.legs}
        # The corporate (TAB) leg lands on the $5 grid; the Polymarket leg does
        # not -- it takes any amount and soaks up TAB's rounding.
        self.assertEqual(legs["tab"].stake % 5, 0)
        self.assertNotAlmostEqual(legs["polymarket"].stake % 5, 0.0)
        # Rounding no longer produces a loss: the two legs still pay out
        # equally (a clean hedge), so the guaranteed profit stays positive.
        payouts = [leg.stake * leg.price for leg in plan.legs]
        self.assertAlmostEqual(min(payouts), max(payouts), delta=0.05)
        self.assertGreater(plan.guaranteed_profit, 0.0)

    def test_betfair_leg_is_not_rounded_and_hedges_the_corporate_leg(self):
        # Betfair takes any fractional stake, so its leg is never forced onto
        # the $5 grid -- the corporate (sportsbet) leg rounds, and the Betfair
        # leg is re-solved to hedge it exactly. sport=tennis prices in
        # Betfair's 6% commission (green tier).
        plan = plan_from_legs(
            labels=["A", "B"],
            prices_per_leg=[{"betfair": 2.05}, {"sportsbet": 2.10}],
            fair_per_leg=[None, None],
            book_refs_per_leg=[{}, {}],
            total_stake=1000.0,
            sport="tennis",
        )
        self.assertIsNotNone(plan)
        legs = {leg.bookie: leg for leg in plan.legs}
        self.assertEqual(legs["sportsbet"].stake % 5, 0)
        self.assertNotAlmostEqual(legs["betfair"].stake % 5, 0.0)
        # The hedge is scored NET of Betfair's commission -- its raw payout
        # (stake*price) is deliberately a bit ABOVE the corporate leg's, since
        # that headroom is exactly what the commission eats before it lands
        # in the account (see arb_plan._rebalance_free_legs).
        net_payouts = [leg.stake * after_fee_price(leg.bookie, leg.price, "tennis") for leg in plan.legs]
        self.assertAlmostEqual(min(net_payouts), max(net_payouts), delta=0.05)
        self.assertGreater(plan.guaranteed_profit, 0.0)

    def test_capped_fractional_leg_still_hedges_the_rounded_corporate_leg(self):
        # Betfair's leg has only $50 of liquidity, so the whole plan is scaled
        # to fit it -- but rounding the corporate leg could otherwise leave the
        # capped exchange leg over-hedging into a loss. Because the exchange
        # leg is fractional, it re-solves DOWN from its $50 ceiling to hedge
        # the rounded corporate leg exactly, keeping the arb clean. (This is
        # the "capped exchange leg fucks the arb" case the rebalance fixes.)
        plan = plan_from_legs(
            labels=["A", "B"],
            prices_per_leg=[{"betfair": 2.05}, {"sportsbet": 2.10}],
            fair_per_leg=[None, None],
            book_refs_per_leg=[{}, {}],
            total_stake=1000.0,
            sport="tennis",
            sizes_per_leg=[{"betfair": 50.0}, {}],
        )
        self.assertIsNotNone(plan)
        self.assertTrue(plan.liquidity_capped)
        legs = {leg.bookie: leg for leg in plan.legs}
        # Betfair never exceeds its $50 ceiling...
        self.assertLessEqual(legs["betfair"].stake, 50.0 + 1e-9)
        # ...and the two legs still pay out equally NET of Betfair's
        # commission -- a clean hedge, no loss (see
        # test_betfair_leg_is_not_rounded_and_hedges_the_corporate_leg for why
        # this is scored net rather than on the raw stake*price payout).
        net_payouts = [leg.stake * after_fee_price(leg.bookie, leg.price, "tennis") for leg in plan.legs]
        self.assertAlmostEqual(min(net_payouts), max(net_payouts), delta=0.05)
        self.assertGreater(plan.guaranteed_profit, 0.0)

    def test_guaranteed_profit_is_net_of_betfair_commission_not_raw(self):
        # Reproduces a real reported case: TabTouch backs one side at 4.60,
        # Betfair the other at 1.33 (tennis, 6% commission). guaranteed_profit
        # must be scored off the NET (after-commission) payout gap, not the
        # raw one -- otherwise it silently overclaims the guarantee by
        # exactly the commission Betfair actually withholds if that leg wins.
        plan = plan_from_legs(
            labels=["Arseneault", "Trotter"],
            prices_per_leg=[{"tabtouch": 4.60}, {"betfair": 1.33}],
            fair_per_leg=[None, None],
            book_refs_per_leg=[{}, {}],
            total_stake=65.0,
            sport="tennis",
        )
        self.assertIsNotNone(plan)
        total = sum(leg.stake for leg in plan.legs)
        raw_payouts = [leg.stake * leg.price for leg in plan.legs]
        net_payouts = [leg.stake * after_fee_price(leg.bookie, leg.price, "tennis") for leg in plan.legs]
        old_buggy_profit = min(raw_payouts) - total  # what _plan_totals returned before the fix
        self.assertAlmostEqual(plan.guaranteed_profit, min(net_payouts) - total, places=6)
        self.assertLess(plan.guaranteed_profit, old_buggy_profit)

    def test_exact_split_matches_rounded_when_round_to_is_none(self):
        plan = plan_from_legs(
            labels=["A", "B"],
            prices_per_leg=[{"tab": 3.80}, {"polymarket": 1.36986301369863}],
            fair_per_leg=[None, None],
            book_refs_per_leg=[{}, {}],
            total_stake=500.0,
            round_to=None,
        )
        self.assertIsNotNone(plan)
        self.assertFalse(plan.stakes_rounded)
        for leg in plan.legs:
            self.assertAlmostEqual(leg.stake, leg.stake_exact)
        self.assertAlmostEqual(plan.guaranteed_profit, plan.guaranteed_profit_exact)
        self.assertAlmostEqual(plan.total_stake, plan.total_stake_exact)

    def test_ev_uses_devigged_fair_prices(self):
        # Fair prices deliberately don't sum to 100% (1/2.00 + 1/2.00 = 100%
        # exactly would hide the devig step) -- 1/1.90 + 1/1.90 = 105.3%, so
        # this only passes if plan_from_legs actually devigs before using
        # fair_per_leg's probabilities, not just plugging raw 1/price in.
        plan = plan_from_legs(
            labels=["A", "B"],
            prices_per_leg=[{"sportsbet": 2.10}, {"tab": 2.10}],
            fair_per_leg=[(1.90, "pinnacle"), (1.90, "pinnacle")],
            book_refs_per_leg=[{}, {}],
            total_stake=1000.0,
            round_to=None,
        )
        self.assertIsNotNone(plan)
        self.assertIsNotNone(plan.ev)
        # Devigged fair probs are 50/50 here (prices are symmetric), so EV
        # should equal the guaranteed profit exactly: both outcomes pay the
        # same amount, so the probability weighting doesn't matter.
        self.assertAlmostEqual(plan.ev, plan.guaranteed_profit, places=6)
        self.assertAlmostEqual(plan.ev_pct, plan.edge, places=6)

    def test_ev_is_none_when_a_leg_has_no_fair_price(self):
        plan = plan_from_legs(
            labels=["A", "B"],
            prices_per_leg=[{"sportsbet": 2.10}, {"tab": 2.10}],
            fair_per_leg=[(1.90, "pinnacle"), None],
            book_refs_per_leg=[{}, {}],
            total_stake=1000.0,
        )
        self.assertIsNotNone(plan)
        self.assertIsNone(plan.ev)
        self.assertIsNone(plan.ev_pct)

    def test_ev_diverges_from_guaranteed_profit_once_rounding_breaks_equal_payout(self):
        # $5 rounding leaves stakes 55/50 -- payouts $110 (A @ 2.00) vs $105
        # (B @ 2.10) on $105 realized total, so guaranteed_profit is exactly
        # breakeven (0). But fair odds say A (the bigger payout) is the 2/3
        # favourite, not a coinflip, so weighting each payout by its real
        # probability -- not "assume whichever pays least" -- is +EV. Fair
        # prices (1.4/2.8) deliberately imply 107% (vig), so this only comes
        # out to the clean 2/3-1/3 split if plan_from_legs actually devigs
        # them rather than using their raw implied probabilities.
        plan = plan_from_legs(
            labels=["A", "B"],
            prices_per_leg=[{"sportsbet": 2.00}, {"tab": 2.10}],
            fair_per_leg=[(1.4, "pinnacle"), (2.8, "pinnacle")],
            book_refs_per_leg=[{}, {}],
            total_stake=103.0,
        )
        self.assertIsNotNone(plan)
        self.assertAlmostEqual(plan.guaranteed_profit, 0.0, places=6)
        self.assertIsNotNone(plan.ev)
        self.assertAlmostEqual(plan.ev, 10.0 / 3.0, places=6)

    def test_small_leg_rounds_to_whole_dollar_not_five(self):
        # Leg B's proportional stake (~$3.38) is well under $5 -- a flat $5
        # grid would round it to either $0 (killing the hedge entirely) or
        # $5 (a ~50% distortion). It should land on the nearest whole
        # dollar instead; leg A (~$96.62, comfortably over $5) still rounds
        # to the nearest 5 as normal.
        plan = plan_from_legs(
            labels=["A", "B"],
            prices_per_leg=[{"sportsbet": 1.05}, {"tab": 30.0}],
            fair_per_leg=[None, None],
            book_refs_per_leg=[{}, {}],
            total_stake=100.0,
        )
        self.assertIsNotNone(plan)
        stakes = {leg.bookie: leg.stake for leg in plan.legs}
        self.assertEqual(stakes["sportsbet"], 95.0)
        self.assertEqual(stakes["tab"], 3.0)

    def test_wide_edge_keeps_rounding(self):
        plan = plan_from_legs(
            labels=["A", "B"],
            prices_per_leg=[{"sportsbet": 2.10}, {"tab": 2.10}],
            fair_per_leg=[None, None],
            book_refs_per_leg=[{}, {}],
            total_stake=1000.0,
        )
        self.assertIsNotNone(plan)
        self.assertTrue(plan.stakes_rounded)
        self.assertGreater(plan.guaranteed_profit, 0.0)

    def test_no_rounding_when_round_to_is_none(self):
        plan = plan_from_legs(
            labels=["A", "B"],
            prices_per_leg=[{"sportsbet": 2.10}, {"tab": 2.10}],
            fair_per_leg=[None, None],
            book_refs_per_leg=[{}, {}],
            total_stake=333.0,
            round_to=None,
        )
        self.assertIsNotNone(plan)
        self.assertAlmostEqual(plan.total_stake, 333.0)

    def test_polymarket_fee_erases_edge_falls_back_to_yellow(self):
        # Pre-fee this arbs (~1%); Polymarket's 5% taker fee eats it.
        plan = plan_from_legs(
            labels=["A", "B"],
            prices_per_leg=[{"polymarket": 2.02}, {"sportsbet": 2.02}],
            fair_per_leg=[None, None],
            book_refs_per_leg=[{}, {}],
            total_stake=1000.0,
        )
        self.assertIsNotNone(plan)
        self.assertEqual(plan.tier, "yellow")

    def test_offshore_only_arb_has_no_plan(self):
        # Pinnacle isn't in USABLE_BOOKIES -- nothing usable prices leg A at all.
        plan = plan_from_legs(
            labels=["A", "B"],
            prices_per_leg=[{"pinnacle": 5.0}, {"sportsbet": 1.5}],
            fair_per_leg=[None, None],
            book_refs_per_leg=[{}, {}],
            total_stake=1000.0,
        )
        self.assertIsNone(plan)

    def test_non_arb_has_no_plan(self):
        plan = plan_from_legs(
            labels=["A", "B"],
            prices_per_leg=[{"sportsbet": 1.80}, {"tab": 1.80}],
            fair_per_leg=[None, None],
            book_refs_per_leg=[{}, {}],
            total_stake=1000.0,
        )
        self.assertIsNone(plan)

    def test_forced_bookie_backs_the_chosen_book_not_the_best(self):
        # Leg A's best price is sportsbet 2.20, but the user clicked tab's chip
        # (2.05) to back it there instead. Detection still keys off the best
        # prices, so the plan is offered; leg A just prices onto tab.
        plan = plan_from_legs(
            labels=["A", "B"],
            prices_per_leg=[{"sportsbet": 2.20, "tab": 2.05}, {"tab": 2.10}],
            fair_per_leg=[None, None],
            book_refs_per_leg=[{}, {}],
            total_stake=1000.0,
            forced_bookie_per_leg=["tab", None],
        )
        self.assertIsNotNone(plan)
        leg_a = next(leg for leg in plan.legs if leg.label == "A")
        self.assertEqual(leg_a.bookie, "tab")
        self.assertAlmostEqual(leg_a.price, 2.05)

    def test_forced_bookie_falls_back_to_best_when_book_absent(self):
        # A forced book that doesn't price this leg (or isn't usable) is
        # ignored -- the auto best-price pick stands rather than breaking.
        plan = plan_from_legs(
            labels=["A", "B"],
            prices_per_leg=[{"sportsbet": 2.10}, {"tab": 2.10}],
            fair_per_leg=[None, None],
            book_refs_per_leg=[{}, {}],
            total_stake=1000.0,
            forced_bookie_per_leg=["ladbrokes", None],
        )
        self.assertIsNotNone(plan)
        leg_a = next(leg for leg in plan.legs if leg.label == "A")
        self.assertEqual(leg_a.bookie, "sportsbet")

    def test_max_stake_caps_each_leg(self):
        plan = plan_from_legs(
            labels=["A", "B"],
            prices_per_leg=[{"sportsbet": 2.10}, {"tab": 2.10}],
            fair_per_leg=[None, None],
            book_refs_per_leg=[{}, {}],
            total_stake=1000.0,
            max_stake=50.0,
        )
        self.assertIsNotNone(plan)
        for leg in plan.legs:
            self.assertLessEqual(leg.stake, 50.0)
            self.assertTrue(leg.capped)  # proportional target (500) far exceeds the $50 cap
        self.assertTrue(plan.capped)
        self.assertAlmostEqual(plan.total_stake, 100.0)  # both legs pinned at the cap

    def test_max_stake_below_target_still_arbs_and_flags_capped(self):
        # Capping breaks the equal-payout property (unlike round_to's
        # fallback, capping is never undone), but the plan must still report
        # accurate (possibly reduced) numbers rather than refuse to plan.
        plan = plan_from_legs(
            labels=["A", "B"],
            prices_per_leg=[{"sportsbet": 2.10}, {"tab": 2.10}],
            fair_per_leg=[None, None],
            book_refs_per_leg=[{}, {}],
            total_stake=1000.0,
            max_stake=50.0,
        )
        self.assertIsNotNone(plan)
        # Both legs symmetric at 2.10/2.10 -> both cap at $50 identically, so
        # equal-payout survives capping here and profit is still positive.
        self.assertGreater(plan.guaranteed_profit, 0.0)

    def test_max_stake_scales_uneven_legs_instead_of_pinning_both(self):
        # Reproduces a live case: over 152.5 @ 1.22 vs under 152.5 @ 6.00,
        # $50 max stake. The naive fix (clamp each leg to $50 independently)
        # staked $50 on BOTH legs, which isn't hedged at all -- the 1.22 leg
        # needs roughly 5x the money the 6.00 leg does. The largest leg
        # (1.22) should pin at the $50 cap; the other leg should scale down
        # with it, not also sit at $50.
        plan = plan_from_legs(
            labels=["Over 152.5", "Under 152.5"],
            prices_per_leg=[{"ladbrokes": 1.22}, {"betr": 6.00}],
            fair_per_leg=[None, None],
            book_refs_per_leg=[{}, {}],
            total_stake=1000.0,
            round_to=None,
            max_stake=50.0,
        )
        self.assertIsNotNone(plan)
        stakes = {leg.bookie: leg.stake for leg in plan.legs}
        self.assertAlmostEqual(stakes["ladbrokes"], 50.0)
        # Proportional to 1.22's share: 50 * (1/6.00) / (1/1.22) ~= 10.17.
        self.assertLess(stakes["betr"], 15.0)
        self.assertGreater(stakes["betr"], 5.0)
        capped_by_bookie = {leg.bookie: leg.capped for leg in plan.legs}
        self.assertTrue(capped_by_bookie["ladbrokes"])
        self.assertFalse(capped_by_bookie["betr"])
        # Scaling preserves the ratio, so the hedge (and its profit) survives
        # capping intact -- unlike independently pinning both legs at $50.
        self.assertGreater(plan.guaranteed_profit, 0.0)

    def test_max_stake_not_binding_leaves_capped_false(self):
        plan = plan_from_legs(
            labels=["A", "B"],
            prices_per_leg=[{"sportsbet": 2.10}, {"tab": 2.10}],
            fair_per_leg=[None, None],
            book_refs_per_leg=[{}, {}],
            total_stake=100.0,
            max_stake=50.0,
        )
        self.assertIsNotNone(plan)
        self.assertFalse(plan.capped)
        for leg in plan.legs:
            self.assertFalse(leg.capped)

    def test_all_prices_carries_every_bookie_unfiltered(self):
        plan = plan_from_legs(
            labels=["A", "B"],
            prices_per_leg=[{"sportsbet": 2.10, "pinnacle": 2.05}, {"tab": 2.10}],
            fair_per_leg=[None, None],
            book_refs_per_leg=[{}, {}],
            total_stake=1000.0,
        )
        self.assertIsNotNone(plan)
        leg_a = next(leg for leg in plan.legs if leg.label == "A")
        # Pinnacle isn't usable/backable, but its price is still surfaced for
        # context alongside the book actually backed (sportsbet).
        self.assertEqual(leg_a.all_prices, {"sportsbet": 2.10, "pinnacle": 2.05})
        self.assertEqual(leg_a.bookie, "sportsbet")

    def test_legs_ordered_by_edge_vs_fair_descending(self):
        plan = plan_from_legs(
            labels=["A", "B"],
            prices_per_leg=[{"sportsbet": 2.10}, {"tab": 3.05}],
            # A: 2.10/2.00 - 1 = 5% edge vs fair. B: 3.05/2.80 - 1 ~= 8.9% edge vs fair.
            fair_per_leg=[(2.00, "pinnacle"), (2.80, "pinnacle")],
            book_refs_per_leg=[{}, {}],
            total_stake=1000.0,
        )
        self.assertIsNotNone(plan)
        self.assertEqual([leg.label for leg in plan.legs], ["B", "A"])
        self.assertGreater(plan.legs[0].edge_vs_fair, plan.legs[1].edge_vs_fair)

    def test_leg_with_no_fair_value_sorts_last(self):
        plan = plan_from_legs(
            labels=["A", "B"],
            prices_per_leg=[{"sportsbet": 2.10}, {"tab": 3.05}],
            fair_per_leg=[(2.00, "pinnacle"), None],
            book_refs_per_leg=[{}, {}],
            total_stake=1000.0,
        )
        self.assertIsNotNone(plan)
        self.assertEqual(plan.legs[-1].label, "B")
        self.assertIsNone(plan.legs[-1].edge_vs_fair)

    def test_book_refs_carried_onto_the_winning_leg(self):
        plan = plan_from_legs(
            labels=["A", "B"],
            prices_per_leg=[{"polymarket": 2.30}, {"sportsbet": 2.10}],
            fair_per_leg=[None, None],
            book_refs_per_leg=[{"polymarket": ("cond-1", "tok-1")}, {}],
            total_stake=1000.0,
        )
        self.assertIsNotNone(plan)
        poly_leg = next(leg for leg in plan.legs if leg.bookie == "polymarket")
        self.assertTrue(poly_leg.is_polymarket)
        self.assertEqual(poly_leg.condition_id, "cond-1")
        self.assertEqual(poly_leg.token_id, "tok-1")


class TestFindCleanPlan(unittest.TestCase):
    # 1.35 / 4.20 at $200 total: the $50 cap's rounded split is a $2.00 LOSS
    # (stakes $50/$15 pay $67.50/$63.00 on a $65 total), but $45 rounds to a
    # genuine $0.75 profit ($45/$15 pays $60.75/$63.00 on $60) -- hand-verified
    # via the same stake_plan/round_stakes arithmetic before writing this.
    LABELS = ["A", "B"]
    PRICES = [{"sportsbet": 1.35}, {"tab": 4.20}]
    FAIR = [None, None]
    REFS = [{}, {}]

    def test_retries_a_smaller_cap_when_the_requested_one_does_not_round_clean(self):
        unclean = plan_from_legs(self.LABELS, self.PRICES, self.FAIR, self.REFS, 200.0, max_stake=50.0)
        self.assertIsNotNone(unclean)
        self.assertLessEqual(unclean.guaranteed_profit, 0.0)  # sanity: $50 alone isn't clean

        plan, cap_used = find_clean_plan(self.LABELS, self.PRICES, self.FAIR, self.REFS, 200.0, max_stake=50.0)
        self.assertIsNotNone(plan)
        self.assertEqual(cap_used, 45.0)
        self.assertGreater(plan.guaranteed_profit, 0.0)

    def test_gives_up_and_returns_the_requested_cap_when_search_is_exhausted(self):
        # cap_search_limit=0 means "don't actually retry" -- even though $45
        # would have worked (previous test), this must fall back to exactly
        # the $50-cap plan rather than silently returning some other cap.
        plan, cap_used = find_clean_plan(
            self.LABELS, self.PRICES, self.FAIR, self.REFS, 200.0, max_stake=50.0, cap_search_limit=0,
        )
        self.assertIsNotNone(plan)
        self.assertEqual(cap_used, 50.0)
        self.assertLessEqual(plan.guaranteed_profit, 0.0)

    def test_no_search_needed_when_the_requested_cap_already_rounds_clean(self):
        plan, cap_used = find_clean_plan(
            labels=["A", "B"],
            prices_per_leg=[{"sportsbet": 2.10}, {"tab": 2.10}],
            fair_per_leg=[None, None],
            book_refs_per_leg=[{}, {}],
            total_stake=100.0,
            max_stake=50.0,
        )
        self.assertIsNotNone(plan)
        self.assertEqual(cap_used, 50.0)
        self.assertGreater(plan.guaranteed_profit, 0.0)

    def test_no_max_stake_skips_the_search_entirely(self):
        plan, cap_used = find_clean_plan(self.LABELS, self.PRICES, self.FAIR, self.REFS, 200.0, max_stake=None)
        self.assertIsNotNone(plan)
        self.assertIsNone(cap_used)

    def test_no_round_to_skips_the_search_entirely(self):
        plan, cap_used = find_clean_plan(
            self.LABELS, self.PRICES, self.FAIR, self.REFS, 200.0, round_to=None, max_stake=50.0,
        )
        self.assertIsNotNone(plan)
        self.assertEqual(cap_used, 50.0)  # untouched -- round_to=None means there's no rounding to route around


class TestLegBreakevenPrice(unittest.TestCase):
    def test_breakeven_is_total_over_leg_stake(self):
        self.assertAlmostEqual(leg_breakeven_price(1000.0, 500.0), 2.0)

    def test_smaller_leg_stake_needs_a_higher_price(self):
        self.assertAlmostEqual(leg_breakeven_price(1000.0, 250.0), 4.0)

    def test_no_bookie_is_unchanged_from_the_naive_answer(self):
        self.assertAlmostEqual(leg_breakeven_price(1000.0, 500.0, bookie=None), 2.0)

    def test_non_fee_bookie_matches_the_naive_answer(self):
        self.assertAlmostEqual(leg_breakeven_price(1000.0, 500.0, bookie="sportsbet", sport="tennis"), 2.0)

    def test_betfair_leg_needs_more_than_the_naive_price(self):
        # Naive (fee-blind) breakeven is 2.00; Betfair's 6% tennis commission
        # eats into the winnings, so the RAW price actually needed is higher.
        naive = leg_breakeven_price(1000.0, 500.0)
        actual = leg_breakeven_price(1000.0, 500.0, bookie="betfair", sport="tennis")
        self.assertGreater(actual, naive)
        # And it must be the exact inverse of after_fee_price at that price.
        self.assertAlmostEqual(after_fee_price("betfair", actual, "tennis"), naive, places=6)

    def test_polymarket_leg_needs_more_than_the_naive_price(self):
        naive = leg_breakeven_price(1000.0, 500.0)
        actual = leg_breakeven_price(1000.0, 500.0, bookie="polymarket")
        self.assertGreater(actual, naive)
        self.assertAlmostEqual(after_fee_price("polymarket", actual), naive, places=4)


class TestPlanBonusConversion(unittest.TestCase):
    """Converting a fixed SNR (stake-not-returned) bonus bet on one leg into
    locked cash by sizing the other, real-money legs against it."""

    def test_sizes_cash_leg_to_equalise_and_locks_profit(self):
        # $50 bonus on the 3.20 side (backed corporate, wins as 2.20) sets the
        # in-hand target P = 50 * 2.20 = 110; the 1.45 cash leg is staked
        # 110/1.45 = 75.86 (rounds to 75). Verified by hand: if the favourite
        # wins 75*1.45 - 75 = 33.75; if the underdog wins 110 - 75 = 35.
        plan = plan_bonus_conversion(
            labels=["Underdog", "Favourite"],
            prices_per_leg=[{"sportsbet": 3.20}, {"betr": 1.45}],
            fair_per_leg=[None, None],
            book_refs_per_leg=[{}, {}],
            snr_index=0,
            bonus_amount=50.0,
            round_to=5.0,
        )
        self.assertIsNotNone(plan)
        self.assertEqual(plan.tier, "bonus")
        legs = {leg.label: leg for leg in plan.legs}
        snr, cash = legs["Underdog"], legs["Favourite"]
        self.assertTrue(snr.is_snr)
        self.assertFalse(cash.is_snr)
        self.assertEqual(snr.bookie, "sportsbet")
        self.assertAlmostEqual(snr.stake, 50.0)  # the bonus's fixed face value
        self.assertAlmostEqual(snr.net_price, 2.20)  # effective "wins as" odds
        self.assertAlmostEqual(snr.payout, 110.0)  # in-hand winnings, stake NOT returned
        self.assertEqual(cash.stake % 5, 0)
        # total_stake is the real cash outlay only -- the bonus doesn't count.
        self.assertAlmostEqual(plan.total_stake, cash.stake)
        self.assertGreater(plan.guaranteed_profit, 0.0)
        self.assertAlmostEqual(plan.guaranteed_profit_exact, 50.0 * 2.20 - (50.0 * 2.20 / 1.45))

    def test_snr_leg_leads_the_ordering(self):
        plan = plan_bonus_conversion(
            labels=["Fav", "Dog"],
            prices_per_leg=[{"betr": 1.50}, {"sportsbet": 3.00}],
            fair_per_leg=[None, None],
            book_refs_per_leg=[{}, {}],
            snr_index=1,
            bonus_amount=50.0,
        )
        self.assertIsNotNone(plan)
        self.assertTrue(plan.legs[0].is_snr)  # the bonus leg anchors the plan, shown first

    def test_snr_leg_backs_the_best_corporate_book_not_an_exchange(self):
        # An exchange (Betfair) or prediction market (Polymarket) has no bonus
        # product, so even when they price the leg best it must sit on the
        # highest corporate book instead.
        plan = plan_bonus_conversion(
            labels=["Dog", "Fav"],
            prices_per_leg=[{"betfair": 3.50, "polymarket": 3.40, "sportsbet": 3.20, "tab": 3.10}, {"betr": 1.45}],
            fair_per_leg=[None, None],
            book_refs_per_leg=[{}, {}],
            snr_index=0,
            bonus_amount=50.0,
        )
        self.assertIsNotNone(plan)
        snr = next(leg for leg in plan.legs if leg.is_snr)
        self.assertEqual(snr.bookie, "sportsbet")  # best corporate, not betfair/polymarket
        self.assertAlmostEqual(snr.price, 3.20)

    def test_no_corporate_book_for_the_snr_leg_returns_none(self):
        self.assertIsNone(
            plan_bonus_conversion(
                labels=["Dog", "Fav"],
                prices_per_leg=[{"betfair": 3.50, "polymarket": 3.40}, {"betr": 1.45}],
                fair_per_leg=[None, None],
                book_refs_per_leg=[{}, {}],
                snr_index=0,
                bonus_amount=50.0,
            )
        )

    def test_cash_leg_uses_after_fee_odds(self):
        # A Betfair cash leg has commission netted out of its odds when sizing,
        # so the plan is honest about the guaranteed profit (sport-aware rate).
        plan = plan_bonus_conversion(
            labels=["Dog", "Fav"],
            prices_per_leg=[{"sportsbet": 3.00}, {"betfair": 1.60}],
            fair_per_leg=[None, None],
            book_refs_per_leg=[{}, {}],
            snr_index=0,
            bonus_amount=50.0,
            round_to=None,
            sport="nrl",  # 10% Betfair commission
        )
        self.assertIsNotNone(plan)
        cash = next(leg for leg in plan.legs if not leg.is_snr)
        # net odds 1 + (1.60-1)*(1-0.10) = 1.54; stake = 100 / 1.54.
        self.assertAlmostEqual(cash.net_price, 1.54)
        self.assertAlmostEqual(cash.stake, (50.0 * 2.0) / 1.54)

    def test_ev_is_net_of_betfair_commission_not_raw(self):
        # Same setup as test_cash_leg_uses_after_fee_odds, but with real fair
        # prices so `ev` is actually computed. The Betfair cash leg is sized
        # to hit `target_payout` net of its 10% NRL commission -- so its RAW
        # in-hand (stake*price) sits above target_payout. Weighting that raw
        # figure into ev (rather than the net one it was actually sized
        # against) silently inflates the plan's expected value.
        plan = plan_bonus_conversion(
            labels=["Dog", "Fav"],
            prices_per_leg=[{"sportsbet": 3.00}, {"betfair": 1.60}],
            fair_per_leg=[(3.00, "pinnacle"), (1.60, "pinnacle")],
            book_refs_per_leg=[{}, {}],
            snr_index=0,
            bonus_amount=50.0,
            round_to=5.0,
            sport="nrl",
        )
        self.assertIsNotNone(plan)
        self.assertIsNotNone(plan.ev)
        cash = next(leg for leg in plan.legs if not leg.is_snr)
        snr = next(leg for leg in plan.legs if leg.is_snr)
        target_payout = 50.0 * (snr.price - 1.0)
        net_inhand = cash.stake * after_fee_price("betfair", cash.price, "nrl")
        raw_inhand = cash.stake * cash.price
        probs = devig_probs([snr.price, cash.price])
        ev_net = probs[0] * target_payout + probs[1] * net_inhand - cash.stake
        ev_raw_bug = probs[0] * target_payout + probs[1] * raw_inhand - cash.stake
        self.assertAlmostEqual(plan.ev, ev_net, places=6)
        self.assertLess(plan.ev, ev_raw_bug)


if __name__ == "__main__":
    unittest.main()

"""Regression tests for arb.py -- the Overview tab's moneyline arb check.

Covers: a genuine cross-bookie arb, a normal (non-arb) matched market, a
bookie that lists the same match with sides swapped (matching.py accepts
both orientations, so odds must be aligned before comparing), and
Polymarket's executable (ask-based) price being what's compared, not its
non-tradeable bid/ask midpoint.
"""
import unittest
from datetime import datetime, timezone

from bookviewer.arb import (
    BETFAIR_COMMISSION_BY_SPORT,
    MIN_GREEN_EDGE,
    POLYMARKET_SPORTS_FEE_RATE,
    USABLE_BOOKIES,
    after_fee_price,
    arb_edge,
    best_moneyline_arb,
    fair_market,
    is_arb,
    is_worthwhile_edge,
    moneyline_alignment,
    moneyline_arb,
    raw_price_for_net_price,
)
from bookviewer.matching import MatchedEvent
from bookviewer.models import NormalizedEvent

T0 = datetime(2026, 7, 18, 12, 0, tzinfo=timezone.utc)


def make_event(bookie, side_a, side_b, odds_a, odds_b, executable_odds_a=None, executable_odds_b=None):
    return NormalizedEvent(
        bookie=bookie,
        event_id=f"{bookie}-1",
        sport="tennis",
        competition="Test Open",
        start_time=T0,
        side_a=side_a,
        side_b=side_b,
        odds_a=odds_a,
        odds_b=odds_b,
        executable_odds_a=executable_odds_a,
        executable_odds_b=executable_odds_b,
    )


def group(*events):
    g = MatchedEvent(key="test")
    for event in events:
        g.events[event.bookie] = event
    return g


class TestIsArb(unittest.TestCase):
    def test_two_way_arb(self):
        self.assertTrue(is_arb([{"a": 2.10}, {"b": 2.10}]))

    def test_two_way_no_arb(self):
        self.assertFalse(is_arb([{"a": 1.90}, {"b": 1.90}]))

    def test_best_price_taken_per_outcome_across_bookies(self):
        self.assertTrue(is_arb([{"a": 1.80, "b": 2.20}, {"a": 2.20, "b": 1.80}]))

    def test_missing_side_is_no_arb(self):
        self.assertFalse(is_arb([{"a": 2.50}, {}]))

    def test_single_outcome_is_no_arb(self):
        self.assertFalse(is_arb([{"a": 10.0}]))


class TestArbEdge(unittest.TestCase):
    def test_edge_is_guaranteed_profit_fraction(self):
        # implied total = 1/2.10 + 1/2.10 = 20/21 -> profit = 21/20 - 1 = 5%.
        self.assertAlmostEqual(arb_edge([{"a": 2.10}, {"b": 2.10}]), 0.05)

    def test_no_edge_when_not_an_arb(self):
        self.assertIsNone(arb_edge([{"a": 1.90}, {"b": 1.90}]))

    def test_edge_uses_best_price_per_outcome_across_bookies(self):
        # Best of each outcome is 2.20 both times -> implied total = 1/2.2*2 -> profit = 10%.
        self.assertAlmostEqual(arb_edge([{"a": 1.80, "b": 2.20}, {"a": 2.20, "b": 1.80}]), 0.10)

    def test_missing_side_has_no_edge(self):
        self.assertIsNone(arb_edge([{"a": 2.50}, {}]))


class TestMoneylineArbDetection(unittest.TestCase):
    def test_genuine_arb_across_two_bookies(self):
        pin = make_event("pinnacle", "Rublev", "Tabilo", 1.60, 2.40)
        betr = make_event("betr", "Rublev", "Tabilo", 2.30, 1.65)
        # Best of each side: 1.60/2.30 vs 2.40/1.65 -> take max per side.
        self.assertIsNotNone(moneyline_arb(group(pin, betr)))

    def test_normal_market_no_arb(self):
        pin = make_event("pinnacle", "Rublev", "Tabilo", 1.85, 1.95)
        betr = make_event("betr", "Rublev", "Tabilo", 1.83, 1.90)
        self.assertIsNone(moneyline_arb(group(pin, betr)))

    def test_swapped_side_order_still_aligns(self):
        """Betr lists the same match with sides swapped -- matching.py
        would still have grouped this (its own forward/reverse check), so
        the arb check must align odds by name, not by position."""
        pin = make_event("pinnacle", "Rublev", "Tabilo", 1.60, 2.40)
        betr_swapped = make_event("betr", "Tabilo", "Rublev", 1.65, 2.30)
        self.assertIsNotNone(moneyline_arb(group(pin, betr_swapped)))

    def test_polymarket_executable_price_used_not_midpoint(self):
        """Polymarket's odds_a/b is a non-tradeable bid/ask midpoint that
        can look better than what's actually available -- the arb check
        must use executable_odds_a/b (the ask-based buy price) instead."""
        pin = make_event("pinnacle", "Rublev", "Tabilo", 1.98, 1.98)
        # Midpoint (2.10/2.10) would show an arb against Pinnacle's book...
        poly = make_event(
            "polymarket", "Rublev", "Tabilo", odds_a=2.10, odds_b=2.10, executable_odds_a=1.90, executable_odds_b=1.90
        )
        # ...but the tradeable ask-based price (1.90/1.90, worse than Pinnacle) does not.
        self.assertIsNone(moneyline_arb(group(pin, poly)))

    def test_single_bookie_no_arb(self):
        pin = make_event("pinnacle", "Rublev", "Tabilo", 1.85, 1.95)
        self.assertIsNone(moneyline_arb(group(pin)))


class TestPolymarketFee(unittest.TestCase):
    """Polymarket charges a taker fee that worsens each leg's real payout;
    every other book charges nothing. See after_fee_price / apply_fees."""

    def test_fee_only_touches_polymarket(self):
        self.assertEqual(after_fee_price("sportsbet", 2.00), 2.00)
        self.assertEqual(after_fee_price("pinnacle", 3.50), 3.50)
        self.assertLess(after_fee_price("polymarket", 2.00), 2.00)

    def test_fee_matches_the_share_cost_formula(self):
        # p = 0.50, effective cost 0.5*(1 + 0.05*0.5) = 0.5125, odds 1/0.5125.
        self.assertAlmostEqual(after_fee_price("polymarket", 2.00), 1.0 / 0.5125, places=6)
        self.assertEqual(POLYMARKET_SPORTS_FEE_RATE, 0.05)

    def test_arb_that_only_exists_before_the_fee(self):
        prices = [{"polymarket": 2.05}, {"sportsbet": 2.00}]
        self.assertTrue(is_arb(prices))  # before fees
        self.assertFalse(is_arb(prices, after_fees=True))  # the fee erases it
        self.assertIsNotNone(arb_edge(prices))
        self.assertIsNone(arb_edge(prices, after_fees=True))

    def test_arb_wide_enough_to_survive_the_fee(self):
        prices = [{"polymarket": 2.15}, {"sportsbet": 2.00}]
        self.assertTrue(is_arb(prices, after_fees=True))
        self.assertLess(arb_edge(prices, after_fees=True), arb_edge(prices))


class TestMoneylineArbFees(unittest.TestCase):
    def _group(self, poly_a, poly_b, sbet_a, sbet_b):
        poly = make_event("polymarket", "Alice", "Bob", poly_a, poly_b)
        sbet = make_event("sportsbet", "Alice", "Bob", sbet_a, sbet_b)
        return group(poly, sbet)

    def test_fee_kills_a_marginal_moneyline_arb(self):
        g = self._group(2.05, 1.50, 1.50, 2.00)
        self.assertIsNotNone(moneyline_arb(g))  # before fees
        self.assertIsNone(moneyline_arb(g, after_fees=True))  # after fees

    def test_wide_arb_survives_and_reports_the_raw_leg_price(self):
        g = self._group(2.15, 1.50, 1.50, 2.00)
        arb = moneyline_arb(g, after_fees=True)
        self.assertIsNotNone(arb)
        self.assertEqual(arb.leg_a.bookie, "polymarket")
        # The leg price is the raw number the user places on Polymarket, not
        # the fee-adjusted one -- the fee is charged separately.
        self.assertAlmostEqual(arb.leg_a.price, 2.15)
        # ...but the edge is net of the fee, so smaller than the gross edge.
        self.assertLess(arb.edge, moneyline_arb(g).edge)

    def test_fee_can_hand_the_best_leg_to_a_rival_book(self):
        # Raw, Polymarket's 2.02 tops Sportsbet's 2.00 on Alice; once the fee
        # nets it below 2.00, Sportsbet wins that leg instead.
        g = self._group(2.02, 1.01, 2.00, 2.10)
        self.assertEqual(moneyline_arb(g).leg_a.bookie, "polymarket")
        self.assertEqual(moneyline_arb(g, after_fees=True).leg_a.bookie, "sportsbet")


class TestBetfairCommission(unittest.TestCase):
    """Betfair (a usable book now) charges commission on winnings at a per-sport
    Market Base Rate -- netted out the same after-fee way as Polymarket's fee,
    via a per-leg effective-odds transform 1 + (O-1)*(1-c). See after_fee_price
    / BETFAIR_COMMISSION_BY_SPORT."""

    def test_betfair_is_a_usable_book(self):
        self.assertIn("betfair", USABLE_BOOKIES)

    def test_rates_are_the_confirmed_market_base_rates(self):
        # Sport MBR 6%, except NRL at 10% (confirmed with the user 2026-07-25).
        self.assertEqual(BETFAIR_COMMISSION_BY_SPORT["tennis"], 0.06)
        self.assertEqual(BETFAIR_COMMISSION_BY_SPORT["mlb"], 0.06)
        self.assertEqual(BETFAIR_COMMISSION_BY_SPORT["afl"], 0.06)
        self.assertEqual(BETFAIR_COMMISSION_BY_SPORT["nrl"], 0.10)

    def test_commission_only_touches_betfair(self):
        self.assertEqual(after_fee_price("sportsbet", 2.00, "tennis"), 2.00)
        self.assertEqual(after_fee_price("pinnacle", 3.50, "tennis"), 3.50)
        self.assertLess(after_fee_price("betfair", 2.00, "tennis"), 2.00)

    def test_effective_odds_formula_per_sport(self):
        # O=2.00: profit (O-1)=1.00, so net odds 1 + 1.00*(1-c).
        self.assertAlmostEqual(after_fee_price("betfair", 2.00, "tennis"), 1.94, places=6)  # 6%
        self.assertAlmostEqual(after_fee_price("betfair", 2.00, "nrl"), 1.90, places=6)  # 10%
        # O=3.00: profit 2.00 -> 1 + 2.00*0.94 = 2.88 at 6%.
        self.assertAlmostEqual(after_fee_price("betfair", 3.00, "afl"), 2.88, places=6)

    def test_unknown_sport_leaves_price_raw(self):
        # No known rate (or sport None) -> Betfair leg priced at its raw odds
        # rather than guessing a commission.
        self.assertEqual(after_fee_price("betfair", 2.00, None), 2.00)
        self.assertEqual(after_fee_price("betfair", 2.00, "soccer"), 2.00)

    def test_commission_erases_a_marginal_arb(self):
        prices = [{"betfair": 2.05}, {"sportsbet": 2.00}]
        self.assertTrue(is_arb(prices))  # before commission
        self.assertFalse(is_arb(prices, after_fees=True, sport="tennis"))  # commission erases it
        self.assertIsNone(arb_edge(prices, after_fees=True, sport="tennis"))

    def test_arb_survival_depends_on_the_sport_rate(self):
        # Wide enough to clear at tennis's 6% but not NRL's 10%.
        prices = [{"betfair": 2.50}, {"sportsbet": 1.72}]
        self.assertTrue(is_arb(prices))  # raw
        self.assertTrue(is_arb(prices, after_fees=True, sport="tennis"))
        self.assertFalse(is_arb(prices, after_fees=True, sport="nrl"))

    def _group(self):
        # side_a best is Betfair @2.50, side_b best is Sportsbet @1.72.
        betfair = make_event("betfair", "Alice", "Bob", 2.50, 1.55)
        sbet = make_event("sportsbet", "Alice", "Bob", 1.55, 1.72)
        return group(betfair, sbet)

    def test_moneyline_tier_is_green_when_it_survives_commission(self):
        tier, arb = best_moneyline_arb(self._group(), sport="tennis")
        self.assertEqual(tier, "green")
        # The leg price stays the raw number placed on Betfair; commission is
        # charged separately, so it isn't baked into the quote.
        self.assertEqual(arb.leg_a.bookie, "betfair")
        self.assertAlmostEqual(arb.leg_a.price, 2.50)

    def test_moneyline_tier_falls_to_yellow_when_commission_erases_it(self):
        # Same prices, NRL's higher rate: still a raw arb (yellow), but no
        # longer one after commission -- exactly the user's "not always +ve"
        # case, shown yellow (consistent with Polymarket's fee tier).
        tier, arb = best_moneyline_arb(self._group(), sport="nrl")
        self.assertEqual(tier, "yellow")
        self.assertIsNotNone(arb)


class TestRawPriceForNetPrice(unittest.TestCase):
    """raw_price_for_net_price is after_fee_price's inverse -- round-tripping
    a raw price through after_fee_price then back through
    raw_price_for_net_price must recover the original raw price, for every
    fee-charging book and a non-fee book alike. Used by
    arb_plan.leg_breakeven_price to turn a target NET payout back into the
    RAW price you need to see quoted on a not-yet-placed Betfair/Polymarket
    leg."""

    def test_betfair_round_trip(self):
        for raw in (1.5, 2.0, 3.25, 10.0):
            net = after_fee_price("betfair", raw, "tennis")
            self.assertAlmostEqual(raw_price_for_net_price("betfair", net, "tennis"), raw, places=6)

    def test_betfair_matches_closed_form(self):
        # O=2.00 nets to 1.94 at 6% (see TestBetfairCommission); inverting
        # 1.94 must recover 2.00.
        self.assertAlmostEqual(raw_price_for_net_price("betfair", 1.94, "tennis"), 2.00, places=6)

    def test_betfair_unknown_sport_is_identity(self):
        # No known rate -> after_fee_price left the price raw, so its inverse
        # must too (same identity fallback).
        self.assertEqual(raw_price_for_net_price("betfair", 2.00, None), 2.00)

    def test_polymarket_round_trip(self):
        for raw in (1.2, 1.36986301369863, 2.0, 3.25, 10.0):
            net = after_fee_price("polymarket", raw)
            self.assertAlmostEqual(raw_price_for_net_price("polymarket", net), raw, places=4)

    def test_non_fee_book_is_identity(self):
        self.assertEqual(raw_price_for_net_price("sportsbet", 2.00, "tennis"), 2.00)
        self.assertEqual(raw_price_for_net_price("pinnacle", 3.50), 3.50)


class TestMoneylineArb(unittest.TestCase):
    def test_legs_name_best_bookie_and_price_per_side(self):
        pin = make_event("pinnacle", "Rublev", "Tabilo", 1.60, 2.40)
        betr = make_event("betr", "Rublev", "Tabilo", 2.30, 1.65)
        arb = moneyline_arb(group(pin, betr))
        self.assertIsNotNone(arb)
        # Best side_a (Rublev) is Betr @2.30; best side_b (Tabilo) is Pinnacle @2.40.
        self.assertEqual(arb.leg_a.bookie, "betr")
        self.assertAlmostEqual(arb.leg_a.price, 2.30)
        self.assertEqual(arb.leg_b.bookie, "pinnacle")
        self.assertAlmostEqual(arb.leg_b.price, 2.40)
        # implied = 1/2.30 + 1/2.40 -> ~0.8514 -> edge ~17.4%.
        self.assertAlmostEqual(arb.edge, arb_edge([{"betr": 2.30}, {"pinnacle": 2.40}]))

    def test_legs_align_to_supplied_representative(self):
        """leg_a follows the representative's side_a even when the group's
        first event lists the sides the other way round."""
        pin = make_event("pinnacle", "Rublev", "Tabilo", 1.60, 2.40)
        betr_swapped = make_event("betr", "Tabilo", "Rublev", 1.65, 2.30)
        g = group(pin, betr_swapped)
        arb = moneyline_arb(g, rep=betr_swapped)
        # rep.side_a is Tabilo -> its best price is Pinnacle's 2.40.
        self.assertEqual(arb.leg_a.bookie, "pinnacle")
        self.assertAlmostEqual(arb.leg_a.price, 2.40)
        self.assertEqual(arb.leg_b.bookie, "betr")
        self.assertAlmostEqual(arb.leg_b.price, 2.30)

    def test_allowed_bookies_excludes_unusable_leg(self):
        """An arb that only exists because Pinnacle prices one side is gone
        once Pinnacle is excluded from the allowed set."""
        pin = make_event("pinnacle", "Rublev", "Tabilo", 1.60, 2.40)
        betr = make_event("betr", "Rublev", "Tabilo", 2.30, 1.65)
        usable = {"betr", "sportsbet", "tab", "ladbrokes", "polymarket"}
        self.assertIsNone(moneyline_arb(group(pin, betr), allowed_bookies=usable))
        # ...but it's still there without the restriction.
        self.assertIsNotNone(moneyline_arb(group(pin, betr)))

    def test_suspended_side_is_excluded_not_none_in_the_pool(self):
        """odds_a/odds_b are None when a bookie has that side suspended/
        unavailable (see NormalizedEvent's docstring) -- a real, live state,
        not a test artefact. That bookie must simply be excluded from the
        side it doesn't price, not leave a None entry that later blows up
        max()/arb_edge with a None-vs-float comparison."""
        pin = make_event("pinnacle", "Rublev", "Tabilo", 1.60, 2.40)
        suspended = make_event("betr", "Rublev", "Tabilo", None, 1.65)
        g = group(pin, suspended)
        arb = moneyline_arb(g)  # must not raise
        # Betr's side_a is suspended, so Pinnacle's 1.60 is the only candidate.
        self.assertIsNone(arb)  # 1/1.60 + 1/2.40 > 1 -- no arb, and no crash either

        arbing_pair = make_event("sportsbet", "Rublev", "Tabilo", 2.30, None)
        g2 = group(pin, arbing_pair)
        arb2 = moneyline_arb(g2)
        self.assertIsNotNone(arb2)
        self.assertEqual(arb2.leg_a.bookie, "sportsbet")
        self.assertEqual(arb2.leg_b.bookie, "pinnacle")

    def test_allowed_bookies_realisable_on_usable_books(self):
        betr = make_event("betr", "Rublev", "Tabilo", 2.30, 1.65)
        sbet = make_event("sportsbet", "Rublev", "Tabilo", 1.65, 2.30)
        usable = {"betr", "sportsbet", "tab", "ladbrokes", "polymarket"}
        arb = moneyline_arb(group(betr, sbet), allowed_bookies=usable)
        self.assertIsNotNone(arb)
        self.assertEqual(arb.leg_a.bookie, "betr")
        self.assertEqual(arb.leg_b.bookie, "sportsbet")


class TestWorthwhileEdge(unittest.TestCase):
    def test_none_and_zero_are_not_worthwhile(self):
        self.assertFalse(is_worthwhile_edge(None))
        self.assertFalse(is_worthwhile_edge(0.0))

    def test_below_display_precision_is_not_worthwhile(self):
        # 0.00025 -> "+0.0%" once printed as +.1f, so it's not a green edge.
        self.assertFalse(is_worthwhile_edge(0.00025))

    def test_threshold_and_above_is_worthwhile(self):
        self.assertTrue(is_worthwhile_edge(MIN_GREEN_EDGE))
        self.assertTrue(is_worthwhile_edge(0.02))


class TestBestMoneylineArbTier(unittest.TestCase):
    def test_healthy_edge_on_usable_books_is_green(self):
        betr = make_event("betr", "Rublev", "Tabilo", 2.10, 1.75)
        sbet = make_event("sportsbet", "Rublev", "Tabilo", 1.75, 2.10)
        tier, arb = best_moneyline_arb(group(betr, sbet))
        self.assertEqual(tier, "green")
        self.assertIsNotNone(arb)

    def test_breakeven_edge_on_usable_books_is_yellow_not_green(self):
        """A real but vanishing edge -- both legs on usable books, surviving
        the (absent) Polymarket fee, yet rounding to a displayed 0.0% -- is a
        yellow arb, not green. Best side_a is Betr @2.0005, best side_b is
        Sportsbet @2.0005: implied ~0.99975, edge ~0.025%."""
        betr = make_event("betr", "Rublev", "Tabilo", 2.0005, 1.50)
        sbet = make_event("sportsbet", "Rublev", "Tabilo", 1.50, 2.0005)
        g = group(betr, sbet)
        # It genuinely arbs (edge is strictly positive)...
        self.assertIsNotNone(moneyline_arb(g))
        edge = moneyline_arb(g).edge
        self.assertGreater(edge, 0.0)
        self.assertLess(edge, MIN_GREEN_EDGE)
        # ...but the tier is yellow because that edge rounds away to 0.0%.
        tier, arb = best_moneyline_arb(g)
        self.assertEqual(tier, "yellow")
        self.assertIsNotNone(arb)


class TestFairMarketFromMoneylineAlignment(unittest.TestCase):
    """fair_market must accept the (price, executable, size) 3-tuples
    moneyline_alignment produces, not just props' 2-tuples.

    Caught live: the /api/arb_plan window 500'd on a doubles fixture priced
    only by corporate books (no exchange or Pinnacle on either side). Every
    tier of fair_market indexes the value tuple by [0]/[1] except the
    all_books best-price fallback, which unpacked `for price, executable in
    ...` and blew up on the extra size element -- reached only when no
    exchange/Pinnacle prices the whole market, which is why it fired on this
    match and not the ones an exchange covers. This drives the exact app.py
    path: moneyline_alignment -> fair_market."""

    def test_corporate_only_market_reaches_all_books_tier(self):
        # No exchange (poly/kalshi/betfair) and no Pinnacle -> all_books tier,
        # the one that used to crash on the 3-tuple size element.
        ttouch = make_event("tabtouch", "A/B", "C/D", 1.22, 4.50)
        sbet = make_event("sportsbet", "A/B", "C/D", 1.20, 5.75)
        _rep, side_a, side_b = moneyline_alignment(group(ttouch, sbet))
        # side_a/side_b values are (price, executable, size) 3-tuples.
        self.assertEqual(len(next(iter(side_a.values()))), 3)
        legs = fair_market([side_a, side_b])
        self.assertEqual(len(legs), 2)
        self.assertTrue(all(leg is not None for leg in legs))
        self.assertTrue(all(leg.source == "all_books" for leg in legs))


if __name__ == "__main__":
    unittest.main()

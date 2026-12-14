"""Regression tests for Polymarket's MLB support: the align_key mapping
(props.polymarket_mlb_align_key) and the handicap-sign-flip rule extended to
the new game_run_line/first5_run_line keys (bookies/polymarket.py's
_HANDICAP_ALIGN_KEYS). Verified live against gamma-api's /events?series_id=3
MLB board -- see props.py's polymarket_mlb_align_key docstring and
docs/polymarket_mlb.txt for the full sweep this was built from."""
import unittest

from bookviewer.bookies.polymarket import PolymarketClient
from bookviewer.props import polymarket_mlb_align_key


class TestPolymarketMlbAlignKey(unittest.TestCase):
    def test_moneyline(self):
        self.assertEqual(polymarket_mlb_align_key("moneyline"), "match_winner")

    def test_run_line(self):
        self.assertEqual(polymarket_mlb_align_key("spreads"), "game_run_line")

    def test_total_runs(self):
        self.assertEqual(polymarket_mlb_align_key("totals"), "game_total_runs")

    def test_nrfi(self):
        self.assertEqual(polymarket_mlb_align_key("nrfi"), "nrfi")

    def test_first_five_run_line(self):
        self.assertEqual(
            polymarket_mlb_align_key("baseball_team_first_five_spread"), "first5_run_line"
        )

    def test_first_five_total_runs(self):
        self.assertEqual(
            polymarket_mlb_align_key("baseball_team_first_five_total"), "first5_total_runs"
        )

    def test_extra_innings(self):
        self.assertEqual(polymarket_mlb_align_key("baseball_game_extra_innings"), "extra_innings")

    def test_unknown_type_falls_back_to_namespaced_key(self):
        self.assertEqual(
            polymarket_mlb_align_key("baseball_something_new"),
            "polymarket_only:baseball_something_new",
        )


class TestBuildLineForMlbHandicaps(unittest.TestCase):
    def test_run_line_labels_get_signed_points_from_line(self):
        """Same index-0/index-1 sign-flip _build_line already applies to
        tennis's match_set_handicap (see test_polymarket_props.py), now
        exercised through game_run_line -- outcomes arrive as bare team
        names ("Atlanta Braves", "San Diego Padres"), verified live."""
        market = {"outcomes": '["Atlanta Braves", "San Diego Padres"]', "line": -1.5}
        line = PolymarketClient._build_line(market, "game_run_line", best_bid=0.60, best_ask=0.62, spread=0.02)
        labels = [o.label for o in line.outcomes]
        self.assertEqual(labels, ["Atlanta Braves -1.5", "San Diego Padres +1.5"])

    def test_first_five_run_line_also_gets_signed_points(self):
        market = {"outcomes": '["San Diego Padres", "Atlanta Braves"]', "line": -1.5}
        line = PolymarketClient._build_line(
            market, "first5_run_line", best_bid=0.40, best_ask=0.42, spread=0.02
        )
        labels = [o.label for o in line.outcomes]
        self.assertEqual(labels, ["San Diego Padres -1.5", "Atlanta Braves +1.5"])

    def test_total_runs_gets_bare_over_under_line_appended(self):
        """Same Over/Under-plus-line rule tennis's match_total_games already
        gets (_BARE_OU_RE), now exercised through game_total_runs."""
        market = {"outcomes": '["Over", "Under"]', "line": 7.5}
        line = PolymarketClient._build_line(
            market, "game_total_runs", best_bid=0.46, best_ask=0.48, spread=0.02
        )
        labels = [o.label for o in line.outcomes]
        self.assertEqual(labels, ["Over 7.5", "Under 7.5"])

    def test_nrfi_yes_no_labels_are_untouched(self):
        """nrfi has no `line` and isn't a handicap or bare Over/Under, so the
        outcome names pass through unchanged."""
        market = {"outcomes": '["Yes", "No"]', "line": None}
        line = PolymarketClient._build_line(market, "nrfi", best_bid=0.49, best_ask=0.51, spread=0.02)
        labels = [o.label for o in line.outcomes]
        self.assertEqual(labels, ["Yes", "No"])


class TestBuildCategoriesGroupsAltLinesTogether(unittest.TestCase):
    def test_multiple_run_line_markets_collapse_into_one_category_with_multiple_prop_lines(self):
        """MLB ships several alternate run-line markets sharing one
        sportsMarketType ('spreads') -- verified live (a single game had 3
        distinct spread lines simultaneously). They must collapse into one
        game_run_line PropCategory with one PropLine per alt line, not
        overwrite each other."""
        event = {
            "markets": [
                {
                    "sportsMarketType": "moneyline",
                    "active": True,
                    "closed": False,
                    "archived": False,
                    "bestBid": 0.59,
                    "bestAsk": 0.61,
                    "spread": 0.02,
                    "outcomes": '["Atlanta Braves", "San Diego Padres"]',
                    "line": None,
                },
                {
                    "sportsMarketType": "spreads",
                    "active": True,
                    "closed": False,
                    "archived": False,
                    "bestBid": 0.40,
                    "bestAsk": 0.42,
                    "spread": 0.02,
                    "outcomes": '["Atlanta Braves", "San Diego Padres"]',
                    "line": -1.5,
                },
                {
                    "sportsMarketType": "spreads",
                    "active": True,
                    "closed": False,
                    "archived": False,
                    "bestBid": 0.30,
                    "bestAsk": 0.32,
                    "spread": 0.02,
                    "outcomes": '["Atlanta Braves", "San Diego Padres"]',
                    "line": -2.5,
                },
            ]
        }
        client = PolymarketClient.__new__(PolymarketClient)  # no network needed for _build_categories
        categories = client._build_categories(event, lambda st, m: polymarket_mlb_align_key(st))
        by_key = {c.align_key: c for c in categories}
        self.assertEqual(set(by_key), {"match_winner", "game_run_line"})
        self.assertEqual(len(by_key["game_run_line"].lines), 2)
        line_labels = {
            tuple(o.label for o in line.outcomes) for line in by_key["game_run_line"].lines
        }
        self.assertEqual(
            line_labels,
            {("Atlanta Braves -1.5", "San Diego Padres +1.5"), ("Atlanta Braves -2.5", "San Diego Padres +2.5")},
        )


class TestEventsFromPricesSideAOffItsOwnOutcomeIndex(unittest.TestCase):
    """Regression test for a real fabricated-arb bug, caught live: home/away
    order and the moneyline market's own `outcomes` order aren't always the
    same. On a real San Diego Padres @ Atlanta Braves game, `outcomes` was
    `["San Diego Padres", "Atlanta Braves"]` (away first) but `teams` marked
    Atlanta Braves as home -- _events_from used to always price side_a
    (whichever name won the home/away pick) off outcomes[0]'s bestAsk
    regardless, so Atlanta Braves (quoted ~73% favourite everywhere else)
    came back priced at San Diego's own ~31%, and vice versa. That fabricated
    a ~54% moneyline arb out of two prices for the same real side. See
    bookies/polymarket.py's _side_names docstring for the full story."""

    def _event(self, home: str, away: str, outcomes: list[str], best_bid: float, best_ask: float) -> dict:
        return {
            "id": 1,
            "slug": "test-event",
            "title": f"{away} vs. {home}",
            "startDate": "2026-07-23T21:15:00Z",
            "teams": [
                {"name": home, "ordering": "home"},
                {"name": away, "ordering": "away"},
            ],
            "markets": [
                {
                    "sportsMarketType": "moneyline",
                    "active": True,
                    "closed": False,
                    "archived": False,
                    "bestBid": best_bid,
                    "bestAsk": best_ask,
                    "gameStartTime": "2026-07-23 21:15:00+00",
                    "outcomes": str(outcomes).replace("'", '"'),
                }
            ],
        }

    def test_home_team_priced_correctly_when_it_is_outcomes_index_1(self):
        """outcomes lists the away team first (index 0), matching the real
        live case this bug was caught on."""
        event = self._event(
            home="Atlanta Braves",
            away="San Diego Padres",
            outcomes=["San Diego Padres", "Atlanta Braves"],
            best_bid=0.31,
            best_ask=0.32,
        )
        client = PolymarketClient.__new__(PolymarketClient)
        client._slug_by_event_id = {}
        [normalized] = client._events_from([event], sport="mlb")
        self.assertEqual(normalized.side_a, "Atlanta Braves")
        self.assertEqual(normalized.side_b, "San Diego Padres")
        # Atlanta is priced off outcomes[1] (1 - bestBid / 1 - bestAsk), not
        # off outcomes[0]'s own bestAsk -- the favourite, ~1.45, not ~3.1.
        self.assertAlmostEqual(normalized.odds_a, 1.0 / (1.0 - 0.315), places=6)
        self.assertAlmostEqual(normalized.executable_odds_a, 1.0 / (1.0 - 0.31), places=6)
        self.assertAlmostEqual(normalized.odds_b, 1.0 / 0.315, places=6)
        self.assertAlmostEqual(normalized.executable_odds_b, 1.0 / 0.32, places=6)

    def test_home_team_priced_correctly_when_it_is_outcomes_index_0(self):
        """The previously-assumed case (home == outcomes[0]) must still work
        unchanged."""
        event = self._event(
            home="Atlanta Braves",
            away="San Diego Padres",
            outcomes=["Atlanta Braves", "San Diego Padres"],
            best_bid=0.68,
            best_ask=0.69,
        )
        client = PolymarketClient.__new__(PolymarketClient)
        client._slug_by_event_id = {}
        [normalized] = client._events_from([event], sport="mlb")
        self.assertEqual(normalized.side_a, "Atlanta Braves")
        self.assertAlmostEqual(normalized.odds_a, 1.0 / 0.685, places=6)
        self.assertAlmostEqual(normalized.executable_odds_a, 1.0 / 0.69, places=6)

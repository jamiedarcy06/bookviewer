"""Regression tests for Polymarket prop-market building: the align_key
mapping (its `sportsMarketType` is inconsistent for set-level markets, so
the set number is parsed from `question` instead -- see props.py) and the
midpoint-vs-"bid@offer" pricing rule verified live against a real match's
bestBid/bestAsk/spread fields (see conversation history: mid_0 landed
exactly on outcomePrices[0], confirming index 0's book is the one Gamma
reports and index 1's is its complement)."""
import unittest

from bookviewer.bookies.polymarket import PolymarketClient
from bookviewer.props import polymarket_align_key


class TestPolymarketAlignKey(unittest.TestCase):
    def test_moneyline(self):
        self.assertEqual(polymarket_align_key("moneyline", "A vs B"), "match_winner")

    def test_set_handicap(self):
        self.assertEqual(polymarket_align_key("tennis_set_handicap", "Set Handicap: A (-1.5) vs B (+1.5)"), "match_set_handicap")

    def test_total_sets(self):
        self.assertEqual(polymarket_align_key("tennis_set_totals", "A vs. B: Total Sets O/U 2.5"), "match_total_sets")

    def test_match_total_games(self):
        self.assertEqual(polymarket_align_key("tennis_match_totals", "A vs. B: Match O/U 22.5"), "match_total_games")

    def test_first_set_winner_parsed_from_question_not_type(self):
        """sportsMarketType is 'tennis_first_set_winner' for set 1 but
        'tennis_set_winner' for every later set -- both must resolve
        through the question text's "Set N Winner", not the type string."""
        self.assertEqual(polymarket_align_key("tennis_first_set_winner", "Set 1 Winner: A vs B"), "set1_winner")
        self.assertEqual(polymarket_align_key("tennis_set_winner", "Set 2 Winner: A vs B"), "set2_winner")

    def test_set_total_games_parsed_from_question(self):
        self.assertEqual(polymarket_align_key("tennis_first_set_totals", "A vs. B: Set 1 Games O/U 8.5"), "set1_total_games")
        self.assertEqual(polymarket_align_key("tennis_set_games_totals", "A vs. B: Set 2 Games O/U 10.5"), "set2_total_games")

    def test_unknown_type_falls_back_to_namespaced_key(self):
        self.assertEqual(polymarket_align_key("tennis_something_new", "Whatever"), "polymarket_only:tennis_something_new")


class TestBuildLine(unittest.TestCase):
    def test_moneyline_tight_spread_shows_midpoint_with_bracketed_bid_at_offer(self):
        market = {"outcomes": '["Daniel Merida Aguilar", "Damir Dzumhur"]', "line": None}
        line = PolymarketClient._build_line(market, "match_winner", best_bid=0.659, best_ask=0.66, spread=0.001)
        labels = [o.label for o in line.outcomes]
        displays = [o.display for o in line.outcomes]
        self.assertEqual(labels, ["Daniel Merida Aguilar", "Damir Dzumhur"])
        # index 0: bid=0.659 -> implied 1.52, ask=0.66 -> implied 1.52 (both round to 1.52 here)
        self.assertEqual(displays[0], "1.52 (1.52@1.52)")
        # index 1 (complement): bid=1-0.66=0.34 -> implied 2.94, ask=1-0.659=0.341 -> implied 2.93
        self.assertEqual(displays[1], "2.94 (2.94@2.93)")
        self.assertAlmostEqual(line.outcomes[0].price, 1 / 0.6595, places=4)
        self.assertAlmostEqual(line.outcomes[1].price, 1 / 0.3405, places=4)
        # Percent mode quotes bid/ask directly (they're already implied
        # probabilities) rather than round-tripping through decimal odds.
        display_percents = [o.display_percent for o in line.outcomes]
        self.assertEqual(display_percents[0], "66.0% (65.9%@66.0%)")
        self.assertEqual(display_percents[1], "34.0% (34.0%@34.1%)")

    def test_wide_spread_falls_back_to_implied_bid_at_offer_with_no_headline_price(self):
        market = {"outcomes": '["Aguilar", "Dzumhur"]', "line": None}
        line = PolymarketClient._build_line(market, "match_winner", best_bid=0.29, best_ask=0.58, spread=0.29)
        displays = [o.display for o in line.outcomes]
        self.assertEqual(displays, ["3.45@1.72", "2.38@1.41"])
        display_percents = [o.display_percent for o in line.outcomes]
        self.assertEqual(display_percents, ["29.0%@58.0%", "42.0%@71.0%"])

    def test_spread_exactly_at_threshold_falls_back(self):
        """"less than 4 wide" -- exactly 4 cents must NOT use the midpoint."""
        market = {"outcomes": '["A", "B"]', "line": None}
        line = PolymarketClient._build_line(market, "match_winner", best_bid=0.48, best_ask=0.52, spread=0.04)
        display = line.outcomes[0].display
        self.assertIn("@", display)
        self.assertNotIn("(", display)
        display_percent = line.outcomes[0].display_percent
        self.assertIn("@", display_percent)
        self.assertNotIn("(", display_percent)

    def test_narrow_spread_display_is_not_confused_for_the_grey_fallback(self):
        """web/render.py greys a cell iff it has "@" but no "(" -- the
        narrow-spread display has both, so it must not match that rule.
        Same rule must hold for the percent-mode display."""
        market = {"outcomes": '["A", "B"]', "line": None}
        line = PolymarketClient._build_line(market, "match_winner", best_bid=0.50, best_ask=0.51, spread=0.01)
        display = line.outcomes[0].display
        self.assertIn("@", display)
        self.assertIn("(", display)
        display_percent = line.outcomes[0].display_percent
        self.assertIn("@", display_percent)
        self.assertIn("(", display_percent)

    def test_set_handicap_labels_get_signed_points_from_line(self):
        """Outcomes arrive as bare names ("Aguilar", "Dzumhur") -- the line
        (home's handicap) must be attached with the sign flipped for the
        second (away) outcome, matching Pinnacle/Betr's "Name +-N.N" format."""
        market = {"outcomes": '["Aguilar", "Dzumhur"]', "line": -1.5}
        line = PolymarketClient._build_line(market, "match_set_handicap", best_bid=0.44, best_ask=0.46, spread=0.02)
        labels = [o.label for o in line.outcomes]
        self.assertEqual(labels, ["Aguilar -1.5", "Dzumhur +1.5"])

    def test_bare_over_under_gets_line_appended(self):
        market = {"outcomes": '["Over", "Under"]', "line": 22.5}
        line = PolymarketClient._build_line(market, "match_total_games", best_bid=0.43, best_ask=0.46, spread=0.03)
        labels = [o.label for o in line.outcomes]
        self.assertEqual(labels, ["Over 22.5", "Under 22.5"])

    def test_already_labeled_over_under_left_unchanged(self):
        """Some Polymarket market types (e.g. tennis_set_totals) already
        bake the line into the outcome name ("Over 2.5") -- must not become
        "Over 2.5 2.5"."""
        market = {"outcomes": '["Over 2.5", "Under 2.5"]', "line": 2.5}
        line = PolymarketClient._build_line(market, "match_total_sets", best_bid=0.39, best_ask=0.41, spread=0.02)
        labels = [o.label for o in line.outcomes]
        self.assertEqual(labels, ["Over 2.5", "Under 2.5"])


class TestEventTokenAlignment(unittest.TestCase):
    """book_token_id_a/b must follow side_a/side_b, NOT the market's raw
    outcomes order -- the arb planner keys each side's live order-book depth off
    them, so a flip would cap the wrong leg (the same class of swap _side_names'
    a_is_outcome0 guard exists to prevent for prices)."""

    def _event(self, outcomes_json: str, token_ids_json: str) -> dict:
        return {
            "id": 123,
            "slug": "home-vs-away",
            "teams": [
                {"ordering": "home", "name": "Home Player"},
                {"ordering": "away", "name": "Away Player"},
            ],
            "markets": [
                {
                    "sportsMarketType": "moneyline",
                    "active": True,
                    "closed": False,
                    "archived": False,
                    "bestBid": 0.40,
                    "bestAsk": 0.60,
                    "gameStartTime": "2026-07-18 20:00:00+00",
                    "outcomes": outcomes_json,
                    "clobTokenIds": token_ids_json,
                }
            ],
        }

    def test_outcomes_in_home_away_order_maps_tokens_straight(self):
        event = self._event('["Home Player", "Away Player"]', '["TOK_HOME", "TOK_AWAY"]')
        (ev,) = PolymarketClient()._events_from([event], sport="tennis")
        self.assertEqual(ev.side_a, "Home Player")
        self.assertEqual(ev.book_token_id_a, "TOK_HOME")
        self.assertEqual(ev.book_token_id_b, "TOK_AWAY")

    def test_outcomes_in_away_home_order_still_aligns_tokens_to_sides(self):
        # outcomes lists away first, so side_a (home) is outcomes[1]; the token
        # for side_a must be the second token, not the first (the flip).
        event = self._event('["Away Player", "Home Player"]', '["TOK_AWAY", "TOK_HOME"]')
        (ev,) = PolymarketClient()._events_from([event], sport="tennis")
        self.assertEqual(ev.side_a, "Home Player")
        self.assertEqual(ev.book_token_id_a, "TOK_HOME")
        self.assertEqual(ev.book_token_id_b, "TOK_AWAY")


if __name__ == "__main__":
    unittest.main()

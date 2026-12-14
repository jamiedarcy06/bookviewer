"""Regression tests for Kalshi prop-market building: the align_key mapping
(the per-match tennis series -- moneyline, exact score, set winner, total
games, game spread -- see props.kalshi_align_key), the games-ladder label
derivation (each rung's own Yes/No pair is a verified two-way complement,
see docs/kalshi.txt), and the midpoint-vs-"bid@offer" pricing rule -- same
display convention as Polymarket, but built from each side's own real
bid/ask directly since Kalshi (unlike Polymarket) already gives every
outcome its own order book, with no index-based complement to derive."""
import unittest

from bookviewer.bookies.kalshi import KalshiClient, _tennis_ladder_labels
from bookviewer.models import NormalizedEvent
from bookviewer.props import kalshi_align_key


class TestKalshiAlignKey(unittest.TestCase):
    def test_atp_moneyline(self):
        self.assertEqual(kalshi_align_key("KXATPMATCH"), "match_winner")

    def test_wta_moneyline(self):
        self.assertEqual(kalshi_align_key("KXWTAMATCH"), "match_winner")

    def test_exact_match_score_series_map_to_shared_set_betting_key(self):
        """Kalshi's "Exact Match Score" ("Henrique Rocha wins 2-0") is the same
        market the sportsbooks call "Set Betting", so it aligns with them
        rather than sitting in its own namespaced key."""
        self.assertEqual(kalshi_align_key("KXATPEXACTMATCH"), "match_set_betting")
        self.assertEqual(kalshi_align_key("KXWTAEXACTMATCH"), "match_set_betting")

    def test_total_games_series_map_to_shared_key(self):
        """Whole-match games over/under -- the same market the sportsbooks
        quote under match_total_games (verified live 2026-07-23)."""
        self.assertEqual(kalshi_align_key("KXATPGTOTAL"), "match_total_games")
        self.assertEqual(kalshi_align_key("KXWTAGTOTAL"), "match_total_games")

    def test_game_spread_series_map_to_shared_key(self):
        """Whole-match games handicap ladder -> match_games_handicap."""
        self.assertEqual(kalshi_align_key("KXATPGSPREAD"), "match_games_handicap")
        self.assertEqual(kalshi_align_key("KXWTAGSPREAD"), "match_games_handicap")

    def test_unknown_series_falls_back_to_namespaced_key(self):
        self.assertEqual(kalshi_align_key("KXATPGAMES"), "kalshi_only:KXATPGAMES")


class TestTennisLadderLabels(unittest.TestCase):
    def test_total_games_reads_floor_strike_not_text(self):
        market = {"floor_strike": 22.5, "yes_sub_title": "Over 22.5 games"}
        self.assertEqual(_tennis_ladder_labels("total", market, None), ("Over 22.5", "Under 22.5"))

    def test_total_games_without_strike_returns_none(self):
        self.assertIsNone(_tennis_ladder_labels("total", {"yes_sub_title": "Over 22.5 games"}, None))

    def test_spread_parses_player_and_strike_and_derives_opponent(self):
        market = {"yes_sub_title": "Alexander Bublik -5.5 games", "floor_strike": 5.5}
        players = ("Alexander Bublik", "Alex Molcan")
        self.assertEqual(
            _tennis_ladder_labels("spread", market, players),
            ("Alexander Bublik -5.5", "Alex Molcan +5.5"),
        )

    def test_spread_labels_strip_the_games_unit_so_the_point_is_trailing(self):
        """The bare "{player} {signed line}" shape is what props.extract_point
        clusters on across bookies -- a trailing " games" would leave the point
        unparseable and silently unalign the rung."""
        from bookviewer.props import extract_point

        own, other = _tennis_ladder_labels(
            "spread", {"yes_sub_title": "Alex Molcan -1.5 games"}, ("Alexander Bublik", "Alex Molcan")
        )
        self.assertEqual(extract_point(own), -1.5)
        self.assertEqual(extract_point(other), 1.5)

    def test_spread_without_resolvable_opponent_returns_none(self):
        self.assertIsNone(
            _tennis_ladder_labels("spread", {"yes_sub_title": "Alexander Bublik -5.5 games"}, None)
        )

    def test_unrecognised_kind_returns_none(self):
        self.assertIsNone(_tennis_ladder_labels("aces", {}, None))


class TestMatchUrl(unittest.TestCase):
    @staticmethod
    def _event(event_id, sport="tennis"):
        return NormalizedEvent(
            bookie="kalshi", event_id=event_id, sport=sport, competition="",
            start_time=None, side_a="a", side_b="b", odds_a=None, odds_b=None, is_live=False,
        )

    def test_wta_match_url_matches_the_live_site_pattern(self):
        self.assertEqual(
            KalshiClient().match_url(self._event("KXWTAMATCH-26JUL23BADUDV")),
            "https://kalshi.com/markets/kxwtamatch/wta-tennis-match/kxwtamatch-26jul23badudv",
        )

    def test_atp_and_mlb_series_have_verified_slugs(self):
        self.assertEqual(
            KalshiClient().match_url(self._event("KXATPMATCH-26JUL23BUBMOL")),
            "https://kalshi.com/markets/kxatpmatch/atp-tennis-match/kxatpmatch-26jul23bubmol",
        )
        self.assertEqual(
            KalshiClient().match_url(self._event("KXMLBGAME-26JUL251915SEATEX", sport="mlb")),
            "https://kalshi.com/markets/kxmlbgame/professional-baseball-game/kxmlbgame-26jul251915seatex",
        )

    def test_series_without_a_confirmed_slug_returns_none(self):
        self.assertIsNone(KalshiClient().match_url(self._event("KXATPEXACTMATCH-26JUL23BUBMOL")))


class TestToNormalized(unittest.TestCase):
    @staticmethod
    def _market(sub_title, bid, ask, market_type="binary"):
        return {
            "market_type": market_type,
            "yes_sub_title": sub_title,
            "yes_bid_dollars": bid,
            "yes_ask_dollars": ask,
            "occurrence_datetime": "2026-07-19T15:00:00Z",
        }

    def _event(self, market_a, market_b, mutually_exclusive=True):
        return {
            "event_ticker": "KXATPMATCH-26JUL19RUBDAR",
            "mutually_exclusive": mutually_exclusive,
            "product_metadata": {"competition": "ATP Bastad"},
            "markets": [market_a, market_b],
        }

    def test_builds_normalized_event_from_independent_books(self):
        event = self._event(
            self._market("Andrey Rublev", "0.9100", "0.9200"),
            self._market("Luciano Darderi", "0.0800", "0.0900"),
        )
        normalized = KalshiClient._to_normalized(event)
        self.assertEqual(normalized.side_a, "Andrey Rublev")
        self.assertEqual(normalized.side_b, "Luciano Darderi")
        self.assertEqual(normalized.competition, "ATP Bastad")
        self.assertAlmostEqual(normalized.odds_a, 1 / 0.915, places=4)
        self.assertAlmostEqual(normalized.odds_b, 1 / 0.085, places=4)
        # executable = ask-based, not the midpoint
        self.assertAlmostEqual(normalized.executable_odds_a, 1 / 0.92, places=4)
        self.assertAlmostEqual(normalized.executable_odds_b, 1 / 0.09, places=4)

    def test_volume_sums_both_sides_24h_contract_counts(self):
        market_a = self._market("Andrey Rublev", "0.9100", "0.9200")
        market_b = self._market("Luciano Darderi", "0.0800", "0.0900")
        market_a["volume_24h"] = 1200
        market_b["volume_24h"] = 3400
        normalized = KalshiClient._to_normalized(self._event(market_a, market_b))
        self.assertEqual(normalized.volume, 4600.0)

    def test_volume_is_none_when_no_market_reports_it(self):
        event = self._event(
            self._market("A", "0.5", "0.51"), self._market("B", "0.49", "0.50")
        )
        self.assertIsNone(KalshiClient._to_normalized(event).volume)

    def test_not_mutually_exclusive_is_rejected(self):
        event = self._event(
            self._market("A", "0.5", "0.51"), self._market("B", "0.49", "0.50"), mutually_exclusive=False
        )
        self.assertIsNone(KalshiClient._to_normalized(event))

    def test_non_binary_market_is_rejected(self):
        event = self._event(
            self._market("A", "0.5", "0.51", market_type="scalar"), self._market("B", "0.49", "0.50")
        )
        self.assertIsNone(KalshiClient._to_normalized(event))


class TestTennisCategories(unittest.TestCase):
    """_tennis_categories_for assembly from sibling series events already in
    hand (the shape fetch_board/fetch_all_props hand it), including the Set
    Winner series' per-set {code}-{n} ticker whose set number rides on the
    ticker rather than the series."""

    @staticmethod
    def _two_way(sub_a, sub_b):
        return {
            "markets": [
                {"yes_sub_title": sub_a, "yes_bid_dollars": "0.58", "yes_ask_dollars": "0.60"},
                {"yes_sub_title": sub_b, "yes_bid_dollars": "0.40", "yes_ask_dollars": "0.42"},
            ]
        }

    def _by_ticker(self):
        code = "26JUL23BUBMOL"
        total = {
            "title": "Alexander Bublik vs Alex Molcan: Total Games",
            "markets": [
                {"floor_strike": 22.5, "yes_sub_title": "Over 22.5 games",
                 "yes_bid_dollars": "0.56", "yes_ask_dollars": "0.57",
                 "no_bid_dollars": "0.43", "no_ask_dollars": "0.44"},
            ],
        }
        spread = {
            "title": "Alexander Bublik vs Alex Molcan: Game Spread",
            "markets": [
                {"floor_strike": 2.5, "yes_sub_title": "Alexander Bublik -2.5 games",
                 "yes_bid_dollars": "0.44", "yes_ask_dollars": "0.45",
                 "no_bid_dollars": "0.55", "no_ask_dollars": "0.56"},
            ],
        }
        return {
            f"KXATPMATCH-{code}": self._two_way("Alexander Bublik", "Alex Molcan"),
            f"KXATPSETWINNER-{code}-1": self._two_way("Alexander Bublik", "Alex Molcan"),
            f"KXATPSETWINNER-{code}-2": self._two_way("Alexander Bublik", "Alex Molcan"),
            f"KXATPGTOTAL-{code}": total,
            f"KXATPGSPREAD-{code}": spread,
        }

    def test_builds_every_recognised_category_with_shared_keys(self):
        cats = KalshiClient()._tennis_categories_for("KXATPMATCH", "26JUL23BUBMOL", self._by_ticker())
        self.assertEqual(
            [c.align_key for c in cats],
            ["match_winner", "set1_winner", "set2_winner", "match_total_games", "match_games_handicap"],
        )

    def test_set_winner_number_is_read_from_the_ticker_suffix(self):
        cats = KalshiClient()._tennis_categories_for("KXATPMATCH", "26JUL23BUBMOL", self._by_ticker())
        set_labels = {c.align_key: c.label for c in cats if c.align_key.startswith("set")}
        self.assertEqual(set_labels, {"set1_winner": "1st Set Winner", "set2_winner": "2nd Set Winner"})

    def test_spread_ladder_outcomes_carry_complementary_handicap_labels(self):
        cats = KalshiClient()._tennis_categories_for("KXATPMATCH", "26JUL23BUBMOL", self._by_ticker())
        spread = next(c for c in cats if c.align_key == "match_games_handicap")
        self.assertEqual(
            [o.label for o in spread.lines[0].outcomes],
            ["Alexander Bublik -2.5", "Alex Molcan +2.5"],
        )

    def test_missing_sibling_series_just_drops_its_category(self):
        by_ticker = {"KXATPMATCH-26JUL23BUBMOL": self._two_way("Alexander Bublik", "Alex Molcan")}
        cats = KalshiClient()._tennis_categories_for("KXATPMATCH", "26JUL23BUBMOL", by_ticker)
        self.assertEqual([c.align_key for c in cats], ["match_winner"])

    def test_wta_has_no_game_ladders_only_set_winners(self):
        code = "26JUL23BADUDV"
        by_ticker = {
            f"KXWTAMATCH-{code}": self._two_way("Paula Badosa", "Panna Udvardy"),
            f"KXWTASETWINNER-{code}-1": self._two_way("Paula Badosa", "Panna Udvardy"),
            f"KXWTASETWINNER-{code}-2": self._two_way("Paula Badosa", "Panna Udvardy"),
        }
        cats = KalshiClient()._tennis_categories_for("KXWTAMATCH", code, by_ticker)
        self.assertEqual([c.align_key for c in cats], ["match_winner", "set1_winner", "set2_winner"])


class TestBuildLine(unittest.TestCase):
    def test_narrow_spread_shows_midpoint_with_bracketed_bid_at_offer(self):
        markets = [
            {"yes_sub_title": "A", "yes_bid_dollars": "0.659", "yes_ask_dollars": "0.66"},
            {"yes_sub_title": "B", "yes_bid_dollars": "0.34", "yes_ask_dollars": "0.341"},
        ]
        line = KalshiClient._build_line(markets)
        displays = [o.display for o in line.outcomes]
        self.assertEqual(displays[0], "1.52 (1.52@1.52)")
        self.assertEqual(displays[1], "2.94 (2.94@2.93)")

    def test_wide_spread_falls_back_to_bid_at_offer_with_no_headline_price(self):
        markets = [
            {"yes_sub_title": "A", "yes_bid_dollars": "0.29", "yes_ask_dollars": "0.58"},
            {"yes_sub_title": "B", "yes_bid_dollars": "0.42", "yes_ask_dollars": "0.71"},
        ]
        line = KalshiClient._build_line(markets)
        displays = [o.display for o in line.outcomes]
        self.assertEqual(displays, ["3.45@1.72", "2.38@1.41"])

    def test_missing_price_field_is_skipped_not_fatal(self):
        markets = [
            {"yes_sub_title": "A", "yes_bid_dollars": "0.5", "yes_ask_dollars": "0.51"},
            {"yes_sub_title": "B"},
        ]
        line = KalshiClient._build_line(markets)
        self.assertEqual(len(line.outcomes), 1)
        self.assertEqual(line.outcomes[0].label, "A")

    def test_all_missing_prices_returns_none(self):
        markets = [{"yes_sub_title": "A"}, {"yes_sub_title": "B"}]
        self.assertIsNone(KalshiClient._build_line(markets))


if __name__ == "__main__":
    unittest.main()

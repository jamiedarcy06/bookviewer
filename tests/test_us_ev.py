"""NBA/NFL team identity, team-sport matching and the +EV engine."""
import unittest
from datetime import datetime, timedelta, timezone

from bookviewer import us_teams
from bookviewer.ev import _source_probs, confident, find_ev
from bookviewer.matching import match_events_only, match_key
from bookviewer.models import NormalizedEvent
from bookviewer.props import PropLine, PropOutcome


class TestResolve(unittest.TestCase):
    def test_book_spellings(self):
        cases = {
            "Los Angeles C": "LAC", "Los Angeles L": "LAL", "LA Clippers": "LAC",
            "Clippers": "LAC", "Los Angeles Lakers": "LAL", "New York": "NYK",
            "Brooklyn": "BKN", "Philadelphia 76ers": "PHI", "76ers": "PHI", "Sixers": "PHI",
            "Portland Trail Blazers": "POR", "Trail Blazers": "POR", "Golden State": "GSW",
            "Detroit": "DET", "Oklahoma City": "OKC", "San Antonio": "SAS",
        }
        for name, code in cases.items():
            self.assertEqual(us_teams.resolve("nba", name), code, name)

    def test_nfl_same_city_never_guessed(self):
        self.assertIsNone(us_teams.resolve("nfl", "New York"))
        self.assertIsNone(us_teams.resolve("nfl", "Los Angeles"))
        self.assertEqual(us_teams.resolve("nfl", "New York G"), "NYG")
        self.assertEqual(us_teams.resolve("nfl", "New York J"), "NYJ")
        self.assertEqual(us_teams.resolve("nfl", "Los Angeles R"), "LAR")
        self.assertEqual(us_teams.resolve("nfl", "Los Angeles C"), "LAC")
        self.assertEqual(us_teams.resolve("nfl", "San Francisco 49ers"), "SF")

    def test_two_nicknames_refused(self):
        self.assertIsNone(us_teams.resolve("nba", "Lakers Clippers"))


def _ev(bookie, a, b, start, eid=None, sport="nba", oa=2.0, ob=2.0):
    return NormalizedEvent(bookie=bookie, event_id=eid or f"{bookie}-{a}", sport=sport, competition="X",
                           start_time=start, side_a=a, side_b=b, odds_a=oa, odds_b=ob)


class TestTeamMatching(unittest.TestCase):
    T = datetime(2026, 11, 5, 3, 0, tzinfo=timezone.utc)

    def test_same_city_teams_do_not_merge(self):
        groups = match_events_only({
            "kalshi": [_ev("kalshi", "Los Angeles L", "Sacramento", self.T, "k1"),
                       _ev("kalshi", "Los Angeles C", "Miami", self.T, "k2")],
            "tab": [_ev("tab", "Sacramento Kings", "Los Angeles Lakers", self.T, "t1"),
                    _ev("tab", "Miami Heat", "LA Clippers", self.T, "t2")],
        })
        pairs = sorted(sorted(e.event_id for e in g.events.values()) for g in groups)
        self.assertEqual(pairs, [["k1", "t1"], ["k2", "t2"]])

    def test_back_to_back_series_kept_apart(self):
        groups = match_events_only({
            "a": [_ev("a", "Bucks", "Hornets", self.T, "a1"), _ev("a", "Bucks", "Hornets", self.T + timedelta(days=1), "a2")],
            "b": [_ev("b", "Milwaukee Bucks", "Charlotte Hornets", self.T, "b1"),
                  _ev("b", "Milwaukee Bucks", "Charlotte Hornets", self.T + timedelta(days=1), "b2")],
        })
        pairs = sorted(sorted(e.event_id for e in g.events.values()) for g in groups)
        self.assertEqual(pairs, [["a1", "b1"], ["a2", "b2"]])

    def test_unresolved_never_matches(self):
        groups = match_events_only({
            "a": [_ev("a", "New York", "Dallas", self.T, sport="nfl")],
            "b": [_ev("b", "New York Giants", "Dallas Cowboys", self.T, sport="nfl")],
        })
        self.assertTrue(all(len(g.events) == 1 for g in groups))

    def test_key_is_canonical(self):
        self.assertEqual(match_key(_ev("a", "LA Clippers", "Heat", self.T)),
                         match_key(_ev("b", "Miami", "Los Angeles C", self.T)))


def _line(*pairs):
    return [PropLine(outcomes=[PropOutcome(label=l, price=p, executable_price=x) for l, p, x in pairs])]


class TestEv(unittest.TestCase):
    def test_soft_book_beats_pinnacle_fair(self):
        lines = {
            "nba_line": {
                "pinnacle": _line(("Detroit Pistons -1.5", 1.95, None), ("Philadelphia 76ers +1.5", 1.95, None)),
                "sportsbet": _line(("Detroit Pistons -1.5", 2.10, None), ("Philadelphia 76ers +1.5", 1.75, None)),
                # Different spelling, same team -> must cluster with sportsbet's row.
                "tab": _line(("Pistons -1.5", 1.90, None), ("76ers +1.5", 1.90, None)),
            }
        }
        rows = find_ev(lines, ["pinnacle", "sportsbet", "tab"], "nba", min_ev=0.0)
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual((r.bookie, r.outcome), ("sportsbet", "Detroit Pistons -1.5"))
        self.assertAlmostEqual(r.fair_prob, 0.5)
        self.assertAlmostEqual(r.ev, 0.05)
        self.assertEqual(r.other_prices.get("tab"), 1.90)

    def test_opposite_line_never_paired(self):
        # Only "-1.5" vs "+2.5" -- not complementary -> no pair -> no EV.
        lines = {"nba_line": {
            "pinnacle": _line(("Detroit Pistons -1.5", 1.95, None), ("Philadelphia 76ers +2.5", 1.95, None)),
            "sportsbet": _line(("Detroit Pistons -1.5", 3.0, None), ("Philadelphia 76ers +1.5", 1.3, None)),
        }}
        self.assertEqual(find_ev(lines, ["pinnacle", "sportsbet"], "nba"), [])

    def test_whole_lines_skipped(self):
        lines = {"nba_line": {
            "pinnacle": _line(("Detroit Pistons -2.0", 1.95, None), ("Philadelphia 76ers +2.0", 1.95, None)),
            "tab": _line(("Detroit Pistons -2.0", 2.5, None), ("Philadelphia 76ers +2.0", 1.5, None)),
        }}
        self.assertEqual(find_ev(lines, ["pinnacle", "tab"], "nba"), [])

    def test_wide_exchange_ignored_and_single_exchange_not_confident(self):
        wide = _source_probs({"kalshi": (2.0, 1.6)}, {"kalshi": (2.0, 1.6)})
        self.assertIsNone(wide)
        tight = _source_probs({"kalshi": (2.0, 1.96)}, {"kalshi": (2.0, 1.96)})
        self.assertEqual(tight.sources, ("kalshi",))
        self.assertFalse(confident(tight.sources))
        self.assertTrue(confident(("pinnacle",)))

    def test_betfair_commission_netted(self):
        lines = {"match_winner": {
            "pinnacle": _line(("Detroit Pistons", 1.95, None), ("Philadelphia 76ers", 1.95, None)),
            "betfair": _line(("Detroit Pistons", 2.06, 2.04), ("Philadelphia 76ers", 1.96, 1.94)),
        }}
        rows = find_ev(lines, ["pinnacle", "betfair"], "nba", min_ev=-1)
        det = next(r for r in rows if r.outcome.startswith("Detroit"))
        self.assertAlmostEqual(det.net_price, 1 + 1.04 * 0.94)
        self.assertLess(det.ev, 0)  # 2.04 minus 6% commission is not +EV at 50%

    def test_stale_outlier_rejected(self):
        lines = {"match_winner": {
            "pinnacle": _line(("Detroit Pistons", 1.5, None), ("Philadelphia 76ers", 2.7, None)),
            "tab": _line(("Detroit Pistons", 1.2, None), ("Philadelphia 76ers", 6.0, None)),
        }}
        self.assertEqual(find_ev(lines, ["pinnacle", "tab"], "nba"), [])


class TestPredictfunFair(unittest.TestCase):
    """ev.py's fair is predictfun's fair.blend_fair (see the module docstring)."""

    def test_pinnacle_power_devig_and_margin_weight(self):
        from bookviewer import devig
        fair = _source_probs({"pinnacle": (1.5, None)}, {"pinnacle": (2.6, None)})
        pa, _ = devig.devig([1 / 1.5, 1 / 2.6], "power")
        self.assertAlmostEqual(fair.prob_a, pa)
        pin = fair.inputs[0]
        self.assertAlmostEqual(pin.weight_a, 1 / (1 / 1.5 + 1 / 2.6 - 1))

    def test_fast_pair_devig_matches_power(self):
        from bookviewer import devig
        from bookviewer.ev import _devig_pair
        for a, b in ((0.52, 0.52), (0.9, 0.15), (0.05, 0.97), (0.6, 0.45), (0.3, 0.6), (0.5, 0.49)):
            got = _devig_pair.__wrapped__(a, b)
            want = devig.devig([a, b], "power")
            self.assertAlmostEqual(got[0], want[0], places=8)
            self.assertAlmostEqual(got[1], want[1], places=8)

    def test_inverse_spread_blend_with_pinnacle(self):
        # Kalshi 1c wide at 0.60 (weight 100) vs Pinnacle 4% margin at 0.50
        # (weight 25): leg = (100*.60 + 25*.50) / 125 = 0.58.
        k_a, k_b = (1 / 0.60, 1 / 0.605), (1 / 0.40, 1 / 0.405)
        fair = _source_probs({"pinnacle": (1.0 / 0.52, None), "kalshi": k_a},
                             {"pinnacle": (1.0 / 0.52, None), "kalshi": k_b})
        self.assertAlmostEqual(fair.raw_a, 0.58)
        self.assertAlmostEqual(fair.prob_a, 0.58)

    def test_predictfun_carries_no_weight(self):
        q = (2.0, 1.98)
        self.assertIsNone(_source_probs({"predictfun": q}, {"predictfun": q}))

    def test_ask_only_leg_is_not_a_zero_spread(self):
        self.assertIsNone(_source_probs({"kalshi": (2.0, 2.0)}, {"kalshi": (2.0, 2.0)}))

    def test_venue_cross_blanks_the_fair(self):
        # Kalshi bids 0.60 for leg A, Polymarket offers it at 0.52: 8c cross.
        a = {"kalshi": (1 / 0.605, 1 / 0.61), "polymarket": (1 / 0.515, 1 / 0.52), "pinnacle": (1.9, None)}
        b = {"kalshi": (1 / 0.395, 1 / 0.40), "polymarket": (1 / 0.485, 1 / 0.49), "pinnacle": (1.9, None)}
        self.assertIsNone(_source_probs(a, b))

    def test_fourcodds_self_crossed_left_out(self):
        self.assertIsNone(_source_probs({"fourcodds": (2.1, 2.1)}, {"fourcodds": (2.1, 2.1)}))

    def test_explain_lists_sources_and_books(self):
        lines = {"nba_line": {
            "pinnacle": _line(("Detroit Pistons -1.5", 1.95, None), ("Philadelphia 76ers +1.5", 1.95, None)),
            "sportsbet": _line(("Detroit Pistons -1.5", 2.10, None), ("Philadelphia 76ers +1.5", 1.75, None)),
            "tab": _line(("Pistons -1.5", 1.90, None), ("76ers +1.5", 1.90, None)),
        }}
        row = find_ev(lines, ["pinnacle", "sportsbet", "tab"], "nba", min_ev=0.0)[0]
        info = row.explain()
        self.assertEqual(info["opposite"], "Philadelphia 76ers +1.5")
        self.assertAlmostEqual(info["fair_prob"], 0.5)
        self.assertEqual([s["bookie"] for s in info["sources"]], ["pinnacle"])
        self.assertAlmostEqual(info["sources"][0]["share"], 1.0)
        books = {b["bookie"]: b for b in info["books"]}
        self.assertEqual(set(books), {"pinnacle", "sportsbet", "tab"})
        self.assertAlmostEqual(books["sportsbet"]["ev"], 0.05)
        self.assertAlmostEqual(books["sportsbet"]["opp_price"], 1.75)
        self.assertAlmostEqual(books["tab"]["hold"], 2 / 1.9 - 1, places=4)
        self.assertEqual(info["books"][0]["bookie"], "sportsbet")  # best price first


class TestDetailSheetEvMode(unittest.TestCase):
    """US detail sheets show +EV in the Arb column (render.build_detail)."""

    def _detail(self, sport):
        from bookviewer.web.render import build_detail
        lines = {"nba_line": {
            "pinnacle": _line(("Detroit Pistons -1.5", 1.95, None), ("Philadelphia 76ers +1.5", 1.95, None)),
            "sportsbet": _line(("Detroit Pistons -1.5", 2.10, None), ("Philadelphia 76ers +1.5", 1.75, None)),
        }}
        detail, _, _ = build_detail(lines, {"nba_line": "Line"}, ["pinnacle", "sportsbet"], False, sport=sport)
        return detail

    def test_ev_row_and_header(self):
        detail = self._detail("nba")
        self.assertEqual(detail["mode"], "ev")
        self.assertEqual(detail["arb_header"], "+EV [1]")
        rows = {r["label"]: r for s in detail["sections"] for r in s["rows"]}
        det = rows["Detroit Pistons -1.5"]
        self.assertAlmostEqual(det["ev"], 0.05)
        self.assertTrue(det["ev_text"].startswith("+5.0% "))
        self.assertEqual(det["fair_text"], "2.00")
        self.assertIn("ev-leg", det["cells"][1]["cls"])
        self.assertFalse(det["arb"])
        self.assertEqual(rows["Philadelphia 76ers +1.5"]["ev_text"], "")

    def test_non_us_sport_keeps_arbs(self):
        from bookviewer.web.render import build_detail
        lines = {"match_winner": {"tab": _line(("A", 2.1, None), ("B", 2.1, None))}}
        detail, _, _ = build_detail(lines, {}, ["tab"], False, sport="tennis")
        self.assertEqual(detail["mode"], "arb")
        self.assertTrue(detail["arb_header"].startswith("Arb ["))


class TestBetfairScorerUnderFromLay(unittest.TestCase):
    def test_lay_side_becomes_under(self):
        from bookviewer.bookies.betfair import _footy_tryscorer_lines
        market = {"runners": [{"selectionId": 1, "runnerName": "Bhayshul Tuten"},
                              {"selectionId": 2, "runnerName": "Ameer Abdullah"}]}
        book = {"runners": [
            {"selectionId": 1, "ex": {"availableToBack": [{"price": 2.08, "size": 29.75}],
                                      "availableToLay": [{"price": 2.8, "size": 38.71}]}},
            # Caught live: back offered, nobody laying -> no Under to quote.
            {"selectionId": 2, "ex": {"availableToBack": [{"price": 6.2, "size": 6.17}]}},
        ]}
        tuten, abdullah = _footy_tryscorer_lines(market, book)
        over, under = tuten.outcomes
        self.assertEqual((over.label, under.label), ("Bhayshul Tuten Over 0.5", "Bhayshul Tuten Under 0.5"))
        self.assertAlmostEqual(under.executable_price, 2.8 / 1.8)
        self.assertAlmostEqual(under.available_size, 38.71 * 1.8)
        # Mids complement: the No side is the Yes side mirrored.
        self.assertAlmostEqual(1 / over.price + 1 / under.price, 1.0)
        self.assertEqual([o.label for o in abdullah.outcomes], ["Ameer Abdullah Over 0.5"])


if __name__ == "__main__":
    unittest.main()


class TestLookalikeMarketsStayNamespaced(unittest.TestCase):
    def test_prefix_rules_reject_non_two_way(self):
        from bookviewer.props import (crownbet_nba_align_key, crownbet_nfl_align_key,
                                      tradiebet_nba_align_key, tradiebet_nfl_align_key)
        for fn in (crownbet_nba_align_key, crownbet_nfl_align_key, tradiebet_nba_align_key, tradiebet_nfl_align_key):
            for name in ("Total Points Bands", "Total Points 3-Way",
                         "Point Spread 3-Way", "handicap 3-way", "Total Points Over/Under Odd/Even"):
                self.assertIn("_only:", fn(name), (fn.__name__, name))
            # CrownBet's full-game odd/even has its own verified key now -- it
            # must reach THAT key, never the Over/Under total it shares a prefix
            # with.
            key = fn("total points odd/even")
            self.assertTrue(key.endswith("_only:total points odd/even") or key.endswith("_total_odd_even"), (fn.__name__, key))
        self.assertEqual(crownbet_nba_align_key("handicap +1.5"), "nba_line")
        self.assertEqual(crownbet_nfl_align_key("total points 44.5"), "nfl_total_points")
        self.assertEqual(tradiebet_nba_align_key("Point Spread +1.5"), "nba_line")


class TestKalshiStartTime(unittest.TestCase):
    def test_occurrence_is_end_time(self):
        from bookviewer.bookies.kalshi import KalshiClient
        mk = lambda side: {"market_type": "binary", "yes_sub_title": side, "occurrence_datetime": "2026-11-05T03:00:00Z",
                           "yes_bid_dollars": "0.50", "yes_ask_dollars": "0.52"}
        ev = KalshiClient._to_normalized({"event_ticker": "KXNBAGAME-26NOV04PHIDET", "mutually_exclusive": True,
                                          "markets": [mk("Philadelphia"), mk("Detroit")]}, sport="nba")
        self.assertEqual(ev.start_time, datetime(2026, 11, 5, 0, 0, tzinfo=timezone.utc))


class TestDepthAndKelly(unittest.TestCase):
    def test_share_sized_depth_is_shares_times_ask(self):
        from bookviewer.ev import depth_stake
        # 200 shares at ask 0.40 (odds 2.5) = $80 stakeable.
        self.assertAlmostEqual(depth_stake("novig", 200.0, 2.5), 80.0)
        self.assertAlmostEqual(depth_stake("betfair", 200.0, 2.5), 200.0)
        self.assertIsNone(depth_stake("sportsbet", None, 2.5))

    def test_kelly(self):
        from bookviewer.ev import kelly_fraction
        # p=0.55 at 2.0: f = (1.1-1)/1 = 0.10.
        self.assertAlmostEqual(kelly_fraction(2.0, 0.55), 0.10)
        self.assertIsNone(kelly_fraction(2.0, 0.45))

    def test_ladder_stops_at_first_minus_ev_level(self):
        from bookviewer.ev import ladder_depth
        d = ladder_depth([(0.40, 100.0), (0.44, 50.0), (0.50, 100.0)], "novig", 0.47)
        self.assertEqual(d["top"], 40.0)
        self.assertAlmostEqual(d["plus_ev"], 40.0 + 22.0)
        self.assertEqual(len(d["levels"]), 3)


class TestKalshiDepth(unittest.TestCase):
    def test_ladder_sides_carry_their_ask_size(self):
        from bookviewer.bookies.kalshi import _ladder_line
        m = {"yes_bid_dollars": "0.25", "yes_ask_dollars": "0.26", "no_bid_dollars": "0.74",
             "no_ask_dollars": "0.75", "yes_ask_size_fp": "8.00", "yes_bid_size_fp": "2.00"}
        over, under = _ladder_line(m, "Max Strus Over 14.5", "Max Strus Under 14.5").outcomes
        self.assertEqual(over.available_size, 8.0)   # Yes ask
        self.assertEqual(under.available_size, 2.0)  # No ask = 1 - Yes bid
        m["yes_bid_size_fp"] = "0.00"
        self.assertIsNone(_ladder_line(m, "a", "b").outcomes[1].available_size)

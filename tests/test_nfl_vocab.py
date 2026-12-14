"""NFL (American football) vocabulary and matching -- pure logic, no network.

Covers the per-bookie NFL align_key functions (the whole-game two-way markets a
human hand-verified live 2026-07-26 -- match_winner / nfl_line / nfl_total_points
-- plus the conservative namespacing of everything else), the NFL team-name
aliases, and cross-bookie fixture matching for NFL (including the same-city pairs
that must never be conflated). See docs/*_nfl.txt for the live market shapes.
"""
import unittest

from bookviewer.models import NormalizedEvent
from bookviewer.matching import match_events
from bookviewer.bookies.polymarket import PolymarketClient
from bookviewer.bookies.tradiebet import (
    _nfl_money_line_market,
    _straight_price,
    _to_normalized as _tradiebet_to_normalized,
)
from bookviewer.text_normalize import names_match
from bookviewer.props import (
    is_verified_market,
    label_for,
    betfair_nfl_align_key,
    betr_nfl_align_key,
    betright_nfl_align_key,
    crownbet_nfl_align_key,
    kalshi_nfl_align_key,
    ladbrokes_nfl_align_key,
    palmerbet_nfl_align_key,
    picklebet_nfl_align_key,
    pinnacle_nfl_align_key,
    playup_nfl_align_key,
    pointsbet_nfl_align_key,
    polymarket_nfl_align_key,
    sportsbet_nfl_align_key,
    tab_nfl_align_key,
    tabtouch_nfl_align_key,
    tradiebet_nfl_align_key,
    unibet_nfl_align_key,
)


class TestNflAlignKeysCore(unittest.TestCase):
    """Every bookie's NFL align function maps its live-verified moneyline,
    point spread and total to the three shared keys."""

    def test_each_bookie_maps_the_three_core_markets(self):
        # (align_fn, moneyline_input, line_input, total_input)
        cases = [
            (sportsbet_nfl_align_key, "Match Betting", "Handicap Betting", "Total Match Points"),
            (sportsbet_nfl_align_key, "Match Betting", "Handicap", "Total Points"),
            (tab_nfl_align_key, "Head To Head", "Line", "Total Points Over/Under"),
            (ladbrokes_nfl_align_key, "Head To Head", "Line", "Total"),
            (pointsbet_nfl_align_key, "Moneyline", "Point Spread", "Total"),
            (betr_nfl_align_key, "Win Match Including Overtime", "Handicap Betting", "Total Points Over/Under"),
            (playup_nfl_align_key, "Head To Head", "Line", "Total Points Over/Under"),
            (playup_nfl_align_key, "Head To Head", "Alternate Line", "Alternate Total Points Over/Under"),
            (tradiebet_nfl_align_key, "Money Line (Including Overtime)", "Point Spread (Including Overtime) -3.5", "Total Points Over/Under (Including Overtime) +44.5"),
            (palmerbet_nfl_align_key, "Match Result", "Line", "Total Score"),
            (crownbet_nfl_align_key, "Match Winner", "Handicap 4.5", "Total Points 44.5"),
            (picklebet_nfl_align_key, None, "HANDICAP_INC_OT", "TOTAL_INC_OT"),
            (unibet_nfl_align_key, "Moneyline - Including Overtime", "Point Spread - Including Overtime", "Total Points - Including Overtime"),
            (tabtouch_nfl_align_key, "Moneyline - Including Overtime", "Point Spread - Including Overtime", "Total Points - Including Overtime"),
        ]
        for align_fn, ml, line, total in cases:
            if ml is not None:
                with self.subTest(fn=align_fn.__name__, market=ml):
                    self.assertEqual(align_fn(ml), "match_winner")
            with self.subTest(fn=align_fn.__name__, market=line):
                self.assertEqual(align_fn(line), "nfl_line")
            with self.subTest(fn=align_fn.__name__, market=total):
                self.assertEqual(align_fn(total), "nfl_total_points")

    def test_betright_moneyline_and_spread(self):
        # BetRight total isn't open yet -> only moneyline + spread verified.
        self.assertEqual(betright_nfl_align_key("Win Match Including Overtime"), "match_winner")
        self.assertEqual(betright_nfl_align_key("Point Spread"), "nfl_line")

    def test_betfair_market_type_codes(self):
        self.assertEqual(betfair_nfl_align_key("MATCH_ODDS"), "match_winner")
        self.assertEqual(betfair_nfl_align_key("HANDICAP"), "nfl_line")
        self.assertEqual(betfair_nfl_align_key("COMBINED_TOTAL"), "nfl_total_points")

    def test_pinnacle_period_units(self):
        self.assertEqual(pinnacle_nfl_align_key("Regular", "moneyline", 0), "match_winner")
        self.assertEqual(pinnacle_nfl_align_key("Regular", "spread", 0), "nfl_line")
        self.assertEqual(pinnacle_nfl_align_key("Regular", "total", 0), "nfl_total_points")

    def test_kalshi_moneyline_only(self):
        self.assertEqual(kalshi_nfl_align_key("KXNFLGAME"), "match_winner")

    def test_polymarket_maps_all_three(self):
        # The rollout read "moneyline only" off an offseason board that had no
        # per-game markets at all. In season each game carries the same three
        # sportsMarketType values MLB does -- verified live 2026-08-07.
        self.assertEqual(polymarket_nfl_align_key("moneyline"), "match_winner")
        self.assertEqual(polymarket_nfl_align_key("spreads"), "nfl_line")
        self.assertEqual(polymarket_nfl_align_key("totals"), "nfl_total_points")

    def test_crownbet_moneyline_is_the_live_spelling(self):
        # "win match inc overtime" is what CrownBet's NFL board actually uses
        # (live 2026-08-07); the rollout's footy-spelling guesses are kept as
        # harmless never-firing arms.
        self.assertEqual(crownbet_nfl_align_key("win match inc overtime"), "match_winner")
        self.assertEqual(crownbet_nfl_align_key("Win Match Inc Overtime"), "match_winner")


class TestNflAlignKeysNamespacing(unittest.TestCase):
    """Anything that isn't a verified clean two-way stays namespaced -- most
    importantly a 3-way handicap/total carrying a Tie/push leg, which must never
    reach nfl_line/nfl_total_points (it would fabricate an arb against the clean
    2-way)."""

    def test_three_way_tie_markets_stay_namespaced(self):
        self.assertTrue(sportsbet_nfl_align_key("Handicap Betting (Inc. Tie)").startswith("sportsbet_only:"))
        self.assertTrue(playup_nfl_align_key("Handicap 3-Way").startswith("playup_only:"))
        self.assertTrue(playup_nfl_align_key("Total Points 3-Way").startswith("playup_only:"))
        # CrownBet's 2-way handicap guard: a 3-way "handicap X-way" keeps "way".
        self.assertTrue(crownbet_nfl_align_key("Handicap 3-Way 4.5").startswith("crownbet_only:"))

    def test_margin_and_scorer_markets_stay_namespaced(self):
        self.assertTrue(sportsbet_nfl_align_key("Big Win Little Win").startswith("sportsbet_only:"))
        self.assertTrue(ladbrokes_nfl_align_key("Winning Margin 1-13").startswith("ladbrokes_only:"))

    def test_prefixed_lookalikes_not_swallowed(self):
        # tradiebet anchors on prefixes so scoped siblings stay namespaced.
        self.assertTrue(tradiebet_nfl_align_key("1st Half Money Line").startswith("tradiebet_only:"))
        self.assertTrue(tradiebet_nfl_align_key("Total Points Odd/Even").startswith("tradiebet_only:"))
        # kalshi's spread/total ladders are live-verified in season (2026-11-03).
        self.assertEqual(kalshi_nfl_align_key("KXNFLSPREAD"), "nfl_line")
        self.assertEqual(kalshi_nfl_align_key("KXNFLTOTAL"), "nfl_total_points")
        self.assertTrue(kalshi_nfl_align_key("KXNFLTEAMTOTAL").startswith("kalshi_only:"))
        # Polymarket's real types are the PLURAL "spreads"/"totals"; a singular
        # near-miss must not be swallowed into the canonical key.
        self.assertTrue(polymarket_nfl_align_key("spread").startswith("polymarket_only:"))
        self.assertTrue(polymarket_nfl_align_key("total").startswith("polymarket_only:"))


class TestNflVerifiedAndLabels(unittest.TestCase):
    def test_core_keys_are_arb_verified(self):
        for key in ("match_winner", "nfl_line", "nfl_total_points"):
            self.assertTrue(is_verified_market(key), key)

    def test_namespaced_keys_never_verified(self):
        for key in ("sportsbet_only:Big Win Little Win", "playup_only:Handicap 3-Way"):
            self.assertFalse(is_verified_market(key), key)

    def test_labels_exist(self):
        self.assertEqual(label_for("nfl_line", fallback="x"), "Line")
        self.assertEqual(label_for("nfl_total_points", fallback="x"), "Total Points")


class TestNflTeamNameMatching(unittest.TestCase):
    """The dangerous NFL classes: the two multi-team cities (LA Rams/Chargers,
    NY Giants/Jets) must never be conflated, while a bookie's abbreviated city
    ("LA Rams") must still match another's full name ("Los Angeles Rams")."""

    def test_abbreviated_cities_match_full_names(self):
        for short, full in [
            ("LA Rams", "Los Angeles Rams"),
            ("LA Chargers", "Los Angeles Chargers"),
            ("NY Giants", "New York Giants"),
            ("NY Jets", "New York Jets"),
        ]:
            with self.subTest(pair=(short, full)):
                self.assertTrue(names_match(short, full))

    def test_bare_city_matches_full_name(self):
        for short, full in [
            ("New England", "New England Patriots"),
            ("San Francisco", "San Francisco 49ers"),
            ("Tampa Bay", "Tampa Bay Buccaneers"),
            ("Green Bay", "Green Bay Packers"),
            ("Kansas City", "Kansas City Chiefs"),
            ("Seattle", "Seattle Seahawks"),
        ]:
            with self.subTest(pair=(short, full)):
                self.assertTrue(names_match(short, full))

    def test_same_city_teams_never_conflated(self):
        for a, b in [
            ("Los Angeles Rams", "Los Angeles Chargers"),
            ("LA Rams", "LA Chargers"),
            ("Los Angeles Rams", "LA Chargers"),
            ("New York Giants", "New York Jets"),
            ("NY Giants", "NY Jets"),
            ("New York Giants", "NY Jets"),
        ]:
            with self.subTest(pair=(a, b)):
                self.assertFalse(names_match(a, b))

    def test_different_teams_never_conflated(self):
        for a, b in [
            ("Kansas City Chiefs", "Kansas City Royals"),   # NFL vs MLB same city
            ("Los Angeles Rams", "Las Vegas Raiders"),
            ("New England Patriots", "Seattle Seahawks"),
        ]:
            with self.subTest(pair=(a, b)):
                self.assertFalse(names_match(a, b))


def _nfl_event(bookie, side_a, side_b, hours=0):
    from datetime import datetime, timedelta, timezone
    return NormalizedEvent(
        bookie=bookie, event_id=f"{bookie}-{side_a}-{side_b}", sport="nfl",
        competition="NFL",
        start_time=datetime(2026, 9, 13, 17, 0, tzinfo=timezone.utc) + timedelta(hours=hours),
        side_a=side_a, side_b=side_b, odds_a=1.9, odds_b=1.9,
    )


class TestNflCrossBookieMatching(unittest.TestCase):
    def test_reversed_order_and_abbreviations_match(self):
        # sportsbet full names, listed order home/away; tab abbreviations, reversed.
        sb = [
            _nfl_event("sportsbet", "Dallas Cowboys", "New York Giants"),
            _nfl_event("sportsbet", "Arizona Cardinals", "Los Angeles Chargers"),
        ]
        tab = [
            _nfl_event("tab", "NY Giants", "Dallas"),                 # reversed + abbrev
            _nfl_event("tab", "LA Chargers", "Arizona"),              # reversed + abbrev
        ]
        matched, ambiguous = match_events({"sportsbet": sb, "tab": tab})
        both = [m for m in matched if len(m.events) == 2]
        self.assertEqual(len(both), 2)
        self.assertEqual(sum(len(v) for v in ambiguous.values()), 0)

    def test_two_la_games_same_slate_do_not_cross(self):
        # Rams game and Chargers game both present -- must stay two rows.
        sb = [
            _nfl_event("sportsbet", "Los Angeles Rams", "Seattle Seahawks"),
            _nfl_event("sportsbet", "Los Angeles Chargers", "Denver Broncos"),
        ]
        pin = [
            _nfl_event("pinnacle", "Seattle Seahawks", "LA Rams"),
            _nfl_event("pinnacle", "Denver Broncos", "LA Chargers"),
        ]
        matched, ambiguous = match_events({"sportsbet": sb, "pinnacle": pin})
        both = [m for m in matched if len(m.events) == 2]
        self.assertEqual(len(both), 2)
        # Each merged group's two events must be the SAME fixture (share the LA team).
        for m in both:
            teams = {e.side_a for e in m.events.values()} | {e.side_b for e in m.events.values()}
            self.assertFalse(
                any("Rams" in t for t in teams) and any("Chargers" in t for t in teams),
                f"Rams and Chargers merged into one row: {teams}",
            )


class TestPolymarketNflLadderLabels(unittest.TestCase):
    """Every rung of Polymarket's NFL spread ladder must stay its OWN row.

    Polymarket labels every spread outcome with the bare team alias
    ("Seahawks"/"Patriots") and carries the handicap only in the market's own
    `line` field. nfl_line's membership in polymarket.py::_HANDICAP_ALIGN_KEYS
    is what appends that line to the label. Without it all four rungs of a
    ladder render identical labels, collapse into one row, and cluster a -1.5
    leg against another bookie's -6.5 -- a fabricated arb across two different
    lines. This pins that membership.
    """

    def _line(self, align_key, line):
        return PolymarketClient._build_line(
            {
                "outcomes": '["Seahawks", "Patriots"]',
                "line": line,
                "conditionId": "0xabc",
                "clobTokenIds": '["1", "2"]',
            },
            align_key,
            best_bid=0.50,
            best_ask=0.52,
            spread=0.02,
        )

    def test_spread_rungs_get_distinct_signed_labels(self):
        labels = [
            [o.label for o in self._line("nfl_line", line).outcomes]
            for line in (-1.5, -3.5, -6.5)
        ]
        self.assertEqual(
            labels,
            [
                ["Seahawks -1.5", "Patriots +1.5"],
                ["Seahawks -3.5", "Patriots +3.5"],
                ["Seahawks -6.5", "Patriots +6.5"],
            ],
        )
        # No two rungs may share a label -- that's the collapse this guards.
        flat = [label for rung in labels for label in rung]
        self.assertEqual(len(flat), len(set(flat)))

    def test_totals_carry_their_line_without_handicap_membership(self):
        line = PolymarketClient._build_line(
            {"outcomes": '["Over", "Under"]', "line": 44.5, "clobTokenIds": '["1", "2"]'},
            "nfl_total_points",
            best_bid=0.50,
            best_ask=0.52,
            spread=0.02,
        )
        self.assertEqual([o.label for o in line.outcomes], ["Over 44.5", "Under 44.5"])


class TestTradiebetNflBoardMoneyline(unittest.TestCase):
    """Tradiebet serves no quick-markets board feed for american-football, so
    the NFL grid moneyline is read from the per-match /markets payload. NFL's
    headline "Match Winner" there is priced SAME-GAME-MULTI only -- not a
    backable standalone price -- so it must never be picked up; the backable
    one is the "straight" "Money Line (Including Overtime)".
    """

    def _payload(self):
        return {
            "Markets": [
                {   # SGM-only headline market -- must be ignored
                    "Description": "Match Winner",
                    "MarketTypes": ["same-game-multi"],
                    "Status": "Open",
                    "Outcomes": [
                        {"Name": "Seattle Seahawks", "Prices": [{"MarketType": "same-game-multi", "WinPrice": 1.11}]},
                        {"Name": "New England Patriots", "Prices": [{"MarketType": "same-game-multi", "WinPrice": 9.99}]},
                    ],
                },
                {
                    "Description": "Money Line (Including Overtime)",
                    "MarketTypes": ["straight"],
                    "Status": "Open",
                    "IsLive": False,
                    "Outcomes": [
                        {"Name": "Seattle Seahawks", "Prices": [{"MarketType": "straight", "WinPrice": 1.45}]},
                        {"Name": "New England Patriots", "Prices": [{"MarketType": "straight", "WinPrice": 2.62}]},
                    ],
                },
            ]
        }

    def test_picks_the_straight_moneyline_not_the_sgm_headline(self):
        market = _nfl_money_line_market(self._payload())
        self.assertIsNotNone(market)
        prices = {o["Name"]: _straight_price(o) for o in market["Outcomes"]}
        self.assertEqual(prices, {"Seattle Seahawks": 1.45, "New England Patriots": 2.62})

    def test_sgm_only_payload_yields_no_moneyline(self):
        payload = {"Markets": [self._payload()["Markets"][0]]}
        self.assertIsNone(_nfl_money_line_market(payload))

    def test_normalizes_into_a_priced_nfl_event(self):
        event = {
            "EventKey": "13906257",
            "EventType": "american-football",
            "EventSubType": "nfl",
            "MasterEventKey": "174528-1447270",
            "Name": "Seattle Seahawks v New England Patriots",
            "StartTime": "1788999600000",  # epoch millis in a string, as tradiebet quotes it
            "Competitors": [{"Name": "Seattle Seahawks"}, {"Name": "New England Patriots"}],
        }
        normalized = _tradiebet_to_normalized(
            event, "2026/2027 NFL - Week 1", _nfl_money_line_market(self._payload()), sport="nfl"
        )
        self.assertEqual(normalized.sport, "nfl")
        self.assertEqual((normalized.odds_a, normalized.odds_b), (1.45, 2.62))


if __name__ == "__main__":
    unittest.main()

"""Regression tests for crownbet_align_key and the parts of
bookies/crownbet.py that have to be right before any of its prices can be
trusted: the string-odds parse, the moneyline build (positional odds, doubles
'&' -> '/'), and the market -> category build (display_flag / trading-status
gating, ladder rungs).

Every string and payload shape below is real, taken from a live sweep of
CrownBet's whole tennis board (92 open fixtures) over its Apollo GraphQL
endpoint -- see docs/crownbet.txt.
"""
import unittest
from datetime import datetime, timezone

from bookviewer.bookies.crownbet import (
    CrownbetClient,
    _build_categories,
    _parse_odds,
    _to_normalized,
)
from bookviewer.props import crownbet_align_key


def _sel(name: str, odds: str | None, status: str = "trading") -> dict:
    return {"id": name, "name": name, "odds": odds, "status": status}


def _market(name: str, selections: list[dict], display_flag: bool = True, status: str = "Open") -> dict:
    return {
        "id": name,
        "event_id": "e1",
        "name": name,
        "status": status,
        "display_flag": display_flag,
        "selections": selections,
    }


# Carle v Kalinina, 34 Palermo Ladies Open -- the shape every event has.
_EVENT = {
    "id": "abc-123",
    "name": "Maria Lourdes Carle vs Anhelina Kalinina",
    "status": "prematch",
    "start_date": "2026-07-22T16:30:00Z",
    "markets": [
        _market("head to head", [_sel("Carle, Maria Lourdes", "4.80"), _sel("Kalinina, Anhelina", "1.19")]),
    ],
}


class TestCrownbetAlignKey(unittest.TestCase):
    def test_match_level_markets(self):
        self.assertEqual(crownbet_align_key("head to head"), "match_winner")
        self.assertEqual(crownbet_align_key("match correct score"), "match_set_betting")

    def test_each_ladder_rung_shares_one_key(self):
        """CrownBet spells the line into the market name, so a whole ladder
        arrives as several markets that must all land on the same key."""
        self.assertEqual(crownbet_align_key("set handicap -1.5"), "match_set_handicap")
        self.assertEqual(crownbet_align_key("set handicap +2.5"), "match_set_handicap")
        self.assertEqual(crownbet_align_key("match handicap games 2way -2.5"), "match_games_handicap")
        self.assertEqual(crownbet_align_key("match handicap games 2way -5.5"), "match_games_handicap")
        self.assertEqual(crownbet_align_key("Match Total Games 2way 23.5"), "match_total_games")
        self.assertEqual(crownbet_align_key("Match Total Games 2way 19.5"), "match_total_games")

    def test_set_scoped_markets(self):
        self.assertEqual(crownbet_align_key("set 1 winner"), "set1_winner")
        self.assertEqual(crownbet_align_key("set 2 winner"), "set2_winner")
        self.assertEqual(crownbet_align_key("set 1 total games 2way 8.5"), "set1_total_games")
        self.assertEqual(crownbet_align_key("set 2 total games 2way 10.5"), "set2_total_games")

    def test_set_scoped_checked_before_match_level(self):
        """"set 1 total games ..." must not be swallowed by the whole-match
        "match total games" rule, and "set handicap" (no set number, the
        whole-match sets handicap) must not be mistaken for a set-scoped one."""
        self.assertEqual(crownbet_align_key("set 1 total games 2way 8.5"), "set1_total_games")
        self.assertEqual(crownbet_align_key("set handicap -1.5"), "match_set_handicap")

    def test_odd_even_never_joins_the_total_games_ladder(self):
        """Shares the "match total games" wording with the Over/Under ladder
        while being a different proposition -- offered on 33 of the fixtures in
        the sweep, so this collision is the common case, not an edge one."""
        self.assertEqual(
            crownbet_align_key("match total games odd/even"),
            "crownbet_only:match total games odd/even",
        )

    def test_unobserved_set_market_stays_unaligned(self):
        """A per-set handicap/correct-score was never seen on the board, so it
        renders unpaired rather than being guessed into the shared vocabulary."""
        self.assertEqual(
            crownbet_align_key("set 1 handicap -1.5"), "crownbet_only:set 1 handicap -1.5"
        )
        self.assertEqual(
            crownbet_align_key("player games won 2way 8.5"),
            "crownbet_only:player games won 2way 8.5",
        )


class TestParseOdds(unittest.TestCase):
    def test_string_decimal_odds(self):
        self.assertEqual(_parse_odds("4.80"), 4.80)
        self.assertEqual(_parse_odds("1.19"), 1.19)

    def test_non_backable_values_are_none(self):
        for raw in (None, "", "0", "1.0", "1.00", "abc"):
            self.assertIsNone(_parse_odds(raw))


class TestToNormalized(unittest.TestCase):
    def test_reads_head_to_head_positionally(self):
        """Selection order matches the event-name order (verified live), so
        selection[0] is side_a."""
        event = _to_normalized(_EVENT, "34 Palermo Ladies Open")
        self.assertEqual(event.side_a, "Maria Lourdes Carle")
        self.assertEqual(event.side_b, "Anhelina Kalinina")
        self.assertEqual(event.odds_a, 4.80)
        self.assertEqual(event.odds_b, 1.19)
        self.assertEqual(event.start_time, datetime(2026, 7, 22, 16, 30, tzinfo=timezone.utc))
        self.assertFalse(event.is_live)

    def test_doubles_ampersand_becomes_slash(self):
        """CrownBet joins a doubles pair with ' & ' in the event name, but the
        rest of the app splits doubles on '/'."""
        event = _to_normalized(
            {
                "id": "d1",
                "name": "Dalila Jakupovic & Nika Radisic vs Lara Salden & Yvonne Cavalle-Reimers",
                "status": "prematch",
                "start_date": "2026-07-22T08:05:00Z",
                "markets": [
                    _market(
                        "head to head",
                        [_sel("Jakupovic, Dalila/Radisic, Nika", "1.57"),
                         _sel("Cavalle-Reimers, Yvonne/Salden, Lara", "2.25")],
                    )
                ],
            },
            "Hamburg European Open Women Doubles",
        )
        self.assertEqual(event.side_a, "Dalila Jakupovic / Nika Radisic")
        self.assertEqual(event.side_b, "Lara Salden / Yvonne Cavalle-Reimers")
        self.assertEqual((event.odds_a, event.odds_b), (1.57, 2.25))

    def test_suspended_selection_leaves_odds_blank(self):
        event = _to_normalized(
            {
                **_EVENT,
                "markets": [
                    _market(
                        "head to head",
                        [_sel("Carle, Maria Lourdes", "4.80", status="suspended"),
                         _sel("Kalinina, Anhelina", "1.19")],
                    )
                ],
            },
            "34 Palermo Ladies Open",
        )
        self.assertIsNone(event.odds_a)
        self.assertEqual(event.odds_b, 1.19)

    def test_fixture_with_no_head_to_head_still_listed(self):
        event = _to_normalized(
            {**_EVENT, "markets": []}, "34 Palermo Ladies Open"
        )
        self.assertIsNotNone(event)
        self.assertIsNone(event.odds_a)
        self.assertIsNone(event.odds_b)

    def test_name_without_vs_is_skipped(self):
        self.assertIsNone(
            _to_normalized({**_EVENT, "name": "Some Outright Market"}, "Futures")
        )

    def test_live_status(self):
        event = _to_normalized({**_EVENT, "status": "inplay"}, "34 Palermo Ladies Open")
        self.assertTrue(event.is_live)


class TestBuildCategories(unittest.TestCase):
    def _by_key(self, markets):
        return {c.align_key: c for c in _build_categories(markets)}

    def test_string_odds_parsed_and_labels_passed_through(self):
        cats = self._by_key([
            _market("head to head", [_sel("Carle, Maria Lourdes", "4.80"), _sel("Kalinina, Anhelina", "1.19")]),
        ])
        outcomes = cats["match_winner"].lines[0].outcomes
        self.assertEqual([(o.label, o.price) for o in outcomes],
                         [("Carle, Maria Lourdes", 4.80), ("Kalinina, Anhelina", 1.19)])

    def test_hidden_market_is_dropped(self):
        cats = self._by_key([
            _market("head to head", [_sel("Carle, Maria Lourdes", "4.80"), _sel("Kalinina, Anhelina", "1.19")],
                    display_flag=False),
        ])
        self.assertEqual(cats, {})

    def test_non_trading_selection_dropped(self):
        cats = self._by_key([
            _market("head to head",
                    [_sel("Carle, Maria Lourdes", "4.80", status="suspended"),
                     _sel("Kalinina, Anhelina", "1.19")]),
        ])
        self.assertEqual([o.label for o in cats["match_winner"].lines[0].outcomes], ["Kalinina, Anhelina"])

    def test_each_ladder_rung_is_its_own_line(self):
        """One PropLine claims its legs are a mutually exclusive, exhaustive
        market. CrownBet hands each rung over as its own market, so the claim
        holds rung by rung with no splitting needed."""
        cats = self._by_key([
            _market("Match Total Games 2way 19.5", [_sel("Over +19.5", "1.95"), _sel("Under +19.5", "1.85")]),
            _market("Match Total Games 2way 23.5", [_sel("Over +23.5", "1.90"), _sel("Under +23.5", "1.90")]),
        ])
        lines = cats["match_total_games"].lines
        self.assertEqual([[o.label for o in line.outcomes] for line in lines],
                         [["Over +19.5", "Under +19.5"], ["Over +23.5", "Under +23.5"]])

    def test_unmapped_market_keeps_its_own_label(self):
        cats = self._by_key([
            _market("match total games odd/even", [_sel("Even", "1.90"), _sel("Odd", "1.90")]),
        ])
        category = cats["crownbet_only:match total games odd/even"]
        self.assertEqual(category.label, "match total games odd/even")


class TestFetchMatchProps(unittest.TestCase):
    def test_uses_cached_competition_and_builds_categories(self):
        client = CrownbetClient()
        client._event_competition["abc-123"] = "comp-1"
        client._events_for_competitions = lambda cids: [_EVENT] if cids == ["comp-1"] else []
        cats = {c.align_key: c for c in client.fetch_match_props("abc-123")}
        self.assertEqual(list(cats), ["match_winner"])


if __name__ == "__main__":
    unittest.main()

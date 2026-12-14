"""Regression tests for palmerbet_align_key plus bookies/palmerbet.py's
payload-shaping helpers: _to_normalized (a board match -> moneyline
NormalizedEvent), _bulk_props (the scanner's inline board markets) and the
per-market outcome shaping (line re-attachment for bare Over/Under totals).

Every string below is a real value captured live off fixture.palmerbet.online
on 2026-07-22 (see docs/palmerbet.txt) -- the whole-board sweep behind the
market vocabulary, and the "Quentin Halys v Valentin Vacherot" (ATP Kitzbuhel)
and "Yi Zhou v Luka Pavlovic" fixtures behind the detail shapes.
"""
import unittest

from bookviewer.bookies.palmerbet import (
    PalmerbetClient,
    _bulk_props,
    _detail_outcome,
    _list_outcome,
    _outcome_label,
    _to_normalized,
)
from bookviewer.models import NormalizedEvent
from bookviewer.props import (
    build_outcome_rows,
    is_verified_market,
    palmerbet_align_key,
)


class TestPalmerbetAlignKey(unittest.TestCase):
    def test_match_level_markets(self):
        self.assertEqual(palmerbet_align_key("Match Result"), "match_winner")
        self.assertEqual(palmerbet_align_key("Set Betting"), "match_set_betting")
        self.assertEqual(palmerbet_align_key("Games Handicap"), "match_games_handicap")
        self.assertEqual(palmerbet_align_key("Total Games"), "match_total_games")
        self.assertEqual(palmerbet_align_key("Set Handicap +1.5"), "match_set_handicap")
        self.assertEqual(palmerbet_align_key("Set Handicap -1.5"), "match_set_handicap")
        self.assertEqual(palmerbet_align_key("Total Sets Over/Under +2.5"), "match_total_sets")

    def test_set_scoped_markets_read_the_ordinal_word(self):
        self.assertEqual(palmerbet_align_key("First Set Winner"), "set1_winner")
        self.assertEqual(palmerbet_align_key("Second Set Winner"), "set2_winner")
        self.assertEqual(
            palmerbet_align_key("First Set Total Games Over/Under +9.5"), "set1_total_games"
        )
        self.assertEqual(
            palmerbet_align_key("Second Set Total Games Over/Under +8.5"), "set2_total_games"
        )
        self.assertEqual(palmerbet_align_key("First Set Correct Score"), "set1_correct_score")
        self.assertEqual(palmerbet_align_key("Second Set Correct Score"), "set2_correct_score")

    def test_ordinal_parser_covers_best_of_five(self):
        """No best-of-5 fixture was on the board at capture time (all Bo3), but
        the parser must cover Third..Fifth for the Grand Slam case."""
        self.assertEqual(palmerbet_align_key("Third Set Winner"), "set3_winner")
        self.assertEqual(palmerbet_align_key("Fifth Set Winner"), "set5_winner")

    def test_total_games_odd_or_even_stays_namespaced(self):
        """Shares the "Total Games" words with the whole-match total but is a
        different proposition -- must be tested before the bare prefix so it
        can't be mislabelled as match_total_games."""
        self.assertEqual(
            palmerbet_align_key("Total Games Odd Or Even"),
            "palmerbet_only:Total Games Odd Or Even",
        )

    def test_unmapped_set_market_falls_through_to_namespaced(self):
        """A set-prefixed remainder that isn't a mapped market must NOT be forced
        into a set{n}_ key -- it namespaces and renders unpaired."""
        self.assertEqual(
            palmerbet_align_key("First Set Score Double Chance"),
            "palmerbet_only:First Set Score Double Chance",
        )

    def test_score_after_games_uses_digit_ordinal(self):
        """Unlike every other Palmerbet set market (word ordinal, "First Set
        Winner"), the score-after checkpoints spell the set as a DIGIT ordinal
        ("1st Set Score after 6 games", outcomes "Zhou, Y 4-2"), so they need
        their own regex and would miss the word-based one. Aligns across bookies
        with Ladbrokes/Sportsbet/PlayUp; set + checkpoint both in the key."""
        self.assertEqual(palmerbet_align_key("1st Set Score after 6 games"), "set1_score_after_6")
        self.assertEqual(palmerbet_align_key("1st Set Score after 2 games"), "set1_score_after_2")
        self.assertEqual(palmerbet_align_key("2nd Set Score after 4 games"), "set2_score_after_4")

    def test_arb_gating_of_the_mapped_keys(self):
        """The clean two-way / laddered markets are arb-verified; the scoreline
        ones align for display only."""
        for key in (
            "match_winner",
            "match_set_handicap",
            "match_total_sets",
            "match_games_handicap",
            "match_total_games",
            "set1_winner",
            "set1_total_games",
        ):
            self.assertTrue(is_verified_market(key), key)
        for key in ("match_set_betting", "set1_correct_score", "set2_correct_score", "set1_score_after_6"):
            self.assertFalse(is_verified_market(key), key)


class TestOutcomeLabel(unittest.TestCase):
    def test_bare_over_under_gets_the_market_line_reattached(self):
        """Total Sets / per-set Total Games quote a bare "Over"/"Under" with the
        line only on the market -- re-attached so the outcome clusters."""
        self.assertEqual(_outcome_label("Over", 2.5), "Over 2.5")
        self.assertEqual(_outcome_label("Under", 9.5), "Under 9.5")

    def test_already_self_describing_label_passes_through(self):
        """Games/Set handicap and the whole-match Total Games already spell the
        line into the outcome -- left untouched."""
        self.assertEqual(_outcome_label("Yi Zhou -2.5", 2.5), "Yi Zhou -2.5")
        self.assertEqual(_outcome_label("Over 22.5", 22.5), "Over 22.5")
        self.assertEqual(_outcome_label("Zhou, Y -1.50", -1.5), "Zhou, Y -1.50")

    def test_detail_outcome_reads_price_snapshot_current(self):
        raw = {"title": "Over", "status": "Active", "prices": [{"name": "Fixed", "priceSnapshot": {"opening": 0.0, "top": 0.0, "current": 1.78}}]}
        outcome = _detail_outcome(raw, 9.5)
        self.assertEqual((outcome.label, outcome.price), ("Over 9.5", 1.78))

    def test_list_outcome_reads_flat_price(self):
        raw = {"outcomeId": "x", "title": "Radu David Turcanu -7.5", "price": 1.94, "type": "Home"}
        outcome = _list_outcome(raw, 7.5)
        self.assertEqual((outcome.label, outcome.price), ("Radu David Turcanu -7.5", 1.94))

    def test_suspended_price_drops_the_outcome(self):
        """A price of 0/None/<=1.0 is suspended, not real odds."""
        self.assertIsNone(_detail_outcome({"title": "Over", "prices": [{"priceSnapshot": {"current": 0.0}}]}, 9.5))
        self.assertIsNone(_list_outcome({"title": "Over 22.5", "price": 1.0}, None))


def _team(title: str, price):
    win = None if price is None else {"marketId": "m", "outcomeId": "o", "price": price, "title": "Match Result", "type": "Win"}
    return {"competitorId": "c", "title": title, "win": win}


class TestToNormalized(unittest.TestCase):
    def _match(self, **overrides) -> dict:
        match = {
            "eventId": "e7a010d3-fb9d-4d80-9d5f-33fc966cbda3",
            "sportType": "Tennis",
            "startTime": "2026-07-22T06:30:00Z",
            "status": "NotStarted",
            "homeTeam": _team("Yi Zhou", 1.65),
            "awayTeam": _team("Luka Pavlovic", 2.16),
            "paths": [
                {"id": "s", "title": "Sports", "isEventGroup": False, "sportType": "Unknown"},
                {"id": "t", "title": "Tennis", "isEventGroup": False, "sportType": "Tennis"},
                {"id": "g", "title": "ATP Kitzbuhel", "isEventGroup": True, "sportType": "Tennis"},
                {"id": "y", "title": "2026", "isEventGroup": True, "sportType": "Tennis"},
            ],
        }
        match.update(overrides)
        return match

    def test_moneyline_and_competition(self):
        event = _to_normalized(self._match())
        self.assertEqual((event.side_a, event.odds_a), ("Yi Zhou", 1.65))
        self.assertEqual((event.side_b, event.odds_b), ("Luka Pavlovic", 2.16))
        self.assertEqual(event.event_id, "e7a010d3-fb9d-4d80-9d5f-33fc966cbda3")
        # Competition is the first event-group breadcrumb; Palmerbet has no region.
        self.assertEqual(event.competition, "ATP Kitzbuhel")
        self.assertIsNone(event.region)

    def test_suspended_side_keeps_name_but_blank_price(self):
        event = _to_normalized(self._match(homeTeam=_team("Yi Zhou", None)))
        self.assertIsNone(event.odds_a)
        self.assertEqual(event.side_a, "Yi Zhou")
        self.assertEqual((event.side_b, event.odds_b), ("Luka Pavlovic", 2.16))

    def test_outright_without_home_away_pair_dropped(self):
        self.assertIsNone(_to_normalized(self._match(homeTeam=None)))


class TestBulkProps(unittest.TestCase):
    """The scanner's per-match view: moneyline + the inline additionalMarkets
    (Games Handicap, Total Games), each already outcome-and-line complete."""

    def _match(self) -> dict:
        return {
            "eventId": "e7a010d3-fb9d-4d80-9d5f-33fc966cbda3",
            "startTime": "2026-07-22T06:30:00Z",
            "homeTeam": _team("Radu David Turcanu", 1.03),
            "awayTeam": _team("Gheorghe Claudiu Schinteie", 10.1),
            "additionalMarkets": [
                {
                    "marketId": "h", "title": "Games Handicap", "type": "GamesHandicap",
                    "isHandicap": True, "handicap": 7.5,
                    "outcomes": [
                        {"outcomeId": "1", "title": "Radu David Turcanu -7.5", "price": 1.94, "type": "Home"},
                        {"outcomeId": "2", "title": "Gheorghe Claudiu Schinteie 7.5", "price": 1.8, "type": "Away"},
                    ],
                },
                {
                    "marketId": "t", "title": "Total Games", "type": "TotalGames",
                    "isHandicap": True, "handicap": 16.5,
                    "outcomes": [
                        {"outcomeId": "3", "title": "Over 16.5", "price": 1.78},
                        {"outcomeId": "4", "title": "Under 16.5", "price": 2.04},
                    ],
                },
            ],
        }

    def test_bulk_yields_moneyline_and_the_two_whole_match_ladders(self):
        props = {cat.align_key: cat for cat in _bulk_props(self._match())}
        self.assertEqual(set(props), {"match_winner", "match_games_handicap", "match_total_games"})
        winner_labels = [o.label for l in props["match_winner"].lines for o in l.outcomes]
        self.assertEqual(winner_labels, ["Radu David Turcanu", "Gheorghe Claudiu Schinteie"])


class TestCrossBookieAlignment(unittest.TestCase):
    """The point of the align keys: Palmerbet's games-handicap ladder lines up
    outcome-for-outcome with another bookie's, despite Palmerbet leaving the
    favourite side's line unsigned ("Luka Pavlovic 2.5")."""

    def test_games_handicap_ladder_pairs_by_signed_line(self):
        from bookviewer.props import PropLine, PropOutcome

        pb = [PropLine([PropOutcome("Yi Zhou -2.5", 1.97), PropOutcome("Luka Pavlovic 2.5", 1.78)])]
        other = [PropLine([PropOutcome("Yi Zhou -2.5", 2.0), PropOutcome("Luka Pavlovic +2.5", 1.75)])]
        rows = build_outcome_rows({"palmerbet": pb, "betr": other}, ["palmerbet", "betr"], "match_games_handicap")
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertIn("palmerbet", row.prices)
            self.assertIn("betr", row.prices)


class TestMatchUrl(unittest.TestCase):
    def _event(self, **overrides) -> NormalizedEvent:
        from datetime import datetime, timezone

        fields = dict(
            bookie="palmerbet",
            event_id="e7a010d3-fb9d-4d80-9d5f-33fc966cbda3",
            sport="tennis",
            competition="ITF M15 Bali",
            start_time=datetime(2026, 7, 22, 6, 30, tzinfo=timezone.utc),
            side_a="Yuttana Charoenphon",
            side_b="Yuya Hirose",
            odds_a=1.3,
            odds_b=3.32,
        )
        fields.update(overrides)
        return NormalizedEvent(**fields)

    def test_reproduces_the_supplied_url_exactly(self):
        """The confirmed shape: /sports/tennis/{competition}/{sideA-v-sideB}/{eventId},
        each slug case-preserved with non-alphanumeric runs collapsed to hyphens."""
        self.assertEqual(
            PalmerbetClient.match_url(None, self._event()),
            "https://www.palmerbet.com/sports/tennis/ITF-M15-Bali/"
            "Yuttana-Charoenphon-v-Yuya-Hirose/e7a010d3-fb9d-4d80-9d5f-33fc966cbda3",
        )

    def test_doubles_subject_stays_one_path_segment(self):
        """A doubles side carries '/' and ',' -- collapsed to hyphens so the slug
        can't spill into extra path segments and displace the eventId."""
        url = PalmerbetClient.match_url(
            None, self._event(side_a="Sarritzu, Boris/Stella, Giulio", side_b="A B/C D")
        )
        tail = url.split("/sports/tennis/")[1]
        self.assertEqual(tail.count("/"), 2)  # {competition}/{subject}/{eventId}
        self.assertTrue(tail.endswith("/e7a010d3-fb9d-4d80-9d5f-33fc966cbda3"))


if __name__ == "__main__":
    unittest.main()


class TestTruncatedBoardGuard(unittest.TestCase):
    """Caught live 2026-10-15: Palmerbet's origin intermittently answers the
    first board page with a truncated, cursor-less listing (10 of ~257), which
    reads as complete. A collapse against the last good board must be retried
    and then rejected, until it persists long enough to be a real shrink."""

    def _client(self, sizes):
        from bookviewer.bookies.palmerbet import PalmerbetClient

        client = PalmerbetClient()
        walks = iter(sizes)
        client._walk_matches = lambda sport: [{} for _ in range(next(walks))]
        return client

    def test_truncated_walk_is_retried(self):
        client = self._client([257, 10, 257])
        self.assertEqual(len(client._all_matches()), 257)
        self.assertEqual(len(client._all_matches()), 257)  # 10 -> retried -> 257

    def test_persistent_truncation_raises_then_is_accepted(self):
        client = self._client([257] + [10] * 9)
        client._all_matches()
        with self.assertRaises(RuntimeError):
            client._all_matches()
        with self.assertRaises(RuntimeError):
            client._all_matches()
        self.assertEqual(len(client._all_matches()), 10)  # third walk in a row: a real shrink

    def test_small_boards_are_never_second_guessed(self):
        client = self._client([5, 0])
        client._all_matches()
        self.assertEqual(client._all_matches(), [])

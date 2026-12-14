"""Regression tests for Betfair prop-market building: the align_key
mapping (only MATCH_ODDS is a confirmed shared vocabulary hit, see
props.py) and the catalogue+book join in _to_normalized/_build_line --
Betfair splits market metadata (listMarketCatalogue) and live prices
(listMarketBook) across two calls keyed by marketId/selectionId, unlike
every other bookie in this app which gets both in one response."""
import unittest

from bookviewer.bookies.betfair import (
    BetfairClient,
    _combined_total_lines,
    _handicap_lines,
    _number_of_sets_line,
)
from bookviewer.props import betfair_align_key


class TestBetfairAlignKey(unittest.TestCase):
    def test_match_odds(self):
        self.assertEqual(betfair_align_key("MATCH_ODDS"), "match_winner")

    def test_set_winner_takes_set_number_from_market_name(self):
        """SET_WINNER is the same marketType code for every set (like
        SET_CORRECT_SCORE) -- the set number is only in the human market
        name ("Set 2 Winner"), so it must be parsed from there to align with
        Betr's "Second Set Winner" and Sportsbet's "Set 2 Winner". Verified
        live against Kawa v Badosa (Hamburg 2026), where Betfair's "Set 1
        Winner"/"Set 2 Winner" markets were landing under a betfair_only:
        key and rendering as a separate section from the other bookies'
        "2nd Set Winner" -- the exact duplication this parse fixes."""
        self.assertEqual(betfair_align_key("SET_WINNER", "Set 1 Winner"), "set1_winner")
        self.assertEqual(betfair_align_key("SET_WINNER", "Set 2 Winner"), "set2_winner")

    def test_set_winner_without_parseable_name_stays_namespaced(self):
        self.assertEqual(betfair_align_key("SET_WINNER", "Winner"), "betfair_only:SET_WINNER")

    def test_set_correct_score_takes_set_number_from_market_name(self):
        """SET_CORRECT_SCORE is the same marketType code for every set -- the
        set number is only in the human market name ("Set 1 - Correct
        Score"), so it must be parsed from there to align with the other
        bookies' per-set scoreline markets."""
        self.assertEqual(
            betfair_align_key("SET_CORRECT_SCORE", "Set 1 - Correct Score"), "set1_correct_score"
        )
        self.assertEqual(
            betfair_align_key("SET_CORRECT_SCORE", "Set 2 - Correct Score"), "set2_correct_score"
        )

    def test_set_correct_score_without_parseable_name_stays_namespaced(self):
        self.assertEqual(
            betfair_align_key("SET_CORRECT_SCORE", "Correct Score"), "betfair_only:SET_CORRECT_SCORE"
        )

    def test_whole_match_totals_and_handicap_types_map(self):
        """The whole-match totals/handicap ladders each map to the shared
        vocabulary; betfair.py then rebuilds their outcome labels (the line
        lives on the runner, not in the name) -- see the builder tests below."""
        self.assertEqual(betfair_align_key("COMBINED_TOTAL", "Total Games"), "match_total_games")
        self.assertEqual(betfair_align_key("HANDICAP", "Handicap"), "match_games_handicap")
        self.assertEqual(betfair_align_key("NUMBER_OF_SETS", "Number of Sets"), "match_total_sets")

    def test_set_betting_maps_to_shared_scoreline_key(self):
        self.assertEqual(betfair_align_key("SET_BETTING", "Set Betting"), "match_set_betting")

    def test_unknown_type_falls_back_to_namespaced_key(self):
        self.assertEqual(
            betfair_align_key("PLAYER_A_WIN_A_SET", "Kawa To Win A Set?"),
            "betfair_only:PLAYER_A_WIN_A_SET",
        )


def _book_runner(selection_id, handicap, back, lay=None):
    """A listMarketBook runner. For the ladder markets (COMBINED_TOTAL/
    HANDICAP) the same selectionId recurs at different `handicap` values --
    that's how Betfair keys an alternate line, so the fixtures below repeat
    a selectionId on purpose."""
    ex = {"availableToBack": [{"price": back}] if back is not None else []}
    if lay is not None:
        ex["availableToLay"] = [{"price": lay}]
    return {"selectionId": selection_id, "handicap": handicap, "ex": ex}


class TestNumberOfSetsLine(unittest.TestCase):
    @staticmethod
    def _market():
        return {"runners": [{"selectionId": 1, "runnerName": "Two Sets"}, {"selectionId": 2, "runnerName": "Three Sets"}]}

    def test_translates_set_counts_to_over_under_threshold(self):
        """Betfair's "Two Sets"/"Three Sets" become "Under 2.5"/"Over 2.5"
        so the market clusters with every other bookie's match_total_sets."""
        book = {"runners": [_book_runner(1, 0.0, 1.40), _book_runner(2, 0.0, 3.05)]}
        line = _number_of_sets_line(self._market(), book)
        self.assertEqual([(o.label, o.price) for o in line.outcomes], [("Under 2.5", 1.40), ("Over 2.5", 3.05)])

    def test_non_set_count_runner_names_bail_out(self):
        """Anything that isn't a recognised "{N} Sets" phrase returns None,
        so the caller keeps the market under its own namespaced key rather
        than force a fit."""
        market = {"runners": [{"selectionId": 1, "runnerName": "Yes"}, {"selectionId": 2, "runnerName": "No"}]}
        book = {"runners": [_book_runner(1, 0.0, 1.40), _book_runner(2, 0.0, 3.05)]}
        self.assertIsNone(_number_of_sets_line(market, book))


class TestCombinedTotalLines(unittest.TestCase):
    @staticmethod
    def _market():
        return {"runners": [{"selectionId": 10, "runnerName": "Over"}, {"selectionId": 11, "runnerName": "Under"}]}

    def test_one_line_per_total_with_over_under_paired(self):
        """The Over and Under runners for a given line share the same
        `handicap` value (the line), so they group into one PropLine each,
        labelled "Over 21.5"/"Under 21.5"."""
        book = {
            "runners": [
                _book_runner(10, 21.5, 2.68),
                _book_runner(11, 21.5, 1.50),
                _book_runner(10, 22.5, 3.10),
                _book_runner(11, 22.5, 1.38),
            ]
        }
        lines = _combined_total_lines(self._market(), book)
        self.assertEqual(
            [[(o.label, o.price) for o in line.outcomes] for line in lines],
            [[("Over 21.5", 2.68), ("Under 21.5", 1.50)], [("Over 22.5", 3.10), ("Under 22.5", 1.38)]],
        )

    def test_unpriced_runner_dropped(self):
        book = {"runners": [_book_runner(10, 21.5, 2.68), _book_runner(11, 21.5, None)]}
        lines = _combined_total_lines(self._market(), book)
        self.assertEqual([(o.label, o.price) for o in lines[0].outcomes], [("Over 21.5", 2.68)])


class TestHandicapLines(unittest.TestCase):
    @staticmethod
    def _market():
        return {"runners": [{"selectionId": 20, "runnerName": "Kawa"}, {"selectionId": 21, "runnerName": "P Badosa"}]}

    def test_complementary_legs_grouped_into_one_line(self):
        """Each alternate line quotes one player at +h and the other at -h;
        those two are one MECE pair, so they land in the same PropLine even
        though they carry opposite (and differently-named) handicaps."""
        book = {
            "runners": [
                _book_runner(20, -1.5, 2.50),  # Kawa -1.5
                _book_runner(21, 1.5, 1.55),   # P Badosa +1.5  (pairs with Kawa -1.5)
                _book_runner(20, 1.5, 1.30),   # Kawa +1.5
                _book_runner(21, -1.5, 3.40),  # P Badosa -1.5  (pairs with Kawa +1.5)
            ]
        }
        lines = _handicap_lines(self._market(), book)
        grouped = [sorted((o.label, o.price) for o in line.outcomes) for line in lines]
        self.assertIn([("Kawa -1.5", 2.50), ("P Badosa +1.5", 1.55)], grouped)
        self.assertIn([("Kawa +1.5", 1.30), ("P Badosa -1.5", 3.40)], grouped)
        self.assertEqual(len(lines), 2)

    def test_abbreviated_runner_names_recovered_to_full_contestants(self):
        """Betfair's handicap runners carry a TRUNCATED given name ("Vero
        Podrez", "Domi Salkova") -- not a single-letter initial, so the shared
        token matcher can't unify it with the other bookies' "Veronika Podrez",
        and the row duplicates at every line. Recovering against the match's
        contestants collapses them back to one row. Caught live on Podrez v Suh
        Lee and Ruzic v Salkova."""
        market = {
            "runners": [
                {"selectionId": 30, "runnerName": "Vero Podrez"},
                {"selectionId": 31, "runnerName": "C Suh Lee"},
            ]
        }
        book = {"runners": [_book_runner(30, -1.5, 2.10), _book_runner(31, 1.5, 1.80)]}
        contestants = ["Veronika Podrez", "Carol Young Suh Lee"]
        lines = _handicap_lines(market, book, contestants=contestants)
        self.assertEqual(
            sorted((o.label, o.price) for o in lines[0].outcomes),
            [("Carol Young Suh Lee +1.5", 1.80), ("Veronika Podrez -1.5", 2.10)],
        )

    def test_unresolvable_name_kept_verbatim(self):
        """No contestants to match against -> labels stay exactly as Betfair
        quoted them rather than being guessed at."""
        market = {"runners": [{"selectionId": 30, "runnerName": "Vero Podrez"}]}
        book = {"runners": [_book_runner(30, -1.5, 2.10)]}
        lines = _handicap_lines(market, book, contestants=None)
        self.assertEqual(lines[0].outcomes[0].label, "Vero Podrez -1.5")


class TestToNormalized(unittest.TestCase):
    @staticmethod
    def _market():
        return {
            "marketId": "1.260178561",
            "marketName": "Match Odds",
            "event": {"id": "35839579", "name": "Pellegrino v Bueno", "openDate": "2026-07-19T11:00:00.000Z"},
            "competition": {"name": "ATP Estoril 2026"},
            "runners": [
                {"selectionId": 8979352, "runnerName": "Andrea Pellegrino"},
                {"selectionId": 21067278, "runnerName": "Gonzalo Bueno"},
            ],
        }

    @staticmethod
    def _book(status="OPEN", inplay=False):
        return {
            "marketId": "1.260178561",
            "status": status,
            "inplay": inplay,
            "runners": [
                {"selectionId": 8979352, "ex": {"availableToBack": [{"price": 1.85, "size": 100.0}]}},
                {"selectionId": 21067278, "ex": {"availableToBack": [{"price": 2.1, "size": 80.0}]}},
            ],
        }

    def test_builds_normalized_event_from_best_back_prices(self):
        normalized = BetfairClient._to_normalized(self._market(), self._book())
        self.assertEqual(normalized.side_a, "Andrea Pellegrino")
        self.assertEqual(normalized.side_b, "Gonzalo Bueno")
        self.assertEqual(normalized.competition, "ATP Estoril 2026")
        self.assertEqual(normalized.odds_a, 1.85)
        self.assertEqual(normalized.odds_b, 2.1)
        # Betfair's own back price is already executable -- no separate
        # executable_odds_a/b needed, unlike Polymarket/Kalshi.
        self.assertIsNone(normalized.executable_odds_a)
        self.assertIsNone(normalized.executable_odds_b)
        self.assertFalse(normalized.is_live)

    def test_inplay_flag_maps_to_is_live(self):
        normalized = BetfairClient._to_normalized(self._market(), self._book(inplay=True))
        self.assertTrue(normalized.is_live)

    def test_closed_market_is_rejected(self):
        self.assertIsNone(BetfairClient._to_normalized(self._market(), self._book(status="CLOSED")))

    def test_missing_runner_price_degrades_to_none_odds_not_a_rejection(self):
        """A runner with no book at all (suspended selection) still
        produces an event -- just with that side's odds as None, same
        convention as every other bookie client (see models.py) -- rather
        than throwing the whole match away."""
        book = self._book()
        book["runners"][1]["ex"] = {"availableToBack": []}
        normalized = BetfairClient._to_normalized(self._market(), book)
        self.assertIsNotNone(normalized)
        self.assertEqual(normalized.odds_a, 1.85)
        self.assertIsNone(normalized.odds_b)

    def test_non_two_runner_market_is_rejected(self):
        market = self._market()
        market["runners"].append({"selectionId": 999, "runnerName": "Extra"})
        self.assertIsNone(BetfairClient._to_normalized(market, self._book()))


class TestBuildLine(unittest.TestCase):
    def test_builds_one_outcome_per_priced_runner(self):
        market = {
            "runners": [
                {"selectionId": 1, "runnerName": "Pellegrino 2-0"},
                {"selectionId": 2, "runnerName": "Pellegrino 2-1"},
                {"selectionId": 3, "runnerName": "Bueno 2-0"},
                {"selectionId": 4, "runnerName": "Bueno 2-1"},
            ]
        }
        book = {
            "runners": [
                {"selectionId": 1, "ex": {"availableToBack": [{"price": 3.5}]}},
                {"selectionId": 2, "ex": {"availableToBack": [{"price": 5.0}]}},
                {"selectionId": 3, "ex": {"availableToBack": []}},
                {"selectionId": 4, "ex": {"availableToBack": [{"price": 8.0}]}},
            ]
        }
        line = BetfairClient._build_line(market, book)
        labels = [o.label for o in line.outcomes]
        prices = [o.price for o in line.outcomes]
        self.assertEqual(labels, ["Pellegrino 2-0", "Pellegrino 2-1", "Bueno 2-1"])
        self.assertEqual(prices, [3.5, 5.0, 8.0])

    def test_tight_spread_quotes_midpoint_with_lay_at_back_alongside(self):
        """Under the 4c threshold the exchange's book is reported the same
        way Polymarket/Kalshi's is: midpoint headline, "lay@back" alongside.
        `price` is that (untradeable) midpoint, so the executable best-back
        is carried separately for arb/best-odds logic."""
        market = {"runners": [{"selectionId": 1, "runnerName": "Andrea Pellegrino"}]}
        book = {
            "runners": [
                {
                    "selectionId": 1,
                    "ex": {
                        "availableToBack": [{"price": 2.0, "size": 100.0}],
                        "availableToLay": [{"price": 2.04, "size": 50.0}],
                    },
                }
            ]
        }
        outcome = BetfairClient._build_line(market, book).outcomes[0]
        self.assertAlmostEqual(outcome.price, 2.0198, places=4)
        self.assertEqual(outcome.executable_price, 2.0)
        self.assertEqual(outcome.display, "2.02 (2.04@2.00)")
        self.assertEqual(outcome.display_percent, "49.5% (49.0%@50.0%)")

    def test_wide_spread_quotes_the_book_alone(self):
        """4c or wider, the midpoint isn't meaningful enough to headline, so
        the cell is just "lay@back" -- again matching Polymarket/Kalshi."""
        market = {"runners": [{"selectionId": 1, "runnerName": "Andrea Pellegrino"}]}
        book = {
            "runners": [
                {
                    "selectionId": 1,
                    "ex": {
                        "availableToBack": [{"price": 2.0, "size": 100.0}],
                        "availableToLay": [{"price": 3.0, "size": 50.0}],
                    },
                }
            ]
        }
        outcome = BetfairClient._build_line(market, book).outcomes[0]
        self.assertAlmostEqual(outcome.price, 2.4, places=4)
        self.assertEqual(outcome.executable_price, 2.0)
        self.assertEqual(outcome.display, "3.00@2.00")
        self.assertEqual(outcome.display_percent, "33.3%@50.0%")

    def test_no_lay_side_leaves_display_none_for_default_formatting(self):
        """No availableToLay (empty ladder) -> no override, so the cell
        renders exactly like every other single-price bookie."""
        market = {"runners": [{"selectionId": 1, "runnerName": "Andrea Pellegrino"}]}
        book = {
            "runners": [
                {"selectionId": 1, "ex": {"availableToBack": [{"price": 2.0}], "availableToLay": []}}
            ]
        }
        outcome = BetfairClient._build_line(market, book).outcomes[0]
        self.assertEqual(outcome.price, 2.0)
        self.assertIsNone(outcome.executable_price)
        self.assertIsNone(outcome.display)
        self.assertIsNone(outcome.display_percent)

    def test_no_priced_runners_returns_none(self):
        market = {"runners": [{"selectionId": 1, "runnerName": "A"}]}
        book = {"runners": [{"selectionId": 1, "ex": {"availableToBack": []}}]}
        self.assertIsNone(BetfairClient._build_line(market, book))

    def test_correct_score_labels_recovered_to_full_contestant_names(self):
        """Betfair abbreviates one player to a single initial ("M Bouzkova")
        and the other to a two-letter stub ("Je Bouzas Maneiro") in the same
        market. Passing the match's contestants recovers both to their full
        names AND collapses the spaced "6 - 0" to "6-0", so every row
        clusters with the other bookies' "Marie Bouzkova 6-0" form."""
        market = {
            "runners": [
                {"selectionId": 1, "runnerName": "M Bouzkova 6 - 0"},
                {"selectionId": 2, "runnerName": "M Bouzkova 7 - 6"},
                {"selectionId": 3, "runnerName": "Je Bouzas Maneiro 6 - 3"},
            ]
        }
        book = {
            "runners": [
                {"selectionId": 1, "ex": {"availableToBack": [{"price": 2.0}]}},
                {"selectionId": 2, "ex": {"availableToBack": [{"price": 9.0}]}},
                {"selectionId": 3, "ex": {"availableToBack": [{"price": 8.0}]}},
            ]
        }
        contestants = ["Marie Bouzkova", "Jessica Bouzas Maneiro"]
        line = BetfairClient._build_line(market, book, contestants=contestants)
        self.assertEqual(
            [o.label for o in line.outcomes],
            ["Marie Bouzkova 6-0", "Marie Bouzkova 7-6", "Jessica Bouzas Maneiro 6-3"],
        )

    def test_correct_score_without_contestants_only_normalizes_spacing(self):
        """No contestants to match against -> still collapse the spaced dash
        (so the score parses), but leave the abbreviated name as-is rather
        than guess."""
        market = {"runners": [{"selectionId": 1, "runnerName": "Je Bouzas Maneiro 6 - 3"}]}
        book = {"runners": [{"selectionId": 1, "ex": {"availableToBack": [{"price": 8.0}]}}]}
        line = BetfairClient._build_line(market, book, contestants=[])
        self.assertEqual(line.outcomes[0].label, "Je Bouzas Maneiro 6-3")

    def test_non_correct_score_market_keeps_native_runner_names(self):
        """contestants=None (every non-correct-score market) -> runner names
        used verbatim, spacing untouched."""
        market = {"runners": [{"selectionId": 1, "runnerName": "Marie Bouzkova 2 - 0"}]}
        book = {"runners": [{"selectionId": 1, "ex": {"availableToBack": [{"price": 3.0}]}}]}
        line = BetfairClient._build_line(market, book)
        self.assertEqual(line.outcomes[0].label, "Marie Bouzkova 2 - 0")


if __name__ == "__main__":
    unittest.main()

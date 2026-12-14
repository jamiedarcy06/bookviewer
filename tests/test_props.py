"""Regression tests for build_outcome_rows -- the clustering that turns two
bookies' PropLines into one row per specific outcome. Covers cases found
during live verification (see conversation history): a signed line value
alone disambiguates a handicap's two outcomes without needing subject
matching, while a per-player total needs subject matching *in addition* to
(marker, point) because two different players can share the same line."""
import unittest

from bookviewer.props import (
    PropLine,
    PropOutcome,
    _subject_name,
    build_outcome_rows,
    category_sort_key,
    extract_point,
    label_for,
)

BOOKIES = ["pinnacle", "betr"]


def outcome(label, price):
    return PropOutcome(label=label, price=price)


class TestBuildOutcomeRows(unittest.TestCase):
    def test_moneyline_two_players_two_rows(self):
        lines_by_bookie = {
            "pinnacle": [PropLine(outcomes=[outcome("Sofia Costoulas", 2.22), outcome("Nao Hibino", 1.72)])],
            "betr": [PropLine(outcomes=[outcome("Sofia Costoulas", 2.20), outcome("Nao Hibino", 1.64)])],
        }
        rows = build_outcome_rows(lines_by_bookie, BOOKIES, "match_winner")
        self.assertEqual(len(rows), 2)
        by_label = {r.label: r.cells for r in rows}
        self.assertIn("Sofia Costoulas", by_label)
        self.assertIn("Nao Hibino", by_label)
        self.assertEqual(by_label["Sofia Costoulas"], {"pinnacle": "2.220 (45.0%)", "betr": "2.20 (45.5%)"})
        self.assertEqual(by_label["Nao Hibino"], {"pinnacle": "1.720 (58.1%)", "betr": "1.64 (61.0%)"})

    def test_handicap_signed_point_keeps_outcomes_separate(self):
        """A -1.5/+1.5 handicap must become two distinct rows, not merged
        into one just because they're "the same line"."""
        lines_by_bookie = {
            "pinnacle": [
                PropLine(outcomes=[outcome("Sofia Costoulas -1.5", 1.54), outcome("Nao Hibino +1.5", 2.61)])
            ],
            "betr": [
                PropLine(outcomes=[outcome("Sofia Costoulas -1.5", 1.47), outcome("Nao Hibino +1.5", 2.40)])
            ],
        }
        rows = build_outcome_rows(lines_by_bookie, BOOKIES, "match_set_handicap")
        self.assertEqual(len(rows), 2)
        by_label = {r.label: r.cells for r in rows}
        self.assertEqual(by_label["Sofia Costoulas -1.5"], {"pinnacle": "1.540 (64.9%)", "betr": "1.47 (68.0%)"})
        self.assertEqual(by_label["Nao Hibino +1.5"], {"pinnacle": "2.610 (38.3%)", "betr": "2.40 (41.7%)"})

    def test_sportsbet_parenthesized_point_still_aligns(self):
        """Sportsbet quotes handicap outcomes as "Daniel Merida (-3.5)" --
        every other bookie quotes a bare "Daniel Merida -3.5". extract_point
        must still pull -3.5 out from behind the paren, or this line never
        clusters with anyone else's (caught live: every Sportsbet games/set
        handicap market was landing as its own unaligned row, with every
        other bookie's cell blank, since its point parsed as None)."""
        lines_by_bookie = {
            "pinnacle": [
                PropLine(outcomes=[outcome("Daniel Merida Aguilar -3.5", 1.84), outcome("Damir Dzumhur +3.5", 2.06)])
            ],
            "betr": [
                PropLine(outcomes=[outcome("Daniel Merida (-3.5)", 1.80), outcome("Damir Dzumhur (+3.5)", 1.84)])
            ],
        }
        rows = build_outcome_rows(lines_by_bookie, BOOKIES, "match_games_handicap")
        self.assertEqual(len(rows), 2)
        by_label = {r.label: r.cells for r in rows}
        merida_row = by_label.get("Daniel Merida Aguilar -3.5") or by_label.get("Daniel Merida (-3.5)")
        self.assertIsNotNone(merida_row)
        self.assertEqual(set(merida_row.values()) - {""}, {"1.840 (54.3%)", "1.80 (55.6%)"})

    def test_one_bookie_missing_a_line_leaves_cell_blank(self):
        """No 'betr_only' special-casing -- a line only Pinnacle offers
        still gets a row, just with Betr's cell blank."""
        lines_by_bookie = {
            "pinnacle": [
                PropLine(outcomes=[outcome("Sofia Costoulas -2.5", 1.83), outcome("Nao Hibino +2.5", 2.03)])
            ],
            "betr": [],
        }
        rows = build_outcome_rows(lines_by_bookie, BOOKIES, "match_set_handicap")
        self.assertEqual(len(rows), 2)
        by_label = {r.label: r.cells for r in rows}
        self.assertEqual(by_label["Sofia Costoulas -2.5"], {"pinnacle": "1.830 (54.6%)", "betr": ""})

    def test_player_totals_different_players_same_point_not_merged(self):
        """Player Games Won: both players can have an 11.5 line -- these
        must land in different rows, not collide just because (marker,
        point) match."""
        lines_by_bookie = {
            "pinnacle": [
                PropLine(
                    outcomes=[
                        outcome("Sofia Costoulas Over 11.5", 1.62),
                        outcome("Sofia Costoulas Under 11.5", 2.34),
                    ]
                ),
                PropLine(
                    outcomes=[
                        outcome("Nao Hibino Over 11.5", 1.90),
                        outcome("Nao Hibino Under 11.5", 1.90),
                    ]
                ),
            ],
            "betr": [],
        }
        rows = build_outcome_rows(lines_by_bookie, BOOKIES, "player_games_won")
        labels = {r.label for r in rows}
        self.assertEqual(
            labels,
            {
                "Sofia Costoulas Over 11.5",
                "Sofia Costoulas Under 11.5",
                "Nao Hibino Over 11.5",
                "Nao Hibino Under 11.5",
            },
        )

    def test_player_totals_same_player_grouped_as_ladder(self):
        """One player's own Over/Under lines at different points must not
        be confused with each other."""
        lines_by_bookie = {
            "pinnacle": [
                PropLine(
                    outcomes=[
                        outcome("Sofia Costoulas Over 11.0", 1.56),
                        outcome("Sofia Costoulas Under 11.0", 2.42),
                    ]
                ),
                PropLine(
                    outcomes=[
                        outcome("Sofia Costoulas Over 11.5", 1.62),
                        outcome("Sofia Costoulas Under 11.5", 2.34),
                    ]
                ),
            ],
            "betr": [],
        }
        rows = build_outcome_rows(lines_by_bookie, BOOKIES, "player_games_won")
        self.assertEqual(len(rows), 4)
        labels = [r.label for r in rows]
        self.assertEqual(len(labels), len(set(labels)))

    def test_compound_surname_still_merges_into_one_row(self):
        """Same edge case as the match-level matcher: a fuller name on one
        bookie must still cluster with a shorter form on the other."""
        lines_by_bookie = {
            "pinnacle": [
                PropLine(
                    outcomes=[
                        outcome("Daniel Merida Aguilar -1.5", 2.05),
                        outcome("Damir Dzumhur +1.5", 1.64),
                    ]
                )
            ],
            "betr": [
                PropLine(outcomes=[outcome("Daniel Merida -1.5", 2.05), outcome("Damir Dzumhur +1.5", 1.64)])
            ],
        }
        rows = build_outcome_rows(lines_by_bookie, BOOKIES, "match_set_handicap")
        self.assertEqual(len(rows), 2)
        cells = {r.label: r.cells for r in rows}
        merida_row = next(c for label, c in cells.items() if "Merida" in label)
        self.assertEqual(merida_row, {"pinnacle": "2.050 (48.8%)", "betr": "2.05 (48.8%)"})

    def test_doubles_match_winner_merges_across_slash_spacing(self):
        """Doubles pairs are joined with '/', with or without surrounding
        spaces depending on the bookie ("R. Arribage / G. Cabral" vs
        "Arribage/Cabral") -- both forms must still cluster into one row."""
        lines_by_bookie = {
            "pinnacle": [
                PropLine(
                    outcomes=[
                        outcome("R. Arribage / G. Cabral", 1.85),
                        outcome("I. Doumbia / B. Reboul", 1.95),
                    ]
                )
            ],
            "betr": [
                PropLine(
                    outcomes=[
                        outcome("Arribage/Cabral", 1.80),
                        outcome("Doumbia/Reboul", 2.00),
                    ]
                )
            ],
        }
        rows = build_outcome_rows(lines_by_bookie, BOOKIES, "match_winner")
        self.assertEqual(len(rows), 2)
        by_label = {r.label: r.cells for r in rows}
        arribage_row = next(c for label, c in by_label.items() if "Arribage" in label)
        doumbia_row = next(c for label, c in by_label.items() if "Doumbia" in label)
        self.assertEqual(arribage_row, {"pinnacle": "1.850 (54.1%)", "betr": "1.80 (55.6%)"})
        self.assertEqual(doumbia_row, {"pinnacle": "1.950 (51.3%)", "betr": "2.00 (50.0%)"})

    def test_total_over_under_no_subject(self):
        lines_by_bookie = {
            "pinnacle": [PropLine(outcomes=[outcome("Over 20.5", 1.75), outcome("Under 20.5", 2.15)])],
            "betr": [PropLine(outcomes=[outcome("Over 20.5", 1.73), outcome("Under 20.5", 2.05)])],
        }
        rows = build_outcome_rows(lines_by_bookie, BOOKIES, "match_total_games")
        self.assertEqual(len(rows), 2)
        by_label = {r.label: r.cells for r in rows}
        self.assertEqual(by_label["Over 20.5"], {"pinnacle": "1.750 (57.1%)", "betr": "1.73 (57.8%)"})
        self.assertEqual(by_label["Under 20.5"], {"pinnacle": "2.150 (46.5%)", "betr": "2.05 (48.8%)"})

    def test_set_correct_score_clusters_by_player_and_scoreline(self):
        """Per-player scoreline outcomes ("Daniel Merida 6-4") line up across
        bookies into one row per (player, scoreline). The scoreline digits
        leak into the parsed subject/point (extract_point reads "6-4" as -4),
        but that's internally consistent: the same label on two bookies still
        lands in one row, and two different scorelines never collide."""
        lines_by_bookie = {
            "pinnacle": [
                PropLine(
                    outcomes=[
                        outcome("Daniel Merida 6-4", 5.3),
                        outcome("Daniel Merida 7-6", 9.0),
                        outcome("Damir Dzumhur 6-4", 7.0),
                    ]
                )
            ],
            "betr": [
                PropLine(
                    outcomes=[
                        outcome("Daniel Merida 6-4", 6.0),
                        outcome("Daniel Merida 7-6", 10.0),
                        outcome("Damir Dzumhur 6-4", 9.0),
                    ]
                )
            ],
        }
        rows = build_outcome_rows(lines_by_bookie, BOOKIES, "set1_correct_score")
        self.assertEqual(len(rows), 3)
        by_label = {r.label: r.cells for r in rows}
        self.assertEqual(by_label["Daniel Merida 6-4"], {"pinnacle": "5.300 (18.9%)", "betr": "6.00 (16.7%)"})
        self.assertEqual(by_label["Daniel Merida 7-6"], {"pinnacle": "9.000 (11.1%)", "betr": "10.00 (10.0%)"})
        # Same parsed point (-4) as "Daniel Merida 6-4" but a different
        # player -- must stay its own row, not collide.
        self.assertEqual(by_label["Damir Dzumhur 6-4"], {"pinnacle": "7.000 (14.3%)", "betr": "9.00 (11.1%)"})

    def test_score_after_games_clusters_player_scorelines_across_bookies(self):
        """The per-set "score after N games" checkpoint lines up its player
        scorelines ("Ayla Aksu 4-2") across bookies into one row each, the same
        way correct score does -- AND the level tie, which each book words its
        own way ("Draw 3-3" / bare "3-3" / "Tie 3-3"), collapses into one row
        too rather than three near-duplicates. Every outcome pairs cleanly."""
        lines_by_bookie = {
            "pinnacle": [  # Ladbrokes-style "Draw 3-3" wording
                PropLine(
                    outcomes=[
                        outcome("Ayla Aksu 4-2", 7.25),
                        outcome("Daria Snigur 4-2", 2.75),
                        outcome("Draw 3-3", 3.45),
                    ]
                )
            ],
            "betr": [  # Palmerbet-style bare "3-3" wording
                PropLine(
                    outcomes=[
                        outcome("Ayla Aksu 4-2", 8.00),
                        outcome("Daria Snigur 4-2", 2.75),
                        outcome("3-3", 3.50),
                    ]
                )
            ],
        }
        rows = build_outcome_rows(lines_by_bookie, BOOKIES, "set1_score_after_6")
        by_label = {r.label: r.cells for r in rows}
        self.assertEqual(by_label["Ayla Aksu 4-2"], {"pinnacle": "7.250 (13.8%)", "betr": "8.00 (12.5%)"})
        self.assertEqual(by_label["Daria Snigur 4-2"], {"pinnacle": "2.750 (36.4%)", "betr": "2.75 (36.4%)"})
        # The two tie spellings collapse into a single row (labelled from the
        # first bookie in order), carrying both books' prices -- exactly three
        # rows total, no stray single-book tie duplicates.
        self.assertEqual(len(rows), 3)
        self.assertEqual(by_label["Draw 3-3"], {"pinnacle": "3.450 (29.0%)", "betr": "3.50 (28.6%)"})
        # Never arb-flagged -- a scoreline-in-label, non-MECE-verified market.
        self.assertTrue(all(not r.arb for r in rows))

    def test_as_percentage_quotes_implied_probability(self):
        lines_by_bookie = {
            "pinnacle": [PropLine(outcomes=[outcome("Sofia Costoulas", 2.00), outcome("Nao Hibino", 4.00)])],
            "betr": [],
        }
        rows = build_outcome_rows(lines_by_bookie, BOOKIES, "match_winner", as_percentage=True)
        by_label = {r.label: r.cells for r in rows}
        self.assertEqual(by_label["Sofia Costoulas"], {"pinnacle": "50.0% (2.000)", "betr": ""})
        self.assertEqual(by_label["Nao Hibino"], {"pinnacle": "25.0% (4.000)", "betr": ""})

    def test_as_percentage_uses_display_percent_override_when_present(self):
        lines_by_bookie = {
            "pinnacle": [
                PropLine(
                    outcomes=[
                        PropOutcome(label="Sofia Costoulas", price=1.90, display="1.90", display_percent="52.6%@60.0%")
                    ]
                )
            ],
            "betr": [],
        }
        rows = build_outcome_rows(lines_by_bookie, BOOKIES, "match_winner", as_percentage=True)
        row = next(r for r in rows if r.label == "Sofia Costoulas")
        self.assertEqual(row.cells, {"pinnacle": "52.6%@60.0%", "betr": ""})
        # Decimal mode is untouched by the percent override.
        decimal_rows = build_outcome_rows(lines_by_bookie, BOOKIES, "match_winner", as_percentage=False)
        decimal_row = next(r for r in decimal_rows if r.label == "Sofia Costoulas")
        self.assertEqual(decimal_row.cells, {"pinnacle": "1.90", "betr": ""})

    def test_prices_reflect_executable_price_not_display_price(self):
        """Best-odds highlighting (web/render.py) compares on
        OutcomeRow.prices, which must use PropOutcome.executable_price when
        given -- e.g. Polymarket's headline number can be a non-tradeable
        midpoint that reads higher than what you can actually get."""
        lines_by_bookie = {
            "pinnacle": [PropLine(outcomes=[outcome("Sofia Costoulas", 1.80)])],
            "betr": [
                PropLine(
                    outcomes=[
                        PropOutcome(label="Sofia Costoulas", price=1.90, executable_price=1.70)
                    ]
                )
            ],
        }
        rows = build_outcome_rows(lines_by_bookie, BOOKIES, "match_winner")
        row = next(r for r in rows if r.label == "Sofia Costoulas")
        # Display text still shows the (non-executable) headline price...
        self.assertEqual(row.cells, {"pinnacle": "1.800 (55.6%)", "betr": "1.90 (52.6%)"})
        # ...but the comparison price is the executable one, which is lower.
        self.assertEqual(row.prices, {"pinnacle": 1.80, "betr": 1.70})


class TestExtractPoint(unittest.TestCase):
    def test_plain_trailing_point(self):
        self.assertEqual(extract_point("Daniel Merida -3.5"), -3.5)
        self.assertEqual(extract_point("Over 20.5"), 20.5)

    def test_parenthesized_point(self):
        """Sportsbet's own outcome-label format for every handicap market
        (match/set games handicap, set handicap) -- see
        test_sportsbet_parenthesized_point_still_aligns above."""
        self.assertEqual(extract_point("Daniel Merida (-3.5)"), -3.5)
        self.assertEqual(extract_point("Damir Dzumhur (+4)"), 4.0)

    def test_no_point_returns_none(self):
        self.assertIsNone(extract_point("Daniel Merida"))
        self.assertIsNone(extract_point("Handicap Draw"))


class TestScoreAfterVocabulary(unittest.TestCase):
    """The synthesised header label and ordering for the score-after family."""

    def test_label_synthesised_from_the_key(self):
        self.assertEqual(label_for("set1_score_after_6", "?"), "1st Set Score After 6 Games")
        self.assertEqual(label_for("set2_score_after_10", "?"), "2nd Set Score After 10 Games")

    def test_tie_label_collapses_to_empty_subject_only_for_real_ties(self):
        """A level tie ("Draw 3-3"/"Tie 3-3"/bare "3-3", any spacing) loses its
        subject so the three spellings cluster; anything that isn't a symmetric
        scoreline keeps its subject and can't be folded in."""
        for tie in ("Draw 3-3", "Tie 3-3", "3-3", "5 - 5", "TIE 10-10"):
            self.assertEqual(_subject_name(tie), "", tie)
        # Not ties: a decided scoreline, a named player, a handicap draw leg,
        # and TAB's set-prefixed form all keep a non-empty subject.
        self.assertNotEqual(_subject_name("Ayla Aksu 4-2"), "")
        self.assertNotEqual(_subject_name("Handicap Draw"), "")
        self.assertNotEqual(_subject_name("Set 1 3-3"), "")
        self.assertNotEqual(_subject_name("2-0"), "")  # asymmetric bare scoreline

    def test_checkpoints_sort_after_their_sets_correct_score_in_order(self):
        keys = [
            "set2_winner",
            "set1_score_after_6",
            "set1_correct_score",
            "set1_score_after_2",
            "set1_score_after_10",
        ]
        ordered = sorted(keys, key=category_sort_key)
        # set 1's correct score, then its checkpoints in numeric (not lexical)
        # order -- 2 < 6 < 10 -- then set 2's block.
        self.assertEqual(
            ordered,
            [
                "set1_correct_score",
                "set1_score_after_2",
                "set1_score_after_6",
                "set1_score_after_10",
                "set2_winner",
            ],
        )


class TestArbFlag(unittest.TestCase):
    """OutcomeRow.arb -- the per-market-sheet arb column (web/render.py).
    Legs of the same bet are identified via shared PropLine membership (see
    build_outcome_rows), not re-derived from labels, so pairing follows
    whatever each bookie itself bundled together as one market -- but only
    for the hand-verified market types in is_verified_market; every other
    market never arbs regardless of price (see
    test_unverified_market_never_arbs_even_with_arb_worthy_prices)."""

    def test_moneyline_arb_marks_both_rows(self):
        lines_by_bookie = {
            "pinnacle": [PropLine(outcomes=[outcome("Sofia Costoulas", 1.60), outcome("Nao Hibino", 2.40)])],
            "betr": [PropLine(outcomes=[outcome("Sofia Costoulas", 2.30), outcome("Nao Hibino", 1.65)])],
        }
        rows = build_outcome_rows(lines_by_bookie, BOOKIES, "match_winner")
        self.assertTrue(all(r.arb for r in rows))
        # Best price per leg: Sofia @ 2.30 (betr), Nao @ 2.40 (pinnacle) ->
        # implied total = 1/2.30 + 1/2.40 -> same edge on both legs.
        expected_edge = 1 / (1 / 2.30 + 1 / 2.40) - 1
        for row in rows:
            self.assertAlmostEqual(row.arb_edge, expected_edge)

    def test_arb_market_id_stable_across_reordered_refetch(self):
        """arb_market_id has to survive a live refetch, not just one render
        call: /api/arb_plan re-derives it a poll cycle after the sheet first
        showed it, and the same real-world market must land on the same id or
        the lookup 404s as "moved off" even though nothing priced actually
        changed (caught live: happened on every refresh). A bookie's API
        handing outcomes back in a different order between polls -- plausible
        and here simulated by reversing both bookies' outcome lists -- must
        not change the id."""
        lines_by_bookie = {
            "pinnacle": [
                PropLine(outcomes=[outcome("Sofia Costoulas -1.5", 1.90), outcome("Nao Hibino +1.5", 2.20)])
            ],
            "betr": [
                PropLine(outcomes=[outcome("Sofia Costoulas -1.5", 2.10), outcome("Nao Hibino +1.5", 1.90)])
            ],
        }
        reordered_lines_by_bookie = {
            "pinnacle": [
                PropLine(outcomes=[outcome("Nao Hibino +1.5", 2.20), outcome("Sofia Costoulas -1.5", 1.90)])
            ],
            "betr": [
                PropLine(outcomes=[outcome("Nao Hibino +1.5", 1.90), outcome("Sofia Costoulas -1.5", 2.10)])
            ],
        }
        rows = build_outcome_rows(lines_by_bookie, BOOKIES, "match_set_handicap")
        reordered_rows = build_outcome_rows(reordered_lines_by_bookie, BOOKIES, "match_set_handicap")
        ids = {r.label: r.arb_market_id for r in rows}
        reordered_ids = {r.label: r.arb_market_id for r in reordered_rows}
        self.assertTrue(all(v is not None for v in ids.values()))
        self.assertEqual(ids, reordered_ids)
        # arb_market_id round-trips through JSON to the browser and back on
        # every /api/arb_plan poll (see arb_modal.js) -- a raw 64-bit hash
        # overflows what a JS `Number` holds exactly and gets silently
        # rounded in transit, so the id the client echoes back never matches
        # what the server computes next, and every single poll 404s as
        # "moved off" (caught live: this is what actually broke it, not
        # merely reordering -- see conversation history).
        js_max_safe_integer = 2**53 - 1
        for value in ids.values():
            self.assertGreaterEqual(value, 0)
            self.assertLessEqual(value, js_max_safe_integer)

    def test_arb_tier_green_when_takeable_on_usable_books(self):
        """Two books the user can bet with, arbing cleanly and no Polymarket
        leg to charge a fee on -> green. This is the tier the detail row must
        paint, and it agrees with the Overview cell."""
        lines_by_bookie = {
            "betr": [PropLine(outcomes=[outcome("Sofia Costoulas", 2.10), outcome("Nao Hibino", 1.95)])],
            "sportsbet": [PropLine(outcomes=[outcome("Sofia Costoulas", 1.95), outcome("Nao Hibino", 2.10)])],
        }
        rows = build_outcome_rows(lines_by_bookie, ["betr", "sportsbet"], "match_winner")
        self.assertTrue(all(r.arb for r in rows))
        self.assertTrue(all(r.arb_tier == "green" for r in rows))
        self.assertTrue(all(r.arb_edge > 0 for r in rows))

    def test_arb_tier_yellow_when_polymarket_fee_erases_edge(self):
        """The reported bug: an arb that clears on usable books before
        Polymarket's taker fee but not after it must read yellow, not green --
        the row highlight was flatly green for any arb, contradicting the
        Overview cell (which correctly tiered it yellow). Best price on the Nao
        leg is Polymarket's 2.02; once the fee is netted out the two-leg book
        tips back over 100%."""
        lines_by_bookie = {
            "betr": [PropLine(outcomes=[outcome("Sofia Costoulas", 2.02), outcome("Nao Hibino", 1.80)])],
            "polymarket": [PropLine(outcomes=[outcome("Sofia Costoulas", 1.80), outcome("Nao Hibino", 2.02)])],
        }
        rows = build_outcome_rows(lines_by_bookie, ["betr", "polymarket"], "match_winner")
        self.assertTrue(all(r.arb for r in rows))
        self.assertTrue(all(r.arb_tier == "yellow" for r in rows))
        # Yellow quotes the pre-fee usable edge (positive), like the Overview.
        self.assertTrue(all(r.arb_edge > 0 for r in rows))

    def test_arb_tier_red_when_arb_needs_offshore_book(self):
        """Best price on the Nao leg is Pinnacle's 2.40, a book the user can't
        bet on; restricted to usable books the market no longer arbs -> red.
        The reported edge stays the all-books figure (same as before this
        change), so the existing moneyline-edge test is unaffected."""
        lines_by_bookie = {
            "pinnacle": [PropLine(outcomes=[outcome("Sofia Costoulas", 1.60), outcome("Nao Hibino", 2.40)])],
            "betr": [PropLine(outcomes=[outcome("Sofia Costoulas", 2.30), outcome("Nao Hibino", 1.65)])],
        }
        rows = build_outcome_rows(lines_by_bookie, BOOKIES, "match_winner")
        self.assertTrue(all(r.arb for r in rows))
        self.assertTrue(all(r.arb_tier == "red" for r in rows))

    def test_no_arb_has_no_tier(self):
        lines_by_bookie = {
            "pinnacle": [PropLine(outcomes=[outcome("Sofia Costoulas", 1.85), outcome("Nao Hibino", 1.95)])],
            "betr": [PropLine(outcomes=[outcome("Sofia Costoulas", 1.83), outcome("Nao Hibino", 1.90)])],
        }
        rows = build_outcome_rows(lines_by_bookie, BOOKIES, "match_winner")
        self.assertTrue(all(r.arb_tier is None for r in rows))

    def test_normal_book_no_arb(self):
        lines_by_bookie = {
            "pinnacle": [PropLine(outcomes=[outcome("Sofia Costoulas", 1.85), outcome("Nao Hibino", 1.95)])],
            "betr": [PropLine(outcomes=[outcome("Sofia Costoulas", 1.83), outcome("Nao Hibino", 1.90)])],
        }
        rows = build_outcome_rows(lines_by_bookie, BOOKIES, "match_winner")
        self.assertFalse(any(r.arb for r in rows))
        self.assertTrue(all(r.arb_edge is None for r in rows))

    def test_arb_uses_executable_price_not_display_price(self):
        """A bookie's headline `price` can read better than what's actually
        tradeable (Polymarket's midpoint) -- arb must be computed on
        `executable_price`, same as the best-odds highlight, not the number
        shown in the cell."""
        lines_by_bookie = {
            "pinnacle": [PropLine(outcomes=[outcome("Sofia Costoulas", 1.90), outcome("Nao Hibino", 1.90)])],
            "betr": [
                PropLine(
                    outcomes=[
                        PropOutcome(label="Sofia Costoulas", price=2.20, executable_price=1.70),
                        outcome("Nao Hibino", 1.90),
                    ]
                )
            ],
        }
        rows = build_outcome_rows(lines_by_bookie, BOOKIES, "match_winner")
        # Naively using the displayed 2.20 would read as an arb; the
        # tradeable 1.70 does not.
        self.assertFalse(any(r.arb for r in rows))

    def test_ladder_thresholds_are_independent_pairs(self):
        """One player's Over/Under at 11.0 and at 11.5 are separate bets --
        an arb at one threshold must not flag the other."""
        lines_by_bookie = {
            "pinnacle": [
                PropLine(
                    outcomes=[outcome("Sofia Costoulas Over 11.0", 1.90), outcome("Sofia Costoulas Under 11.0", 1.90)]
                ),
                PropLine(
                    outcomes=[outcome("Sofia Costoulas Over 11.5", 1.60), outcome("Sofia Costoulas Under 11.5", 2.40)]
                ),
            ],
            "betr": [
                PropLine(
                    outcomes=[outcome("Sofia Costoulas Over 11.0", 1.85), outcome("Sofia Costoulas Under 11.0", 1.95)]
                ),
                PropLine(
                    outcomes=[outcome("Sofia Costoulas Over 11.5", 2.30), outcome("Sofia Costoulas Under 11.5", 1.65)]
                ),
            ],
        }
        rows = build_outcome_rows(lines_by_bookie, BOOKIES, "player_games_won")
        by_label = {r.label: r.arb for r in rows}
        self.assertFalse(by_label["Sofia Costoulas Over 11.0"])
        self.assertFalse(by_label["Sofia Costoulas Under 11.0"])
        self.assertTrue(by_label["Sofia Costoulas Over 11.5"])
        self.assertTrue(by_label["Sofia Costoulas Under 11.5"])

    def test_single_bookie_line_no_arb(self):
        """Both legs coming from the same bookie's own book -- that
        bookie's own vig means this is never an arb in practice."""
        lines_by_bookie = {
            "pinnacle": [PropLine(outcomes=[outcome("Sofia Costoulas -2.5", 1.83), outcome("Nao Hibino +2.5", 2.03)])],
            "betr": [],
        }
        rows = build_outcome_rows(lines_by_bookie, BOOKIES, "match_set_handicap")
        self.assertFalse(any(r.arb for r in rows))

    def test_disagreeing_bookies_about_a_legs_complement_blocks_arb(self):
        """Pinnacle pairs Over 20.5 with Under 20.5 on its own line; Betr's
        line instead pairs Over 20.5 with something else entirely (e.g. a
        mis-scraped or genuinely different leg). The two bookies disagree
        about what Over 20.5's complement is, so we can't vouch that either
        pairing is truly mutually exclusive and exhaustive -- neither
        candidate market may arb, even though taken in isolation each looks
        like an ordinary two-way market with attractive prices."""
        lines_by_bookie = {
            "pinnacle": [PropLine(outcomes=[outcome("Over 20.5", 2.10), outcome("Under 20.5", 2.10)])],
            "betr": [PropLine(outcomes=[outcome("Over 20.5", 2.10), outcome("Under 19.5", 2.10)])],
        }
        rows = build_outcome_rows(lines_by_bookie, BOOKIES, "match_total_games")
        self.assertFalse(any(r.arb for r in rows))
        self.assertTrue(all(r.arb_edge is None for r in rows))

    def test_correct_score_aligns_but_never_arbs(self):
        """set{n}_correct_score is aligned across bookies for side-by-side
        comparison but deliberately NOT arb-verified (see
        props.is_verified_market): a per-set scoreline market is only a clean
        MECE set pre-match/full-book, and its scoreline-in-label parsing was
        never meant to underwrite a money signal. Even a two-leg subset
        priced as a textbook arb must not be flagged."""
        lines_by_bookie = {
            "pinnacle": [
                PropLine(outcomes=[outcome("Daniel Merida 6-4", 2.30), outcome("Damir Dzumhur 6-4", 2.40)])
            ],
            "betr": [
                PropLine(outcomes=[outcome("Daniel Merida 6-4", 2.30), outcome("Damir Dzumhur 6-4", 2.40)])
            ],
        }
        rows = build_outcome_rows(lines_by_bookie, BOOKIES, "set1_correct_score")
        self.assertFalse(any(r.arb for r in rows))
        self.assertTrue(all(r.arb_edge is None for r in rows))

    def test_unverified_market_never_arbs_even_with_arb_worthy_prices(self):
        """The exact bug this guards against: a bookie's own "unmapped
        market" fallback category (e.g. Sportsbet's "To Win Match & Both
        Players To Win A Set") produces one PropLine with one selection per
        player -- structurally identical to a moneyline to this module's
        clustering, but NOT actually a two-way, exhaustive proposition
        (there's a real chance neither selection's condition is met, e.g. a
        straight-sets win). The same prices that would correctly arb on a
        verified market type (match_winner) must never arb here, no matter
        how attractive they look."""
        lines_by_bookie = {
            "sportsbet": [PropLine(outcomes=[outcome("Sofia Costoulas", 2.30), outcome("Nao Hibino", 2.40)])],
        }
        unverified_rows = build_outcome_rows(
            lines_by_bookie, ["sportsbet"], "sportsbet_only:To Win Match & Both Players To Win A Set"
        )
        self.assertFalse(any(r.arb for r in unverified_rows))
        self.assertTrue(all(r.arb_edge is None for r in unverified_rows))

        # Same shape, same prices, but a verified market type -- this one
        # legitimately arbs, confirming the difference is the align_key
        # gate and not something else about this data.
        verified_rows = build_outcome_rows(lines_by_bookie, ["sportsbet"], "match_winner")
        self.assertTrue(all(r.arb for r in verified_rows))


def exchange_outcome(label, mid, ask):
    return PropOutcome(label=label, price=mid, executable_price=ask)


class TestFairValue(unittest.TestCase):
    """OutcomeRow.fair_price/fair_source -- the detail sheet's Fair column
    (see arb.fair_market). Gated on the same confirmed_markets clustering as
    OutcomeRow.arb, so an unverified market never gets a fair value either,
    for the same reason it never arbs (see TestArbFlag.
    test_unverified_market_never_arbs_even_with_arb_worthy_prices)."""

    def test_exchange_midpoint_used_when_spread_tight(self):
        # mid=0.60/0.40 (odds 1.6667/2.5), bid/ask 0.59/0.61 on Sofia's side
        # -> 2pp spread, under the 3pp gate -- trusted verbatim.
        lines_by_bookie = {
            "polymarket": [
                PropLine(
                    outcomes=[
                        exchange_outcome("Sofia Costoulas", 1 / 0.60, 1 / 0.61),
                        exchange_outcome("Nao Hibino", 1 / 0.40, 1 / 0.41),
                    ]
                )
            ],
        }
        rows = build_outcome_rows(lines_by_bookie, ["polymarket"], "match_winner")
        by_label = {r.label: r for r in rows}
        self.assertEqual(by_label["Sofia Costoulas"].fair_source, "exchange")
        self.assertAlmostEqual(by_label["Sofia Costoulas"].fair_price, 1 / 0.60, places=6)
        self.assertAlmostEqual(by_label["Nao Hibino"].fair_price, 1 / 0.40, places=6)

    def test_wide_spread_exchange_falls_back_to_pinnacle(self):
        # 20pp spread on Polymarket -- nowhere near liquid enough to trust.
        lines_by_bookie = {
            "polymarket": [
                PropLine(
                    outcomes=[
                        exchange_outcome("Sofia Costoulas", 1 / 0.60, 1 / 0.70),
                        exchange_outcome("Nao Hibino", 1 / 0.40, 1 / 0.30),
                    ]
                )
            ],
            "pinnacle": [PropLine(outcomes=[outcome("Sofia Costoulas", 1.80), outcome("Nao Hibino", 2.20)])],
        }
        rows = build_outcome_rows(lines_by_bookie, ["polymarket", "pinnacle"], "match_winner")
        by_label = {r.label: r for r in rows}
        self.assertTrue(all(row.fair_source == "pinnacle" for row in by_label.values()))
        implied_a, implied_b = 1 / 1.80, 1 / 2.20
        total = implied_a + implied_b
        self.assertAlmostEqual(by_label["Sofia Costoulas"].fair_price, total / implied_a, places=6)
        self.assertAlmostEqual(by_label["Nao Hibino"].fair_price, total / implied_b, places=6)

    def test_tied_tightest_spread_exchanges_average(self):
        # Polymarket and Kalshi both quote a 1pp spread (tied tightest);
        # Betfair's 5pp spread is too wide to even qualify.
        lines_by_bookie = {
            "polymarket": [
                PropLine(
                    outcomes=[
                        exchange_outcome("Sofia Costoulas", 1 / 0.60, 1 / 0.605),
                        exchange_outcome("Nao Hibino", 1 / 0.40, 1 / 0.405),
                    ]
                )
            ],
            "kalshi": [
                PropLine(
                    outcomes=[
                        exchange_outcome("Sofia Costoulas", 1 / 0.62, 1 / 0.625),
                        exchange_outcome("Nao Hibino", 1 / 0.38, 1 / 0.385),
                    ]
                )
            ],
            "betfair": [
                PropLine(
                    outcomes=[
                        exchange_outcome("Sofia Costoulas", 1 / 0.58, 1 / 0.605),
                        exchange_outcome("Nao Hibino", 1 / 0.42, 1 / 0.555),
                    ]
                )
            ],
        }
        rows = build_outcome_rows(lines_by_bookie, ["polymarket", "kalshi", "betfair"], "match_winner")
        by_label = {r.label: r for r in rows}
        self.assertTrue(all(row.fair_source == "exchange" for row in by_label.values()))
        avg_prob_a = (0.60 + 0.62) / 2
        self.assertAlmostEqual(by_label["Sofia Costoulas"].fair_price, 1 / avg_prob_a, places=6)
        self.assertAlmostEqual(by_label["Nao Hibino"].fair_price, 1 / (1 - avg_prob_a), places=6)

    def test_no_exchange_or_pinnacle_devigs_best_price_across_all_books(self):
        lines_by_bookie = {
            "sportsbet": [PropLine(outcomes=[outcome("Sofia Costoulas", 1.90), outcome("Nao Hibino", 1.90)])],
            "betr": [PropLine(outcomes=[outcome("Sofia Costoulas", 1.95), outcome("Nao Hibino", 1.85)])],
        }
        rows = build_outcome_rows(lines_by_bookie, ["sportsbet", "betr"], "match_winner")
        by_label = {r.label: r for r in rows}
        self.assertTrue(all(row.fair_source == "all_books" for row in by_label.values()))
        # Best Sofia is Betr's 1.95, best Nao is Sportsbet's 1.90.
        implied_a, implied_b = 1 / 1.95, 1 / 1.90
        total = implied_a + implied_b
        self.assertAlmostEqual(by_label["Sofia Costoulas"].fair_price, total / implied_a, places=6)
        self.assertAlmostEqual(by_label["Nao Hibino"].fair_price, total / implied_b, places=6)

    def test_missing_price_on_one_leg_leaves_the_whole_market_without_a_fair_value(self):
        """Sofia and Nao are still one bookie's own two-way bundle (so the
        market clusters as a confirmed 2-leg market at all), but Nao's own
        price has been dismissed (see build_outcome_rows' removed_cells) --
        a real "single-sided" market with nothing left to devig on that leg,
        so neither row gets a fair value."""
        lines_by_bookie = {
            "sportsbet": [PropLine(outcomes=[outcome("Sofia Costoulas", 1.90), outcome("Nao Hibino", 1.90)])],
        }
        rows = build_outcome_rows(
            lines_by_bookie, ["sportsbet"], "match_winner",
            removed_cells=frozenset({("Nao Hibino", "sportsbet")}),
        )
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row.fair_price is None for row in rows))

    def test_unverified_market_has_no_fair_value_even_with_clean_two_way_prices(self):
        """Same shape/prices as the arb guard above -- a bookie's own
        unmapped-market fallback can look exactly like a moneyline to this
        clustering, but it's never one of is_verified_market's trusted
        shapes, so it gets no fair value either."""
        lines_by_bookie = {
            "sportsbet": [PropLine(outcomes=[outcome("Sofia Costoulas", 2.30), outcome("Nao Hibino", 2.40)])],
        }
        unverified_rows = build_outcome_rows(
            lines_by_bookie, ["sportsbet"], "sportsbet_only:To Win Match & Both Players To Win A Set"
        )
        self.assertTrue(all(row.fair_price is None for row in unverified_rows))

        verified_rows = build_outcome_rows(lines_by_bookie, ["sportsbet"], "match_winner")
        self.assertTrue(all(row.fair_price is not None for row in verified_rows))


class TestSubjectClusteringGuards(unittest.TestCase):
    """The outcome clustering compares names permissively, so it needs the same
    two guards matching.py applies to fixtures. Every case here was found on
    the live board (see each docstring) and every one of them silently showed a
    price for a bet that was never offered."""

    def test_name_shared_by_both_players_does_not_merge_them(self):
        """Polymarket labels set-winner outcomes with a bare surname, and on
        "Daniel Merida Aguilar v Taro Daniel" that surname is "Daniel" -- a
        genuine subset of BOTH players. Unioning it with each in turn collapsed
        every bookie's two outcomes into a single row that showed one arbitrary
        price per bookie and dropped the other player's row entirely.

        Polymarket's two labels are left unpaired here, which is the honest
        answer: "Daniel" really could be either player, and its ambiguity also
        blocks "Aguilar" from claiming a partner that "Daniel" still contests.
        An unpaired row costs one price comparison; a wrongly paired one shows
        a price for a bet nobody offered."""
        lines_by_bookie = {
            "polymarket": [PropLine(outcomes=[outcome("Aguilar", 1.65), outcome("Daniel", 2.53)])],
            "pinnacle": [
                PropLine(outcomes=[outcome("Daniel Merida Aguilar", 1.57), outcome("Taro Daniel", 2.49)])
            ],
            "betr": [PropLine(outcomes=[outcome("Daniel Merida", 1.52), outcome("Taro Daniel", 2.40)])],
        }
        rows = build_outcome_rows(lines_by_bookie, ["polymarket", "pinnacle", "betr"], "set1_winner")
        # Every bookie's two outcomes stay two outcomes -- nothing is dropped,
        # and no row ever carries two prices from the same bookie.
        for bookie in ("polymarket", "pinnacle", "betr"):
            self.assertEqual(sum(1 for r in rows if bookie in r.prices), 2)
        # One bookie's ambiguous labels must not poison the bookies that ARE
        # unambiguous about each other: pinnacle and betr still pair up.
        pairings = sorted(sorted(r.prices) for r in rows)
        self.assertEqual(
            pairings, [["betr", "pinnacle"], ["betr", "pinnacle"], ["polymarket"], ["polymarket"]]
        )

    def test_doubles_initials_do_not_match_an_unrelated_pair(self):
        """Flattening a doubles side into one token bag lets one pair's
        initials stand in for the other pair's surnames: "Kalyanpur/
        Nedunchezhiyan" scored a perfect overlap against "S D P Dev / N K
        Sinha" (kalyanpur->K, nedunchezhiyan->N), merging both sides of the
        match into one Match Winner row."""
        lines_by_bookie = {
            "polymarket": [
                PropLine(outcomes=[outcome("Dev/Sinha", 1.96), outcome("Kalyanpur/Nedunchezhiyan", 2.04)])
            ],
            "sportsbet": [
                PropLine(
                    outcomes=[outcome("S D P Dev / N K Sinha", 1.90), outcome("A Kalyanpur / J Nedunchezhiyan", 2.10)]
                )
            ],
        }
        rows = build_outcome_rows(lines_by_bookie, ["polymarket", "sportsbet"], "match_winner")
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(set(row.prices), {"polymarket", "sportsbet"})

    def test_doubles_pair_matches_in_either_listed_order(self):
        """Set Betting outcomes carry a scoreline ("2-0"); the subject must not
        keep its leading digit, which on a doubles label attaches to whichever
        player is written last and so differs with the pair's order -- enough
        to stop TAB's "Matos/Luz 2-0" pairing with Ladbrokes' "O. Luz/R. Matos
        2-0" (caught live)."""
        lines_by_bookie = {
            "tab": [
                PropLine(outcomes=[outcome("Ho/Kittay 2-0", 3.0), outcome("Matos/Luz 2-0", 2.5)])
            ],
            "ladbrokes": [
                PropLine(outcomes=[outcome("R. Ho/B. Kittay 2-0", 3.1), outcome("O. Luz/R. Matos 2-0", 2.4)])
            ],
        }
        rows = build_outcome_rows(lines_by_bookie, ["tab", "ladbrokes"], "match_set_betting")
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(set(row.prices), {"tab", "ladbrokes"})

    def test_one_bookie_repeating_a_selection_still_pairs_across_bookies(self):
        """An alternative-line ladder re-offers the same selection on a second
        market of its own. Those repeats are one selection, not two competing
        candidates -- counting them as two made the uniqueness test refuse the
        cross-bookie pairing outright."""
        lines_by_bookie = {
            "sportsbet": [
                PropLine(outcomes=[outcome("Gonzalo Villanueva +1.5", 1.30), outcome("Ilya Ivashka -1.5", 3.40)]),
                PropLine(outcomes=[outcome("Gonzalo Villanueva +1.5", 1.32), outcome("Ilya Ivashka -1.5", 3.30)]),
            ],
            "ladbrokes": [
                PropLine(outcomes=[outcome("Gonzalo Villanueva +1.5", 1.28), outcome("Ilya Ivashka -1.5", 3.50)])
            ],
        }
        rows = build_outcome_rows(lines_by_bookie, ["sportsbet", "ladbrokes"], "match_set_handicap")
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(set(row.prices), {"sportsbet", "ladbrokes"})

    def test_one_bookies_own_truncated_name_is_not_folded_into_the_other_player(self):
        """Betfair truncates runner names, so its games-handicap ladder carries
        "Daniel Merida +0.5" and a bare "Daniel +0.5" (Taro Daniel, off the
        opposite rung) on two different lines of one category. A name match
        calls those the same person; only exact-name grouping keeps a bookie's
        own two players apart."""
        lines_by_bookie = {
            "betfair": [
                PropLine(outcomes=[outcome("Daniel Merida +0.5", 1.90), outcome("Daniel -0.5", 1.95)]),
                PropLine(outcomes=[outcome("Daniel +0.5", 2.10), outcome("Daniel Merida -0.5", 1.75)]),
            ],
        }
        rows = build_outcome_rows(lines_by_bookie, ["betfair"], "match_games_handicap")
        self.assertEqual(sum(1 for r in rows if "betfair" in r.prices), 4)

    def test_two_outcomes_of_one_line_never_share_a_row(self):
        """One PropLine is one bookie's own market: its legs are different bets
        by definition, whatever their labels look like."""
        lines_by_bookie = {
            "betfair": [PropLine(outcomes=[outcome("Daniel Merida 6-0", 34.0), outcome("Daniel 6-0", 26.0)])],
        }
        rows = build_outcome_rows(lines_by_bookie, ["betfair"], "set1_correct_score")
        self.assertEqual(len(rows), 2)


if __name__ == "__main__":
    unittest.main()

"""Cross-bookie MLB alignment tests (pure logic, no network).

This file is the MLB twin of test_footy_bookie_align.py, and fills the gap that
audit turned up: the per-bookie MLB prop tests each verify ONE book's
market->align_key mapping against its own fixtures, but nothing pinned the
load-bearing *cross-bookie* contract -- "the same shared key means the same
market on every book, so backing every leg across books is a real arb, not two
unrelated bets on one row."

Two layers, matching how the alignment actually works:

  * TestSharedKeyMapping asserts every book that carries a given MLB market maps
    it to the SAME shared key (and that the known look-alike traps -- runs-vs-
    games units, 3-way "Match Result", first-5-innings vs whole-game -- stay
    apart). This is the mapping half of the contract, consolidated the way
    test_footy_bookie_align.py does for footy.

  * TestCrossBookieClustering drives the real props.build_outcome_rows with
    multi-book synthetic lines for one game and asserts the outcomes cluster the
    way arb detection depends on: run-line legs collapse across differing team
    spellings, home/away team totals at the SAME line stay four distinct rows
    (the collapse this app fabricates arbs from if a book drops its team name),
    and a clean 2-way (nrfi) is read as one arb-eligible market across books.

Every mapping here was hand-verified live during the MLB rollout (see the
docs/*_mlb.txt notes and each bookie client's own module comments).
"""
import unittest

from bookviewer.props import (
    PropLine,
    PropOutcome,
    betfair_mlb_align_key,
    betr_align_key,
    betright_mlb_align_key,
    build_outcome_rows,
    crownbet_align_key,
    is_verified_market,
    kalshi_mlb_align_key,
    ladbrokes_align_key,
    ladbrokes_mlb_lumped_ladder,
    palmerbet_align_key,
    picklebet_align_key,
    pinnacle_align_key,
    playup_align_key,
    pointsbet_align_key,
    polymarket_mlb_align_key,
    sportsbet_align_key,
    sportsbet_mlb_player_prop,
    tab_mlb_align_key,
    tabtouch_mlb_align_key,
    tradiebet_mlb_align_key,
    unibet_mlb_align_key,
)

# A player-prop criterion Kambi (Unibet/TabTouch) ships with a long boilerplate
# suffix on every string -- kept here so the assertions below read cleanly.
_KAMBI_SUFFIX = (
    " - Including Extra Innings (Listed player must be in starting lineup"
    " for bets to stand)"
)


class TestSharedKeyMapping(unittest.TestCase):
    """The mapping half of the cross-bookie contract: every book's own name for
    a market resolves to the one shared key, and the look-alike traps don't."""

    def test_moneyline_is_match_winner_on_every_book(self):
        # The whole-game two-way winner. Each book spells it differently; all
        # must land on the single shared key the Overview head-to-head reads.
        self.assertEqual(pinnacle_align_key("Regular", "moneyline", 0), "match_winner")
        self.assertEqual(betr_align_key("Money Line"), "match_winner")
        self.assertEqual(betright_mlb_align_key("Money Line", "Money Line"), "match_winner")
        self.assertEqual(pointsbet_align_key("Moneyline OF", "Moneyline OF"), "match_winner")
        self.assertEqual(polymarket_mlb_align_key("moneyline"), "match_winner")
        self.assertEqual(betfair_mlb_align_key("MATCH_ODDS"), "match_winner")
        self.assertEqual(kalshi_mlb_align_key("KXMLBGAME"), "match_winner")
        self.assertEqual(sportsbet_align_key("Money Line"), "match_winner")
        self.assertEqual(tab_mlb_align_key("Head To Head"), "match_winner")
        self.assertEqual(ladbrokes_align_key("Head To Head"), "match_winner")
        self.assertEqual(crownbet_align_key("head to head"), "match_winner")
        self.assertEqual(palmerbet_align_key("Match Result"), "match_winner")
        self.assertEqual(playup_align_key(646, "Head To Head"), "match_winner")
        self.assertEqual(tradiebet_mlb_align_key("Money Line"), "match_winner")
        self.assertEqual(tabtouch_mlb_align_key("Moneyline"), "match_winner")
        self.assertEqual(unibet_mlb_align_key("Moneyline"), "match_winner")

    def test_run_line_is_game_run_line_on_every_book(self):
        self.assertEqual(pinnacle_align_key("Regular", "spread", 0), "game_run_line")
        self.assertEqual(betr_align_key("Run Line"), "game_run_line")
        self.assertEqual(betright_mlb_align_key("Run Line", "Run Line"), "game_run_line")
        self.assertEqual(pointsbet_align_key("Run Line", ""), "game_run_line")
        self.assertEqual(pointsbet_align_key("Alternate Run Line", ""), "game_run_line")
        self.assertEqual(polymarket_mlb_align_key("spreads"), "game_run_line")
        # Betfair quotes RUNS on the same HANDICAP code tennis uses for GAMES --
        # the separate MLB function is what keeps them from colliding.
        self.assertEqual(betfair_mlb_align_key("HANDICAP"), "game_run_line")
        self.assertEqual(kalshi_mlb_align_key("KXMLBSPREAD"), "game_run_line")
        self.assertEqual(sportsbet_align_key("Run Line"), "game_run_line")
        self.assertEqual(sportsbet_align_key("Alternate Run Lines"), "game_run_line")
        self.assertEqual(tab_mlb_align_key("Line"), "game_run_line")
        self.assertEqual(ladbrokes_align_key("Line"), "game_run_line")
        self.assertEqual(crownbet_align_key("handicap +1.5"), "game_run_line")
        self.assertEqual(palmerbet_align_key("Line"), "game_run_line")
        self.assertEqual(playup_align_key(647, "Line"), "game_run_line")
        self.assertEqual(tradiebet_mlb_align_key("Run Line +1.5"), "game_run_line")

    def test_total_runs_is_game_total_runs_on_every_book(self):
        self.assertEqual(pinnacle_align_key("Regular", "total", 0), "game_total_runs")
        self.assertEqual(betr_align_key("Total Runs Over/Under"), "game_total_runs")
        self.assertEqual(
            betright_mlb_align_key("Total Runs Over/Under", "Total Runs Over/Under"),
            "game_total_runs",
        )
        self.assertEqual(pointsbet_align_key("Total Runs OF", ""), "game_total_runs")
        self.assertEqual(polymarket_mlb_align_key("totals"), "game_total_runs")
        self.assertEqual(betfair_mlb_align_key("COMBINED_TOTAL"), "game_total_runs")
        self.assertEqual(kalshi_mlb_align_key("KXMLBTOTAL"), "game_total_runs")
        self.assertEqual(sportsbet_align_key("Total Runs"), "game_total_runs")
        self.assertEqual(tab_mlb_align_key("Total Runs Over/Under"), "game_total_runs")
        self.assertEqual(ladbrokes_align_key("Total"), "game_total_runs")
        self.assertEqual(crownbet_align_key("total runs 7.5"), "game_total_runs")
        self.assertEqual(palmerbet_align_key("Total Score"), "game_total_runs")
        self.assertEqual(playup_align_key(670, "Total Runs Over/Under"), "game_total_runs")
        self.assertEqual(
            tradiebet_mlb_align_key("Total Runs Over/Under +7.5"), "game_total_runs"
        )
        self.assertEqual(tabtouch_mlb_align_key("Total Runs"), "game_total_runs")

    def test_team_total_runs_is_shared_where_offered(self):
        # Home and away each carry the SAME key; the team is what separates them
        # (asserted for real in TestCrossBookieClustering). Books that reattach
        # the team from the event name still route both sides here.
        self.assertEqual(pinnacle_align_key("Regular", "team_total", 0), "team_total_runs")
        self.assertEqual(betr_align_key("Home Team Total Runs Over/Under"), "team_total_runs")
        self.assertEqual(betr_align_key("Away Team Total Runs Over/Under"), "team_total_runs")
        self.assertEqual(
            betright_mlb_align_key("Home Team Total Runs Over/Under", "x"), "team_total_runs"
        )
        self.assertEqual(pointsbet_align_key("Total Runs - HOMETEAM OF", ""), "team_total_runs")
        self.assertEqual(kalshi_mlb_align_key("KXMLBTEAMTOTAL"), "team_total_runs")
        self.assertEqual(sportsbet_align_key("San Diego Padres Total Runs"), "team_total_runs")
        self.assertEqual(tab_mlb_align_key("Team Total Runs Over/Under"), "team_total_runs")
        self.assertEqual(palmerbet_align_key("Atlanta Braves Total Runs"), "team_total_runs")
        self.assertEqual(unibet_mlb_align_key("Total Runs by Atlanta Braves"), "team_total_runs")

    def test_inning_scoped_totals_do_not_leak_onto_team_total_runs(self):
        # Caught live 2026-07-27 during the MLB submarket audit: an inning-scoped
        # "... Total Runs" market whose outcomes are a 0 / 1 / "2 Or More" runs
        # BUCKET (not an Over/Under) must never take the whole-game
        # team_total_runs key -- it isn't a clean two-way, and team_total_runs is
        # arb-verified. A "2 Or More" top bucket is impossible across a whole
        # game, so the "... Total Runs" suffix alone can't be trusted.
        self.assertEqual(palmerbet_align_key("Atlanta Braves Total Runs"), "team_total_runs")
        for title in (
            "Seattle Mariners 1st Innings Total Runs",
            "Texas Rangers 1st Inning Total Runs",
            "1st Innings Total Runs",
        ):
            with self.subTest(bookie="palmerbet", title=title):
                self.assertTrue(palmerbet_align_key(title).startswith("palmerbet_only:"))
        # Sportsbet already guards the identical class (leading "N Inning"
        # lookahead) -- asserted here so the whole class stays covered in one place.
        for name in ("1st Inning Total Runs", "2nd Inning Total Runs"):
            with self.subTest(bookie="sportsbet", name=name):
                self.assertTrue(sportsbet_align_key(name).startswith("sportsbet_only:"))
        # Kambi's whole-match team total still aligns; an inning-scoped sibling
        # (defensively guarded -- the ".+" would otherwise swallow it) namespaces.
        self.assertEqual(unibet_mlb_align_key("Total Runs by Atlanta Braves"), "team_total_runs")
        self.assertEqual(tabtouch_mlb_align_key("Total Runs by Texas Rangers"), "team_total_runs")
        for crit in (
            "Total Runs by Atlanta Braves - 1st Inning",
            "Total Runs by Atlanta Braves - First 5 Innings",
        ):
            with self.subTest(bookie="kambi", crit=crit):
                self.assertTrue(unibet_mlb_align_key(crit).startswith("unibet_only:"))
                self.assertTrue(tabtouch_mlb_align_key(crit).startswith("tabtouch_only:"))

    def test_first5_keys_are_shared_and_distinct_from_whole_game(self):
        # The first-5-innings scope is a genuinely different market (~half the
        # line) -- it MUST stay off the whole-game keys, or the two would line up
        # against each other and fabricate an edge. Assert both: the shared key,
        # and (at the end) that the same book's whole-game market is a DIFFERENT
        # key. (Pinnacle's own first-5 markets are deliberately namespaced, not
        # mapped to these keys -- covered in test_unmapped_...).
        self.assertEqual(betr_align_key("1st 5 Innings Run Line"), "first5_run_line")
        self.assertEqual(betr_align_key("1st 5 Innings Total Runs"), "first5_total_runs")
        self.assertEqual(polymarket_mlb_align_key("baseball_team_first_five_spread"), "first5_run_line")
        self.assertEqual(polymarket_mlb_align_key("baseball_team_first_five_total"), "first5_total_runs")
        self.assertEqual(kalshi_mlb_align_key("KXMLBF5SPREAD"), "first5_run_line")
        self.assertEqual(kalshi_mlb_align_key("KXMLBF5TOTAL"), "first5_total_runs")
        self.assertEqual(sportsbet_align_key("1st Half Run Line"), "first5_run_line")
        self.assertEqual(sportsbet_align_key("1st 5 Innings Total Runs"), "first5_total_runs")
        self.assertEqual(unibet_mlb_align_key("Handicap - First 5 Innings"), "first5_run_line")
        self.assertEqual(unibet_mlb_align_key("Total Runs - First 5 Innings"), "first5_total_runs")
        self.assertEqual(
            tradiebet_mlb_align_key("Run Line - After 5 Innings +1.5"), "first5_run_line"
        )
        self.assertEqual(
            tradiebet_mlb_align_key("Total Runs - After 5 Innings Over/Under +4.5"),
            "first5_total_runs",
        )
        # None of the whole-game markets leak onto a first-5 key.
        self.assertEqual(betr_align_key("Run Line"), "game_run_line")
        self.assertEqual(sportsbet_align_key("Run Line"), "game_run_line")
        self.assertEqual(tradiebet_mlb_align_key("Run Line +1.5"), "game_run_line")

    def test_nrfi_and_extra_innings_shared(self):
        self.assertEqual(polymarket_mlb_align_key("nrfi"), "nrfi")
        self.assertEqual(kalshi_mlb_align_key("KXMLBRFI"), "nrfi")
        self.assertEqual(betr_align_key("Extra Innings"), "extra_innings")
        self.assertEqual(polymarket_mlb_align_key("baseball_game_extra_innings"), "extra_innings")
        self.assertEqual(kalshi_mlb_align_key("KXMLBEXTRAS"), "extra_innings")

    def test_three_way_match_result_trap_stays_namespaced(self):
        # Baseball's "Match Result" is a 3-way (team/Draw/team, an end-of-
        # regulation draw before extra innings) on the books that ship it under
        # that name -- it must NEVER inherit tennis's "Match Result" ->
        # match_winner mapping, or a Draw leg poisons the two-way guarantee.
        self.assertTrue(
            betright_mlb_align_key("Match Result", "Match Result").startswith("betright_only:")
        )
        self.assertTrue(tradiebet_mlb_align_key("Match Result").startswith("tradiebet_only:"))

    def test_unmapped_first5_winner_and_three_way_stay_namespaced(self):
        # The clean 2-way "1st 5 Innings Money Line" has no comparable market on
        # another book yet, and Kalshi's first-5 winner is a 3-way (Tie) -- both
        # deliberately left unpaired rather than guessed onto a shared key.
        self.assertTrue(betr_align_key("1st 5 Innings Money Line").startswith("betr_only:"))
        self.assertTrue(kalshi_mlb_align_key("KXMLBF5").startswith("kalshi_only:"))
        # Pinnacle's first-5 spread/total are deliberately namespaced (no book to
        # verify a first5 key against on that feed), and its per-team first-5
        # total must not merge into the whole-game team_total_runs key.
        self.assertTrue(pinnacle_align_key("Regular", "team_total", 1).startswith("pinnacle_only:"))

    def test_betfair_and_pinnacle_runs_vs_games_unit_trap(self):
        # Same market-type codes as tennis, different unit (runs, not games/sets)
        # -- the separate MLB functions are the only thing keeping them apart.
        self.assertNotEqual(betfair_mlb_align_key("COMBINED_TOTAL"), "match_total_games")
        self.assertTrue(betfair_mlb_align_key("SET_BETTING").startswith("betfair_only:"))

    def test_pitcher_strikeouts_subject_is_the_pitcher(self):
        # Every book's strikeout market is the PITCHER's strikeouts thrown, not a
        # batter's -- all must share pitcher_strikeouts (no batter/pitcher mixup).
        self.assertEqual(betr_align_key("Player batters struck out"), "pitcher_strikeouts")
        self.assertEqual(betright_mlb_align_key("Player Batters Struck Out", "x"), "pitcher_strikeouts")
        self.assertEqual(pointsbet_align_key("Pitcher Strikeouts OF", ""), "pitcher_strikeouts")
        self.assertEqual(sportsbet_align_key("Chris Sale - Strikeouts"), "pitcher_strikeouts")
        self.assertEqual(picklebet_align_key("PLAYER_NUMBEROFEVENTS_BATTERSTRUCKOUT", None), "pitcher_strikeouts")
        self.assertEqual(tabtouch_mlb_align_key("Strikeouts thrown by the Player" + _KAMBI_SUFFIX), "pitcher_strikeouts")

    def test_player_prop_thresholds(self):
        # The win-only "N+" rungs feed a threshold the client turns into Over
        # N-0.5, so a book that prices only "2+ Hits" still lands on the same
        # (player, point) cell as another book's explicit Over 1.5.
        self.assertEqual(sportsbet_mlb_player_prop("To Record A Hit"), ("player_hits", 1))
        self.assertEqual(sportsbet_mlb_player_prop("To Record 3+ Hits"), ("player_hits", 3))
        self.assertEqual(sportsbet_mlb_player_prop("To Hit A Home Run"), ("player_home_runs", 1))
        self.assertIsNone(sportsbet_mlb_player_prop("Money Line"))
        self.assertEqual(ladbrokes_mlb_lumped_ladder("To Have 2+ Hits"), ("player_hits", 2))
        self.assertEqual(
            ladbrokes_mlb_lumped_ladder("To Have 3+ Hits+Runs+RBIs"), ("player_hits_runs_rbis", 3)
        )
        self.assertIsNone(ladbrokes_mlb_lumped_ladder("Head To Head"))

    def test_every_shared_mlb_key_is_arb_verified(self):
        # The shared two-way / per-leg-two-way keys must all pass the arb gate --
        # if one silently fell out of _LABELS it would stop being arb-eligible on
        # every book at once.
        for key in (
            "match_winner", "game_run_line", "game_total_runs", "team_total_runs",
            "first5_run_line", "first5_total_runs", "nrfi", "extra_innings",
            "player_hits", "player_home_runs", "player_rbis", "player_total_bases",
            "player_singles", "player_doubles", "player_triples", "player_runs",
            "player_stolen_bases", "player_hits_runs_rbis", "pitcher_strikeouts",
            "pitcher_outs_recorded", "pitcher_hits_allowed", "pitcher_walks_allowed",
        ):
            with self.subTest(key=key):
                self.assertTrue(is_verified_market(key), f"{key} is not arb-verified")


# The two real fixture sides, in the canonical spelling the Overview would show.
_CANON = ["Atlanta Braves", "San Diego Padres"]


class TestCrossBookieClustering(unittest.TestCase):
    """The clustering half of the contract, driven through the real
    props.build_outcome_rows the detail sheet and the arb counter both use."""

    def test_run_line_legs_cluster_across_team_spellings(self):
        # Three books, one run line each, spelled three ways -- including Kalshi's
        # city-only form. All three must collapse onto exactly two rows (the -1.5
        # favourite and the +1.5 dog), each carrying all three books' prices.
        lines = {
            "pinnacle": [PropLine([
                PropOutcome("Atlanta Braves -1.5", 1.90),
                PropOutcome("San Diego Padres +1.5", 1.90),
            ])],
            "kalshi": [PropLine([
                PropOutcome("Atlanta -1.5", 2.00),
                PropOutcome("San Diego +1.5", 1.80),
            ])],
            "betr": [PropLine([
                PropOutcome("Atlanta Braves -1.5", 1.95),
                PropOutcome("San Diego Padres +1.5", 1.85),
            ])],
        }
        rows = build_outcome_rows(
            lines, ["pinnacle", "kalshi", "betr"], "game_run_line", canonical_subjects=_CANON
        )
        self.assertEqual(len(rows), 2)
        for row in rows:
            with self.subTest(label=row.label):
                self.assertEqual(set(row.prices), {"pinnacle", "kalshi", "betr"})

    def test_home_and_away_team_totals_at_same_line_stay_four_rows(self):
        # THE regression this file exists for. Home and away team totals share
        # the align_key AND (deliberately, to make the test bite) the same 4.5
        # line, so ONLY the team name separates them. Correctly attributed, that
        # is four distinct rows; a book dropping its team name (bare "Over 4.5")
        # collapses two teams into one and fabricates a phantom two-way -- the
        # contrast is asserted right below.
        attributed = {
            "pinnacle": [
                PropLine([PropOutcome("Atlanta Braves Over 4.5", 1.90),
                          PropOutcome("Atlanta Braves Under 4.5", 1.90)]),
                PropLine([PropOutcome("San Diego Padres Over 4.5", 1.95),
                          PropOutcome("San Diego Padres Under 4.5", 1.85)]),
            ],
            "tab": [
                PropLine([PropOutcome("Atlanta Braves Over 4.5", 1.88),
                          PropOutcome("Atlanta Braves Under 4.5", 1.92)]),
                PropLine([PropOutcome("San Diego Padres Over 4.5", 1.97),
                          PropOutcome("San Diego Padres Under 4.5", 1.83)]),
            ],
        }
        rows = build_outcome_rows(
            attributed, ["pinnacle", "tab"], "team_total_runs", canonical_subjects=_CANON
        )
        self.assertEqual(len(rows), 4, "home & away totals must not collapse by team")
        for row in rows:
            with self.subTest(label=row.label):
                self.assertEqual(set(row.prices), {"pinnacle", "tab"})

        # The failure mode, made explicit: strip the team names and the very same
        # prices collapse to two rows -- which is exactly why every client
        # reattaches the team, and why this test guards that they keep doing so.
        bare = {
            "pinnacle": [
                PropLine([PropOutcome("Over 4.5", 1.90), PropOutcome("Under 4.5", 1.90)]),
                PropLine([PropOutcome("Over 4.5", 1.95), PropOutcome("Under 4.5", 1.85)]),
            ],
        }
        bare_rows = build_outcome_rows(bare, ["pinnacle"], "team_total_runs")
        self.assertEqual(len(bare_rows), 2)

    def test_nrfi_reads_as_one_arb_eligible_two_way_across_books(self):
        # Polymarket and Kalshi both Yes-frame "a run scores in the 1st inning",
        # so Yes clusters with Yes and No with No -- and priced under 100% the
        # pair flags as one arb. A flipped polarity would cross Yes with No and
        # this would not hold.
        lines = {
            "polymarket": [PropLine([PropOutcome("Yes", 2.10), PropOutcome("No", 1.80)])],
            "kalshi": [PropLine([PropOutcome("Yes", 2.05), PropOutcome("No", 2.05)])],
        }
        rows = build_outcome_rows(lines, ["polymarket", "kalshi"], "nrfi")
        self.assertEqual(len(rows), 2)
        for row in rows:
            with self.subTest(label=row.label):
                self.assertEqual(set(row.prices), {"polymarket", "kalshi"})
        # best Yes = 2.10, best No = 2.05 -> 1/2.10 + 1/2.05 = 0.964 < 1 -> arb.
        self.assertTrue(all(row.arb for row in rows))
        market_ids = {row.arb_market_id for row in rows}
        self.assertEqual(len(market_ids), 1, "both legs must belong to one arb market")

    def test_whole_game_and_first5_totals_never_share_a_row(self):
        # They're different align_keys, so build_outcome_rows never even sees them
        # together -- but assert the keys differ per book, which is what enforces
        # that separation upstream (a ~8.5 whole-game line vs a ~4.5 first-5 one
        # must never land in one category).
        self.assertNotEqual(
            sportsbet_align_key("Total Runs"), sportsbet_align_key("1st 5 Innings Total Runs")
        )
        self.assertNotEqual(
            kalshi_mlb_align_key("KXMLBTOTAL"), kalshi_mlb_align_key("KXMLBF5TOTAL")
        )
        self.assertNotEqual(
            betr_align_key("Total Runs Over/Under"), betr_align_key("1st 5 Innings Total Runs")
        )


if __name__ == "__main__":
    unittest.main()

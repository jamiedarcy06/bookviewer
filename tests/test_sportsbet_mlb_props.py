"""Regression tests for Sportsbet's MLB support: the align_key mapping
additions to the shared sportsbet_align_key (no market-name collisions with
tennis, so one function serves both sports -- see props.py), the primary-
line handicap-field label construction, and the alt-line ladder pairing
that fixed a real bug caught during this rollout (see
bookies/sportsbet.py's _mlb_alt_spread_lines docstring and
docs/sportsbet_mlb.txt section 4)."""
import unittest

from bookviewer.bookies.sportsbet import (
    SportsbetClient,
    _mlb_alt_spread_lines,
    _mlb_alt_strikeouts_lines,
    _mlb_alt_total_lines,
    _mlb_player_prop_lines,
)
from bookviewer.props import sportsbet_align_key


class TestSportsbetMlbAlignKey(unittest.TestCase):
    def test_moneyline(self):
        self.assertEqual(sportsbet_align_key("Money Line"), "match_winner")

    def test_run_line_and_its_alternate_ladder_share_one_key(self):
        self.assertEqual(sportsbet_align_key("Run Line"), "game_run_line")
        self.assertEqual(sportsbet_align_key("Alternate Run Lines"), "game_run_line")

    def test_total_runs_and_its_alternate_ladder_share_one_key(self):
        self.assertEqual(sportsbet_align_key("Total Runs"), "game_total_runs")
        self.assertEqual(sportsbet_align_key("Alternate Total Runs"), "game_total_runs")

    def test_first_five_innings_naming_is_1st_half(self):
        """Sportsbet's own naming for first-5-innings scope -- confirmed
        live to be the same grouping as "1st 5 Innings Total Runs"."""
        self.assertEqual(sportsbet_align_key("1st Half Run Line"), "first5_run_line")
        self.assertEqual(sportsbet_align_key("1st Half Alternate Run Lines"), "first5_run_line")
        self.assertEqual(sportsbet_align_key("1st 5 Innings Total Runs"), "first5_total_runs")
        self.assertEqual(sportsbet_align_key("1st Half Alternate Total Runs"), "first5_total_runs")

    def test_team_total_runs(self):
        self.assertEqual(sportsbet_align_key("San Diego Padres Total Runs"), "team_total_runs")
        self.assertEqual(sportsbet_align_key("Atlanta Braves Total Runs"), "team_total_runs")

    def test_per_inning_total_runs_is_not_a_team_total(self):
        """Caught live: an earlier, narrower exclusion (only "1st "-prefixed)
        let "2nd Inning Total Runs" through "8th Inning Total Runs" slip
        through and get mislabelled as team_total_runs -- its selections are
        actually a per-inning 0/1/2+-runs bucket market, not a team total."""
        for ordinal in ("1st", "2nd", "3rd", "4th", "5th", "6th", "7th", "8th"):
            with self.subTest(ordinal=ordinal):
                key = sportsbet_align_key(f"{ordinal} Inning Total Runs")
                self.assertEqual(key, f"sportsbet_only:{ordinal} Inning Total Runs")

    def test_n_innings_scoped_totals_are_not_first_five(self):
        """3/7 innings != 5 innings -- genuinely different propositions,
        must stay namespaced rather than being swallowed by the team-total
        regex (both end in "... Total Runs")."""
        self.assertEqual(sportsbet_align_key("3 Innings Total Runs"), "sportsbet_only:3 Innings Total Runs")
        self.assertEqual(sportsbet_align_key("7 Innings Total Runs"), "sportsbet_only:7 Innings Total Runs")

    def test_first_five_winner_with_tie_is_deliberately_unmapped(self):
        """3-way (team/Tie/team), same shape as Kalshi's KXMLBF5 -- no 2-way
        key fits a market where a tie is a real outcome."""
        self.assertEqual(sportsbet_align_key("1st Half Match Betting"), "sportsbet_only:1st Half Match Betting")


class TestMlbOutcomeLabel(unittest.TestCase):
    def test_run_line_uses_display_handicap_directly(self):
        selection = {"name": "San Diego Padres", "unformattedHandicap": "-1.5", "displayHandicap": "+1.5"}
        self.assertEqual(SportsbetClient._mlb_outcome_label("Run Line", selection), "San Diego Padres +1.5")

    def test_total_runs_uses_unformatted_handicap_magnitude_not_decorative_display(self):
        """displayHandicap is "+8.5" on BOTH Over and Under (decorative,
        not a real sign) -- must use unformattedHandicap's bare magnitude."""
        over = {"name": "Over", "unformattedHandicap": "8.5", "displayHandicap": "+8.5"}
        under = {"name": "Under", "unformattedHandicap": "8.5", "displayHandicap": "+8.5"}
        self.assertEqual(SportsbetClient._mlb_outcome_label("Total Runs", over), "Over 8.5")
        self.assertEqual(SportsbetClient._mlb_outcome_label("Total Runs", under), "Under 8.5")

    def test_team_total_runs_uses_unformatted_handicap(self):
        selection = {"name": "San Diego Padres Over", "unformattedHandicap": "2.5", "displayHandicap": "+2.5"}
        self.assertEqual(
            SportsbetClient._mlb_outcome_label("San Diego Padres Total Runs", selection),
            "San Diego Padres Over 2.5",
        )

    def test_alternate_market_selection_with_no_handicap_field_used_as_is(self):
        selection = {"name": "San Diego Padres +8.5", "unformattedHandicap": None, "displayHandicap": None}
        self.assertEqual(SportsbetClient._mlb_outcome_label("Alternate Run Lines", selection), "San Diego Padres +8.5")


class TestAltSpreadLadderPairing(unittest.TestCase):
    @staticmethod
    def _sel(name, price):
        return {"name": name, "statusCode": "A", "price": {"winPrice": price}}

    def test_pairs_favourite_and_underdog_of_different_teams_at_the_same_magnitude(self):
        selections = [
            self._sel("San Diego Padres +1.5", 1.84),
            self._sel("Atlanta Braves -1.5", 1.86),
            self._sel("Atlanta Braves +1.5", 1.22),
            self._sel("San Diego Padres -1.5", 3.75),
        ]
        lines = _mlb_alt_spread_lines(selections)
        pairs = {frozenset(o.label for o in line.outcomes) for line in lines}
        self.assertEqual(
            pairs,
            {
                frozenset({"San Diego Padres +1.5", "Atlanta Braves -1.5"}),
                frozenset({"Atlanta Braves +1.5", "San Diego Padres -1.5"}),
            },
        )

    def test_does_not_pair_same_signed_selections_of_different_teams(self):
        """The bug this fixed: a flat abs-magnitude grouping would have
        wrongly merged "Padres +8.5" and "Braves +8.5" (NOT complements --
        both being true is likely, they don't sum to one bet) into one line
        just because they share a magnitude."""
        selections = [self._sel("San Diego Padres +8.5", 1.03), self._sel("Atlanta Braves +8.5", 1.01)]
        lines = _mlb_alt_spread_lines(selections)
        # Two unrelated single-sided lines, never merged into one 2-outcome line.
        self.assertEqual(len(lines), 2)
        for line in lines:
            self.assertEqual(len(line.outcomes), 1)

    def test_unpaired_extreme_line_still_renders_alone(self):
        selections = [self._sel("San Diego Padres +8.5", 1.03)]
        lines = _mlb_alt_spread_lines(selections)
        self.assertEqual(len(lines), 1)
        self.assertEqual([o.label for o in lines[0].outcomes], ["San Diego Padres +8.5"])


class TestAltTotalLadderGrouping(unittest.TestCase):
    @staticmethod
    def _sel(name, price):
        return {"name": name, "statusCode": "A", "price": {"winPrice": price}}

    def test_groups_over_and_under_at_the_same_magnitude(self):
        selections = [
            self._sel("Over 6.5", 1.4),
            self._sel("Under 6.5", 2.7),
            self._sel("Over 7.5", 1.67),
            self._sel("Under 7.5", 2.07),
        ]
        lines = _mlb_alt_total_lines(selections)
        pairs = {frozenset(o.label for o in line.outcomes) for line in lines}
        self.assertEqual(pairs, {frozenset({"Over 6.5", "Under 6.5"}), frozenset({"Over 7.5", "Under 7.5"})})


class TestSportsbetMlbPlayerPropAlignKey(unittest.TestCase):
    """Verified live 2026-07-23 -- see docs/sportsbet_mlb.txt."""

    def test_bundled_player_prop_markets(self):
        self.assertEqual(sportsbet_align_key("To Record A Hit"), "player_hits")
        self.assertEqual(sportsbet_align_key("To Record 2+ Hits"), "player_hits")
        self.assertEqual(sportsbet_align_key("To Hit A Home Run"), "player_home_runs")
        self.assertEqual(sportsbet_align_key("To Hit 2+ Home Runs"), "player_home_runs")
        self.assertEqual(sportsbet_align_key("To Hit A Single"), "player_singles")
        self.assertEqual(sportsbet_align_key("To Hit A Double"), "player_doubles")
        self.assertEqual(sportsbet_align_key("To Record An RBI"), "player_rbis")
        self.assertEqual(sportsbet_align_key("To Record 2+ RBIs"), "player_rbis")
        self.assertEqual(sportsbet_align_key("To Record A Run"), "player_runs")
        self.assertEqual(sportsbet_align_key("To Record 2+ Runs"), "player_runs")
        self.assertEqual(sportsbet_align_key("To Record 3+ Total Bases"), "player_total_bases")
        self.assertEqual(sportsbet_align_key("To Record A Stolen Base"), "player_stolen_bases")
        self.assertEqual(sportsbet_align_key("Player To Record 1+ Hits + Runs + RBIs"), "player_hits_runs_rbis")

    def test_pitcher_strikeouts_markets(self):
        self.assertEqual(sportsbet_align_key("Chris Sale - Strikeouts"), "pitcher_strikeouts")
        self.assertEqual(sportsbet_align_key("Chris Sale - Alt Strikeouts"), "pitcher_strikeouts")

    def test_unrelated_pitcher_market_is_unaffected(self):
        self.assertEqual(sportsbet_align_key("Chris Sale Pitching Specials"), "sportsbet_only:Chris Sale Pitching Specials")


class TestMlbPlayerPropLines(unittest.TestCase):
    @staticmethod
    def _sel(name, price):
        return {"name": name, "statusCode": "A", "price": {"winPrice": price}}

    def test_one_line_per_selection_never_shared(self):
        """The critical safety property: 18 unrelated players bundled in one
        market must never become one PropLine, or build_outcome_rows would
        treat them as complementary legs of one bet."""
        selections = [self._sel("Freddy Fermin", 1.89), self._sel("Luis Rengifo", 1.48)]
        lines = _mlb_player_prop_lines(selections, threshold=1)
        self.assertEqual(len(lines), 2)
        for line in lines:
            self.assertEqual(len(line.outcomes), 1)

    def test_label_uses_over_notation_at_threshold_minus_half(self):
        lines = _mlb_player_prop_lines([self._sel("Freddy Fermin", 1.89)], threshold=1)
        self.assertEqual(lines[0].outcomes[0].label, "Freddy Fermin Over 0.5")


class TestMlbAltStrikeoutsLines(unittest.TestCase):
    @staticmethod
    def _sel(name, price):
        return {"name": name, "statusCode": "A", "price": {"winPrice": price}}

    def test_one_line_per_rung_never_shared(self):
        """Ladder rungs for the SAME pitcher aren't mutually exclusive with
        each other (9+ strikeouts also satisfies 3+ through 8+), so each
        must still get its own line."""
        selections = [self._sel("Chris Sale 3+ Strikeouts", 1.005), self._sel("Chris Sale 9+ Strikeouts", 3.32)]
        lines = _mlb_alt_strikeouts_lines(selections)
        self.assertEqual(len(lines), 2)
        labels = {line.outcomes[0].label for line in lines}
        self.assertEqual(labels, {"Chris Sale Over 2.5", "Chris Sale Over 8.5"})

"""Regression tests for TAB's MLB support: the separate tab_mlb_align_key
(TAB reuses the bare betOption "Line" for baseball's run line, which
tennis already maps to match_games_handicap -- a real collision, unlike
Sportsbet's baseball vocabulary), the trailing "Runs" unit-word cleanup
that fixes cross-bookie row clustering, and the sport-gated match_url fix
(the tennis-only version would crash on an MLB event_id, and Sportsbet's
equivalent would silently build a wrong-sport URL) -- see
docs/tab_mlb.txt."""
import unittest

from bookviewer.bookies.sportsbet import SportsbetClient
from bookviewer.bookies.tab import TabClient, _clean_outcome_label
from bookviewer.models import NormalizedEvent
from bookviewer.props import tab_align_key, tab_mlb_align_key
from datetime import datetime, timezone


class TestTabMlbAlignKey(unittest.TestCase):
    def test_moneyline(self):
        self.assertEqual(tab_mlb_align_key("Head To Head"), "match_winner")

    def test_run_line(self):
        self.assertEqual(tab_mlb_align_key("Line"), "game_run_line")

    def test_total_runs(self):
        self.assertEqual(tab_mlb_align_key("Total Runs Over/Under"), "game_total_runs")

    def test_team_total_runs(self):
        self.assertEqual(tab_mlb_align_key("Team Total Runs Over/Under"), "team_total_runs")

    def test_unknown_bet_option_falls_back_to_namespaced_key(self):
        self.assertEqual(tab_mlb_align_key("Winning Margin"), "tab_only:Winning Margin")

    def test_line_means_something_different_for_tennis_the_real_collision(self):
        """The reason MLB needs its own function: tennis's shared
        tab_align_key maps the SAME betOption string "Line" to a totally
        different market (whole-match games handicap, not a run line)."""
        self.assertEqual(tab_align_key("Line", "MLB Atlanta-SanDiego Line +1.5"), "match_games_handicap")
        self.assertEqual(tab_mlb_align_key("Line"), "game_run_line")


class TestCleanOutcomeLabelStripsRunsUnit(unittest.TestCase):
    def test_strips_trailing_runs_word(self):
        self.assertEqual(_clean_outcome_label("Over 7.5 Runs"), "Over 7.5")
        self.assertEqual(_clean_outcome_label("Atln Over 3.5 Runs"), "Atln Over 3.5")

    def test_tennis_games_and_sets_still_stripped(self):
        """Regression guard: extending the regex for "Runs" must not touch
        the existing tennis behaviour."""
        self.assertEqual(_clean_outcome_label("S1 Over 10.5 Games"), "Over 10.5")
        self.assertEqual(_clean_outcome_label("Over 2.5 Sets"), "Over 2.5")

    def test_label_without_a_trailing_unit_word_is_untouched(self):
        self.assertEqual(_clean_outcome_label("Atlanta -1.5"), "Atlanta -1.5")


class TestMatchUrlSportGating(unittest.TestCase):
    """The specific bug this fixed: calling the tennis-only URL builder on
    an MLB event either crashes (TAB, whose event_id doesn't fit the
    3-part "|"-joined tennis scheme) or silently builds a wrong-sport
    link (Sportsbet, whose URL hardcodes "/betting/tennis/")."""

    @staticmethod
    def _mlb_event(bookie, event_id):
        return NormalizedEvent(
            bookie=bookie,
            event_id=event_id,
            sport="mlb",
            competition="Major League Baseball",
            start_time=datetime(2026, 7, 23, tzinfo=timezone.utc),
            side_a="Atlanta",
            side_b="San Diego",
            odds_a=1.5,
            odds_b=2.5,
        )

    def test_tab_returns_none_for_mlb_instead_of_raising(self):
        event = self._mlb_event("tab", "Atlanta v San Diego")  # no "|" separator -- would crash the old code
        self.assertIsNone(TabClient().match_url(event))

    def test_sportsbet_returns_none_for_mlb_instead_of_a_tennis_url(self):
        event = self._mlb_event("sportsbet", "10734278")
        self.assertIsNone(SportsbetClient().match_url(event))

    def test_tab_still_builds_a_real_url_for_tennis(self):
        event = NormalizedEvent(
            bookie="tab",
            event_id="ATP Bastad|ATP Bastad|Daniel Merida Aguilar v Damir Dzumhur",
            sport="tennis",
            competition="ATP Bastad",
            start_time=datetime(2026, 7, 23, tzinfo=timezone.utc),
            side_a="Daniel Merida Aguilar",
            side_b="Damir Dzumhur",
            odds_a=1.5,
            odds_b=2.5,
        )
        self.assertIsNotNone(TabClient().match_url(event))

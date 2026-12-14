"""Regression tests for Ladbrokes' MLB support: the align_key mapping
(shared with tennis -- verified zero collision, unlike TAB) and the
signed-handicap mechanism extended to game_run_line, which needed no new
label-construction logic since Ladbrokes' MLB "Line" market carries the
identical market-wide signed `handicap` scalar tennis's Games/Set Handicap
already use -- see docs/ladbrokes_mlb.txt."""
import unittest

from bookviewer.bookies.ladbrokes import _SIGNED_HANDICAP_KEYS, _signed_handicap_label
from bookviewer.props import ladbrokes_align_key


class TestLadbrokesMlbAlignKey(unittest.TestCase):
    def test_moneyline(self):
        self.assertEqual(ladbrokes_align_key("Head To Head"), "match_winner")

    def test_run_line(self):
        self.assertEqual(ladbrokes_align_key("Line"), "game_run_line")

    def test_total_runs(self):
        self.assertEqual(ladbrokes_align_key("Total"), "game_total_runs")

    def test_unmapped_falls_back_to_namespaced_key(self):
        self.assertEqual(
            ladbrokes_align_key("Total Runs - Odd / Even"),
            "ladbrokes_only:Total Runs - Odd / Even",
        )

    def test_mlb_player_pitcher_props(self):
        """Verified live 2026-07-23 (Braves v Padres) -- see
        docs/ladbrokes_mlb.txt. "Player Batter Walks O/U - {Name}" is a
        clean per-player market (name reattached in bookies/ladbrokes.py);
        "To Have N+ Runs Batted In" is a lumped ladder bundling every
        player as a separate entrant, its threshold on the market itself
        (bookies/ladbrokes.py's ladbrokes_mlb_lumped_ladder); "Pitcher
        Strikeouts - Chris Sale" is the alt-lines sibling of "Pitcher
        Strikeouts O/U - Chris Sale", bundling one pitcher's whole "N+"
        ladder (LADBROKES_ALT_STRIKEOUTS_RE)."""
        self.assertEqual(ladbrokes_align_key("Player Batter Walks O/U - Gavin Sheets"), "player_walks")
        self.assertEqual(ladbrokes_align_key("Player Hits O/U - Matt Olson"), "player_hits")
        self.assertEqual(ladbrokes_align_key("Player Batter Strikeouts O/U - Jase Bowen"), "player_strikeouts")
        self.assertEqual(ladbrokes_align_key("Pitcher Strikeouts O/U - Chris Sale"), "pitcher_strikeouts")
        self.assertEqual(ladbrokes_align_key("Pitcher Strikeouts - Chris Sale"), "pitcher_strikeouts")
        self.assertEqual(ladbrokes_align_key("Player Pitcher Hits Allowed O/U - Chris Sale"), "pitcher_hits_allowed")
        self.assertEqual(ladbrokes_align_key("To Have 3+ Runs Batted In"), "player_rbis")
        self.assertEqual(ladbrokes_align_key("To Record 2+ Bases"), "player_total_bases")
        self.assertEqual(ladbrokes_align_key("To Hit 1+ Home Runs"), "player_home_runs")
        self.assertEqual(ladbrokes_align_key("To Score 2+ Runs"), "player_runs")
        self.assertEqual(ladbrokes_align_key("To Have 4+ Hits+Runs+RBIs"), "player_hits_runs_rbis")

    def test_tennis_vocabulary_is_unaffected(self):
        """Regression guard: adding the MLB branches must not disturb any
        existing tennis mapping."""
        self.assertEqual(ladbrokes_align_key("Match Betting"), "match_winner")
        self.assertEqual(ladbrokes_align_key("Games Handicap"), "match_games_handicap")
        self.assertEqual(ladbrokes_align_key("Set Handicap"), "match_set_handicap")


class TestGameRunLineUsesSignedHandicap(unittest.TestCase):
    def test_game_run_line_is_in_the_signed_handicap_set(self):
        self.assertIn("game_run_line", _SIGNED_HANDICAP_KEYS)

    def test_home_gets_the_negated_market_handicap(self):
        """Verified live: market-level handicap=1.5, HOME (the favourite)
        priced at -1.5, AWAY at +1.5 -- same AWAY-perspective sign
        convention as tennis's Games/Set Handicap, unchanged."""
        self.assertEqual(_signed_handicap_label("Atlanta Braves", "HOME", 1.5), "Atlanta Braves -1.5")
        self.assertEqual(_signed_handicap_label("San Diego Padres", "AWAY", 1.5), "San Diego Padres +1.5")

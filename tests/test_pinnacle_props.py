"""Regression tests for Pinnacle prop-market label building. Caught in live
testing (see conversation history): Pinnacle's "Games"/"Sets" sub-matchups
annotate participant names with a "(Games)"/"(Sets)" suffix (e.g.
"Barbora Palicova (Games)"), stripped by _strip_unit_suffix before
_build_line ever sees the name."""
import unittest

from bookviewer.bookies.pinnacle import PinnacleClient, _strip_unit_suffix


class TestStripUnitSuffix(unittest.TestCase):
    def test_strips_games_suffix(self):
        self.assertEqual(_strip_unit_suffix("Barbora Palicova (Games)"), "Barbora Palicova")

    def test_strips_sets_suffix(self):
        self.assertEqual(_strip_unit_suffix("Barbora Palicova (Sets)"), "Barbora Palicova")

    def test_leaves_plain_names_unchanged(self):
        self.assertEqual(_strip_unit_suffix("Andrey Rublev"), "Andrey Rublev")

    def test_does_not_strip_unrelated_parentheses(self):
        """Only the specific (Games)/(Sets) annotation should be stripped --
        a genuine part of a player's name in parentheses must survive."""
        self.assertEqual(_strip_unit_suffix("Team (Doubles)"), "Team (Doubles)")


class TestBuildLine(unittest.TestCase):
    """_build_line trusts its `participants` dict to already be clean --
    stripping happens once, earlier, in fetch_match_props."""

    def test_spread_labels(self):
        market = {
            "type": "spread",
            "key": "s;0;s;3.5",
            "prices": [
                {"designation": "home", "points": 3.5, "price": -130},
                {"designation": "away", "points": -3.5, "price": 110},
            ],
        }
        participants = {"home": "Barbora Palicova", "away": "Mai Hontama"}
        line = PinnacleClient._build_line(market, participants)
        labels = [o.label for o in line.outcomes]
        self.assertEqual(labels, ["Barbora Palicova +3.5", "Mai Hontama -3.5"])

    def test_team_total_labels_include_player_prefix(self):
        market = {
            "type": "team_total",
            "key": "s;0;tt;11.5;home",
            "prices": [
                {"designation": "over", "points": 11.5, "price": -120},
                {"designation": "under", "points": 11.5, "price": -103},
            ],
        }
        participants = {"home": "Barbora Palicova", "away": "Mai Hontama"}
        line = PinnacleClient._build_line(market, participants)
        labels = [o.label for o in line.outcomes]
        self.assertEqual(labels, ["Barbora Palicova Over 11.5", "Barbora Palicova Under 11.5"])

    def test_moneyline_labels_are_bare_names(self):
        market = {
            "type": "moneyline",
            "key": "s;0;m",
            "prices": [
                {"designation": "home", "points": None, "price": -147},
                {"designation": "away", "points": None, "price": 119},
            ],
        }
        participants = {"home": "Andrey Rublev", "away": "Luciano Darderi"}
        line = PinnacleClient._build_line(market, participants)
        labels = [o.label for o in line.outcomes]
        self.assertEqual(labels, ["Andrey Rublev", "Luciano Darderi"])


if __name__ == "__main__":
    unittest.main()

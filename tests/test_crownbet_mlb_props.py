"""Regression tests for CrownBet's MLB support: the align_key mapping
(shared with tennis directly -- verified live that "head to head" really is
the same two-way moneyline for baseball too, and that "handicap "/"total
runs" don't collide with tennis's own "set handicap"/"match handicap
games"/"match total games" prefixes) and _to_normalized's `sport` param.

Every value below is a real one captured live off sports.crownbet.bmapollo.com
on 2026-07-23 -- the Atlanta Braves v San Diego Padres fixture. See
docs/crownbet_mlb.txt.
"""
import unittest

from bookviewer.bookies.crownbet import _to_normalized
from bookviewer.props import is_verified_market, crownbet_align_key


class TestCrownbetMlbAlignKey(unittest.TestCase):
    def test_shared_moneyline(self):
        self.assertEqual(crownbet_align_key("head to head"), "match_winner")

    def test_whole_game_run_line_and_total(self):
        self.assertEqual(crownbet_align_key("handicap +1.5"), "game_run_line")
        self.assertEqual(crownbet_align_key("handicap -1.5"), "game_run_line")
        self.assertEqual(crownbet_align_key("total runs 7.5"), "game_total_runs")
        self.assertEqual(crownbet_align_key("total runs 8.5"), "game_total_runs")

    def test_no_first5_team_total_or_extra_innings_market_exists(self):
        """Confirmed by sweeping every market name across all 5 live MLB
        fixtures at capture time -- none of these shapes exist on this board,
        so they must fall through to the namespaced default rather than being
        guessed into the shared vocabulary."""
        self.assertEqual(
            crownbet_align_key("first 5 innings handicap -1.5"),
            "crownbet_only:first 5 innings handicap -1.5",
        )

    def test_mlb_player_props(self):
        """"player runs batted in {Player}" (every fixture) and "player hits
        {Player}" (seen on one fixture, Tigers v Royals) are per-player
        markets, one market per player -- verified live 2026-07-23 (the
        market's own `name` field, no dash -- that only appears in each
        SELECTION's own name, "Player runs batted in - M. Dubón 1+ (Match)").
        The player's name is part of the market name here (it's what
        namespaces each player into their own otherwise-identical market), so
        it isn't stripped by crownbet_align_key itself; bookies/crownbet.py
        reads the player and threshold off each selection's own name instead
        (see _MLB_PLAYER_PROP_SELECTION_RE)."""
        self.assertEqual(crownbet_align_key("player runs batted in M. Dubón"), "player_rbis")
        self.assertEqual(crownbet_align_key("player hits Kerry Carpenter"), "player_hits")

    def test_new_prefixes_dont_collide_with_tennis_map(self):
        """"handicap "/"total runs" must not shadow -- or be shadowed by --
        tennis's "set handicap"/"match handicap games"/"match total games"."""
        self.assertEqual(crownbet_align_key("set handicap -1.5"), "match_set_handicap")
        self.assertEqual(crownbet_align_key("match handicap games 2way -2.5"), "match_games_handicap")
        self.assertEqual(crownbet_align_key("Match Total Games 2way 23.5"), "match_total_games")

    def test_arb_gating_of_the_mapped_keys(self):
        for key in ("match_winner", "game_run_line", "game_total_runs"):
            self.assertTrue(is_verified_market(key), key)


def _team(title: str, price: str):
    return {"id": title, "name": title, "odds": price, "status": "trading"}


class TestToNormalizedMlb(unittest.TestCase):
    def _event(self, **overrides) -> dict:
        event = {
            "id": "a2155a23-1ac7-5294-8bdb-b297ab15586e",
            "name": "Atlanta Braves vs San Diego Padres",
            "status": "prematch",
            "start_date": "2026-07-23T16:15:00Z",
            "markets": [
                {
                    "id": "hth",
                    "event_id": "a2155a23-1ac7-5294-8bdb-b297ab15586e",
                    "name": "head to head",
                    "status": "Open",
                    "display_flag": True,
                    "selections": [_team("Atlanta Braves", "1.38"), _team("San Diego Padres", "3.07")],
                },
            ],
        }
        event.update(overrides)
        return event

    def test_tags_mlb_sport_and_reads_the_shared_head_to_head_market(self):
        event = self._event()
        normalized = _to_normalized(event, "Major League Baseball", sport="mlb")
        self.assertEqual(normalized.sport, "mlb")
        self.assertEqual(normalized.competition, "Major League Baseball")
        self.assertEqual((normalized.side_a, normalized.odds_a), ("Atlanta Braves", 1.38))
        self.assertEqual((normalized.side_b, normalized.odds_b), ("San Diego Padres", 3.07))

    def test_vs_split_works_for_team_names_too(self):
        """The same " vs " split tennis relies on works unchanged for MLB team
        names -- verified live, not assumed."""
        event = self._event(name="Cleveland Guardians vs Minnesota Twins")
        normalized = _to_normalized(event, "Major League Baseball", sport="mlb")
        self.assertEqual((normalized.side_a, normalized.side_b), ("Cleveland Guardians", "Minnesota Twins"))

    def test_default_sport_is_still_tennis(self):
        event = self._event()
        normalized = _to_normalized(event, "Major League Baseball")
        self.assertEqual(normalized.sport, "tennis")


if __name__ == "__main__":
    unittest.main()

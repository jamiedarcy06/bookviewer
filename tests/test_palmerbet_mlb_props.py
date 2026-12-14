"""Regression tests for Palmerbet's MLB support: the align_key mapping
(shared with tennis -- verified live that "Match Result" really is the same
clean two-way moneyline for baseball too, unlike Betright's/Tradiebet's
identically-named traps), _competition/_to_normalized's sport-awareness, and
the alt-line ladder splitters (_mlb_alt_spread_lines/_mlb_alt_total_lines)
that fix the same flattened-ladder problem sportsbet.py/pointsbet.py hit.

Every string below is a real value captured live off fixture.palmerbet.online
on 2026-07-23 -- the Atlanta Braves v San Diego Padres fixture behind every
market shape here. See docs/palmerbet_mlb.txt.
"""
import unittest

from bookviewer.bookies.palmerbet import (
    MLB_TOURNAMENT_NAME,
    _competition,
    _mlb_alt_spread_lines,
    _mlb_alt_total_lines,
    _to_normalized,
)
from bookviewer.props import is_verified_market, palmerbet_align_key


class TestPalmerbetMlbAlignKey(unittest.TestCase):
    def test_whole_game_markets(self):
        self.assertEqual(palmerbet_align_key("Line"), "game_run_line")
        self.assertEqual(palmerbet_align_key("Total Score"), "game_total_runs")
        self.assertEqual(palmerbet_align_key("Match Result"), "match_winner")

    def test_first_5_innings_markets(self):
        self.assertEqual(palmerbet_align_key("1st Half Run Line"), "first5_run_line")
        self.assertEqual(palmerbet_align_key("1st 5 Innings Total Runs"), "first5_total_runs")

    def test_team_total_runs(self):
        self.assertEqual(palmerbet_align_key("Atlanta Braves Total Runs"), "team_total_runs")
        self.assertEqual(palmerbet_align_key("San Diego Padres Total Runs"), "team_total_runs")

    def test_alt_ladders_share_their_primary_markets_align_key(self):
        """Caught live before shipping: an earlier version of this mapping put
        "1st Half Alternate Run Lines" under game_run_line instead of
        first5_run_line, which would have merged first-5-innings spread lines
        into the whole-game run line category."""
        self.assertEqual(palmerbet_align_key("Alternate Run Lines"), "game_run_line")
        self.assertEqual(palmerbet_align_key("1st Half Alternate Run Lines"), "first5_run_line")
        self.assertEqual(palmerbet_align_key("Alternate Total Runs"), "game_total_runs")
        self.assertEqual(palmerbet_align_key("1st Half Alternate Total Runs"), "first5_total_runs")

    def test_1st_half_money_line_and_match_betting_stay_unmapped(self):
        """Both are baseball-only propositions with no two-way equivalent already
        in the shared vocabulary -- Money Line is clean two-way (no Tie) but has
        no first5_moneyline key; Match Betting is a genuine 3-way with Tie."""
        self.assertEqual(
            palmerbet_align_key("1st Half Money Line"), "palmerbet_only:1st Half Money Line"
        )
        self.assertEqual(
            palmerbet_align_key("1st Half Match Betting"), "palmerbet_only:1st Half Match Betting"
        )

    def test_tennis_vocabulary_is_unaffected(self):
        self.assertEqual(palmerbet_align_key("Games Handicap"), "match_games_handicap")
        self.assertEqual(palmerbet_align_key("Total Games"), "match_total_games")

    def test_arb_gating_of_the_mapped_keys(self):
        for key in (
            "game_run_line",
            "game_total_runs",
            "first5_run_line",
            "first5_total_runs",
            "team_total_runs",
        ):
            self.assertTrue(is_verified_market(key), key)


def _team(title: str, price):
    win = None if price is None else {"marketId": "m", "outcomeId": "o", "price": price, "title": "Match Result", "type": "Win"}
    return {"competitorId": "c", "title": title, "win": win}


class TestCompetitionAndToNormalizedMlb(unittest.TestCase):
    def _match(self, **overrides) -> dict:
        match = {
            "eventId": "a64efbf2-9725-4d57-bb32-ff9757f5f0d1",
            "startTime": "2026-07-24T23:15:00Z",
            "status": "NotStarted",
            "homeTeam": _team("Atlanta Braves", 1.37),
            "awayTeam": _team("San Diego Padres", 3.11),
            "paths": [
                {"id": "s", "title": "Sports", "isEventGroup": False, "sportType": "Unknown"},
                {"id": "b", "title": "Baseball", "isEventGroup": False, "sportType": "Baseball"},
                {"id": "m", "title": "MLB", "isEventGroup": True, "sportType": "Baseball"},
            ],
        }
        match.update(overrides)
        return match

    def test_competition_reads_the_baseball_event_group(self):
        self.assertEqual(_competition(self._match(), sport="mlb"), MLB_TOURNAMENT_NAME)

    def test_tennis_default_is_unaffected_by_a_baseball_breadcrumb(self):
        """A match with only a Baseball path entry has no Tennis event group,
        so the tennis-sport lookup falls back to its own default rather than
        picking up the baseball league name."""
        self.assertEqual(_competition(self._match(), sport="tennis"), "Tennis")

    def test_to_normalized_tags_mlb_sport_and_competition(self):
        event = _to_normalized(self._match(), sport="mlb")
        self.assertEqual(event.sport, "mlb")
        self.assertEqual(event.competition, "MLB")
        self.assertEqual((event.side_a, event.odds_a), ("Atlanta Braves", 1.37))
        self.assertEqual((event.side_b, event.odds_b), ("San Diego Padres", 3.11))

    def test_default_sport_is_still_tennis(self):
        """Regression guard: calling _to_normalized without a sport must not
        silently start tagging tennis events as mlb."""
        event = _to_normalized(self._match())
        self.assertEqual(event.sport, "tennis")


class TestMlbAltSpreadLines(unittest.TestCase):
    """Alternate Run Lines/1st Half Alternate Run Lines: outcomes are titled
    "{Team} {signed number}" with NO parens, an explicit sign on BOTH sides
    (unlike the primary Line market's unsigned positive side) -- verified live
    against the Atlanta Braves v San Diego Padres board."""

    def _o(self, title: str, price: float) -> dict:
        return {"title": title, "status": "Active", "prices": [{"name": "Fixed", "priceSnapshot": {"current": price}}]}

    def test_pairs_favourite_with_the_other_teams_underdog_side(self):
        raw = [
            self._o("Atlanta Braves -1.5", 1.78),
            self._o("San Diego Padres +1.5", 1.93),
            self._o("Atlanta Braves +7.5", 1.01),
        ]
        lines = _mlb_alt_spread_lines(raw)
        paired = [line for line in lines if len(line.outcomes) == 2]
        solo = [line for line in lines if len(line.outcomes) == 1]
        self.assertEqual(len(paired), 1)
        self.assertEqual(
            {o.label for o in paired[0].outcomes},
            {"Atlanta Braves -1.5", "San Diego Padres +1.5"},
        )
        self.assertEqual(len(solo), 1)
        self.assertEqual(solo[0].outcomes[0].label, "Atlanta Braves +7.5")

    def test_same_team_at_opposite_signs_never_pairs_with_itself(self):
        """The bug this guards against: a flat abs-magnitude grouping would
        wrongly merge "Braves -1.5"/"Braves +1.5" as if they were complementary,
        when they're two different teams' independent propositions."""
        raw = [
            self._o("Atlanta Braves -1.5", 1.78),
            self._o("Atlanta Braves +1.5", 5.0),  # never listed for a real ladder, but must not pair
            self._o("San Diego Padres +1.5", 1.93),
        ]
        lines = _mlb_alt_spread_lines(raw)
        for line in lines:
            if len(line.outcomes) == 2:
                teams = {o.label.rsplit(" ", 1)[0] for o in line.outcomes}
                self.assertEqual(len(teams), 2)

    def test_suspended_outcome_is_dropped(self):
        raw = [{"title": "Atlanta Braves -1.5", "prices": [{"priceSnapshot": {"current": 0.0}}]}]
        self.assertEqual(_mlb_alt_spread_lines(raw), [])

    def test_unsigned_title_is_ignored(self):
        """The primary Line market's positive side ("San Diego Padres 1.5", no
        sign) must not be mistaken for an alt-ladder outcome if it ever ended
        up routed here -- the signed-trailing regex requires an explicit sign."""
        raw = [self._o("San Diego Padres 1.5", 1.99)]
        self.assertEqual(_mlb_alt_spread_lines(raw), [])


class TestMlbAltTotalLines(unittest.TestCase):
    """Alternate Total Runs/1st Half Alternate Total Runs: bare "Over N.N"/
    "Under N.N", no parens, no sign -- grouped by shared magnitude."""

    def _o(self, title: str, price: float) -> dict:
        return {"title": title, "status": "Active", "prices": [{"name": "Fixed", "priceSnapshot": {"current": price}}]}

    def test_groups_over_and_under_by_shared_magnitude(self):
        raw = [
            self._o("Under 14.5", 1.05),
            self._o("Over 6.5", 1.4),
            self._o("Under 6.5", 2.7),
        ]
        lines = _mlb_alt_total_lines(raw)
        by_size = sorted(lines, key=lambda line: len(line.outcomes))
        self.assertEqual(len(by_size[0].outcomes), 1)  # 14.5 has no Over listed
        self.assertEqual(by_size[0].outcomes[0].label, "Under 14.5")
        self.assertEqual({o.label for o in by_size[1].outcomes}, {"Over 6.5", "Under 6.5"})

    def test_suspended_outcome_is_dropped(self):
        raw = [{"title": "Over 6.5", "prices": [{"priceSnapshot": {"current": 0.0}}]}]
        self.assertEqual(_mlb_alt_total_lines(raw), [])


if __name__ == "__main__":
    unittest.main()

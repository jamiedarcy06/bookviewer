"""Regression tests for Pinnacle's MLB support: the pinnacle_align_key MLB
branch (baseball's markets all live on one "Regular"-units matchup, split
only by `period` -- 0 = whole game, 1 = first 5 innings, verified live by
each period's total/team_total line roughly halving), and _events_from's
per-sport league filter/tagging.

Every value below is a real one captured live off
guest.api.arcadia.pinnacle.com on 2026-07-23 -- the Atlanta Braves v San
Diego Padres matchup (id 1632589862). See docs/pinnacle_mlb.txt.
"""
import unittest

from bookviewer.bookies.pinnacle import PinnacleClient, MLB_LEAGUE_NAME
from bookviewer.props import is_verified_market, pinnacle_align_key


class TestPinnacleMlbAlignKey(unittest.TestCase):
    def test_whole_game_markets(self):
        self.assertEqual(pinnacle_align_key("Regular", "moneyline", 0), "match_winner")
        self.assertEqual(pinnacle_align_key("Regular", "spread", 0), "game_run_line")
        self.assertEqual(pinnacle_align_key("Regular", "total", 0), "game_total_runs")
        self.assertEqual(pinnacle_align_key("Regular", "team_total", 0), "team_total_runs")

    def test_first_5_innings_markets(self):
        self.assertEqual(pinnacle_align_key("Regular", "spread", 1), "first5_run_line")
        self.assertEqual(pinnacle_align_key("Regular", "total", 1), "first5_total_runs")

    def test_first_5_innings_team_total_stays_unmapped(self):
        """No first5_team_total_runs key exists in the shared vocabulary --
        conflating it with the whole-game team_total_runs key would put two
        different propositions (first-5-innings vs whole-game team total) on
        the same row."""
        self.assertEqual(
            pinnacle_align_key("Regular", "team_total", 1), "pinnacle_only:Regular:team_total:p1"
        )

    def test_period_3_stays_unmapped(self):
        """Verified live: period 3 on the "Regular" matchup is a 1st-inning-
        scoped market family -- its moneyline is a genuine 3-way (home/away/
        DRAW, since a single inning can end scoreless for both), unlike
        period 0's clean two-way. No equivalent exists in the shared
        vocabulary for any period-3 market."""
        self.assertEqual(
            pinnacle_align_key("Regular", "moneyline", 3), "pinnacle_only:Regular:moneyline:p3"
        )
        self.assertEqual(
            pinnacle_align_key("Regular", "spread", 3), "pinnacle_only:Regular:spread:p3"
        )
        self.assertEqual(
            pinnacle_align_key("Regular", "total", 3), "pinnacle_only:Regular:total:p3"
        )

    def test_regular_units_never_collides_with_tennis_map(self):
        """Tennis only ever produces "Sets"/"Games" units -- "Regular" is a
        new top-level branch, not a change to either existing one."""
        self.assertEqual(pinnacle_align_key("Sets", "moneyline", 0), "match_winner")
        self.assertEqual(pinnacle_align_key("Games", "spread", 0), "match_games_handicap")

    def test_arb_gating_of_the_mapped_keys(self):
        for key in (
            "match_winner",
            "game_run_line",
            "game_total_runs",
            "team_total_runs",
            "first5_run_line",
            "first5_total_runs",
        ):
            self.assertTrue(is_verified_market(key), key)


def _matchup(**overrides) -> dict:
    matchup = {
        "id": 1632589862,
        "parentId": None,
        "hasMarkets": True,
        "isLive": False,
        "units": "Regular",
        "startTime": "2026-07-23T16:15:00Z",
        "league": {"name": "MLB"},
        "participants": [
            {"alignment": "home", "name": "Atlanta Braves"},
            {"alignment": "away", "name": "San Diego Padres"},
        ],
    }
    matchup.update(overrides)
    return matchup


def _moneyline_market(matchup_id: int, home_price: int, away_price: int) -> dict:
    return {
        "matchupId": matchup_id,
        "type": "moneyline",
        "period": 0,
        "status": "open",
        "prices": [
            {"designation": "home", "price": home_price},
            {"designation": "away", "price": away_price},
        ],
    }


class TestEventsFromMlb(unittest.TestCase):
    def test_tags_mlb_sport_and_reads_the_moneyline(self):
        matchups = [_matchup()]
        markets = [_moneyline_market(1632589862, -248, 217)]
        events = PinnacleClient()._events_from(matchups, markets, sport="mlb", league_name="MLB")
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event.sport, "mlb")
        self.assertEqual((event.side_a, event.side_b), ("Atlanta Braves", "San Diego Padres"))
        self.assertIsNotNone(event.odds_a)
        self.assertIsNotNone(event.odds_b)

    def test_excludes_other_baseball_leagues_under_the_same_sport_id(self):
        """Baseball's sport id also carries Korea/Japan/Taiwan leagues --
        genuinely different competitions, not outrights, excluded up front."""
        matchups = [_matchup(id=999, league={"name": "Korea Professional Baseball"})]
        markets = [_moneyline_market(999, -150, 130)]
        events = PinnacleClient()._events_from(matchups, markets, sport="mlb", league_name="MLB")
        self.assertEqual(events, [])

    def test_excludes_non_game_matchups_under_the_mlb_league(self):
        """Caught live once Pinnacle came back from maintenance: a top-level
        (parentId None), 2-participant, league-name-"MLB" matchup that isn't
        a real game -- id 1632814433, "Home Runs (5 Games)" vs "Away Runs (5
        Games)", units "Daily Total" (a derivative bet on aggregate runs
        across the day's slate). Every real MLB game matchup carries units
        "Regular"; this is what actually filters the fake one out, since it
        passes every other check (hasMarkets, no parentId, league == "MLB",
        exactly 2 participants)."""
        matchups = [
            _matchup(
                id=1632814433,
                units="Daily Total",
                participants=[
                    {"alignment": "away", "name": "Away Runs (5 Games)"},
                    {"alignment": "home", "name": "Home Runs (5 Games)"},
                ],
            )
        ]
        markets = [_moneyline_market(1632814433, -150, 130)]
        events = PinnacleClient()._events_from(matchups, markets, sport="mlb", league_name="MLB")
        self.assertEqual(events, [])

    def test_tennis_default_is_unaffected_by_the_league_filter(self):
        """The league filter only applies when sport="mlb" -- a tennis sweep
        (sport left at its default) must not start requiring league name
        "MLB", which would drop every tennis matchup."""
        matchups = [_matchup(league={"name": "ATP Kitzbuhel"})]
        markets = [_moneyline_market(1632589862, -248, 217)]
        events = PinnacleClient()._events_from(matchups, markets)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].sport, "tennis")

    def test_mlb_league_name_constant(self):
        self.assertEqual(MLB_LEAGUE_NAME, "MLB")


class TestMatchUrlSportGating(unittest.TestCase):
    def test_returns_none_for_mlb(self):
        from datetime import datetime, timezone

        from bookviewer.models import NormalizedEvent

        event = NormalizedEvent(
            bookie="pinnacle",
            event_id="1632589862",
            sport="mlb",
            competition="MLB",
            start_time=datetime(2026, 7, 23, 16, 15, tzinfo=timezone.utc),
            side_a="Atlanta Braves",
            side_b="San Diego Padres",
            odds_a=1.4,
            odds_b=3.1,
        )
        self.assertIsNone(PinnacleClient.match_url(None, event))


if __name__ == "__main__":
    unittest.main()

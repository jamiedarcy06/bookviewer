"""College (NCAAB / NCAAF) identity, matching and the US sub-market vocabulary.

Pure logic -- every name below is a spelling seen live on a book on
2026-11-03 (see us_teams.COLLEGE_ALIASES and each book's mapper docstring).
"""
from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from bookviewer import us_teams
from bookviewer.matching import match_events
from bookviewer.models import NormalizedEvent
from bookviewer.props import (
    PropCategory,
    PropLine,
    PropOutcome,
    as_sport_key,
    build_outcome_rows,
    kalshi_college_align_key,
    ladbrokes_us_align_key,
    pinnacle_nba_align_key,
    pinnacle_nfl_align_key,
    playup_us_align_key,
    pointsbet_ncaaf_align_key,
    pointsbet_nfl_align_key,
    polymarket_college_align_key,
    polymarket_nfl_align_key,
    rekey_categories,
    sportsbet_nfl_align_key,
    tab_nba_align_key,
    tab_nfl_align_key,
    tradiebet_nfl_align_key,
    unibet_nfl_align_key,
    betr_nba_align_key,
    betright_nfl_align_key,
    is_verified_market,
    label_for,
)


def _code(sport, name):
    return us_teams.resolve(sport, name)


class TestCollegeIdentity(unittest.TestCase):
    def test_miami_ohio_never_collapses_into_miami(self):
        # Parentheses are kept for college: "Miami (OH)" is not "Miami".
        self.assertEqual(_code("ncaaf", "Miami (OH)"), "M-OH")
        self.assertEqual(_code("ncaaf", "Miami Ohio"), "M-OH")
        self.assertEqual(_code("ncaaf", "Miami RedHawks"), "M-OH")
        self.assertEqual(_code("ncaaf", "Miami (FL)"), "MIA")
        self.assertEqual(_code("ncaaf", "Miami Hurricanes"), "MIA")
        self.assertNotEqual(_code("ncaab", "Miami (OH) RedHawks"), _code("ncaab", "Miami Hurricanes"))

    def test_a_known_school_followed_by_another_schools_words_is_nothing(self):
        # Non-D1 schools whose names start with a D1 school's must not resolve.
        for name in ("Kansas Wesleyan Coyotes", "Indiana-Kokomo Cougars", "Texas A&M-Kingsville Javelinas",
                     "Penn State-Schuylkill Nittany Lions", "Michigan Dearborn Wolverines",
                     "Cornell College Rams", "Louisiana College Wildcats", "Mount Saint Mary Blue Knights"):
            self.assertIsNone(_code("ncaab", name), name)

    def test_a_mascot_alone_is_never_decisive(self):
        for name in ("Tigers", "Bulldogs", "Wildcats", "Broncos", "Eagles"):
            self.assertIsNone(_code("ncaaf", name), name)

    def test_school_plus_its_own_mascot_or_the_tail_of_it(self):
        self.assertEqual(_code("ncaab", "Kansas Jayhawks"), "KU")
        self.assertEqual(_code("ncaab", "Kansas State Wildcats"), "KSU")
        # Polymarket's "Evansville Aces" for ESPN's "Purple Aces".
        self.assertEqual(_code("ncaab", "Evansville Aces"), _code("ncaab", "Evansville Purple Aces"))

    def test_state_st_saint_variants(self):
        self.assertEqual(_code("ncaab", "Coppin St."), _code("ncaab", "Coppin State"))
        self.assertEqual(_code("ncaaf", "Appalachian St."), "APP")
        self.assertEqual(_code("ncaab", "Saint Joseph's"), _code("ncaab", "St. Joseph's"))

    def test_book_specific_forms(self):
        self.assertEqual(_code("ncaaf", "Mississippi"), "MISS")  # Pinnacle's Ole Miss
        self.assertEqual(_code("ncaaf", "Mississippi State"), "MSST")
        self.assertEqual(_code("ncaaf", "Ole Mississippi Rebels"), "MISS")  # Betr/BetRight
        self.assertEqual(_code("ncaaf", "Brigham Young Cougars"), "BYU")
        self.assertEqual(_code("ncaaf", "U.S. Air Force Falcons"), "AF")
        # TAB fixed-width names
        self.assertEqual(_code("ncaaf", "MississippiState"), "MSST")
        self.assertEqual(_code("ncaaf", "Nthn Illinois"), "NIU")
        self.assertEqual(_code("ncaaf", "Sthn Methodist"), "SMU")
        self.assertEqual(_code("ncaaf", "Florida Intl"), "FIU")
        # Kambi ranking prefix and division tag
        self.assertEqual(_code("ncaab", "(12) Arkansas Razorbacks"), "ARK")
        self.assertEqual(_code("ncaaf", "Sacramento State Hornets (FBS)"), "SAC")
        self.assertEqual(_code("ncaab", "Milwaukee Panthers (D1)"), "MILW")
        # Ladbrokes' acute-accent apostrophe
        self.assertEqual(_code("ncaab", "St. Joseph´s"), "JOES")
        # 2026-11-04 sweep: D1 schools books spelled their own way
        self.assertEqual(_code("ncaab", "California Berkeley Golden Bears"), "CAL")
        self.assertEqual(_code("ncaab", "MD Eastern Shore"), "UMES")
        self.assertEqual(_code("ncaab", "Queens Charlotte"), "QUC")
        self.assertEqual(_code("ncaab", "FairleighDicknsn"), "FDU")
        self.assertEqual(_code("ncaab", "MarylandEstnShre"), "UMES")
        self.assertEqual(_code("ncaab", "Nth Dakota State"), "NDSU")
        self.assertEqual(_code("ncaab", "Nth Kentucky"), "NKU")

    def test_full_name_is_the_espn_display(self):
        self.assertEqual(us_teams.full_name("ncaaf", "M-OH"), "Miami (OH) RedHawks")

    def test_december_live_spellings_keep_school_identity(self):
        for spelling, school in (
            ("Arkansas Little Rock Trojans", "Little Rock"),
            ("SE Missouri St", "Southeast Missouri State"),
            ("Cal Irvine", "UC Irvine"),
            ("IUPUI", "IU Indianapolis"),
            ("Georgia (US State)", "Georgia Bulldogs"),
        ):
            self.assertIsNotNone(_code("ncaab", spelling), spelling)
            self.assertEqual(_code("ncaab", spelling), _code("ncaab", school))
        self.assertNotEqual(_code("ncaab", "Georgia (US State)"), _code("ncaab", "Georgia State"))
        for name in ("Arkansas Little Rock Wildcats", "Penn State-Scranton Nittany Lions",
                     "Penn State-York Nittany Lions", "Haskell Jayhawks", "St. Francis IL Fighting Saints"):
            self.assertIsNone(_code("ncaab", name), name)


def _ev(bookie, sport, a, b, start, eid=None):
    return NormalizedEvent(bookie=bookie, event_id=eid or f"{bookie}-{a}-{b}", sport=sport, competition="x",
                           start_time=start, side_a=a, side_b=b, odds_a=1.9, odds_b=1.9)


class TestCollegeMatching(unittest.TestCase):
    T0 = datetime(2026, 11, 7, 17, 0, tzinfo=timezone.utc)

    def test_ncaaf_tolerates_tba_kickoff_stamps(self):
        # Kalshi's placeholder 23:00Z vs the real noon-ET kickoff: same game.
        matched, _ = match_events({
            "kalshi": [_ev("kalshi", "ncaaf", "Michigan", "Michigan St.", self.T0 + timedelta(hours=6))],
            "sportsbet": [_ev("sportsbet", "ncaaf", "Michigan State Spartans", "Michigan Wolverines", self.T0)],
        })
        self.assertEqual([sorted(g.bookies) for g in matched if len(g.bookies) > 1], [["kalshi", "sportsbet"]])

    def test_ncaab_keeps_the_3h_window(self):
        matched, _ = match_events({
            "kalshi": [_ev("kalshi", "ncaab", "Kansas", "Duke", self.T0 + timedelta(hours=6))],
            "sportsbet": [_ev("sportsbet", "ncaab", "Kansas Jayhawks", "Duke Blue Devils", self.T0)],
        })
        self.assertFalse([g for g in matched if len(g.bookies) > 1])

    def test_different_pairs_never_match_whatever_the_window(self):
        matched, _ = match_events({
            "kalshi": [_ev("kalshi", "ncaaf", "Miami (OH)", "Buffalo", self.T0)],
            "tab": [_ev("tab", "ncaaf", "Miami (FL)", "Buffalo", self.T0)],
        })
        self.assertFalse([g for g in matched if len(g.bookies) > 1])

    def test_unresolved_opponent_matches_nothing(self):
        matched, _ = match_events({
            "polymarket": [_ev("polymarket", "ncaab", "Paine Lions", "Jacksonville Dolphins", self.T0)],
            "predictfun": [_ev("predictfun", "ncaab", "Paine Lions", "Jacksonville Dolphins", self.T0)],
        })
        self.assertFalse([g for g in matched if len(g.bookies) > 1])


class TestCollegeVocabulary(unittest.TestCase):
    def test_as_sport_key(self):
        self.assertEqual(as_sport_key("nba_line", "ncaab"), "ncaab_line")
        self.assertEqual(as_sport_key("nfl_team_total_points", "ncaaf"), "ncaaf_team_total_points")
        self.assertEqual(as_sport_key("match_winner", "ncaab"), "match_winner")
        self.assertEqual(as_sport_key("sportsbet_only:Wire To Wire", "ncaab"), "sportsbet_only:Wire To Wire")
        self.assertEqual(as_sport_key("nfl_line", "ncaab"), "nfl_line")  # other family untouched

    def test_rekey_keeps_lines(self):
        line = PropLine(outcomes=[PropOutcome(label="Ohio -3.5", price=1.9), PropOutcome(label="Akron +3.5", price=1.9)])
        [cat] = rekey_categories([PropCategory(align_key="nfl_line", label="Line", lines=[line])], "ncaaf")
        self.assertEqual(cat.align_key, "ncaaf_line")
        self.assertIs(cat.lines[0], line)

    def test_kalshi_and_polymarket_college_keys(self):
        self.assertEqual(kalshi_college_align_key("KXNCAAMBSPREAD"), "ncaab_line")
        self.assertEqual(kalshi_college_align_key("KXNCAAFTOTAL"), "ncaaf_total_points")
        self.assertTrue(kalshi_college_align_key("KXNCAAWBGAME").startswith("kalshi_only:"))
        self.assertEqual(polymarket_college_align_key("spreads", "ncaaf"), "ncaaf_line")
        self.assertEqual(polymarket_college_align_key("first_half_spreads", "ncaaf"), "ncaaf_h1_line")

    def test_pointsbet_college_football_feed(self):
        self.assertEqual(pointsbet_ncaaf_align_key("Win Match Including Overtime"), "match_winner")
        self.assertEqual(pointsbet_ncaaf_align_key("Handicap Betting"), "ncaaf_line")
        self.assertEqual(pointsbet_ncaaf_align_key("Total Points Over/Under"), "ncaaf_total_points")
        # The 3-way regulation result must never be the moneyline.
        self.assertTrue(pointsbet_ncaaf_align_key("Win Match Normal Time").startswith("pointsbet_only:"))

    def test_college_keys_are_labelled_and_verified(self):
        for key in ("ncaab_line", "ncaab_total_points", "ncaaf_line", "ncaaf_h1_line", "ncaab_team_total_points"):
            self.assertNotEqual(label_for(key, "FALLBACK"), "FALLBACK", key)
            self.assertTrue(is_verified_market(key), key)
        # Men's college basketball has no quarters: no ncaab_q1 vocabulary.
        self.assertEqual(label_for("ncaab_q1_line", "FALLBACK"), "FALLBACK")


class TestUsSubmarketMappers(unittest.TestCase):
    def test_sportsbet(self):
        self.assertEqual(sportsbet_nfl_align_key("Alternate Handicap"), "nfl_line")
        self.assertEqual(sportsbet_nfl_align_key("Alternate Total Points"), "nfl_total_points")
        self.assertEqual(sportsbet_nfl_align_key("First Half Handicap"), "nfl_h1_line")
        self.assertEqual(sportsbet_nfl_align_key("1st Quarter Total"), "nfl_q1_total_points")
        self.assertEqual(sportsbet_nfl_align_key("Will there be Overtime?"), "nfl_overtime")
        for name in ("Second Half Handicap", "1st Quarter Winner", "Handicap Betting (Inc. Tie)", "2nd Quarter Total"):
            self.assertTrue(sportsbet_nfl_align_key(name).startswith("sportsbet_only:"), name)

    def test_ladbrokes_team_total_needs_a_real_team_and_no_period(self):
        self.assertEqual(ladbrokes_us_align_key("Akron Zips Total", "ncaaf"), "ncaaf_team_total_points")
        self.assertEqual(ladbrokes_us_align_key("1st Half Total", "ncaaf"), "ncaaf_h1_total_points")
        self.assertTrue(ladbrokes_us_align_key("1st Half Akron Zips Total", "ncaaf").startswith("ladbrokes_only:"))
        self.assertTrue(ladbrokes_us_align_key("Total Bands (OT not incl) Total", "ncaab").startswith("ladbrokes_only:"))
        self.assertEqual(ladbrokes_us_align_key("Game to go into overtime", "nfl"), "nfl_overtime")

    def test_playup(self):
        self.assertEqual(playup_us_align_key("Total Detroit Pistons Points Over/Under", "nba"), "nba_team_total_points")
        self.assertEqual(playup_us_align_key("Ohio Total Points O/U", "ncaaf"), "ncaaf_team_total_points")
        self.assertTrue(playup_us_align_key("1st Half Ohio Total Points O/U", "ncaaf").startswith("playup_only:"))
        self.assertEqual(playup_us_align_key("1st Quarter Line", "nfl"), "nfl_q1_line")

    def test_kambi_tab_bluebet_pointsbet_tradiebet(self):
        self.assertEqual(unibet_nfl_align_key("Handicap - 1st Half"), "nfl_h1_line")
        self.assertEqual(unibet_nfl_align_key("Total Points by Baltimore Ravens - Including Overtime"), "nfl_team_total_points")
        self.assertTrue(unibet_nfl_align_key("Total Points by Baltimore Ravens - 1st Half").startswith("unibet_only:"))
        self.assertEqual(tab_nfl_align_key("Pick Your Own Line"), "nfl_line")
        self.assertEqual(tab_nba_align_key("Home Total Points O/U"), "nba_team_total_points")
        self.assertTrue(tab_nba_align_key("Home Total Points").startswith("tab_only:"))  # banded
        self.assertEqual(betr_nba_align_key("First Half Point Spread"), "nba_h1_line")
        self.assertEqual(betright_nfl_align_key("Total Points Over/Under"), "nfl_total_points")
        self.assertEqual(pointsbet_nfl_align_key("AWAYTEAM Total"), "nfl_team_total_points")
        self.assertTrue(pointsbet_nfl_align_key("AWAYTEAM Total 1st Half").startswith("pointsbet_only:"))
        self.assertEqual(tradiebet_nfl_align_key("1st Quarter Point Spread -2.5"), "nfl_q1_line")
        self.assertTrue(tradiebet_nfl_align_key("1st Half Money Line").startswith("tradiebet_only:"))

    def test_pinnacle_periods_football_only(self):
        self.assertEqual(pinnacle_nfl_align_key("Regular", "spread", 1), "nfl_h1_line")
        self.assertEqual(pinnacle_nfl_align_key("Regular", "total", 3), "nfl_q1_total_points")
        self.assertEqual(pinnacle_nfl_align_key("Regular", "team_total", 0), "nfl_team_total_points")
        self.assertTrue(pinnacle_nfl_align_key("Regular", "moneyline", 1).startswith("pinnacle_only:"))
        # Basketball periods are unverified: never aligned.
        self.assertTrue(pinnacle_nba_align_key("Regular", "spread", 1).startswith("pinnacle_only:"))

    def test_polymarket(self):
        self.assertEqual(polymarket_nfl_align_key("q1_spreads"), "nfl_q1_line")
        self.assertEqual(polymarket_nfl_align_key("team_totals"), "nfl_team_total_points")
        self.assertTrue(polymarket_nfl_align_key("second_half_spreads").startswith("polymarket_only:"))
        self.assertTrue(polymarket_nfl_align_key("first_half_team_totals").startswith("polymarket_only:"))


class TestTeamTotalsCluster(unittest.TestCase):
    def test_every_books_spelling_lands_on_one_row_per_team(self):
        def line(*pairs):
            return PropLine(outcomes=[PropOutcome(label=lab, price=p) for lab, p in pairs])
        lines = {
            "sportsbet": [line(("JAX Jaguars Over 26.5", 1.88), ("JAX Jaguars Under 26.5", 1.85)),
                          line(("BAL Ravens Over 16.5", 1.92), ("BAL Ravens Under 16.5", 1.81))],
            "unibet": [line(("Jacksonville Jaguars Over 26.5", 1.96), ("Jacksonville Jaguars Under 26.5", 1.86))],
            "polymarket": [line(("Jaguars Over 26.5", 1.9), ("Jaguars Under 26.5", 1.9))],
            "tab": [line(("Baltimore Over 16.5", 1.95), ("Baltimore Under 16.5", 1.8))],
        }
        rows = build_outcome_rows(lines, list(lines), sport="nfl", align_key="nfl_team_total_points")
        by_label = {r["label"] if isinstance(r, dict) else r.label: r for r in rows}
        text = repr(rows)
        # Four rows: each team's Over and Under -- never a merged Over 26.5/16.5.
        self.assertEqual(len(rows), 4, text)
        self.assertTrue(any("Jacksonville Jaguars" in k and "Over" in k for k in by_label), by_label.keys())
        self.assertTrue(any("Baltimore Ravens" in k and "Under" in k for k in by_label), by_label.keys())


class TestBetfairLadderFloor(unittest.TestCase):
    def test_min_price_rung_is_dropped(self):
        from bookviewer.bookies.betfair import _ladder_outcome

        dead = {"ex": {"availableToBack": [{"price": 1.01, "size": 5.0}], "availableToLay": [{"price": 990, "size": 1}]}}
        live = {"ex": {"availableToBack": [{"price": 1.95, "size": 50.0}], "availableToLay": [{"price": 2.0, "size": 30}]}}
        self.assertIsNone(_ladder_outcome("Over 240.5", dead))
        self.assertIsNotNone(_ladder_outcome("Over 218.5", live))


if __name__ == "__main__":
    unittest.main()


class TestTeamRowsResolveRawSpelling:
    """Row clustering resolves a team from the book's own spelling, not from
    the normalised subject ("texas a m" never resolved), and a "(D1)" tag is
    not a line (caught live 2026-11-04)."""

    def test_team_subject_raw_keeps_punctuation(self):
        from bookviewer.props import _team_subject_raw
        from bookviewer import us_teams

        cases = [
            ("ncaaf", "Texas A&M Aggies -3.5", "TA&M"),
            ("ncaaf", "Hawai'i Rainbow Warriors +7", "HAW"),
            ("ncaab", "Saint Mary's Gaels Over 70.5", "SMC"),
            ("ncaaf", "#9 Alabama Crimson Tide", "ALA"),
            ("ncaab", "Milwaukee Panthers (D1) (+4.5)", "MILW"),
        ]
        for sport, label, code in cases:
            assert us_teams.resolve(sport, _team_subject_raw(label)) == code, label
        assert _team_subject_raw("Over 220.5") == ""

    def test_d1_tag_is_not_a_point(self):
        from bookviewer.props import extract_point

        assert extract_point("Milwaukee Panthers (D1)") is None
        assert extract_point("Milwaukee Panthers (D1) -4.5") == -4.5
        assert extract_point("Merida (-3.5)") == -3.5

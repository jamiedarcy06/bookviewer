"""NFL period moneylines, three-ways and novelty game markets (us_player_props
GAME_RULES) -- every label shape copied from the live JAX @ BAL board,
2026-11-04."""
from __future__ import annotations

from bookviewer.bookies.unibet import UnibetClient
from bookviewer.props import PropCategory, PropLine, PropOutcome, build_outcome_rows, is_verified_market
from bookviewer.us_player_props import defense_label, normalize_categories

SIDES = ["Baltimore Ravens", "Jacksonville Jaguars"]


def cat(key, *pairs, label=None):
    return PropCategory(align_key=key, label=label or key, lines=[PropLine([PropOutcome(l, p) for l, p in pairs])])


def norm(book, *cats):
    return {c.align_key: c for c in normalize_categories(book, "nfl", list(cats))}


def labels(c):
    return [o.label for line in c.lines for o in line.outcomes]


def rows(key, by_book):
    return {
        r.label: set(r.prices)
        for r in build_outcome_rows(by_book, list(by_book), key, format_cells=False, canonical_subjects=SIDES, sport="nfl")
    }


class TestPeriodMoneylines:
    def test_tie_refund_books_share_a_row_polymarket_does_not(self):
        lines = {}
        for book, key, legs in [
            ("sportsbet", "sportsbet_only:1st Half Winner", [("Baltimore Ravens", 3.78), ("Jacksonville Jaguars", 1.25)]),
            ("ladbrokes", "ladbrokes_only:1st Half Head To Head", [("Baltimore Ravens", 3.4), ("Jacksonville Jaguars", 1.3)]),
            ("tab", "tab_only:1st Half Head to Head", [("Baltimore", 3.4), ("Jacksonville", 1.28)]),
            ("pinnacle", "pinnacle_only:moneyline:p1", [("Baltimore Ravens", 3.64), ("Jacksonville Jaguars", 1.315)]),
            ("unibet", "unibet_only:Draw No Bet - 1st Half", [("Baltimore Ravens", 3.55), ("Jacksonville Jaguars", 1.3)]),
            ("polymarket", "polymarket_only:first_half_moneyline", [("Ravens", 3.9), ("Jaguars", 1.35)]),
        ]:
            out = norm(book, cat(key, *legs))
            for k, c in out.items():
                lines.setdefault(k, {})[book] = c.lines
        assert set(lines["nfl_h1_moneyline"]) == {"sportsbet", "ladbrokes", "tab", "pinnacle", "unibet"}
        # Polymarket pays 50-50 on a tied half: its own key, never this row.
        assert set(lines["nfl_h1_moneyline_5050"]) == {"polymarket"}
        got = rows("nfl_h1_moneyline", lines["nfl_h1_moneyline"])
        assert got == {
            "Baltimore Ravens": {"sportsbet", "ladbrokes", "tab", "pinnacle", "unibet"},
            "Jacksonville Jaguars": {"sportsbet", "ladbrokes", "tab", "pinnacle", "unibet"},
        }
        assert is_verified_market("nfl_h1_moneyline")

    def test_quarter_moneylines(self):
        out = norm("pointsbet", cat("pointsbet_only:Moneyline 3rd Quarter", ("Baltimore Ravens", 2.65), ("Jacksonville Jaguars", 1.44)))
        assert "nfl_q3_moneyline" in out
        out = norm("pinnacle", cat("pinnacle_only:moneyline:p3", ("Baltimore Ravens", 2.96), ("Jacksonville Jaguars", 1.43)))
        assert "nfl_q1_moneyline" in out

    def test_tradiebet_untagged_second_half_left_alone(self):
        out = norm("tradiebet", cat("tradiebet_only:2nd Half Money Line", ("Baltimore Ravens", 3.0), ("Jacksonville Jaguars", 1.34)))
        assert "tradiebet_only:2nd Half Money Line" in out


class TestThreeWaysAndNeither:
    def test_tie_legs_cluster_across_draw_and_tie_spellings(self):
        lines = {}
        for book, key, legs in [
            ("betr", "betr_only:1st Half Result", [("Baltimore Ravens", 3.75), ("Draw", 10.0), ("Jacksonville Jaguars", 1.36)]),
            ("tab", "tab_only:1st Half Result", [("Baltimore", 3.6), ("Tie", 13.0), ("Jacksonville", 1.36)]),
            ("unibet", "unibet_only:1st Half", [("Baltimore Ravens", 3.75), ("Draw", 10.5), ("Jacksonville Jaguars", 1.38)]),
        ]:
            for k, c in norm(book, cat(key, *legs)).items():
                lines.setdefault(k, {})[book] = c.lines
        got = rows("nfl_h1_result", lines["nfl_h1_result"])
        assert got["Tie"] == {"betr", "tab", "unibet"}
        assert got["Baltimore Ravens"] == {"betr", "tab", "unibet"}

    def test_race_to_neither(self):
        lines = {}
        for book, key, legs in [
            ("ladbrokes", "ladbrokes_only:Race to 35 Points", [("Neither Team", 1.11), ("Jacksonville Jaguars", 5.8), ("Baltimore Ravens", 81.0)]),
            ("pointsbet", "pointsbet_only:Race to 35 Points", [("Baltimore Ravens", 29.0), ("Jacksonville Jaguars", 4.75), ("Neither", 1.18)]),
            ("unibet", "unibet_only:First to 35 Points (Draw: No Teams to Reach 35) - Including Overtime",
             [("Draw", 1.13), ("Baltimore Ravens", 29.0), ("Jacksonville Jaguars", 5.4)]),
        ]:
            for k, c in norm(book, cat(key, *legs)).items():
                lines.setdefault(k, {})[book] = c.lines
        assert rows("nfl_race_to_35", lines["nfl_race_to_35"])["Neither"] == {"ladbrokes", "pointsbet", "unibet"}

    def test_tribet_number_checked_against_each_leg(self):
        sb = norm("sportsbet", cat("sportsbet_only:Tri-Bet", ("Jacksonville Jaguars -7.5", 1.64), ("Either Team 7 or Less", 2.4),
                                   ("Baltimore Ravens -7.5", 13.0)))
        assert labels(sb["nfl_tribet_7"]) == ["Jacksonville Jaguars", "Neither", "Baltimore Ravens"]
        tab = norm("tab", cat("tab_only:Tri Bet 1-7", ("Baltimore by 8+", 13.0), ("Either Team By 7 or Less", 2.45), ("Jacksonville by 8+", 1.65)))
        assert labels(tab["nfl_tribet_7"]) == ["Baltimore", "Neither", "Jacksonville"]
        br = norm("betright", cat("betright_only:Tribet 6.5", ("Baltimore Ravens Win By 7+", 9.0), ("Jacksonville Jaguars Win By 7+", 1.58),
                                  ("Any Other Result", 2.9)))
        assert labels(br["nfl_tribet_6"]) == ["Baltimore Ravens", "Jacksonville Jaguars", "Neither"]
        # a leg whose own number disagrees with the market's N is dropped
        bad = norm("tab", cat("tab_only:Tri Bet 1-7", ("Baltimore by 9+", 13.0), ("Either Team By 7 or Less", 2.45)))
        assert labels(bad["nfl_tribet_7"]) == ["Neither"]

    def test_both_teams_points_betr_each_team_over_is_the_yes_leg(self):
        out = norm("betr", cat("betr_only:Match both teams points under/over", ("Each Team Over 14.5", 2.2), ("Each Team Under 14.5", 9.5)))
        assert labels(out["nfl_both_teams_points_15"]) == ["Yes"]  # "Each Team Under" is not the No leg
        out = norm("ladbrokes", cat("ladbrokes_only:Both teams to score 21+ points", ("No", 1.18), ("Yes", 4.6)))
        assert labels(out["nfl_both_teams_points_21"]) == ["No", "Yes"]


class TestTeamsFromHomeAway:
    def test_team_odd_even_not_merged(self):
        br = norm("betright", cat("betright_only:Home Team Total Points (Odd/Even)", ("Even", 1.89), ("Odd", 1.91),
                                  label="Baltimore Ravens Total Points Odd/Even"))
        td = norm("tradiebet", cat("tradiebet_only:Home Team Total Points Odd/Even (Including Overtime)",
                                   ("Baltimore Ravens Odd", 1.83), ("Baltimore Ravens Even", 1.83)))
        got = rows("nfl_team_total_odd_even", {"betright": br["nfl_team_total_odd_even"].lines,
                                               "tradiebet": td["nfl_team_total_odd_even"].lines})
        assert got == {"Baltimore Ravens Even": {"betright", "tradiebet"}, "Baltimore Ravens Odd": {"betright", "tradiebet"}}

    def test_betr_home_team_needs_its_label_team(self):
        ok = norm("betr", cat("betr_only:Home Team Total Points Over/Under", ("Over 14.5", 1.92), ("Under 14.5", 1.82),
                              label="Baltimore Ravens Team Total Points Over/Under"))
        assert labels(ok["nfl_team_total_points"]) == ["Baltimore Ravens Over 14.5", "Baltimore Ravens Under 14.5"]
        bare = norm("betr", cat("betr_only:Home Team Total Points Over/Under", ("Over 14.5", 1.92),
                                label="Home Team Total Points Over/Under"))
        assert "betr_only:Home Team Total Points Over/Under" in bare


class TestDisplayOnly:
    def test_htft_kambi_codes_and_books(self):
        assert UnibetClient._label({"type": "OT_UNTYPED", "label": "1/X"}, "Baltimore Ravens", "Jacksonville Jaguars", None, False) \
            == "Baltimore Ravens/Draw"
        lines = {}
        for book, key, legs in [
            ("pointsbet", "pointsbet_only:Halftime/Full Time", [("Baltimore Ravens - Tie", 36.0)]),
            ("betr", "betr_only:Half-time/Normal-time", [("Baltimore Ravens/Draw", 29.0)]),
            ("unibet", "unibet_only:Half Time/Full Time - End of Quarter 4", [("Baltimore Ravens/Draw", 41.0)]),
        ]:
            for k, c in norm(book, cat(key, *legs)).items():
                lines.setdefault(k, {})[book] = c.lines
        got = rows("nfl_half_time_full_time", lines["nfl_half_time_full_time"])
        assert got == {"Baltimore Ravens / Draw": {"pointsbet", "betr", "unibet"}}
        assert not is_verified_market("nfl_half_time_full_time")

    def test_margin_bands_keep_their_band(self):
        lines = {}
        for book, key, legs in [
            ("pointsbet", "pointsbet_only:Winning Margin", [("Jacksonville Jaguars (7-12)", 4.2)]),
            ("tab", "tab_only:Winning Margin", [("Jacksonville by 7-12", 4.25), ("Jacksonville by 1-6", 4.25), ("Tie", 151.0)]),
            ("betright", "betright_only:Margin", [("Jacksonville Jaguars 1-7", 3.5), ("Draw", 101.0)]),
            ("polymarket", "polymarket_only:exact_margin", [("Jaguars by 7-12", 5.0)]),
        ]:
            for k, c in norm(book, cat(key, *legs)).items():
                lines.setdefault(k, {})[book] = c.lines
        got = rows("nfl_winning_margin", lines["nfl_winning_margin"])
        assert {"pointsbet", "tab", "polymarket"} in got.values()  # the 7-12 band
        assert {"betright"} in got.values() and {"tab"} in got.values()  # 1-7 and 1-6 apart
        assert {"tab", "betright"} in got.values()  # Draw

    def test_defense_legs_resolve_to_the_team(self):
        for raw in ("Jaguars Defence (Jacksonville Jaguars)", "Jacksonville Defense", "Jacksonville Jaguars D/St"):
            assert defense_label(raw, "nfl") == "Jacksonville Jaguars D/ST"
        assert defense_label("Mark Andrews", "nfl") is None
        assert defense_label("Jacksonville Defense", None) is None

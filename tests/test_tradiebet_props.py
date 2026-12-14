"""Regression tests for tradiebet_align_key plus the parts of
bookies/tradiebet.py that have to be right before any of its prices can be
trusted: the same-game-multi filter, the abbreviated-name rewrite, and the
Match Result parse.

Every string and payload shape below is real, taken from a live sweep of
tradiebet's whole tennis board (187 fixtures, 116 of them open) and from
hars/www.tradie.bet_Archive [26-07-20 22-55-40].har -- see docs/tradiebet.txt.
"""
import unittest
from datetime import datetime, timezone

from bookviewer.bookies.tradiebet import (
    TradiebetClient,
    _competition,
    _encode_event_id,
    _full_name_label,
    _to_normalized,
)
from bookviewer.props import tradiebet_align_key

# Rocha v Martinez, ATP Estoril -- the shape every event in the listing has.
_EVENT = {
    "EventKey": "14180430",
    "EventType": "tennis",
    "EventSubType": "atp-estoril",
    "MasterEventKey": "180508-1541107",
    "StartTime": "1784561400000",
    "Name": "Henrique Rocha v Pedro Martinez",
    "Open": True,
    "Visible": True,
    "Competitors": [{"Name": "Rocha, H"}, {"Name": "Martinez, P"}],
}
_NAMES = [("Rocha, H", "Henrique Rocha"), ("Martinez, P", "Pedro Martinez")]


def _outcome(name: str, price: float | None, market_type: str = "straight", **extra) -> dict:
    prices = [] if price is None else [{"MarketType": market_type, "WinPrice": price}]
    return {"Name": name, "Scratched": False, "Points": 0, "Prices": prices, **extra}


def _market(description: str, outcomes: list[dict], market_type: str = "straight", status: str = "Open") -> dict:
    return {
        "Description": description,
        "MarketTypes": [market_type],
        "Status": status,
        "Outcomes": outcomes,
    }


class TestTradiebetAlignKey(unittest.TestCase):
    def test_match_level_markets(self):
        self.assertEqual(tradiebet_align_key("Match Result"), "match_winner")
        self.assertEqual(tradiebet_align_key("Set Betting"), "match_set_betting")

    def test_each_ladder_rung_is_its_own_market_and_shares_one_key(self):
        """Tradiebet spells the line into the market name, so a whole ladder
        arrives as several markets that must all land on the same key."""
        self.assertEqual(tradiebet_align_key("Set Handicap -1.5"), "match_set_handicap")
        self.assertEqual(tradiebet_align_key("Set Handicap +1.5"), "match_set_handicap")
        self.assertEqual(tradiebet_align_key("Handicap Games -2.5"), "match_games_handicap")
        self.assertEqual(tradiebet_align_key("Handicap Games +6.5"), "match_games_handicap")
        self.assertEqual(tradiebet_align_key("Total Games Over/Under +21.5"), "match_total_games")
        self.assertEqual(tradiebet_align_key("Total Games Over/Under +17.5"), "match_total_games")

    def test_odd_or_even_never_joins_the_total_games_ladder(self):
        """Shares the "Total Games" wording with the Over/Under ladder while
        being an entirely different proposition -- the anchored
        "Total Games Over/Under" prefix is what keeps them apart. Offered on
        90 of the 116 open fixtures, so this collision is the common case,
        not an edge one."""
        self.assertEqual(
            tradiebet_align_key("Total Games Odd Or Even"), "tradiebet_only:Total Games Odd Or Even"
        )

    def test_same_game_multi_vocabulary_stays_unaligned(self):
        """These names exist only on tradiebet's SGM feed, whose legs aren't
        singly backable and are dropped before any key is asked for. Should a
        straight market ever surface under one, it renders unpaired rather
        than being guessed into the shared vocabulary."""
        self.assertEqual(tradiebet_align_key("Match Winner"), "tradiebet_only:Match Winner")
        self.assertEqual(tradiebet_align_key("Set 1 Winner"), "tradiebet_only:Set 1 Winner")
        self.assertEqual(
            tradiebet_align_key("Playera Games Won Over Under"),
            "tradiebet_only:Playera Games Won Over Under",
        )
        self.assertEqual(
            tradiebet_align_key("Match Handicap Games"), "tradiebet_only:Match Handicap Games"
        )


class TestFullNameLabel(unittest.TestCase):
    def test_abbreviation_replaced_but_suffix_kept(self):
        self.assertEqual(_full_name_label("Rocha, H", _NAMES), "Henrique Rocha")
        self.assertEqual(_full_name_label("Rocha, H +2.5", _NAMES), "Henrique Rocha +2.5")
        self.assertEqual(_full_name_label("Martinez, P 2-0", _NAMES), "Pedro Martinez 2-0")

    def test_outcomes_naming_no_player_are_untouched(self):
        for label in ("Over 21.5", "Under 21.5", "Odd", "Even"):
            self.assertEqual(_full_name_label(label, _NAMES), label)

    def test_doubles_pair_gets_the_spaced_full_form(self):
        """Tradiebet joins a doubles pair with a bare "/" and abbreviates each
        half; the fixture name spells both out. The spaced " / " form is what
        the other bookies quote, and props._subject_tokens splits on the slash
        either way."""
        names = [
            ("Johnson, Luke/Zielinski, Jan", "Luke Johnson / Jan Zielinski"),
            ("Droguet, T/Jacquet, K", "Titouan Droguet / Kyrian Jacquet"),
        ]
        self.assertEqual(
            _full_name_label("Droguet, T/Jacquet, K 2-1", names),
            "Titouan Droguet / Kyrian Jacquet 2-1",
        )

    def test_longer_abbreviation_wins_when_one_prefixes_the_other(self):
        names = [("Faria, J", "Jaime Faria"), ("Faria, Jo", "Joao Faria")]
        self.assertEqual(_full_name_label("Faria, Jo -1.5", names), "Joao Faria -1.5")


class TestCompetition(unittest.TestCase):
    def test_year_and_round_stripped(self):
        self.assertEqual(_competition("2026 ATP Kitzbuhel - Round 1"), "ATP Kitzbuhel")
        self.assertEqual(_competition("2026 WTA Palermo 125K Series - Round 1"), "WTA Palermo 125K Series")

    def test_unrecognised_shape_left_alone(self):
        self.assertEqual(_competition("ATP Estoril - Final"), "ATP Estoril - Final")


class TestToNormalized(unittest.TestCase):
    def test_reads_match_result_and_full_names(self):
        head_to_head = _market(
            "Match Result", [_outcome("Rocha, H", 1.78), _outcome("Martinez, P", 1.96)]
        )["Outcomes"]
        market = {"Status": "Open", "IsLive": False, "Outcomes": head_to_head}
        event = _to_normalized(_EVENT, "ATP Estoril", market)
        self.assertEqual(event.side_a, "Henrique Rocha")
        self.assertEqual(event.side_b, "Pedro Martinez")
        self.assertEqual(event.odds_a, 1.78)
        self.assertEqual(event.odds_b, 1.96)
        self.assertEqual(
            event.start_time, datetime(2026, 7, 20, 15, 30, tzinfo=timezone.utc)
        )

    def test_odds_keyed_on_outcome_name_not_position(self):
        """The Match Result outcomes are listed in either order and numbered
        off a per-event counter that keeps climbing across markets, so nothing
        positional can be relied on."""
        market = {
            "Status": "Open",
            "Outcomes": [_outcome("Martinez, P", 1.96), _outcome("Rocha, H", 1.78)],
        }
        event = _to_normalized(_EVENT, "ATP Estoril", market)
        self.assertEqual((event.odds_a, event.odds_b), (1.78, 1.96))

    def test_suspended_market_leaves_odds_blank(self):
        market = {
            "Status": "Suspended",
            "Outcomes": [_outcome("Rocha, H", 1.78), _outcome("Martinez, P", 1.96)],
        }
        event = _to_normalized(_EVENT, "ATP Estoril", market)
        self.assertIsNone(event.odds_a)
        self.assertIsNone(event.odds_b)

    def test_fixture_with_no_market_still_listed(self):
        event = _to_normalized(_EVENT, "ATP Estoril", None)
        self.assertIsNotNone(event)
        self.assertIsNone(event.odds_a)


class TestMatchUrl(unittest.TestCase):
    def test_url_built_from_event_type_subtype_and_keys(self):
        """Confirmed live (2026-07-23) against a real address-bar URL: WTA
        Prague Doubles, Gamarra Martins/Ninomiya v Kovackova/Kovackova ->
        https://www.tradie.bet/markets/sport/tennis/wta-prague-doubles/
        180536-1541330/14181679 -- every segment matched the fixture's own
        EventType/EventSubType/MasterEventKey/EventKey byte-for-byte."""
        event = {
            "EventKey": "14181679",
            "EventType": "tennis",
            "EventSubType": "wta-prague-doubles",
            "MasterEventKey": "180536-1541330",
            "StartTime": "1784808000000",
            "Name": "Ingrid Gamarra Martins / Makoto Ninomiya v Alena Kovackova / Jana Kovackova",
            "Open": True,
            "Visible": True,
            "Competitors": [
                {"Name": "Gamarra Martins, Ingrid/Ninomiya, Makoto"},
                {"Name": "Kovackova, Alena/Kovackova, Jana"},
            ],
        }
        normalized = _to_normalized(event, "WTA Prague Doubles", None)
        url = TradiebetClient().match_url(normalized)
        self.assertEqual(
            url,
            "https://www.tradie.bet/markets/sport/tennis/wta-prague-doubles/180536-1541330/14181679",
        )


class TestFetchMatchProps(unittest.TestCase):
    def setUp(self):
        self.client = TradiebetClient()
        self.event_id = _encode_event_id("14180430", "tennis", "atp-estoril", "180508-1541107", _NAMES)

    def _props(self, markets):
        self.client._get = lambda url: {"Markets": markets}  # noqa: ARG005
        return {category.align_key: category for category in self.client.fetch_match_props(self.event_id)}

    def test_same_game_multi_markets_are_dropped(self):
        """The headline guard: SGM legs are priced propositions that can only
        go into a multi, never be backed alone, and they arrive in the same
        response under a richer-looking vocabulary. Reading them would
        fabricate arbs out of bets nobody can place."""
        props = self._props(
            [
                _market("Match Result", [_outcome("Rocha, H", 1.78), _outcome("Martinez, P", 1.96)]),
                _market(
                    "Match Winner",
                    [
                        _outcome("Rocha", 1.8, market_type="same-game-multi"),
                        _outcome("Martinez", 1.9, market_type="same-game-multi"),
                    ],
                    market_type="same-game-multi",
                ),
                _market(
                    "Set 1 Winner",
                    [_outcome("Rocha", 1.95, market_type="same-game-multi")],
                    market_type="same-game-multi",
                ),
            ]
        )
        self.assertEqual(list(props), ["match_winner"])
        self.assertEqual(
            [o.label for o in props["match_winner"].lines[0].outcomes],
            ["Henrique Rocha", "Pedro Martinez"],
        )

    def test_non_open_markets_are_dropped(self):
        props = self._props(
            [
                _market(
                    "Handicap Games -2.5",
                    [_outcome("Rocha, H +2.5", 1.94), _outcome("Martinez, P -2.5", 1.77)],
                    status="Suspended",
                ),
                _market(
                    "Handicap Games -1.5",
                    [_outcome("Rocha, H +1.5", 1.77), _outcome("Martinez, P -1.5", 1.94)],
                ),
            ]
        )
        self.assertEqual(list(props), ["match_games_handicap"])
        self.assertEqual(len(props["match_games_handicap"].lines), 1)

    def test_each_ladder_rung_is_its_own_line(self):
        """One PropLine is a claim that those legs are a mutually exclusive,
        exhaustive market. Tradiebet hands each rung over as its own market,
        so the claim holds rung by rung with no splitting needed."""
        props = self._props(
            [
                _market(
                    "Total Games Over/Under +21.5",
                    [_outcome("Over 21.5", 1.77), _outcome("Under 21.5", 1.94)],
                ),
                _market(
                    "Total Games Over/Under +22.5",
                    [_outcome("Over 22.5", 2.04), _outcome("Under 22.5", 1.7)],
                ),
            ]
        )
        lines = props["match_total_games"].lines
        self.assertEqual([[o.label for o in line.outcomes] for line in lines],
                         [["Over 21.5", "Under 21.5"], ["Over 22.5", "Under 22.5"]])

    def test_unpriced_leg_leaves_a_one_legged_line_rather_than_a_false_market(self):
        """A 0.0 WinPrice means "pulled", not "even money". The surviving leg
        still renders, but a single leg forms no candidate market in
        build_outcome_rows, so it can't be read as an exhaustive one."""
        props = self._props(
            [
                _market(
                    "Set Handicap -1.5",
                    [_outcome("Rocha, H +1.5", 2.09), _outcome("Martinez, P -1.5", 0)],
                )
            ]
        )
        outcomes = props["match_set_handicap"].lines[0].outcomes
        self.assertEqual([o.label for o in outcomes], ["Henrique Rocha +1.5"])

    def test_unmapped_market_keeps_its_own_label(self):
        props = self._props(
            [_market("Total Games Odd Or Even", [_outcome("Even", 1.8), _outcome("Odd", 1.87)])]
        )
        category = props["tradiebet_only:Total Games Odd Or Even"]
        self.assertEqual(category.label, "Total Games Odd Or Even")


if __name__ == "__main__":
    unittest.main()

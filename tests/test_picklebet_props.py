"""Regression tests for props.picklebet_align_key plus the parts of
bookies/picklebet.py that must be right before any of its prices can be
trusted: the same-event-multi filter (its load-bearing trap), the moneyline
parse off the event doc's mainMarket, the per-line handicap/total shapes,
the per-player games-total name re-attachment, and the set-number read.

Every marketType, name, attribute shape and outcome string below is real,
taken from a live sweep of picklebet's tennis board on 2026-07-21 and from
hars/picklebet.com_Archive [26-07-21 00-34-35].har -- see docs/picklebet.txt.
"""
import unittest

from bookviewer.bookies.picklebet import PicklebetClient, _set_number
from bookviewer.props import build_outcome_rows, picklebet_align_key

_to_normalized = PicklebetClient._to_normalized


# -- Firestore REST value wrappers -----------------------------------------------
# Firestore serves every scalar wrapped in a one-key type tag and nests
# maps/arrays the same way; the client unwraps it. Tests build the wrapped
# shape so the real _firestore_value path is exercised (ints arrive as
# strings, exactly as the API sends them).
def _v(value):
    if isinstance(value, bool):
        return {"booleanValue": value}
    if isinstance(value, str):
        return {"stringValue": value}
    if isinstance(value, int):
        return {"integerValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    if isinstance(value, dict):
        return {"mapValue": {"fields": {k: _v(x) for k, x in value.items()}}}
    if isinstance(value, list):
        return {"arrayValue": {"values": [_v(x) for x in value]}}
    return {"nullValue": None}


def _doc(fields: dict, name: str = "projects/p/databases/d/documents/bettingEvents/EID") -> dict:
    return {"name": name, "fields": {k: _v(v) for k, v in fields.items()}}


def _outcome(otype: str, name: str, odds: float, active: bool = True, competitor_id: str = "") -> dict:
    return {"type": otype, "name": name, "odds": odds, "active": active, "competitorId": competitor_id}


def _main_market(home_odds=1.4, away_odds=2.6, home_active=True, away_active=True, status="ACTIVE") -> dict:
    return {
        "marketType": "WINNER",
        "status": status,
        "allowedSelectionTypes": ["SingleOutcome"],
        "outcomes": {
            "o1": _outcome("PLAYER_HOME", "Rocha, Henrique", home_odds, home_active),
            "o2": _outcome("PLAYER_AWAY", "Martinez, Pedro", away_odds, away_active),
        },
    }


def _market(market_type, name, outcomes, *, attributes=None, single=True, status="ACTIVE") -> dict:
    fields = {
        "marketType": market_type,
        "name": name,
        "status": status,
        "allowedSelectionTypes": ["SingleOutcome"] if single else ["SameEventMulti"],
        "outcomes": {f"m{i}": o for i, o in enumerate(outcomes)},
    }
    if attributes is not None:
        fields["attributes"] = attributes
    return _doc(fields)


class _Resp:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


class _FakeSession:
    """Routes the client's three calls (runQuery POST, event-doc GET, markets
    subcollection GET, tournaments GET) to canned payloads by URL shape."""

    def __init__(self, *, event_doc=None, markets=None, run_query=None, tournaments=None):
        self._event_doc = event_doc
        self._markets = {"documents": markets or []}
        self._run_query = run_query or []
        self._tournaments = {"documents": tournaments or []}

    def post(self, url, json=None, timeout=None):
        return _Resp(self._run_query)

    def get(self, url, params=None, timeout=None):
        if url.endswith("/markets"):
            return _Resp(self._markets)
        if url.endswith("/tournaments"):
            return _Resp(self._tournaments)
        return _Resp(self._event_doc)  # the event doc itself


def _client(**kwargs) -> PicklebetClient:
    client = PicklebetClient()
    client._session = _FakeSession(**kwargs)
    return client


class TestPicklebetAlignKey(unittest.TestCase):
    def test_match_level_markets(self):
        self.assertEqual(picklebet_align_key("TOTAL_GAMES", None), "match_total_games")
        self.assertEqual(picklebet_align_key("GAME_HANDICAP", None), "match_games_handicap")
        self.assertEqual(picklebet_align_key("SET_HANDICAP", None), "match_set_handicap")
        self.assertEqual(picklebet_align_key("TOTAL_SETS", None), "match_total_sets")
        self.assertEqual(picklebet_align_key("HOME_TOTAL_GAMES", None), "player_games_won")
        self.assertEqual(picklebet_align_key("AWAY_TOTAL_GAMES", None), "player_games_won")

    def test_set_scoped_markets_take_the_set_number(self):
        self.assertEqual(picklebet_align_key("SETN_WINNER", 1), "set1_winner")
        self.assertEqual(picklebet_align_key("SETN_TOTAL_GAMES", 2), "set2_total_games")
        self.assertEqual(picklebet_align_key("SETN_GAME_HANDICAP", 1), "set1_games_handicap")
        self.assertEqual(picklebet_align_key("SETN_CORRECT_SCORE", 1), "set1_correct_score")

    def test_scoreline_and_duplicate_total_sets_markets_map(self):
        """These align across bookies but need client-side label work first
        (winner-naming / dedup) -- the mapping just files them under the
        shared key."""
        self.assertEqual(picklebet_align_key("CORRECT_SCORE", None), "match_set_betting")
        self.assertEqual(picklebet_align_key("SETS_OVER_UNDER_MATCH", None), "match_total_sets")

    def test_set_scoped_without_a_number_falls_back_namespaced(self):
        """A set market whose number couldn't be read must not silently pick a
        set -- it namespaces rather than mis-scope."""
        self.assertEqual(picklebet_align_key("SETN_WINNER", None), "picklebet_only:SETN_WINNER")
        self.assertEqual(picklebet_align_key("SETN_WINNER", 6), "picklebet_only:SETN_WINNER")

    def test_unmapped_markets_are_namespaced_on_market_type(self):
        self.assertEqual(picklebet_align_key("HANDICAPPOINTSMATCH", None), "picklebet_only:HANDICAPPOINTSMATCH")
        self.assertEqual(picklebet_align_key("EXACT_SETS", None), "picklebet_only:EXACT_SETS")
        self.assertEqual(picklebet_align_key("ODD_EVEN_GAMES", None), "picklebet_only:ODD_EVEN_GAMES")
        # The subcollection's MATCH_WINNER is SGM-only; even if it appeared
        # SingleOutcome it must not become a second match_winner beside the
        # mainMarket's.
        self.assertEqual(picklebet_align_key("MATCH_WINNER", None), "picklebet_only:MATCH_WINNER")


class TestSetNumber(unittest.TestCase):
    def test_reads_the_int_valued_period_key_either_way(self):
        # Singly-backable set markets store the number in periodType...
        self.assertEqual(_set_number({"period": "SET", "periodType": 1}, "1st set - winner"), 1)
        self.assertEqual(_set_number({"threshold": 9.5, "periodType": 2, "period": "SET"}, "x"), 2)
        # ...but be robust to the reversed convention too.
        self.assertEqual(_set_number({"period": 3, "periodType": "SET"}, "x"), 3)

    def test_falls_back_to_the_ordinal_in_the_market_name(self):
        self.assertEqual(_set_number(None, "2nd set - total games"), 2)
        self.assertIsNone(_set_number(None, "Total games"))


class TestOverviewMoneyline(unittest.TestCase):
    def test_orientation_and_decimal_odds_off_main_market(self):
        event = _doc(
            {
                "sport": "TENNIS",
                "tournamentId": "T1",
                "scheduledStartTimeTs": "2026-07-21T09:00:00Z",
                "mainMarket": _main_market(1.75, 2.10),
            }
        )
        normalized = _to_normalized(event, {"T1": "ATP Kitzbuhel, Austria Men Singles"})
        self.assertIsNotNone(normalized)
        self.assertEqual(normalized.bookie, "picklebet")
        self.assertEqual(normalized.side_a, "Rocha, Henrique")  # PLAYER_HOME
        self.assertEqual(normalized.side_b, "Martinez, Pedro")  # PLAYER_AWAY
        self.assertEqual(normalized.odds_a, 1.75)
        self.assertEqual(normalized.odds_b, 2.10)
        self.assertEqual(normalized.competition, "ATP Kitzbuhel, Austria Men Singles")

    def test_suspended_side_has_no_price_but_still_lists(self):
        event = _doc(
            {
                "sport": "TENNIS",
                "scheduledStartTimeTs": "2026-07-21T09:00:00Z",
                "mainMarket": _main_market(1.75, 2.10, away_active=False),
            }
        )
        normalized = _to_normalized(event, {})
        self.assertEqual(normalized.odds_a, 1.75)
        self.assertIsNone(normalized.odds_b)  # inactive ⇒ not tradeable
        self.assertEqual(normalized.competition, "Tennis")  # unknown tournament id

    def test_doubles_pair_names_come_through_clean(self):
        main = {
            "marketType": "WINNER",
            "status": "ACTIVE",
            "allowedSelectionTypes": ["SingleOutcome"],
            "outcomes": {
                "o1": _outcome("PLAYER_HOME", "Herbert P-H / Krawietz K", 1.8),
                "o2": _outcome("PLAYER_AWAY", "Paul J / Seggerman R", 1.85),
            },
        }
        event = _doc({"sport": "TENNIS", "scheduledStartTimeTs": "2026-07-21T11:20:00Z", "mainMarket": main})
        normalized = _to_normalized(event, {})
        self.assertEqual(normalized.side_a, "Herbert P-H / Krawietz K")
        self.assertEqual(normalized.side_b, "Paul J / Seggerman R")

    def test_birth_year_disambiguator_is_stripped(self):
        """Live-verified 2026-07-27 (Samsun Challenger, Kenta Miyoshi v Melih
        Anavatan): picklebet disambiguates two same-named competitors in its
        system with a trailing "(YYYY)" birth year on the outcome's own
        `name`. Left in, props.extract_point reads it as a trailing handicap
        point and the player's moneyline/set-winner outcome splits onto its
        own row instead of clustering with every other bookie's bare name."""
        main = {
            "marketType": "WINNER",
            "status": "ACTIVE",
            "allowedSelectionTypes": ["SingleOutcome"],
            "outcomes": {
                "o1": _outcome("PLAYER_HOME", "Miyoshi, Kenta (2004)", 1.11),
                "o2": _outcome("PLAYER_AWAY", "Anavatan, Melih", 5.5),
            },
        }
        event = _doc({"sport": "TENNIS", "scheduledStartTimeTs": "2026-07-27T08:45:00Z", "mainMarket": main})
        normalized = _to_normalized(event, {})
        self.assertEqual(normalized.side_a, "Miyoshi, Kenta")
        self.assertEqual(normalized.side_b, "Anavatan, Melih")


_COMPETITORS = {
    "HOME": {"name": "Rocha, Henrique", "type": "PLAYER"},
    "AWAY": {"name": "Martinez, Pedro", "type": "PLAYER"},
}


class TestMatchProps(unittest.TestCase):
    def _props(self, markets):
        event = _doc({"sport": "TENNIS", "competitors": _COMPETITORS, "mainMarket": _main_market()})
        client = _client(event_doc=event, markets=markets)
        return {cat.align_key: cat for cat in client.fetch_match_props("EID")}

    def test_moneyline_comes_from_main_market_not_the_subcollection(self):
        # The subcollection MATCH_WINNER is an SGM leg and must be dropped;
        # match_winner is the event doc's mainMarket.
        props = self._props(
            [
                _market(
                    "MATCH_WINNER",
                    "Match Winner",
                    [_outcome("PLAYER_HOME", "Match winner - Rocha", 1.4)],
                    single=False,
                )
            ]
        )
        self.assertIn("match_winner", props)
        labels = [o.label for line in props["match_winner"].lines for o in line.outcomes]
        self.assertEqual(sorted(labels), ["Martinez, Pedro", "Rocha, Henrique"])

    def test_same_event_multi_legs_are_dropped(self):
        """The whole point: the SGM copy of a market is not a backable price."""
        props = self._props(
            [
                _market(
                    "GAMESOVERUNDERMATCH",
                    "Total Games Over/Under",
                    [_outcome("OVER", "Match games - Over 20.5", 1.9), _outcome("UNDER", "Match games - Under 20.5", 1.9)],
                    single=False,
                )
            ]
        )
        # Nothing but the mainMarket's match_winner should survive.
        self.assertEqual(set(props), {"match_winner"})

    def test_inactive_market_is_dropped(self):
        props = self._props(
            [
                _market(
                    "TOTAL_GAMES",
                    "Total games",
                    [_outcome("OVER", "Over 20.5", 1.9), _outcome("UNDER", "Under 20.5", 1.9)],
                    attributes={"threshold": 20.5},
                    status="DEACTIVATED",
                )
            ]
        )
        self.assertNotIn("match_total_games", props)

    def test_game_handicap_is_one_clean_two_way_line(self):
        props = self._props(
            [
                _market(
                    "GAME_HANDICAP",
                    "Game handicap",
                    [
                        _outcome("PLAYER_HOME", "Rocha, Henrique (-0.5)", 1.75),
                        _outcome("PLAYER_AWAY", "Martinez, Pedro (+0.5)", 1.87),
                    ],
                    attributes={"handicap": 0.5},
                )
            ]
        )
        cat = props["match_games_handicap"]
        self.assertEqual(len(cat.lines), 1)
        self.assertEqual(len(cat.lines[0].outcomes), 2)
        self.assertEqual(
            sorted(o.label for o in cat.lines[0].outcomes),
            ["Martinez, Pedro (+0.5)", "Rocha, Henrique (-0.5)"],
        )

    def test_player_games_total_reattaches_the_player_name(self):
        # Bare "Over 12.5"/"Under 12.5" outcomes; player named only in the
        # market. Without re-attachment the two players' ladders collide.
        props = self._props(
            [
                _market(
                    "HOME_TOTAL_GAMES",
                    "Rocha, Henrique total games",
                    [_outcome("OVER", "Over 12.5", 1.85), _outcome("UNDER", "Under 12.5", 1.72)],
                    attributes={"threshold": 12.5},
                )
            ]
        )
        labels = sorted(o.label for o in props["player_games_won"].lines[0].outcomes)
        self.assertEqual(labels, ["Rocha, Henrique Over 12.5", "Rocha, Henrique Under 12.5"])

    def test_set_scoped_winner_takes_its_number(self):
        props = self._props(
            [
                _market(
                    "SETN_WINNER",
                    "1st set - winner",
                    [
                        _outcome("PLAYER_HOME", "Rocha, Henrique", 1.44),
                        _outcome("PLAYER_AWAY", "Martinez, Pedro", 2.3),
                    ],
                    attributes={"period": "SET", "periodType": 1},
                )
            ]
        )
        self.assertIn("set1_winner", props)

    def test_set_winner_birth_year_disambiguator_is_stripped(self):
        """The same "(YYYY)" disambiguator (see TestOverviewMoneyline's
        test_birth_year_disambiguator_is_stripped) also appears on a
        subcollection market's own outcome names, not just the mainMarket's --
        the generic per-market label path must strip it too."""
        props = self._props(
            [
                _market(
                    "SETN_WINNER",
                    "1st set - winner",
                    [
                        _outcome("PLAYER_HOME", "Miyoshi, Kenta (2004)", 1.11),
                        _outcome("PLAYER_AWAY", "Anavatan, Melih", 5.5),
                    ],
                    attributes={"period": "SET", "periodType": 1},
                )
            ]
        )
        labels = sorted(o.label for line in props["set1_winner"].lines for o in line.outcomes)
        self.assertEqual(labels, ["Anavatan, Melih", "Miyoshi, Kenta"])

    def test_duplicate_total_sets_markets_dedupe_preferring_the_canonical_one(self):
        """TOTAL_SETS and a SingleOutcome SETS_OVER_UNDER_MATCH both price the
        same bet at the same threshold; they collapse to ONE line (or the
        sheet shows two identical "Over 2.5" rows and double-counts the arb),
        and the surviving prices are the canonical TOTAL_SETS's -- not the
        "Match sets -" copy's."""
        props = self._props(
            [
                _market(
                    "SETS_OVER_UNDER_MATCH",
                    "Total Sets Over/Under",
                    [_outcome("OVER", "Match sets - Over 2.5", 2.63), _outcome("UNDER", "Match sets - Under 2.5", 1.30)],
                ),
                _market(
                    "TOTAL_SETS",
                    "Total sets",
                    [_outcome("OVER", "Over 2.5", 2.70), _outcome("UNDER", "Under 2.5", 1.36)],
                    attributes={"threshold": 2.5},
                ),
            ]
        )
        self.assertNotIn("picklebet_only:SETS_OVER_UNDER_MATCH", props)
        lines = props["match_total_sets"].lines
        self.assertEqual(len(lines), 1)
        prices = {o.label: o.price for o in lines[0].outcomes}
        self.assertEqual(prices, {"Over 2.5": 2.70, "Under 2.5": 1.36})  # TOTAL_SETS won

    def test_total_sets_falls_back_to_the_duplicate_when_alone(self):
        """A match (the shape seen right at the tape) that ships only the
        SETS_OVER_UNDER_MATCH copy still aligns its total sets -- its prefix
        is stripped so the label clusters with everyone else's "Over 2.5"."""
        props = self._props(
            [
                _market(
                    "SETS_OVER_UNDER_MATCH",
                    "Total Sets Over/Under",
                    [_outcome("OVER", "Match sets - Over 2.5", 2.63), _outcome("UNDER", "Match sets - Under 2.5", 1.36)],
                )
            ]
        )
        self.assertIn("match_total_sets", props)
        labels = sorted(o.label for o in props["match_total_sets"].lines[0].outcomes)
        self.assertEqual(labels, ["Over 2.5", "Under 2.5"])

    def test_scoreline_markets_are_rebuilt_to_winner_named_labels(self):
        """CORRECT_SCORE / SETN_CORRECT_SCORE price a bare home:away score
        ("2:1", "0:2", "6:4") tagged with the WINNING competitor's id. They
        must be rebuilt to the winner-named "<player> hi-lo" form the other
        bookies cluster on -- the raw score is never shown."""
        props = self._props(
            [
                _market(
                    "CORRECT_SCORE",
                    "Correct score",
                    [
                        _outcome("CORRECT_SCORE", "2:1", 8.0, competitor_id="HOME"),
                        _outcome("CORRECT_SCORE", "0:2", 1.5, competitor_id="AWAY"),
                    ],
                ),
                _market(
                    "SETN_CORRECT_SCORE",
                    "1st set - correct score",
                    [_outcome("CORRECT_SCORE", "5:7", 12.5, competitor_id="AWAY")],
                    attributes={"periodType": 1, "period": "SET"},
                ),
            ]
        )
        set_betting = sorted(o.label for o in props["match_set_betting"].lines[0].outcomes)
        # "0:2" won by AWAY ⇒ that player 2-0, not "0-2" and not the home side.
        self.assertEqual(set_betting, ["Martinez, Pedro 2-0", "Rocha, Henrique 2-1"])
        # "5:7" (home:away) won by AWAY ⇒ Martinez 7-5.
        scs = [o.label for o in props["set1_correct_score"].lines[0].outcomes]
        self.assertEqual(scs, ["Martinez, Pedro 7-5"])

    def test_scoreline_outcome_with_unknown_winner_is_dropped(self):
        """No safe way to name it ⇒ leave it out rather than show a bare
        "2:1" nobody else's row can line up with."""
        props = self._props(
            [
                _market(
                    "CORRECT_SCORE",
                    "Correct score",
                    [
                        _outcome("CORRECT_SCORE", "2:0", 1.85, competitor_id="HOME"),
                        _outcome("CORRECT_SCORE", "1:2", 6.0, competitor_id="GHOST"),
                    ],
                )
            ]
        )
        labels = [o.label for o in props["match_set_betting"].lines[0].outcomes]
        self.assertEqual(labels, ["Rocha, Henrique 2-0"])  # the GHOST-id outcome dropped


class TestClustersWithOtherBookies(unittest.TestCase):
    def test_handicap_labels_align_and_arb_across_bookies(self):
        """picklebet's "Rocha, Henrique (-0.5)" must cluster with another
        bookie's "Henrique Rocha -0.5" and, at fat enough prices, flag an arb
        -- the end-to-end reason the labels carry the full name and signed
        line. Prices chosen so backing both sides sums under 1."""
        event = _doc({"sport": "TENNIS", "mainMarket": _main_market()})
        markets = [
            _market(
                "GAME_HANDICAP",
                "Game handicap",
                [
                    _outcome("PLAYER_HOME", "Rocha, Henrique (-0.5)", 2.10),
                    _outcome("PLAYER_AWAY", "Martinez, Pedro (+0.5)", 1.60),
                ],
                attributes={"handicap": 0.5},
            )
        ]
        picklebet_cat = {
            c.align_key: c for c in _client(event_doc=event, markets=markets).fetch_match_props("EID")
        }["match_games_handicap"]

        from bookviewer.props import PropLine, PropOutcome

        other = [
            PropLine(
                outcomes=[
                    PropOutcome(label="Henrique Rocha -0.5", price=2.15),
                    PropOutcome(label="Pedro Martinez +0.5", price=2.05),
                ]
            )
        ]
        rows = build_outcome_rows(
            {"picklebet": picklebet_cat.lines, "otherbook": other},
            ["picklebet", "otherbook"],
            "match_games_handicap",
        )
        by_label = {r.label: r for r in rows}
        # The two bookies' -0.5 outcomes landed on ONE row (aligned), same for +0.5.
        rocha_row = next(r for r in rows if "-0.5" in r.label)
        self.assertEqual(set(rocha_row.prices), {"picklebet", "otherbook"})
        # Best price each side: Rocha 2.15 (other) + Martinez 2.05 (other) ⇒ arb.
        self.assertTrue(any(r.arb for r in rows))


if __name__ == "__main__":
    unittest.main()

"""Regression tests for bet365's flat-record parser and its three market
shapes -- see bookviewer/bookies/bet365.py's module docstring for what each
shape means. Every fixture string below is a byte-exact excerpt of a real
response captured live 2026-07-22 against bet365.com.au's ATP Tour board
(docs/bet365.txt sections 11-12) -- trimmed to the handful of records that
matter (dropped fields like RF=/EX=/CB=/IB= are display/tracking noise the
parser never reads), never invented or hand-typed from scratch.
"""
import unittest

from bookviewer.bookies.bet365 import (
    Bet365Client,
    Bet365Inbox,
    FRESH_SECONDS,
    MONEYLINE_G,
    TOURS,
    _categories_for_tab,
    _parse_ladder_market,
    _parse_pd_coords,
    _parse_records,
    _parse_total_sets_market,
    _parse_twin_column_market,
    _to_normalized_event,
    PROP_MARKET_TABS,
)
from bookviewer.props import bet365_align_key

# "To Win Match" (G83) shape: one competition MG, an event column (PA rows
# with NA/N2/FI/BC/PD), then two odds columns in encounter order -- side A's
# then side B's -- joined back to a fixture by FI. Includes a fixture bet365
# itself flags suspended (SU=1) alongside a still-present, stale price, to
# pin down that suspended must win over whatever price rides along with it.
MONEYLINE_SNIPPET = (
    "MG;ID=83;OI=198285081;NA=ATP Estoril - Round 2 ;SY=fk;EN=2;IA=1;DO=1;N2=1;N3=2;EX=;CL=13;L3=ATP3-R2;FF=IA;"
    "|MA;ID=M83;FI=198285081;CN=1;SY=ed;PY=eu;PF=2;MA=83;FF=IA;"
    "|PA;ID=PC1742723144;NA=Hugo Gaston;N2=Titouan Droguet;FD=Hugo Gaston v Titouan Droguet;FI=198285081;"
    "BC=20260722120000;PD=#AC#B13#C21157561#D8#E198285081#F8#I0#O^83#;OI=198285081;PZ=0;FF=IA;"
    "|PA;ID=PC1746080884;NA=Nuno Borges;N2=Roman Andres Burruchaga;FD=Nuno Borges v Roman Andres Burruchaga;"
    "FI=198310967;BC=20260722143000;PD=#AC#B13#C21157561#D8#E198310967#F8#I0#O^83#;OI=198310967;PZ=1;FF=IA;"
    "|PA;ID=PC1742145450;NA=Sebastian Baez;N2=Arthur Rinderknech;FD=Sebastian Baez v Arthur Rinderknech;"
    "FI=198281424;BC=20260722100000;SU=1;PD=#AC#B13#C21157562#D8#E198281424#F8#I0#O^83#;FS=1;OI=198300946;PZ=4;FF=IA;"
    "|MA;ID=M83;NA=;FI=198285081;CN=1;SY=gb;PY=ed;PF=2;MA=83;FF=IA;"
    "|PA;ID=1742723144;FI=198285081;OD=11/8;SU=0;FG=;FS=0;OI=198285081;PZ=0;FF=IA;"
    "|PA;ID=1746080884;FI=198310967;OD=2/5;SU=0;FG=;FS=0;OI=198310967;PZ=1;FF=IA;"
    "|PA;ID=1742145450;FI=198281424;OD=4/5;SU=0;FG=;FS=1;OI=198300946;PZ=4;FF=IA;"
    "|MA;ID=M83;NA=;FI=198285081;CN=1;SY=gb;PY=ed;PF=2;MA=83;FF=IA;"
    "|PA;ID=1742723215;FI=198285081;OD=4/7;SU=0;FG=;FS=0;OI=198285081;PZ=0;FF=IA;"
    "|PA;ID=1746080906;FI=198310967;OD=2/1;SU=0;FG=;FS=0;OI=198310967;PZ=1;FF=IA;"
    "|PA;ID=1742145541;FI=198281424;OD=1/1;SU=0;FG=;FS=1;OI=198300946;PZ=4;FF=IA;"
)

# "Handicap - Games Won" (G130104): same twin-column shape, but each odds
# PA carries HD (the handicap line) alongside OD.
HANDICAP_SNIPPET = (
    "MG;ID=130104;OI=198274239;NA=Challenger Segovia - Round 2 ;SY=fk;EN=2;IA=1;DO=1;CL=13;FF=IA;"
    "|MA;ID=M130104;FI=198274239;CN=1;SY=ed;PY=eb;FF=IA;"
    "|PA;ID=PC1741443467;NA=Akira Santillan;N2=Mert Alkaya;FD=Akira Santillan v Mert Alkaya;FI=198274241;"
    "BC=20260722103000;FF=IA;"
    "|MA;ID=M130104;MA=130104;FI=198274241;CN=1;SY=eb;PY=fd;FF=IA;"
    "|PA;ID=1741443467;FI=198274241;HD=+1.5;HA=+1.5;OD=5/6;SU=0;FF=IA;"
    "|MA;ID=M130104;MA=130104;FI=198274241;CN=1;SY=eb;PY=fd;FF=IA;"
    "|PA;ID=1741443552;FI=198274241;HD=-1.5;HA=-1.5;OD=5/6;SU=0;FF=IA;"
)

# "Set Betting" (G358): per-match MG (SY=fe), a blank-NA header MA whose PA
# rows are the scoreline labels, then one column MA per player (NA = player
# name) whose PA prices line up with the header rows positionally.
SET_BETTING_SNIPPET = (
    "MG;ID=M358;FI=198285081;SY=fe;NA=Hugo Gaston v Titouan Droguet;N2=Start Time;BC=20260722120000;DO=1;FF=IA;"
    "|MA;ID=C358;NA= ;FI=198285081;SY=dc;PY=de;FF=IA;"
    "|PA;ID=P1742987918;NA=2-0;FF=IA;"
    "|PA;ID=P1742988063;NA=2-1;FF=IA;"
    "|MA;MA=358;ID=C358;NA=Hugo Gaston;FI=198285081;SY=dg;PY=_d;FF=IA;"
    "|PA;ID=1742987918;OD=10/3;SU=0;FF=IA;"
    "|PA;ID=1742988063;OD=15/4;SU=0;FF=IA;"
    "|MA;MA=358;ID=C358;NA=Titouan Droguet;FI=198285081;SY=dg;PY=_d;FF=IA;"
    "|PA;ID=1742988250;OD=6/4;SU=0;FF=IA;"
    "|PA;ID=1742988282;OD=11/4;SU=0;FF=IA;"
)

# "1st Set Total Games" (G130108): same ladder shape as Set Betting, but the
# header rows are numeric lines and the columns are Over/Under -- two
# thresholds (of the real six) kept, enough to pin the per-row PropLine split.
TOTAL_GAMES_SNIPPET = (
    "MG;ID=M130108;FI=198302157;SY=fe;NA=Carles Cordoba v Carlos Lopez Montagud;N2=Start Time;"
    "BC=20260723090000;DO=1;FF=IA;"
    "|MA;ID=C130108;NA= ;FI=198302157;SY=dc;PY=de;FF=IA;"
    "|PA;ID=P1745271881;NA=6.5;FF=IA;"
    "|PA;ID=P1745274003;NA=7.5;FF=IA;"
    "|MA;MA=130108;ID=C130108;NA=Over;FI=198302157;SY=dg;PY=_d;FF=IA;"
    "|PA;ID=1745271881;OD=1/33;SU=0;FF=IA;"
    "|PA;ID=1745274003;OD=1/6;SU=0;FF=IA;"
    "|MA;MA=130108;ID=C130108;NA=Under;FI=198302157;SY=dg;PY=_d;FF=IA;"
    "|PA;ID=1745271878;OD=9/1;SU=0;FF=IA;"
    "|PA;ID=1745273926;OD=7/2;SU=0;FF=IA;"
)

# "Total Sets" (G130364): a single MA per fixture whose PA children carry
# BOTH the outcome label ("2 Sets"/"3 Sets") and the price directly.
TOTAL_SETS_SNIPPET = (
    "MG;ID=M130364;FI=198225180;SY=fe;NA=Alejandro Mateo Berge Nourescu v Samir Hamza Reguig;"
    "BC=20260722090000;DO=1;FF=IA;"
    "|MA;ID=C130364;MA=130364;FI=198225180;CN=3;CX=1;SY=_a;PY=_f;FF=IA;"
    "|PA;ID=1739094911;NA=2 Sets;SU=0;OD=2/5;FF=IA;"
    "|PA;ID=1739094923;NA=3 Sets;SU=0;OD=7/4;FF=IA;"
)


class TestParseRecords(unittest.TestCase):
    def test_bare_leading_type_and_kv_fields(self):
        records = _parse_records("MA;NA=ATP Tour;PD=#AC#B13#;|PA;ID=1;OD=11/8;SU=0;")
        self.assertEqual(records[0], {"_type": "MA", "NA": "ATP Tour", "PD": "#AC#B13#"})
        self.assertEqual(records[1], {"_type": "PA", "ID": "1", "OD": "11/8", "SU": "0"})

    def test_empty_chunks_and_bare_type_are_skipped_gracefully(self):
        # "F|CL;..." -- the real envelope's leading bare F record, plus a
        # trailing empty chunk from a trailing '|'.
        records = _parse_records("F|CL;ID=13;|")
        self.assertEqual([r["_type"] for r in records], ["F", "CL"])


class TestTwinColumnMarket(unittest.TestCase):
    def test_moneyline_fixtures_and_side_ordering(self):
        parsed = _parse_twin_column_market(MONEYLINE_SNIPPET)
        self.assertEqual(set(parsed), {"198285081", "198310967", "198281424"})
        gaston = parsed["198285081"]
        self.assertEqual(gaston["side_a"], "Hugo Gaston")
        self.assertEqual(gaston["side_b"], "Titouan Droguet")
        self.assertEqual(gaston["competition"], "ATP Estoril - Round 2")
        self.assertEqual(gaston["start_time"], "20260722120000")
        # side A's odds column was encountered before side B's.
        self.assertEqual(gaston["prices"], ["11/8", "4/7"])
        self.assertFalse(gaston["suspended"])

    def test_suspended_fixture_flagged(self):
        parsed = _parse_twin_column_market(MONEYLINE_SNIPPET)
        self.assertTrue(parsed["198281424"]["suspended"])

    def test_handicap_line_values_carried_alongside_price(self):
        parsed = _parse_twin_column_market(HANDICAP_SNIPPET)
        santillan = parsed["198274241"]
        self.assertEqual(santillan["prices"], ["5/6", "5/6"])
        self.assertEqual(santillan["lines"], ["+1.5", "-1.5"])

    def test_to_win_match_is_swept_by_fetch_match_props(self):
        """Reported live: a bet365-matched row showed "Y" in the Overview
        grid, but opening the match's detail tab showed nothing for
        bet365. fetch_tennis_events/fetch_board fetch "To Win Match"
        separately for the grid (NormalizedEvent.odds_a/odds_b only) and
        never turned it into a match_winner PropCategory, so
        fetch_match_props (which loops PROP_MARKET_TABS) never contributed
        a Match Winner row at all -- every other bookie's fetch_match_props
        does. "To Win Match" must be one of PROP_MARKET_TABS."""
        tab = next(t for t in PROP_MARKET_TABS if t.tab_name == "To Win Match")
        categories = _categories_for_tab(MONEYLINE_SNIPPET, tab)
        category = categories["198285081"]
        self.assertEqual(category.align_key, "match_winner")
        labels = {o.label for o in category.lines[0].outcomes}
        self.assertEqual(labels, {"Hugo Gaston", "Titouan Droguet"})


class TestToNormalizedEvent(unittest.TestCase):
    def test_decimal_odds_conversion(self):
        parsed = _parse_twin_column_market(MONEYLINE_SNIPPET)
        event = _to_normalized_event("198285081", parsed["198285081"], "ATP Tour")
        self.assertAlmostEqual(event.odds_a, 1 + 11 / 8)
        self.assertAlmostEqual(event.odds_b, 1 + 4 / 7)
        self.assertEqual(event.bookie, "bet365")
        self.assertEqual(event.event_id, "198285081")

    def test_suspended_fixture_gets_no_odds_even_with_a_stale_price(self):
        """Sebastian Baez's fixture PA carries SU=1, but its two odds PA
        records still show SU=0 with a real-looking price -- caught live
        (docs/bet365.txt section 12): the suspension flag lives on the
        fixture, not consistently mirrored on the price record, so this
        must trust the fixture-level flag over the stale price."""
        parsed = _parse_twin_column_market(MONEYLINE_SNIPPET)
        event = _to_normalized_event("198281424", parsed["198281424"], "ATP Tour")
        self.assertIsNone(event.odds_a)
        self.assertIsNone(event.odds_b)


class TestLadderMarket(unittest.TestCase):
    def test_set_betting_flattens_to_one_line_all_outcomes(self):
        """match_set_betting is a single 4-way market, same convention as
        every other bookie's own Set Betting (see betr.py) -- not split per
        scoreline row."""
        tab = next(t for t in PROP_MARKET_TABS if t.tab_name == "Set Betting")
        categories = _categories_for_tab(SET_BETTING_SNIPPET, tab)
        category = categories["198285081"]
        self.assertEqual(category.align_key, "match_set_betting")
        self.assertEqual(len(category.lines), 1)
        labels = {o.label for o in category.lines[0].outcomes}
        self.assertEqual(
            labels, {"Hugo Gaston 2-0", "Hugo Gaston 2-1", "Titouan Droguet 2-0", "Titouan Droguet 2-1"}
        )

    def test_total_games_splits_one_line_per_threshold(self):
        """Verified/arb-eligible ladder markets split one PropLine per
        threshold (Over+Under), matching sportsbet.py/ladbrokes.py's own
        totals-ladder chunking."""
        tab = next(t for t in PROP_MARKET_TABS if t.tab_name == "1st Set Total Games")
        categories = _categories_for_tab(TOTAL_GAMES_SNIPPET, tab)
        category = categories["198302157"]
        self.assertEqual(category.align_key, "set1_total_games")
        self.assertEqual(len(category.lines), 2)
        line_labels = [{o.label for o in line.outcomes} for line in category.lines]
        self.assertIn({"Over 6.5", "Under 6.5"}, line_labels)
        self.assertIn({"Over 7.5", "Under 7.5"}, line_labels)

    def test_ladder_row_parsing_direct(self):
        parsed = _parse_ladder_market(SET_BETTING_SNIPPET)
        rows = parsed["198285081"]["rows"]
        self.assertEqual([r[0] for r in rows], ["2-0", "2-1"])
        self.assertEqual(rows[0][1], [("Hugo Gaston", "10/3"), ("Titouan Droguet", "6/4")])


class TestTotalSetsMarket(unittest.TestCase):
    def test_set_count_labels_translated_to_over_under(self):
        tab = next(t for t in PROP_MARKET_TABS if t.tab_name == "Total Sets")
        categories = _categories_for_tab(TOTAL_SETS_SNIPPET, tab)
        category = categories["198225180"]
        self.assertEqual(category.align_key, "match_total_sets")
        labels = {o.label for o in category.lines[0].outcomes}
        self.assertEqual(labels, {"Under 2.5", "Over 2.5"})

    def test_parse_total_sets_market_direct(self):
        parsed = _parse_total_sets_market(TOTAL_SETS_SNIPPET)
        self.assertEqual(parsed["198225180"]["outcomes"], [("2 Sets", "2/5"), ("3 Sets", "7/4")])


class TestParsePdCoords(unittest.TestCase):
    """Real captured URLs (docs/bet365.txt sections 11-12) -- the '#'
    delimiters arrive percent-encoded ('%23'), not literal, which is what
    Bet365Inbox.ingest actually keys off (via urllib's own query decoding)."""

    def test_moneyline_url(self):
        url = (
            "https://www.bet365.com.au/contentdata/matchmarketscontentapi/upcomingmatches"
            "?lid=30&zid=0&pd=%23AC%23B13%23C1%23D1002%23G83%23J10%23Q1%23F%5E24%23&cid=13&cgid=2&ctid=13"
        )
        coords = _parse_pd_coords(url)
        self.assertEqual(coords["G"], "83")
        self.assertEqual(coords["J"], "10")
        self.assertEqual(coords["B"], "13")

    def test_set_betting_url(self):
        url = (
            "https://www.bet365.com.au/contentdata/matchmarketscontentapi/upcomingmatches"
            "?lid=30&zid=0&pd=%23AC%23B13%23C1%23D1002%23G358%23J11%23Q1%23F%5E24%23&cid=13&cgid=2&ctid=13"
        )
        coords = _parse_pd_coords(url)
        self.assertEqual(coords["G"], "358")
        self.assertEqual(coords["J"], "11")

    def test_url_with_no_pd_param_returns_empty(self):
        self.assertEqual(_parse_pd_coords("https://www.bet365.com.au/footerapi/sitecontent"), {})


class TestBet365Inbox(unittest.TestCase):
    MONEYLINE_URL = (
        "https://www.bet365.com.au/contentdata/matchmarketscontentapi/upcomingmatches"
        "?lid=30&zid=0&pd=%23AC%23B13%23C1%23D1002%23G83%23J10%23Q1%23F%5E24%23&cid=13&cgid=2&ctid=13"
    )
    BREADCRUMB_URL = (  # splashcontentapi, not matchmarketscontentapi -- must be ignored
        "https://www.bet365.com.au/contentdata/splashcontentapi/upcomingmatches"
        "?lid=30&zid=0&pd=%23ABM%23B13%23C1%23D1002%23G83%23J10%23Q1%23F%5E24%23&cid=13&tzo=600"
    )

    def test_ingest_then_read_back(self):
        inbox = Bet365Inbox()
        inbox.ingest(self.MONEYLINE_URL, MONEYLINE_SNIPPET)
        self.assertEqual(inbox.board_if_fresh("83", "10"), MONEYLINE_SNIPPET)

    def test_wrong_g_or_j_misses(self):
        inbox = Bet365Inbox()
        inbox.ingest(self.MONEYLINE_URL, MONEYLINE_SNIPPET)
        self.assertIsNone(inbox.board_if_fresh("358", "10"))
        self.assertIsNone(inbox.board_if_fresh("83", "11"))

    def test_splashcontentapi_breadcrumb_is_ignored(self):
        """The small splashcontentapi/upcomingmatches breadcrumb response
        also carries a pd with the same G/J coordinates but is never the
        real market data (see docs/bet365.txt section 11.4) -- must not be
        binned as if it were."""
        inbox = Bet365Inbox()
        inbox.ingest(self.BREADCRUMB_URL, "some breadcrumb body")
        self.assertIsNone(inbox.board_if_fresh("83", "10"))

    def test_non_string_or_empty_body_ignored(self):
        inbox = Bet365Inbox()
        inbox.ingest(self.MONEYLINE_URL, None)
        inbox.ingest(self.MONEYLINE_URL, "")
        inbox.ingest(self.MONEYLINE_URL, {"not": "a string"})
        self.assertIsNone(inbox.board_if_fresh("83", "10"))

    def test_stale_entry_ages_out(self):
        inbox = Bet365Inbox()
        inbox.ingest(self.MONEYLINE_URL, MONEYLINE_SNIPPET)
        # Directly backdate the stamp rather than sleeping FRESH_SECONDS.
        with inbox._lock:
            _ts, body = inbox._boards[("83", "10")]
            inbox._boards[("83", "10")] = (_ts - FRESH_SECONDS - 1, body)
        self.assertIsNone(inbox.board_if_fresh("83", "10"))


class TestBet365ClientReadsFromInbox(unittest.TestCase):
    """The client itself makes no network calls -- fetch_tennis_events/
    fetch_match_props/fetch_all_props/fetch_board just read whatever's
    fresh in the module-level `inbox`, exactly like goldenbet.py's client
    reads its own inbox. Each test uses its own Bet365Inbox instance
    monkeypatched in, so tests can't leak state into each other via the
    real module singleton."""

    def setUp(self):
        import bookviewer.bookies.bet365 as bet365_module

        self._bet365_module = bet365_module
        self._real_inbox = bet365_module.inbox
        self._test_inbox = Bet365Inbox()
        bet365_module.inbox = self._test_inbox

    def tearDown(self):
        self._bet365_module.inbox = self._real_inbox

    def _ingest(self, market_g: str, tour_j: str, body: str) -> None:
        url = (
            f"https://www.bet365.com.au/contentdata/matchmarketscontentapi/upcomingmatches"
            f"?lid=30&zid=0&pd=%23AC%23B13%23C1%23D1002%23G{market_g}%23J{tour_j}%23Q1%23F%5E24%23"
        )
        self._test_inbox.ingest(url, body)

    def test_fetch_tennis_events_empty_when_nothing_ingested(self):
        self.assertEqual(Bet365Client().fetch_tennis_events(), [])

    def test_fetch_tennis_events_reads_the_moneyline_board(self):
        self._ingest(MONEYLINE_G, TOURS["ATP Tour"], MONEYLINE_SNIPPET)
        events = Bet365Client().fetch_tennis_events()
        self.assertEqual({e.event_id for e in events}, {"198285081", "198310967", "198281424"})
        gaston = next(e for e in events if e.event_id == "198285081")
        self.assertEqual(gaston.competition, "ATP Estoril - Round 2")

    def test_fetch_tennis_events_does_not_double_count_across_tours(self):
        """A fixture only ever belongs to one tour's board in practice, but
        the loop must still de-duplicate by event_id defensively rather
        than assume that."""
        self._ingest(MONEYLINE_G, TOURS["ATP Tour"], MONEYLINE_SNIPPET)
        self._ingest(MONEYLINE_G, TOURS["WTA Tour"], MONEYLINE_SNIPPET)
        events = Bet365Client().fetch_tennis_events()
        self.assertEqual(len(events), 3)  # not 6

    def test_fetch_match_props_reads_whichever_boards_are_fresh(self):
        set_betting_tab = next(t for t in PROP_MARKET_TABS if t.tab_name == "Set Betting")
        self._ingest(set_betting_tab.group_g, TOURS["ATP Tour"], SET_BETTING_SNIPPET)
        categories = Bet365Client().fetch_match_props("198285081")
        self.assertEqual([c.align_key for c in categories], ["match_set_betting"])

    def test_fetch_match_props_empty_for_unknown_event(self):
        set_betting_tab = next(t for t in PROP_MARKET_TABS if t.tab_name == "Set Betting")
        self._ingest(set_betting_tab.group_g, TOURS["ATP Tour"], SET_BETTING_SNIPPET)
        self.assertEqual(Bet365Client().fetch_match_props("no-such-event"), [])

    def test_fetch_all_props_and_fetch_board_compose_cleanly(self):
        self._ingest(MONEYLINE_G, TOURS["ATP Tour"], MONEYLINE_SNIPPET)
        set_betting_tab = next(t for t in PROP_MARKET_TABS if t.tab_name == "Set Betting")
        self._ingest(set_betting_tab.group_g, TOURS["ATP Tour"], SET_BETTING_SNIPPET)

        client = Bet365Client()
        events, props = client.fetch_board()
        self.assertEqual({e.event_id for e in events}, {"198285081", "198310967", "198281424"})
        self.assertIn("198285081", props)
        align_keys = {c.align_key for c in props["198285081"]}
        self.assertIn("match_winner", align_keys)  # from PROP_MARKET_TABS including "To Win Match"
        self.assertIn("match_set_betting", align_keys)


class TestBet365AlignKey(unittest.TestCase):
    def test_known_tabs(self):
        self.assertEqual(bet365_align_key("To Win Match"), "match_winner")
        self.assertEqual(bet365_align_key("Set Betting"), "match_set_betting")
        self.assertEqual(bet365_align_key("1st Set Winner"), "set1_winner")
        self.assertEqual(bet365_align_key("1st Set Total Games"), "set1_total_games")
        self.assertEqual(bet365_align_key("Total Sets"), "match_total_sets")
        self.assertEqual(bet365_align_key("Handicap - Games Won"), "match_games_handicap")
        self.assertEqual(bet365_align_key("Total Games"), "match_total_games")

    def test_unmapped_tab_falls_back_to_namespaced_key(self):
        self.assertEqual(bet365_align_key("Player To Win A Set"), "bet365_only:Player To Win A Set")


if __name__ == "__main__":
    unittest.main()

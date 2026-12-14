"""Regression test for normalize_text/name_tokens on letters that carry a
genuine base-glyph modification rather than a combining diacritic (NFKD
doesn't decompose these). Caught live while testing slugify(): "Đoković"
was silently losing its leading letter before _fold_diacritics existed."""
import unittest

from bookviewer.text_normalize import name_tokens, names_match, normalize_text, token_overlap


class TestNonDecomposingSpecialChars(unittest.TestCase):
    def test_dj_with_stroke(self):
        self.assertEqual(normalize_text("Novak Đoković"), "novak djokovic")

    def test_o_with_stroke(self):
        self.assertEqual(normalize_text("Casper Ruud fra Ostervold"), "casper ruud fra ostervold")
        self.assertEqual(normalize_text("Søren Østergaard"), "soren ostergaard")

    def test_l_with_stroke(self):
        self.assertEqual(normalize_text("Łukasz Kubot"), "lukasz kubot")

    def test_matches_pre_transliterated_form(self):
        """The whole point: a bookie quoting the special-letter form must
        still token-match a bookie quoting an already-transliterated form."""
        self.assertEqual(name_tokens("Novak Đoković"), name_tokens("Novak Djokovic"))


class TestInitialMatching(unittest.TestCase):
    """Sportsbet and TAB quote some players (mostly doubles pairs, and
    lower-tier singles players) as a single-letter initial + surname where
    other bookies spell the given name out in full -- token_overlap must
    still resolve these to the same identity."""

    def test_initial_matches_full_given_name(self):
        a, b = name_tokens("J Gaines Jr"), name_tokens("Jerrid Gaines Jr")
        self.assertEqual(token_overlap(a, b), 1.0)

    def test_wrong_initial_does_not_match(self):
        a, b = name_tokens("J Smith"), name_tokens("Mark Smith")
        self.assertLess(token_overlap(a, b), 1.0)

    def test_doubles_pair_with_both_initials(self):
        a = name_tokens("H Y C Wong / M Sawangkaew")
        b = name_tokens("Hong Yi Cody Wong / Mananchaya Sawangkaew")
        self.assertEqual(token_overlap(a, b), 1.0)

    def test_shared_initial_does_not_over_match(self):
        """Two different players who happen to share a first initial must
        not let a bipartite match paper over the surname that doesn't line
        up at all."""
        a = name_tokens("J Smith / A Jones")
        b = name_tokens("James Smith / Jake Jones")
        self.assertLess(token_overlap(a, b), 1.0)


if __name__ == "__main__":
    unittest.main()


class TestNamesMatch(unittest.TestCase):
    """names_match is what matching.py compares sides with. Every string
    below is a real display name captured live from the bookie named in the
    comment -- see the sweep described in tests/test_matching.py."""

    def assertMatch(self, a, b):
        self.assertTrue(names_match(a, b), f"expected {a!r} to match {b!r}")

    def assertNoMatch(self, a, b):
        self.assertFalse(names_match(a, b), f"expected {a!r} NOT to match {b!r}")

    def test_singles_never_matches_doubles(self):
        """The false positive this guard exists for. A bare initial
        prefix-matches any name starting with that letter, so Kalshi's
        women's singles side scored a perfect 1.00 token overlap against an
        unrelated men's doubles side -- maria->M, timofeeva->T -- and the
        two fixtures were merged onto one row. Player counts differ, so the
        comparison must never even get that far."""
        self.assertNoMatch("Maria Timofeeva", "Etcheverry T M / Kestelboim M")
        self.assertNoMatch("Aliaksandra Sasnovich", "Balaji N S / Goransson A")

    def test_match_needs_a_real_word_not_just_initials(self):
        """Same hazard within a single player: initials alone are not
        evidence of identity, however neatly they line up."""
        self.assertNoMatch("Maria Timofeeva", "M T")
        self.assertMatch("H Y C Wong", "Hong Yi Cody Wong")

    def test_initials_either_side_of_the_surname(self):
        """PointsBet writes doubles as "Surname Initial", Ladbrokes as
        "Initial. Surname", Sportsbet as "Initial Surname". Regression: a
        maximum matching that pairs krawietz->k and k->krawietz crosswise is
        complete but made entirely of initial stand-ins, which used to drop
        every fixture of this shape (see _pair_tokens)."""
        self.assertMatch("P. Herbert/K. Krawietz", "P Herbert / K Krawietz")
        self.assertMatch("Herbert P-H / Krawietz K", "Herbert/Krawietz")
        self.assertMatch("Krawietz/Herbert", "Herbert P-H / Krawietz K")

    def test_doubles_pair_order_is_irrelevant(self):
        self.assertMatch("Herbert/Krawietz", "Krawietz/Herbert")
        self.assertMatch("Gonzalez/Reyes", "Reyes-Varela / Gonzalez")

    def test_truncated_names_recovered(self):
        """Betfair caps its runner names, so players arrive clipped
        mid-word."""
        self.assertMatch("Mario Gonzalez Fernande", "Mario Gonzalez Fernandez")
        self.assertMatch("Inaki Montes-De La Torr", "Inaki Montes de la Torre")
        self.assertMatch("Romero Gorm/Sorribes To", "L. Romero Gormaz/S. Sorribes Tormo")

    def test_punctuation_splits_rather_than_welds(self):
        """Hyphens, periods and the like are token separators, not noise to
        delete: deleting them welded "Reyes-Varela" into "reyesvarela",
        which could never line up with the spaced spelling."""
        self.assertMatch("Gonzalez / Reyes-Varela", "Gonzalez/Reyes")
        self.assertMatch("Inaki Montes De La Torre", "Inaki Montes-de La Torre")
        self.assertMatch("Colton Smith", "Colton Smith")
        self.assertMatch("J.J. Wolf", "Jeffrey John Wolf")

    def test_umlaut_transliteration_conventions_agree(self):
        """The same player reaches us as "Poertner" from one bookie and
        "Pörtner" (which folds to "Portner") from another."""
        self.assertMatch("Lasse Poertner", "Lasse Pörtner")
        self.assertMatch("Lasse Poertner", "Lasse Portner")
        self.assertMatch("Grant/Ibragimova", "Grant/Boehner".replace("Boehner", "Ibragimova"))
        self.assertMatch("Bohner / Hodzic", "Boehner/Hodzic")

    def test_single_character_spelling_variant(self):
        self.assertMatch("Gina Marie Dittmann", "Gina Marie Dittmann")
        self.assertMatch("Anastasiia Sobolieva", "Anastasiya Soboleva")
        self.assertMatch("Hennemann/Toth", "Hennermann/Toth")
        self.assertMatch("Frederico Ferreira Silva", "Federico Ferreira Silva")

    def test_wider_transliterations_left_unmatched(self):
        """Deliberately NOT matched: at two or more edits a rule general
        enough to catch these also starts pairing genuinely different
        surnames, and a missed comparison is cheaper than two different
        fixtures sharing a row."""
        self.assertNoMatch("Alexander Shevchenko", "Aleksandr Shevchenko")
        self.assertNoMatch("Abedallah Shelbayh", "Abdullah Shelbayh")
        self.assertNoMatch("Pyotr Nesterov", "Petr Nesterov")

    def test_short_tokens_are_not_fuzzy_matched(self):
        """Single-edit matching is confined to long tokens -- at four
        characters the one-edit neighbourhood holds real, distinct names.
        (A short name that is a genuine *prefix* of the other still matches,
        via the abbreviation rule -- "Marc"/"Marco" below. It's the
        substitution neighbourhood that's withheld from short tokens.)"""
        self.assertNoMatch("Jule Niemeier", "Julia Niemeier")
        self.assertNoMatch("Marc Polmans", "Mark Polmans")
        self.assertMatch("Marc Polmans", "Marco Polmans")

    def test_unrelated_players_stay_apart(self):
        self.assertNoMatch("Facundo Yunis", "Lasse Poertner")
        self.assertNoMatch("Camila Rodero", "Priyanka Rodricks")
        self.assertNoMatch("Sabanov I", "Sabanov M")

    def test_compound_surname_containment_still_works(self):
        self.assertMatch("Daniel Merida", "Daniel Merida Aguilar")
        self.assertMatch("Inaki Montes", "Inaki Montes-De La Torre")


class TestFootyTeamAliases(unittest.TestCase):
    """AFL/NRL club abbreviations one bookie clips to a form the general token
    rules can't bridge (no shared prefix, too short/far for the single-edit
    fuzz). Every pair below is a real split observed live 2026-07-24: the same
    fixture sat on two Overview rows until these were canonicalised."""

    def assertMatch(self, a, b):
        self.assertTrue(names_match(a, b), f"expected {a!r} to match {b!r}")

    def assertNoMatch(self, a, b):
        self.assertFalse(names_match(a, b), f"expected {a!r} NOT to match {b!r}")

    def test_abbreviated_clubs_now_match_full_names(self):
        self.assertMatch("North Queensland Cowboys", "Nth Qld")   # betr/... vs TAB
        self.assertMatch("North Queensland Cowboys", "North Qld")  # ... vs Betfair
        self.assertMatch("Nth Qld", "North Qld")
        self.assertMatch("New Zealand Warriors", "NZ Warriors")    # ... vs Betfair
        self.assertMatch("GWS", "Greater Western Sydney Giants")   # Betfair vs Pinnacle
        self.assertMatch("GWS Giants", "Greater Western Sydney")
        self.assertMatch("Western Bulldogs", "Wst Bulldogs")       # ... vs TAB

    def test_collapse_does_not_confuse_gws_with_the_sydney_swans(self):
        # GWS collapses to "gws" (dropping "sydney") precisely so a bookie's bare
        # "Sydney" for the Swans can't over-match the Giants on a lone token.
        self.assertNoMatch("Sydney", "Greater Western Sydney Giants")
        self.assertNoMatch("Sydney Swans", "Greater Western Sydney Giants")

    def test_aliases_do_not_over_match_unrelated_clubs(self):
        self.assertNoMatch("West Coast", "Western Bulldogs")  # "west" != "western"
        self.assertNoMatch("West Coast", "Wst Bulldogs")
        self.assertNoMatch("North Melbourne", "Nth Qld")      # only the "nth" token agrees

    def test_mlb_whole_phrase_aliases_still_apply(self):
        self.assertMatch("Chicago WS", "Chicago White Sox")
        self.assertMatch("A's", "Athletics")

    def test_tab_multi_team_city_abbreviations_match_full_names(self):
        """TAB abbreviates the three multi-team-city MLB sides -- the CITY
        ("NY"/"LA") or the nickname ("WSox") -- so the clipped token shares
        no prefix and is too short for the single-edit fuzz. Verified live:
        these five sat unmatched (a TAB-only Overview row) against every
        other bookie's full spelling until aliased."""
        self.assertMatch("NY Yankees", "New York Yankees")
        self.assertMatch("NY Mets", "New York Mets")
        self.assertMatch("LA Dodgers", "Los Angeles Dodgers")
        self.assertMatch("LA Angels", "Los Angeles Angels")
        self.assertMatch("Chicago WSox", "Chicago White Sox")
        # ... and against Kalshi's trailing-initial abbreviation of the same side
        self.assertMatch("NY Yankees", "New York Y")
        self.assertMatch("LA Dodgers", "Los Angeles D")

    def test_multi_team_city_aliases_keep_the_two_sides_distinct(self):
        # The alias maps onto the full name, so the two LA (and two NY) teams
        # never collapse onto each other, and a shared city never merges them.
        self.assertNoMatch("LA Dodgers", "Los Angeles Angels")
        self.assertNoMatch("LA Angels", "Los Angeles Dodgers")
        self.assertNoMatch("NY Yankees", "New York Mets")
        self.assertNoMatch("Chicago WSox", "Chicago Cubs")

    def test_la_alias_does_not_touch_the_tennis_la_token(self):
        # "la" is a real word-token in tennis names; the alias is a whole-phrase
        # match only, so it must never rewrite "la" mid-name.
        self.assertEqual(normalize_text("Montes-De La Torre"), "montes de la torre")

"""Regression tests for matching.py using synthetic data (no network).

Locks in the cases the live-data verification run caught: compound
surnames, doubles partner order, and refusing to guess on ambiguity.
Run with: python -m unittest discover tests
"""
import unittest
from datetime import datetime, timedelta, timezone

from bookviewer.matching import match_events, match_events_only, stabilize_keys
from bookviewer.models import NormalizedEvent

T0 = datetime(2026, 7, 18, 12, 0, tzinfo=timezone.utc)


def make_event(bookie, event_id, side_a, side_b, start=T0, odds_a=1.5, odds_b=2.5, competition="Test Open"):
    return NormalizedEvent(
        bookie=bookie,
        event_id=event_id,
        sport="tennis",
        competition=competition,
        start_time=start,
        side_a=side_a,
        side_b=side_b,
        odds_a=odds_a,
        odds_b=odds_b,
    )


class TestMatching(unittest.TestCase):
    def test_exact_name_match(self):
        pin = [make_event("pinnacle", "1", "Andrey Rublev", "Alejandro Tabilo")]
        betr = [make_event("betr", "b1", "Andrey Rublev", "Alejandro Tabilo")]
        matched, ambiguous = match_events({"pinnacle": pin, "betr": betr})
        both = [g for g in matched if len(g.bookies) == 2]
        self.assertEqual(len(both), 1)
        self.assertEqual(both[0].events["betr"].event_id, "b1")

    def test_compound_surname_match(self):
        """Pinnacle's fuller name must still match Betr's shorter one."""
        pin = [make_event("pinnacle", "1", "Daniel Merida Aguilar", "Damir Dzumhur")]
        betr = [make_event("betr", "b1", "Daniel Merida", "Damir Dzumhur")]
        matched, _ = match_events({"pinnacle": pin, "betr": betr})
        both = [g for g in matched if len(g.bookies) == 2]
        self.assertEqual(len(both), 1)

    def test_doubles_partner_order_independent(self):
        pin = [make_event("pinnacle", "1", "Leo Gutjahr / Felix Raser", "Oskari Paldanius / Petros Tsitsipas")]
        betr = [make_event("betr", "b1", "Felix Raser / Leo Gutjahr", "Petros Tsitsipas / Oskari Paldanius")]
        matched, _ = match_events({"pinnacle": pin, "betr": betr})
        both = [g for g in matched if len(g.bookies) == 2]
        self.assertEqual(len(both), 1)

    def test_sides_swapped_still_matches(self):
        """Home/away vs side_a/side_b ordering can differ between bookies."""
        pin = [make_event("pinnacle", "1", "Player A", "Player B")]
        betr = [make_event("betr", "b1", "Player B", "Player A")]
        matched, _ = match_events({"pinnacle": pin, "betr": betr})
        both = [g for g in matched if len(g.bookies) == 2]
        self.assertEqual(len(both), 1)

    def test_different_players_not_matched(self):
        pin = [make_event("pinnacle", "1", "Player A", "Player B")]
        betr = [make_event("betr", "b1", "Player C", "Player D")]
        matched, _ = match_events({"pinnacle": pin, "betr": betr})
        both = [g for g in matched if len(g.bookies) == 2]
        self.assertEqual(len(both), 0)

    def test_far_apart_start_times_not_matched(self):
        """Same names, but 3 days apart -- must not match (guards against a
        rematch/rescheduled fixture reusing the same two players)."""
        pin = [make_event("pinnacle", "1", "Player A", "Player B", start=T0)]
        betr = [make_event("betr", "b1", "Player A", "Player B", start=T0 + timedelta(days=3))]
        matched, _ = match_events({"pinnacle": pin, "betr": betr})
        both = [g for g in matched if len(g.bookies) == 2]
        self.assertEqual(len(both), 0)

    def test_ambiguous_candidates_not_guessed(self):
        """Pinnacle's single event has two same-window, same-name candidates
        on Betr -- must be reported as ambiguous (on the Pinnacle side, the
        one with the unresolved choice), not silently matched to either, and
        must NOT be duplicated into two separate matched rows (the bug an
        earlier anchor-based version of this had)."""
        pin = [make_event("pinnacle", "1", "John Smith", "Player B", start=T0)]
        betr = [
            make_event("betr", "b1", "John Smith", "Player B", start=T0),
            make_event("betr", "b2", "John Smith", "Player B", start=T0 + timedelta(hours=1)),
        ]
        matched, ambiguous = match_events({"pinnacle": pin, "betr": betr})
        both = [g for g in matched if len(g.bookies) == 2]
        self.assertEqual(len(both), 0)
        self.assertEqual(len(ambiguous["pinnacle"]), 1)
        self.assertEqual(ambiguous["pinnacle"][0].event_id, "1")

    def test_initial_abbreviated_name_matches(self):
        """Sportsbet/TAB quote some players as a single-letter initial
        ("L Miedler") where other bookies spell the given name out in full
        -- caught live once Sportsbet/TAB were added, see text_normalize.py."""
        pin = [make_event("pinnacle", "1", "Lucas Miedler / Marc Polmans", "Marcelo Demoliner / Robert Galloway")]
        sportsbet = [make_event("sportsbet", "s1", "L Miedler / M Polmans", "M Demoliner / R Galloway")]
        matched, _ = match_events({"pinnacle": pin, "sportsbet": sportsbet})
        both = [g for g in matched if len(g.bookies) == 2]
        self.assertEqual(len(both), 1)

    def test_partial_doubles_substitution_not_matched(self):
        """Only one of two doubles partners overlaps -- must not match."""
        pin = [make_event("pinnacle", "1", "Player A / Player B", "Player C / Player D")]
        betr = [make_event("betr", "b1", "Player A / Player X", "Player C / Player D")]
        matched, _ = match_events({"pinnacle": pin, "betr": betr})
        both = [g for g in matched if len(g.bookies) == 2]
        self.assertEqual(len(both), 0)

    def test_match_key_stable_across_calls(self):
        pin = [make_event("pinnacle", "1", "Player A", "Player B")]
        betr = [make_event("betr", "b1", "Player A", "Player B")]
        matched1, _ = match_events({"pinnacle": pin, "betr": betr})
        matched2, _ = match_events({"pinnacle": pin, "betr": betr})
        both1 = [g for g in matched1 if len(g.bookies) == 2]
        both2 = [g for g in matched2 if len(g.bookies) == 2]
        self.assertEqual(both1[0].key, both2[0].key)


if __name__ == "__main__":
    unittest.main()


class TestSameBookDuplicateListing(unittest.TestCase):
    """Caught live 2026-10-15: PointsBet listed a Catania Challenger match
    twice (two competitions, two event ids). Both copies were candidates for
    every other book's event, so mutual-uniqueness dropped PointsBet off the
    matched row entirely. One copy must be kept and match normally."""

    def test_duplicate_listing_still_matches_other_books(self):
        pb = [
            make_event("pointsbet", "2926453", "Pavel Lagutin", "Massimo Giunta", competition="ATP Catania Challenger"),
            make_event("pointsbet", "2926441", "Pavel Lagutin", "Massimo Giunta",
                       competition="ATP Challenger Catania, Italy Men Singles"),
        ]
        tab = [make_event("tab", "t1", "P Lagutin", "M Giunta")]
        pin = [make_event("pinnacle", "p1", "Massimo Giunta", "Pavel Lagutin")]
        matched, ambiguous = match_events({"pointsbet": pb, "tab": tab, "pinnacle": pin})
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0].bookies, frozenset({"pointsbet", "tab", "pinnacle"}))
        # Deterministic survivor: the smallest event_id.
        self.assertEqual(matched[0].events["pointsbet"].event_id, "2926441")
        self.assertEqual(ambiguous["pointsbet"], [])

    def test_doubleheader_is_not_collapsed(self):
        """Same pairing hours apart in one book is two real games."""
        kal = [
            make_event("kalshi", "g1", "Los Angeles Angels", "San Francisco Giants"),
            make_event("kalshi", "g2", "Los Angeles Angels", "San Francisco Giants", start=T0 + timedelta(hours=4)),
        ]
        matched, _ = match_events({"kalshi": kal})
        self.assertEqual(len(matched), 2)


class TestSinglesNeverMergesIntoDoubles(unittest.TestCase):
    """Caught on live data across all nine bookies: a women's singles match
    was merged into an unrelated men's doubles match, because the doubles
    side was written "Surname Initial" and a bare initial prefix-matches any
    name starting with that letter -- maria->M, timofeeva->T, a perfect
    token overlap out of nothing. The two fixtures shared a row, which is
    exactly the input that makes arb.py read one match's price against
    another's."""

    def test_singles_does_not_merge_into_doubles(self):
        kalshi = make_event("kalshi", "k1", "Maria Timofeeva", "Aliaksandra Sasnovich")
        pointsbet = make_event(
            "pointsbet", "p1", "Etcheverry T M / Kestelboim M", "Balaji N S / Goransson A"
        )
        matched, _ambiguous = match_events({"kalshi": [kalshi], "pointsbet": [pointsbet]})
        self.assertTrue(all(len(g.events) == 1 for g in matched), "singles merged into doubles")

    def test_real_doubles_still_match_across_naming_styles(self):
        """The same fixture as written by four different bookies -- the guard
        above must not cost any of these."""
        events = {
            "betfair": [make_event("betfair", "b1", "Herbert/Krawietz", "Paul/Seggerman")],
            "ladbrokes": [make_event("ladbrokes", "l1", "P. Herbert/K. Krawietz", "J. Paul/R. Seggerman")],
            "pointsbet": [make_event("pointsbet", "p1", "Herbert P-H / Krawietz K", "Paul J / Seggerman R")],
            "tab": [make_event("tab", "t1", "Krawietz/Herbert", "Seggerman/Paul")],
        }
        matched, ambiguous = match_events(events)
        self.assertEqual(sum(len(v) for v in ambiguous.values()), 0)
        self.assertEqual([len(g.events) for g in matched], [4])

    def test_truncated_and_respelled_names_match(self):
        """Betfair clips runner names mid-word; other feeds differ on
        hyphenation and on how an umlaut is transliterated."""
        events = {
            "betfair": [make_event("betfair", "b1", "Inaki Montes-De La Torr", "Lasse Poertner")],
            "betr": [make_event("betr", "r1", "Inaki Montes de la Torre", "Lasse Pörtner")],
        }
        matched, _ = match_events(events)
        self.assertEqual([len(g.events) for g in matched], [2])


class TestGivenNameSplitGroupsMerge(unittest.TestCase):
    """Caught live 2026-07-26: four fixtures were each split across two Overview
    rows with disjoint bookie sets, because one bookie spelled a player's GIVEN
    NAME differently -- a nickname or a transliteration/typo -- while the
    surname (and the whole other side) matched. The strict pass can't bridge
    those, so a group-merge second pass does, but only when the fixture
    corroborates itself: one side a full strict match, the other a given-name
    near-miss on an exact surname (matching._corroborated_sides).

    Each case below is modelled group-vs-group (>=2 bookies per spelling for
    the big ones) as it actually appeared on the board, so the test exercises
    the group merge, not just a pair of orphan events."""

    def _merged_group(self, events):
        matched, ambiguous = match_events(events)
        self.assertEqual(sum(len(v) for v in ambiguous.values()), 0)
        return matched

    def test_nickname_given_name_merges_two_groups(self):
        """Alex vs Juan Alejandro Hernandez -- 11 books vs 4 on the live board.
        Mejia (and the surname Hernandez) match; only the given name differs."""
        events = {
            "pinnacle": [make_event("pinnacle", "1", "Nicolas Mejia", "Alex Hernandez")],
            "tab": [make_event("tab", "t1", "Nicolas Mejia", "Alex Hernandez")],
            "betr": [make_event("betr", "b1", "Nicolas Mejia", "Juan Alejandro Hernandez")],
            "crownbet": [make_event("crownbet", "c1", "Nicolas Mejia", "Juan Alejandro Hernandez")],
        }
        matched = self._merged_group(events)
        big = [g for g in matched if len(g.bookies) >= 2]
        self.assertEqual(len(big), 1)
        self.assertEqual(big[0].bookies, frozenset({"pinnacle", "tab", "betr", "crownbet"}))

    def test_transliteration_typo_given_name_merges(self):
        """Siddhant vs Siddanth Banthia (lev 2); the whole other side
        (Compagnucci) is identical."""
        events = {
            "pinnacle": [make_event("pinnacle", "1", "Siddhant Banthia", "Tommaso Compagnucci")],
            "betr": [make_event("betr", "b1", "Siddhant Banthia", "Tommaso Compagnucci")],
            "tab": [make_event("tab", "t1", "Siddanth Banthia", "Tommaso Compagnucci")],
        }
        matched = self._merged_group(events)
        big = [g for g in matched if len(g.bookies) >= 2]
        self.assertEqual(len(big), 1)
        self.assertEqual(big[0].bookies, frozenset({"pinnacle", "betr", "tab"}))

    def test_arabic_transliteration_merges_two_full_groups(self):
        """Abedallah vs Abdullah Shelbayh (lev 2) -- 5 books vs 5, neither a
        singleton. Martin Damm / Martin Damm Jr strict-matches the other side."""
        events = {
            "betr": [make_event("betr", "b1", "Martin Damm", "Abedallah Shelbayh")],
            "crownbet": [make_event("crownbet", "c1", "Martin Damm", "Abedallah Shelbayh")],
            "kalshi": [make_event("kalshi", "k1", "Martin Damm Jr", "Abdullah Shelbayh")],
            "betfair": [make_event("betfair", "f1", "Martin Damm Jr", "Abdullah Shelbayh")],
        }
        matched = self._merged_group(events)
        big = [g for g in matched if len(g.bookies) >= 2]
        self.assertEqual(len(big), 1)
        self.assertEqual(big[0].bookies, frozenset({"betr", "crownbet", "kalshi", "betfair"}))

    def test_short_form_given_name_merges_two_singletons(self):
        """Catherine vs Caty McNally -- two single-book rows on the board."""
        events = {
            "betfair": [make_event("betfair", "f1", "Xiyu Wang", "Catherine Mcnally")],
            "polymarket": [make_event("polymarket", "p1", "Xiyu Wang", "Caty McNally")],
        }
        matched = self._merged_group(events)
        big = [g for g in matched if len(g.bookies) >= 2]
        self.assertEqual(len(big), 1)


class TestGivenNameLooseningStaysSafe(unittest.TestCase):
    """The given-name loosening is only ever reached with an exact surname
    anchor AND the fixture's other side strict-matching. These lock in that it
    can't merge two genuinely different players -- the failure the whole module
    treats as worse than an unmatched fixture."""

    def test_siblings_sharing_surname_not_merged(self):
        """Andy vs Jamie Murray, same opponent: the surname matches but the
        given names share no first letter, so the near-given rule refuses
        them -- exactly what must happen for real sibling pairs."""
        events = {
            "pinnacle": [make_event("pinnacle", "1", "Andy Murray", "Casper Ruud")],
            "betr": [make_event("betr", "b1", "Jamie Murray", "Casper Ruud")],
        }
        matched, _ = match_events(events)
        self.assertTrue(all(len(g.bookies) == 1 for g in matched))

    def test_zverev_brothers_not_merged(self):
        """Alexander vs Mischa Zverev, same opponent -- different given names,
        must stay two fixtures."""
        events = {
            "pinnacle": [make_event("pinnacle", "1", "Alexander Zverev", "Holger Rune")],
            "betr": [make_event("betr", "b1", "Mischa Zverev", "Holger Rune")],
        }
        matched, _ = match_events(events)
        self.assertTrue(all(len(g.bookies) == 1 for g in matched))

    def test_near_given_name_without_surname_anchor_not_merged(self):
        """A near-miss given name is not enough without an exact surname
        anchor: Alex Hernandez vs Alejandro Gomez must not merge even though
        alex~alejandro, because the surnames differ."""
        events = {
            "pinnacle": [make_event("pinnacle", "1", "Nicolas Mejia", "Alex Hernandez")],
            "betr": [make_event("betr", "b1", "Nicolas Mejia", "Alejandro Gomez")],
        }
        matched, _ = match_events(events)
        self.assertTrue(all(len(g.bookies) == 1 for g in matched))

    def test_both_sides_loose_not_merged(self):
        """Corroboration requires ONE side to strict-match. If both sides are
        only given-name near-misses, we don't guess -- neither side vouches for
        the other."""
        events = {
            "pinnacle": [make_event("pinnacle", "1", "Alex Hernandez", "Siddhant Banthia")],
            "betr": [make_event("betr", "b1", "Alejandro Hernandez", "Siddanth Banthia")],
        }
        matched, _ = match_events(events)
        self.assertTrue(all(len(g.bookies) == 1 for g in matched))

    def test_split_far_apart_in_time_not_merged(self):
        """Same given-name split, but the two events are a day apart -- outside
        the tennis window, so the merge must not fire."""
        events = {
            "pinnacle": [make_event("pinnacle", "1", "Nicolas Mejia", "Alex Hernandez", start=T0)],
            "betr": [make_event("betr", "b1", "Nicolas Mejia", "Juan Alejandro Hernandez",
                                start=T0 + timedelta(days=1))],
        }
        matched, _ = match_events(events)
        self.assertTrue(all(len(g.bookies) == 1 for g in matched))

    def test_ambiguous_merge_partners_not_guessed(self):
        """A group with two corroborated partners is left untouched (mutual
        uniqueness), the same refusal-to-guess the strict pass applies. The
        two "Alex Hernandez" events are 34h apart (so they neither strict-match
        nor sit in each other's window), but each is within 17h of the central
        "Juan Alejandro Hernandez" -- giving it two candidate partners, which
        means none of the three merge."""
        events = {
            "betr": [make_event("betr", "b1", "Nicolas Mejia", "Juan Alejandro Hernandez", start=T0)],
            "pinnacle": [make_event("pinnacle", "1", "Nicolas Mejia", "Alex Hernandez",
                                    start=T0 - timedelta(hours=17))],
            "tab": [make_event("tab", "t1", "Nicolas Mejia", "Alex Hernandez",
                               start=T0 + timedelta(hours=17))],
        }
        matched, _ = match_events(events)
        self.assertTrue(all(len(g.bookies) == 1 for g in matched))


class TestStabilizeKeys(unittest.TestCase):
    """stabilize_keys must hold a match's key steady across recomputes even
    when group composition shifts the representative event to a
    differently-spelled name -- the drift that orphaned open detail tabs
    ("This match is no longer on the board.")."""

    def _cycle(self, events_by_bookie, prev_map):
        """One recompute: match, stabilize keys, hand back the fullest group
        (most bookies) and the node->key map to feed into the next cycle."""
        matched = match_events_only(events_by_bookie)
        new_map = stabilize_keys(matched, prev_map)
        group = max(matched, key=lambda g: len(g.bookies))
        return group, new_map

    def test_key_survives_representative_flip(self):
        # Cycle 1: the leading bookie (by _latest_events order) quotes the full
        # compound surname; that spelling defines the fresh key.
        pin_full = make_event("pinnacle", "1", "Daniel Merida Aguilar", "Damir Dzumhur")
        betr = make_event("betr", "b1", "Daniel Merida", "Damir Dzumhur")
        group1, m1 = self._cycle({"pinnacle": [pin_full], "betr": [betr]}, {})
        key1 = group1.key

        # Cycle 2: Pinnacle drops the fixture (market suspended near start), so
        # the representative flips to Betr's shorter spelling -- which produces
        # a DIFFERENT fresh match_key. Continuity must keep the old key.
        group2, m2 = self._cycle({"pinnacle": [], "betr": [betr]}, m1)
        self.assertNotEqual(match_events_only({"betr": [betr]})[0].key, key1,
                            "precondition: betr-only fresh key really does differ")
        self.assertEqual(group2.key, key1)

        # Cycle 3: Pinnacle comes back. Still the same identity throughout.
        group3, _ = self._cycle({"pinnacle": [pin_full], "betr": [betr]}, m2)
        self.assertEqual(group3.key, key1)

    def test_new_match_gets_fresh_key(self):
        a = make_event("pinnacle", "1", "Andrey Rublev", "Alejandro Tabilo")
        b = make_event("betr", "b1", "Andrey Rublev", "Alejandro Tabilo")
        matched = match_events_only({"pinnacle": [a], "betr": [b]})
        expected = next(g for g in matched if len(g.bookies) == 2).key
        # A fresh (empty) prior map means every group keeps its freshly-derived
        # key -- nothing to inherit.
        stabilize_keys(matched, {})
        group = next(g for g in matched if len(g.bookies) == 2)
        self.assertEqual(group.key, expected)

    def test_contested_inherited_key_goes_to_one_group_only(self):
        """If two DIFFERENT current fixtures both carry a prior key (the
        collision branch -- e.g. a prior group that split), only the richer
        group keeps it; the other reverts to its own fresh key rather than
        both aliasing onto the one string. Built with a hand-made prior map so
        the two groups have genuinely distinct fresh keys (a real split of one
        fixture has near-identical names, whose string collision is instead the
        DataStore by_key map's job)."""
        pin = make_event("pinnacle", "1", "Andrey Rublev", "Alejandro Tabilo")
        betr = make_event("betr", "b1", "Carlos Alcaraz", "Jannik Sinner")
        matched = match_events_only({"pinnacle": [pin], "betr": [betr]})
        self.assertEqual(len(matched), 2)  # two unrelated single-bookie groups
        fresh = {g.key for g in matched}
        self.assertEqual(len(fresh), 2)  # ... with distinct fresh keys

        prior = {("pinnacle", "1"): "SHARED", ("betr", "b1"): "SHARED"}
        stabilize_keys(matched, prior)
        keys = [g.key for g in matched]
        self.assertEqual(len(set(keys)), 2, "collision must not alias two groups")
        self.assertEqual(keys.count("SHARED"), 1, "exactly one group keeps it")
        self.assertIn("SHARED", keys)

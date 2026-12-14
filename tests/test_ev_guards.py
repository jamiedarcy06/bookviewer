"""Fair-value guards: a wide reference venue never makes the fair, and two
books crossing each other on EITHER leg blank it."""
import unittest

from bookviewer import ev


def _odds(p):
    return 1.0 / p


class TestWideSourceNeverFair(unittest.TestCase):
    def setUp(self):
        self.saved = ev.fair_max_spread()

    def tearDown(self):
        ev.set_fair_max_spread(self.saved)

    def test_garland_under_21_5(self):
        # 2026-11-04 Darius Garland Under 21.5: 4codds alone, Under 1.279 /
        # Over ~1.91 (31c of hold) made a 62.9% fair and a -14% CLV bet.
        qa = {"fourcodds": (1.2793, None)}
        qb = {"fourcodds": (1.909, None)}
        for cap in (ev.FAIR_MAX_SPREAD, 0.05):
            ev.set_fair_max_spread(cap)
            (src,) = ev._source_inputs(qa, qb)
            self.assertEqual(src.weight_a, 0)
            self.assertIn("too wide", src.note)
            self.assertIsNone(ev._source_probs(qa, qb))

    def test_wide_exchange_alone(self):
        ev.set_fair_max_spread(ev.FAIR_MAX_SPREAD)
        qa = {"fourcasters": (_odds(0.629), _odds(0.782))}
        qb = {"fourcasters": (_odds(0.371), _odds(0.524))}
        self.assertIsNone(ev._source_probs(qa, qb))


class TestVenueCrossBothLegs(unittest.TestCase):
    def setUp(self):
        self.saved = ev.fair_max_spread()
        ev.set_fair_max_spread(ev.FAIR_MAX_SPREAD)

    def tearDown(self):
        ev.set_fair_max_spread(self.saved)

    def test_cross_on_complement_only(self):
        # Separate books per side: leg a agrees, leg b crosses by 6c
        # (novig bids 0.53, betfair offers 0.47).
        qa = {"betfair": (_odds(0.50), _odds(0.51)), "novig": (_odds(0.50), _odds(0.51))}
        qb = {"betfair": (_odds(0.46), _odds(0.47)), "novig": (_odds(0.54), _odds(0.55))}
        pair, crossed = ev._blend(ev._source_inputs(qa, qb))
        self.assertIsNone(pair)
        self.assertEqual(len(crossed), 1)
        self.assertEqual(crossed[0][0], "novig (other side)")
        self.assertEqual(crossed[0][2], "betfair (other side)")

    def test_mirrored_binary_cross_listed_once(self):
        # Kalshi 0.39/0.41 vs Polymarket 0.47/0.49 on a; their mirrors on b.
        qa = {"kalshi": (_odds(0.40), _odds(0.41)), "polymarket": (_odds(0.48), _odds(0.49))}
        qb = {"kalshi": (_odds(0.60), _odds(0.61)), "polymarket": (_odds(0.52), _odds(0.53))}
        pair, crossed = ev._blend(ev._source_inputs(qa, qb))
        self.assertIsNone(pair)
        self.assertEqual([(c[0], c[2]) for c in crossed], [("polymarket", "kalshi")])

    def test_no_cross_keeps_fair(self):
        qa = {"kalshi": (_odds(0.50), _odds(0.51)), "polymarket": (_odds(0.51), _odds(0.52))}
        qb = {"kalshi": (_odds(0.50), _odds(0.51)), "polymarket": (_odds(0.49), _odds(0.50))}
        pair, crossed = ev._blend(ev._source_inputs(qa, qb))
        self.assertIsNotNone(pair)
        self.assertEqual(crossed, [])


if __name__ == "__main__":
    unittest.main()

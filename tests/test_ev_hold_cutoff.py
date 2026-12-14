"""The +EV page's fair hold cutoff (ev.set_fair_max_spread): a reference
venue whose spread (exchange) or margin (Pinnacle) is above it sits out."""
import unittest

from bookviewer import ev


def _odds(p):
    return 1.0 / p


class TestFairHoldCutoff(unittest.TestCase):
    def setUp(self):
        self.saved = ev.fair_max_spread()

    def tearDown(self):
        ev.set_fair_max_spread(self.saved)

    def _inputs(self):
        # Pinnacle at a 6% margin; Kalshi 0.48/0.56 (8c wide) on each leg.
        qa = {"pinnacle": (_odds(0.53), None), "kalshi": (_odds(0.52), _odds(0.56))}
        qb = {"pinnacle": (_odds(0.53), None), "kalshi": (_odds(0.48), _odds(0.52))}
        return {s.bookie: s for s in ev._source_inputs(qa, qb)}

    def test_default_keeps_both(self):
        ev.set_fair_max_spread(ev.FAIR_MAX_SPREAD)
        got = self._inputs()
        self.assertGreater(got["pinnacle"].weight_a, 0)
        self.assertGreater(got["kalshi"].weight_a, 0)

    def test_5c_cutoff_drops_both(self):
        ev.set_fair_max_spread(0.05)
        got = self._inputs()
        self.assertEqual(got["pinnacle"].weight_a, 0)
        self.assertIn("cutoff", got["pinnacle"].note)
        self.assertEqual(got["kalshi"].weight_a, 0)
        self.assertIn("too wide", got["kalshi"].note)

    def test_7c_cutoff_keeps_pinnacle_only(self):
        ev.set_fair_max_spread(0.07)
        got = self._inputs()
        self.assertGreater(got["pinnacle"].weight_a, 0)
        self.assertEqual(got["kalshi"].weight_a, 0)

    def test_clamped(self):
        self.assertEqual(ev.set_fair_max_spread(0), 0.005)
        self.assertEqual(ev.set_fair_max_spread(5), 0.5)


if __name__ == "__main__":
    unittest.main()

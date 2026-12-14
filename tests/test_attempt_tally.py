"""bookies/base.py::AttemptTally -- a skip-the-bad-item fetch loop must still
raise when EVERY item failed (caught live 2026-10-15: Sportsbet behind an
Akamai 403 reported a healthy, empty racing board)."""
import unittest

from bookviewer.bookies.base import AttemptTally


def _loop(outcomes):
    tally = AttemptTally()
    got = []
    for ok in outcomes:
        tally.attempt()
        try:
            if not ok:
                raise ConnectionError("403")
        except Exception as exc:
            tally.fail(exc)
            continue
        got.append(ok)
    tally.raise_if_all_failed("racing date")
    return got


class TestAttemptTally(unittest.TestCase):
    def test_partial_failure_is_skipped(self):
        self.assertEqual(_loop([True, False, True]), [True, True])

    def test_total_failure_raises_with_cause(self):
        with self.assertRaises(RuntimeError) as ctx:
            _loop([False, False])
        self.assertIn("every racing date fetch failed (2/2)", str(ctx.exception))
        self.assertIsInstance(ctx.exception.__cause__, ConnectionError)

    def test_nothing_attempted_is_not_a_failure(self):
        self.assertEqual(_loop([]), [])


if __name__ == "__main__":
    unittest.main()

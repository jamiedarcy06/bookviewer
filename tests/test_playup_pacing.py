"""Tests for bookies/playup.py's shared adaptive pacer and the post-429
short-circuit in fetch_match_props.

The coordination fix: web/datastore.py builds a SEPARATE PlayupClient per sport
(tennis + MLB), but the two share one nextbet per-IP rate budget. The pacer is
therefore keyed by bookie name (`_pacer_for`) so both clients space requests
against ONE schedule instead of two independent ones that jointly hit ~2x the
intended rate. These tests use a fake clock (no real sleeping, no network).
"""
import unittest

from bookviewer.bookies import playup
from bookviewer.bookies.playup import PlayupClient, _Pacer, _pacer_for
from bookviewer.request_log import RateLimited


class _FakeClock:
    """time.monotonic()/sleep() stand-in: sleep advances virtual time so we can
    measure how long a paced sequence *would* take, deterministically."""

    def __init__(self):
        self.t = 0.0

    def monotonic(self):
        return self.t

    def sleep(self, seconds):
        self.t += max(0.0, seconds)


class SharedPacerTest(unittest.TestCase):
    def setUp(self):
        # Fresh registry + fake clock; restore both afterwards.
        self._saved = dict(playup._PACERS)
        playup._PACERS.clear()
        self._real_time = playup.time
        self.clock = _FakeClock()
        playup.time = self.clock
        self.addCleanup(lambda: setattr(playup, "time", self._real_time))
        self.addCleanup(lambda: (playup._PACERS.clear(), playup._PACERS.update(self._saved)))

    def test_two_clients_share_one_pacer(self):
        c1, c2 = PlayupClient(), PlayupClient()
        self.assertIs(c1._pacer, c2._pacer, "both sport clients must share one pacer")
        self.assertIs(c1._pacer, _pacer_for("playup"))

    def test_different_names_get_different_pacers(self):
        self.assertIsNot(_pacer_for("a"), _pacer_for("b"))
        self.assertIs(_pacer_for("a"), _pacer_for("a"))

    def test_429_on_one_client_backs_off_the_other(self):
        c1, c2 = PlayupClient(), PlayupClient()
        base = c2._pacer._interval
        c1._pacer.record_429(None)  # tennis client hits a 429
        self.assertGreater(c2._pacer._interval, base, "MLB client must inherit the backoff")
        self.assertEqual(c1._pacer._interval, c2._pacer._interval)

    def test_shared_pacer_serializes_interleaved_requests(self):
        """6 paces interleaved across the two clients ride ONE schedule, so the
        virtual clock advances 5*interval -- proof the second client can't slip
        a request in ahead of the shared next-slot."""
        c1, c2 = PlayupClient(), PlayupClient()
        interval = c1._pacer._interval
        for client in (c1, c2, c1, c2, c1, c2):
            client._pacer.pace()
        self.assertAlmostEqual(self.clock.t, 5 * interval)

    def test_independent_pacers_would_finish_sooner(self):
        """The pre-fix arrangement (a pacer per instance) under the SAME workload
        finishes in less virtual time -- i.e. lets more requests through per
        second. This pins down exactly what the shared pacer prevents."""
        p1, p2 = _Pacer(), _Pacer()  # two independent schedules, as before
        interval = p1._interval
        shared_clock_start = self.clock.t
        for pacer in (p1, p2, p1, p2, p1, p2):
            pacer.pace()
        independent_elapsed = self.clock.t - shared_clock_start
        self.assertLess(
            independent_elapsed, 5 * interval,
            "independent pacers must let the workload through faster than the shared one",
        )


class FetchMatchPropsRateLimitTest(unittest.TestCase):
    """The post-429 short-circuit: once a group fetch raises RateLimited the whole
    client is parked, so fetch_match_props must propagate (omitting the event so
    its cached markets stand) rather than plod through every remaining group."""

    _DETAIL = {
        "data": {"relationships": {"event_market_groups": {"data": [{"id": "g1"}, {"id": "g2"}]}}},
        "included": [
            {"type": "event_market_groups", "id": "g1",
             "attributes": {"number_of_active_markets": 2, "is_primary": False}},
            {"type": "event_market_groups", "id": "g2",
             "attributes": {"number_of_active_markets": 2, "is_primary": False}},
        ],
    }

    def _client_with(self, group_exc):
        client = PlayupClient()
        calls = []

        def fake_get(path, params=None):
            calls.append(path)
            if path.startswith("/sport_events/"):
                return self._DETAIL
            raise group_exc()

        client._get = fake_get
        return client, calls

    def test_ratelimited_propagates_after_first_group(self):
        client, calls = self._client_with(lambda: RateLimited("playup cooldown, 20s left"))
        with self.assertRaises(RateLimited):
            client.fetch_match_props("176400")
        group_calls = [p for p in calls if p.startswith("/event_market_groups/")]
        self.assertEqual(len(group_calls), 1, "must bail on the first parked group, not try g2")

    def test_generic_group_error_still_skips_and_continues(self):
        client, calls = self._client_with(lambda: ValueError("dead group"))
        with self.assertLogs("bookviewer.bookies.playup", level="WARNING"):
            result = client.fetch_match_props("176400")
        self.assertEqual(result, [], "both groups failed -> empty sheet, but no raise")
        group_calls = [p for p in calls if p.startswith("/event_market_groups/")]
        self.assertEqual(len(group_calls), 2, "a non-cooldown error skips one group and tries the next")


if __name__ == "__main__":
    unittest.main()

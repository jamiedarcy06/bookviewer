"""Reactive rate-limit cooldown tests for request_log.instrument_session.

The universal wrapper every bookie session routes through must, on a 429,
park all further requests to that bookie for a capped cooldown instead of
firing straight through the limit (which is what escalates a brief throttle
into a long ban -- see the module's cooldown section). These drive the wrapper
with a fake session + fake clock (no network) and assert the parking, the
Retry-After capping, the suppression while parked, and the recovery on the
first good response.
"""
import unittest
from unittest.mock import patch

from bookviewer import request_log
from bookviewer.request_log import RateLimited, _retry_after_seconds, instrument_session


class _Resp:
    def __init__(self, status, headers=None):
        self.status_code = status
        self.headers = headers or {}


class _Session:
    """Hands back queued responses in order, counting how many requests
    actually reached it (a suppressed request never does)."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.sent = 0

    def request(self, method, url, *args, **kwargs):
        self.sent += 1
        return self._responses.pop(0)


class _Clock:
    def __init__(self, start=1000.0):
        self.t = start

    def __call__(self):
        return self.t


class CooldownTest(unittest.TestCase):
    def setUp(self):
        # Unique bookie name per test so the module-global cooldown/rate state
        # never bleeds between tests; still clear defensively.
        self.bookie = f"testbook-{self.id()}"
        request_log._cooldown_until.pop(self.bookie, None)
        request_log._history.pop(self.bookie, None)
        self.clock = _Clock()
        self._patch = patch.object(request_log.time, "monotonic", self.clock)
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self.addCleanup(lambda: request_log._cooldown_until.pop(self.bookie, None))
        self.addCleanup(lambda: request_log._history.pop(self.bookie, None))

    def _instrument(self, session, **kwargs):
        instrument_session(session, self.bookie, **kwargs)

    def test_429_parks_then_suppresses_without_sending(self):
        session = _Session([_Resp(429, {"Retry-After": "50"})])
        self._instrument(session)

        # First call reaches the server, gets the 429 back, and parks the book.
        resp = session.request("GET", "http://x")
        self.assertEqual(resp.status_code, 429)
        self.assertEqual(session.sent, 1)

        # Still inside the cooldown: the next call is short-circuited -- it
        # raises RateLimited and never reaches the (now empty) session queue.
        with self.assertRaises(RateLimited):
            session.request("GET", "http://x")
        self.assertEqual(session.sent, 1)

    def test_probes_again_once_cooldown_elapses(self):
        session = _Session([_Resp(429, {"Retry-After": "50"}), _Resp(200)])
        self._instrument(session)
        session.request("GET", "http://x")  # parks 50s

        self.clock.t += 49
        with self.assertRaises(RateLimited):
            session.request("GET", "http://x")  # still parked

        self.clock.t += 2  # now past the 50s park
        resp = session.request("GET", "http://x")  # probe goes out
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(session.sent, 2)

    def test_retry_after_is_capped(self):
        # A punitive Retry-After (~22h) must be clamped to the cap, not honoured.
        session = _Session([_Resp(429, {"Retry-After": "79398"})])
        self._instrument(session, cooldown_cap=120.0)
        session.request("GET", "http://x")
        parked = request_log._cooldown_until[self.bookie] - self.clock.t
        self.assertAlmostEqual(parked, 120.0, places=3)

    def test_no_retry_after_uses_default(self):
        session = _Session([_Resp(429)])
        self._instrument(session, cooldown_default=30.0)
        session.request("GET", "http://x")
        parked = request_log._cooldown_until[self.bookie] - self.clock.t
        self.assertAlmostEqual(parked, 30.0, places=3)

    def test_good_response_clears_cooldown(self):
        session = _Session([_Resp(429, {"Retry-After": "50"}), _Resp(200)])
        self._instrument(session)
        session.request("GET", "http://x")
        self.assertIn(self.bookie, request_log._cooldown_until)

        self.clock.t += 51
        session.request("GET", "http://x")  # 200
        self.assertNotIn(self.bookie, request_log._cooldown_until)

    def test_opt_out_never_parks(self):
        session = _Session([_Resp(429, {"Retry-After": "50"}), _Resp(429, {"Retry-After": "50"})])
        self._instrument(session, cooldown_statuses=frozenset())
        session.request("GET", "http://x")
        # Not parked, so the next call goes straight through rather than raising.
        session.request("GET", "http://x")
        self.assertEqual(session.sent, 2)
        self.assertNotIn(self.bookie, request_log._cooldown_until)

    def test_500_does_not_park(self):
        # A 5xx is logged but not a rate-limit signal, so it must not cool down.
        session = _Session([_Resp(503), _Resp(200)])
        self._instrument(session)
        session.request("GET", "http://x")
        self.assertNotIn(self.bookie, request_log._cooldown_until)
        resp = session.request("GET", "http://x")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(session.sent, 2)


class RetryAfterParseTest(unittest.TestCase):
    def test_delta_seconds(self):
        self.assertEqual(_retry_after_seconds("120"), 120.0)

    def test_absent_or_blank(self):
        self.assertIsNone(_retry_after_seconds(None))
        self.assertIsNone(_retry_after_seconds(""))
        self.assertIsNone(_retry_after_seconds("   "))

    def test_garbage_is_none(self):
        self.assertIsNone(_retry_after_seconds("soon"))

    def test_http_date_never_negative(self):
        # A date in the past clamps to 0, not a negative wait.
        self.assertEqual(_retry_after_seconds("Wed, 21 Oct 2015 07:28:00 GMT"), 0.0)


if __name__ == "__main__":
    unittest.main()

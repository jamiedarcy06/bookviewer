"""Tests for bookies/pointsbet.py's HTTP caching in `_get`.

PointsBet's Cloudflare responses are edge-cacheable with a `Cache-Control`
max-age and Last-Modified/ETag validators (verified live). `_get` mirrors a
browser: serve a still-fresh response with no request at all, and once stale
revalidate conditionally so an unchanged board returns a 0-byte 304 instead of
a full re-download. The cache policy itself lives in http_cache.py (shared with
betr); these tests exercise it end-to-end through PointsbetClient._get, pinning
both the policy and PointsBet's wiring of it, with a fake session and a
controllable clock -- no network, same as the rest of the suite.
"""
import unittest

from bookviewer import http_cache
from bookviewer.bookies.pointsbet import PointsbetClient
from bookviewer.http_cache import parse_max_age as _parse_max_age


class _FakeResponse:
    def __init__(self, status_code, payload=None, headers=None):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}
        self.content = b"" if status_code == 304 else b"x" * 100

    def raise_for_status(self):
        if self.status_code >= 400:
            raise AssertionError(f"unexpected error status {self.status_code}")

    def json(self):
        if self.status_code == 304:
            raise AssertionError("json() must never be called on a 304 (empty body)")
        return self._payload


class _FakeSession:
    """Records every call and returns queued responses. `.request` exists only
    because the real instrument_session patches it; the client calls `.get`."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []  # list of (url, params, headers)

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append((url, params, dict(headers or {})))
        return self._responses.pop(0)

    def request(self, *a, **k):  # pragma: no cover - not exercised
        raise AssertionError("client should call .get, not .request")


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def monotonic(self):
        return self.t


class PointsbetCacheTest(unittest.TestCase):
    def setUp(self):
        self.clock = _Clock()
        self._real_time = http_cache.time
        http_cache.time = self.clock  # ConditionalGetCache reads time.monotonic()
        self.addCleanup(lambda: setattr(http_cache, "time", self._real_time))
        self.client = PointsbetClient()

    def _install(self, responses):
        session = _FakeSession(responses)
        self.client._session = session
        return session

    def test_fresh_within_max_age_serves_without_request(self):
        session = self._install([
            _FakeResponse(200, {"v": 1}, {"Cache-Control": "public, max-age=25", "Last-Modified": "LM1"}),
        ])
        first = self.client._get("https://x/comps")
        self.clock.t += 10  # still inside the 25s window
        second = self.client._get("https://x/comps")
        self.assertEqual(first, {"v": 1})
        self.assertEqual(second, {"v": 1})
        self.assertEqual(len(session.calls), 1, "second call must be served from cache, no request")

    def test_stale_revalidates_conditionally_and_reuses_body_on_304(self):
        session = self._install([
            _FakeResponse(200, {"v": 1}, {"Cache-Control": "max-age=6", "Last-Modified": "LM1", "ETag": "E1"}),
            _FakeResponse(304, headers={"Cache-Control": "max-age=6"}),
        ])
        first = self.client._get("https://x/event")
        self.clock.t += 10  # past the 6s window -> must revalidate
        second = self.client._get("https://x/event")
        self.assertEqual(second, {"v": 1}, "304 must reuse the cached parse")
        self.assertEqual(len(session.calls), 2)
        _, _, cond_headers = session.calls[1]
        self.assertEqual(cond_headers.get("If-Modified-Since"), "LM1")
        self.assertEqual(cond_headers.get("If-None-Match"), "E1")

    def test_304_slides_the_freshness_window(self):
        session = self._install([
            _FakeResponse(200, {"v": 1}, {"Cache-Control": "max-age=6", "Last-Modified": "LM1"}),
            _FakeResponse(304, headers={"Cache-Control": "max-age=6"}),
        ])
        self.client._get("https://x/event")
        self.clock.t += 10
        self.client._get("https://x/event")  # 304 -> window slides to now
        self.clock.t += 3  # inside the fresh 6s again
        self.client._get("https://x/event")
        self.assertEqual(len(session.calls), 2, "third call is within the post-304 window -> no request")

    def test_changed_body_replaces_cache_and_validators(self):
        session = self._install([
            _FakeResponse(200, {"v": 1}, {"Cache-Control": "max-age=6", "ETag": "E1"}),
            _FakeResponse(200, {"v": 2}, {"Cache-Control": "max-age=6", "ETag": "E2"}),
            _FakeResponse(304, headers={"Cache-Control": "max-age=6"}),
        ])
        self.assertEqual(self.client._get("https://x/e"), {"v": 1})
        self.clock.t += 10
        self.assertEqual(self.client._get("https://x/e"), {"v": 2}, "200 must replace the cached body")
        self.clock.t += 10
        self.assertEqual(self.client._get("https://x/e"), {"v": 2}, "next 304 reuses the *new* body")
        _, _, third_headers = session.calls[2]
        self.assertEqual(third_headers.get("If-None-Match"), "E2", "must revalidate against the latest ETag")

    def test_params_are_part_of_the_cache_key(self):
        session = self._install([
            _FakeResponse(200, {"page": 1}, {"Cache-Control": "max-age=25"}),
            _FakeResponse(200, {"page": 2}, {"Cache-Control": "max-age=25"}),
        ])
        self.assertEqual(self.client._get("https://x/e", {"page": 1}), {"page": 1})
        self.assertEqual(self.client._get("https://x/e", {"page": 2}), {"page": 2})
        self.assertEqual(len(session.calls), 2, "different params must not collide in the cache")

    def test_no_cache_control_always_revalidates(self):
        session = self._install([
            _FakeResponse(200, {"v": 1}, {"Last-Modified": "LM1"}),  # no Cache-Control -> max_age 0
            _FakeResponse(304, headers={}),
        ])
        self.client._get("https://x/e")
        self.clock.t += 0  # no time passes, but max_age is 0 so it's already stale
        self.client._get("https://x/e")
        self.assertEqual(len(session.calls), 2, "with no max-age every call revalidates")


class ParseMaxAgeTest(unittest.TestCase):
    def test_variants(self):
        self.assertEqual(_parse_max_age("public, max-age=25"), 25.0)
        self.assertEqual(_parse_max_age("max-age=6"), 6.0)
        self.assertEqual(_parse_max_age("no-cache"), 0.0)
        self.assertEqual(_parse_max_age(None), 0.0)
        self.assertEqual(_parse_max_age(""), 0.0)


if __name__ == "__main__":
    unittest.main()

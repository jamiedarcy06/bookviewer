"""Tests for bookies/betr.py's HTTP caching in `_get_json`.

Betr's ServiceStack/Cloudflare responses are edge-cacheable with a short
`Cache-Control` max-age and Last-Modified/ETag validators, and answer repeat
polls with a 0-byte 304 (verified in docs/betr.txt). `_get_json` routes through
the shared http_cache.ConditionalGetCache: serve a still-fresh response with no
request, and once stale revalidate conditionally. These tests pin betr's WIRING
of that cache (cache key from params, validators merged into HEADERS) with a
fake session and a controllable clock -- no network, same as the rest of the
suite. The cache policy itself is covered by test_pointsbet_cache.py.
"""
import unittest

from bookviewer import http_cache
from bookviewer.bookies.betr import HEADERS, BetrClient


class _FakeResponse:
    def __init__(self, status_code, payload=None, headers=None):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise AssertionError(f"unexpected error status {self.status_code}")

    def json(self):
        if self.status_code == 304:
            raise AssertionError("json() must never be called on a 304 (empty body)")
        return self._payload


class _FakeSession:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []  # list of (url, params, headers)

    def get(self, url, params=None, headers=None, timeout=None, **_kw):
        self.calls.append((url, params, dict(headers or {})))
        return self._responses.pop(0)

    def request(self, *a, **k):  # pragma: no cover - not exercised
        raise AssertionError("client should call .get, not .request")


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def monotonic(self):
        return self.t


class BetrCacheTest(unittest.TestCase):
    def setUp(self):
        self.clock = _Clock()
        self._real_time = http_cache.time
        http_cache.time = self.clock
        self.addCleanup(lambda: setattr(http_cache, "time", self._real_time))
        self.client = BetrClient()

    def _install(self, responses):
        session = _FakeSession(responses)
        self.client._session = session
        return session

    def _get(self, params):
        return self.client._get_json(
            "https://web20-api.bluebet.com.au/MasterCategory",
            params=params,
            headers=HEADERS,
            timeout=20,
        )

    def test_fresh_within_max_age_serves_without_request(self):
        session = self._install([
            _FakeResponse(200, {"v": 1}, {"Cache-Control": "public, max-age=15, s-maxage=30"}),
        ])
        first = self._get({"EventTypeId": 104})
        self.clock.t += 5  # inside the 15s window
        second = self._get({"EventTypeId": 104})
        self.assertEqual(first, {"v": 1})
        self.assertEqual(second, {"v": 1})
        self.assertEqual(len(session.calls), 1, "second call must be served from cache, no request")

    def test_stale_revalidates_with_validators_merged_into_headers(self):
        session = self._install([
            _FakeResponse(200, {"v": 1}, {"Cache-Control": "max-age=10", "Last-Modified": "LM1", "ETag": "E1"}),
            _FakeResponse(304, headers={"Cache-Control": "max-age=10"}),
        ])
        self._get({"EventTypeId": 104})
        self.clock.t += 20  # past the 10s window -> must revalidate
        second = self._get({"EventTypeId": 104})
        self.assertEqual(second, {"v": 1}, "304 must reuse the cached parse")
        self.assertEqual(len(session.calls), 2)
        _, _, cond_headers = session.calls[1]
        # The conditional validators ride alongside betr's own HEADERS, not
        # instead of them (ServiceStack picks JSON vs HTML off Content-Type).
        self.assertEqual(cond_headers.get("If-Modified-Since"), "LM1")
        self.assertEqual(cond_headers.get("If-None-Match"), "E1")
        self.assertEqual(cond_headers.get("Content-Type"), HEADERS["Content-Type"])

    def test_params_are_part_of_the_cache_key(self):
        session = self._install([
            _FakeResponse(200, {"sport": "tennis"}, {"Cache-Control": "max-age=15"}),
            _FakeResponse(200, {"sport": "mlb"}, {"Cache-Control": "max-age=15"}),
        ])
        self.assertEqual(self._get({"EventTypeId": 104}), {"sport": "tennis"})
        self.assertEqual(self._get({"EventTypeId": 103}), {"sport": "mlb"})
        self.assertEqual(len(session.calls), 2, "different EventTypeId must not collide in the cache")


if __name__ == "__main__":
    unittest.main()

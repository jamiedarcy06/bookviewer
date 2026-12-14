"""request_log._fast_json must never read the body when it wraps a response.

requests' `.content` is a property that downloads the whole body, so touching
it at wrap time (even via hasattr) hung every streamed SSE response forever --
bestbook's /slate and /events never end, and BestBook sat at 0 events in every
sport (caught live 2026-11-07)."""

import json

from bookviewer.request_log import _fast_json


class _StreamedResponse:
    """Stands in for a streamed response: reading the body is an error."""

    def __init__(self, body: bytes = b'{"a": 1}'):
        self._body = body
        self.reads = 0

    @property
    def content(self):
        self.reads += 1
        return self._body

    def json(self, **kwargs):
        return json.loads(self._body, **kwargs)


def test_wrapping_does_not_read_the_body():
    r = _StreamedResponse()
    _fast_json(r)
    assert r.reads == 0


def test_wrapped_json_still_decodes():
    r = _StreamedResponse(b'{"a": [1, 2.5, "x"]}')
    _fast_json(r)
    assert r.json() == {"a": [1, 2.5, "x"]}


def test_falls_back_on_what_orjson_refuses():
    r = _StreamedResponse(b'{"a": NaN}')
    _fast_json(r)
    out = r.json()
    assert out["a"] != out["a"]  # NaN, via the stdlib fallback

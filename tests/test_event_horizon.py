"""The US event window: one setting (bookies/_exchange), 24h by default
(2026-11-06), BOOKVIEWER_EVENT_HORIZON_HOURS to widen it."""
from datetime import timedelta

from bookviewer.bookies import _exchange


def test_default_is_24h_everywhere(monkeypatch):
    monkeypatch.delenv("BOOKVIEWER_EVENT_HORIZON_HOURS", raising=False)
    assert _exchange._horizon_hours() == 24.0


def test_env_override_and_bad_values(monkeypatch):
    monkeypatch.setenv("BOOKVIEWER_EVENT_HORIZON_HOURS", "168")
    assert _exchange._horizon_hours() == 168.0
    for bad in ("", "abc", "-5", "0"):
        monkeypatch.setenv("BOOKVIEWER_EVENT_HORIZON_HOURS", bad)
        assert _exchange._horizon_hours() == 24.0


def test_store_and_scan_windows_follow_it():
    from bookviewer.web.datastore import EVENT_HORIZON_BY_SPORT, SCAN_HORIZON_HOURS_BY_SPORT
    for sport, window in EVENT_HORIZON_BY_SPORT.items():
        assert window == _exchange.horizon(sport)
        assert SCAN_HORIZON_HOURS_BY_SPORT[sport] <= window / timedelta(hours=1)

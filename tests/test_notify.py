"""Desktop arb alerts (notify.py): only new arbs toast, batched, with a repeat
window and an on/off switch persisted to settings.json."""
from __future__ import annotations

import pytest

from bookviewer import notify
from bookviewer.notify import Alert, AlertTracker


@pytest.fixture
def toasts(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(notify, "_enabled", None)
    monkeypatch.setattr(notify, "_last_alerted", {})
    sent = []
    monkeypatch.setattr(notify, "toast", lambda title, body, url=None: sent.append((title, body, url)))
    return sent


def _a(key, edge=0.02):
    return Alert(key=(key,), edge=edge, line=f"arb {key}", path=f"/x?{key}")


def test_on_by_default_and_persisted(toasts, tmp_path):
    assert notify.enabled() is True
    notify.set_enabled(False)
    notify._enabled = None  # as after a restart
    assert notify.enabled() is False
    assert (tmp_path / "bookviewer" / "settings.json").exists()


def test_only_new_arbs_toast_once_batched_best_first(toasts):
    t = AlertTracker("racing")
    assert [a.key for a in t.update([_a("x", 0.01), _a("y", 0.03)], "Racing", now=0)] == [("y",), ("x",)]
    assert toasts == [("Racing: 2 new arbs", "arb y\narb x", notify.BASE_URL + "/x?y")]
    # Still live next cycle: nothing.
    assert t.update([_a("x"), _a("y")], "Racing", now=10) == []
    # A third appears: just that one.
    t.update([_a("x"), _a("y"), _a("z")], "Racing", now=20)
    assert toasts[-1][0] == "Racing: new arb" and toasts[-1][1] == "arb z"


def test_flicker_within_repeat_window_is_not_reannounced(toasts):
    t = AlertTracker("racing")
    t.update([_a("x")], "Racing", now=0)
    t.update([], "Racing", now=10)
    assert t.update([_a("x")], "Racing", now=20) == []
    t.update([], "Racing", now=30)
    assert t.update([_a("x")], "Racing", now=notify.REPEAT_SECONDS + 1) != []
    assert len(toasts) == 2


def test_disabled_sends_nothing_and_new_means_new_after_reenabling(toasts):
    notify.set_enabled(False)
    t = AlertTracker("racing")
    assert t.update([_a("x")], "Racing", now=0) == []
    notify.set_enabled(True)
    # x was already live while off -- only arbs appearing after re-enabling toast.
    assert t.update([_a("x"), _a("y")], "Racing", now=10)[0].key == ("y",)
    assert len(toasts) == 1


@pytest.fixture
def fresh_feed(toasts, monkeypatch):
    from collections import deque

    monkeypatch.setattr(notify, "_feed", deque(maxlen=notify.FEED_MAX))
    monkeypatch.setattr(notify, "_overlay_seen", float("-inf"))
    monkeypatch.setattr(notify, "_live_by_source", {})
    return toasts


def test_overlay_running_gets_cards_not_toasts(fresh_feed):
    t = AlertTracker("racing")
    notify.feed(now=100)  # the overlay polls
    t.update([_a("x", 0.02), _a("y", 0.03)], "Racing", now=101)
    assert fresh_feed == []  # no toast while the overlay is up
    cards = notify.feed(now=102)
    assert [c["line"] for c in cards] == ["arb y", "arb x"] and all(c["live"] for c in cards)
    # x closes: its card stays, flagged not live, until acknowledged.
    t.update([_a("y")], "Racing", now=103)
    assert {c["line"]: c["live"] for c in notify.feed(now=104)} == {"arb y": True, "arb x": False}
    assert notify.ack([cards[0]["id"]]) == 1
    assert [c["line"] for c in notify.feed(now=105)] == ["arb x"]
    assert notify.ack() == 1 and notify.feed(now=106) == []


def test_closed_card_is_told_what_changed_once(fresh_feed):
    t = AlertTracker("racing")
    notify.feed(now=100)
    t.update([Alert(key=("x",), edge=0.02, line="arb x", path="/x", detail=(4.0, 3.0))], "Racing", now=101)
    assert notify.closed_unexplained("racing") == []  # still live
    t.update([], "Racing", now=102)
    ((card_id, key, detail),) = notify.closed_unexplained("racing")
    assert (key, detail) == (("x",), (4.0, 3.0))
    notify.set_change(card_id, "Ladbrokes 4.00 → 3.50")
    notify.set_change(card_id, "later")  # set once: the first cycle it was gone
    assert notify.closed_unexplained("racing") == []
    assert [c["change"] for c in notify.feed(now=103)] == ["Ladbrokes 4.00 → 3.50"]


def test_live_card_follows_the_price_and_closes_against_the_last_one(fresh_feed):
    # Caught live: a card said Ladbrokes 51 while the arb stayed open and the
    # book came in to 46 -- a live card must show this cycle's prices.
    def lad(back, edge):
        return Alert(key=("x",), edge=edge, headline=f"WIN #1 @ {back:.2f}", line=f"Ladbrokes @ {back:.2f}",
                     path="/x", detail=(back, 16.5))

    t = AlertTracker("racing")
    notify.feed(now=100)
    t.update([lad(51.0, 2.0)], "Racing", now=101)
    t.update([lad(46.0, 1.8)], "Racing", now=102)  # still live, price moved: no new card
    (card,) = notify.feed(now=103)
    assert (card["headline"], card["line"], card["edge"]) == ("WIN #1 @ 46.00", "Ladbrokes @ 46.00", 1.8)
    t.update([], "Racing", now=104)
    ((_, _, detail),) = notify.closed_unexplained("racing")
    assert detail == (46.0, 16.5)  # the close is told against what the card last showed
    notify.ack()
    t.update([lad(41.0, 1.5)], "Racing", now=105)  # an acked card is left alone
    assert notify.feed(now=106) == []


def test_toast_fallback_when_overlay_stops_polling(fresh_feed):
    t = AlertTracker("racing")
    notify.feed(now=100)
    t.update([_a("x")], "Racing", now=100 + notify.OVERLAY_SEEN_SECONDS + 1)
    assert len(fresh_feed) == 1  # overlay gone: toast
    assert len(notify.feed(now=200)) == 1  # and the card is still there for it


@pytest.mark.parametrize(
    "events, fires",
    [
        ([("d", 0x10, 0), ("u", 0x10, 0.1), ("d", 0x10, 0.2), ("u", 0x10, 0.3)], True),
        ([("d", 0xA0, 0), ("u", 0xA0, 0.1), ("d", 0xA1, 0.2), ("u", 0xA1, 0.3)], True),  # L then R
        # Typing two capitals: Shift held with a letter -> not a tap.
        ([("d", 0x10, 0), ("d", 0x41, 0.05), ("u", 0x10, 0.1), ("d", 0x10, 0.2), ("d", 0x42, 0.25), ("u", 0x10, 0.3)], False),
        # A key between two clean taps cancels.
        ([("d", 0x10, 0), ("u", 0x10, 0.1), ("d", 0x41, 0.15), ("d", 0x10, 0.2), ("u", 0x10, 0.3)], False),
        # Too slow between taps, or Shift held too long.
        ([("d", 0x10, 0), ("u", 0x10, 0.1), ("d", 0x10, 0.8), ("u", 0x10, 0.9)], False),
        ([("d", 0x10, 0), ("u", 0x10, 0.1), ("d", 0x10, 0.2), ("d", 0x10, 0.4), ("u", 0x10, 0.9)], False),
    ],
)
def test_double_shift(events, fires):
    assert _gestures(events) == (["ack"] if fires else [])


def _gestures(events):
    from bookviewer.overlay import KeyGestures

    d = KeyGestures()
    out = []
    for kind, vk, t in events:
        g = d.down(vk, t) if kind == "d" else d.up(vk, t)
        if g:
            out.append(g)
    return out


@pytest.mark.parametrize(
    "events, expected",
    [
        ([("d", 0xA0, 0), ("d", 0x09, 0.1), ("u", 0x09, 0.15), ("u", 0xA0, 0.2)], ["open"]),
        # Held Tab auto-repeats: still one open.
        ([("d", 0xA0, 0), ("d", 0x09, 0.1), ("d", 0x09, 0.6), ("u", 0x09, 0.7), ("u", 0xA0, 0.8)], ["open"]),
        # Ctrl+Shift+Tab (browser previous tab) and plain Tab: nothing.
        ([("d", 0xA2, 0), ("d", 0xA0, 0.05), ("d", 0x09, 0.1), ("u", 0x09, 0.15), ("u", 0xA0, 0.2), ("u", 0xA2, 0.25)], []),
        ([("d", 0x09, 0), ("u", 0x09, 0.1)], []),
        # Shift+Esc opens our race sheet; Ctrl+Shift+Esc (Task Manager) doesn't.
        ([("d", 0xA1, 0), ("d", 0x1B, 0.1), ("u", 0x1B, 0.15), ("u", 0xA1, 0.2)], ["sheet"]),
        # A 60% board (Ducky One 2 Mini) sends Shift+` for Shift+Esc.
        ([("d", 0xA0, 0), ("d", 0xC0, 0.1), ("u", 0xC0, 0.15), ("u", 0xA0, 0.2)], ["sheet"]),
        ([("d", 0xA2, 0), ("d", 0xA0, 0.05), ("d", 0x1B, 0.1), ("u", 0x1B, 0.15), ("u", 0xA0, 0.2), ("u", 0xA2, 0.25)], []),
        # Shift+Tab, then a quick Shift tap: the Tab spoiled the first tap, no ack.
        ([("d", 0xA0, 0), ("d", 0x09, 0.05), ("u", 0x09, 0.08), ("u", 0xA0, 0.1), ("d", 0xA0, 0.2), ("u", 0xA0, 0.3)], ["open"]),
    ],
)
def test_shift_tab_opens(events, expected):
    assert _gestures(events) == expected

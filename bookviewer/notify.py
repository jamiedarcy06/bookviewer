"""Desktop arb alerts when a new racing arb appears: a card on the arb overlay
(overlay.py -- a stack on the side of the screen, double-Shift to acknowledge),
or a plain Windows toast when the overlay isn't running.

One process-wide switch (on by default), persisted to
%LOCALAPPDATA%\\bookviewer\\settings.json so it survives restarts, toggled from
the Racing screens via /api/settings/arb_alerts. Racing only, by choice -- the
sports grids don't alert. The racing recorder hands AlertTracker.update() the
arbs that are live RIGHT NOW, each under a stable identity key; this module
decides which are new:

  * an arb fires once when it appears, not on every cycle it stays live;
  * an arb that flickers off and back on (one book's poll missing a cycle) is
    not re-announced within REPEAT_SECONDS;
  * every new arb is one card in the alert FEED (feed()/ack(), served at
    /api/alerts), which the overlay polls; a card stays until acknowledged
    and shows whether its arb is still live;
  * only when no overlay has polled for OVERLAY_SEEN_SECONDS does it fall back
    to a toast, folding every arb new in one call into ONE toast ("3 new arbs
    ...", best first), so a busy board can't stack a wall of notifications.

The toast is raised by a detached powershell.exe through the WinRT toast API,
under PowerShell's own registered app id (no install step, no extra Python
dependency). Clicking it opens the race/match in the default browser. Off
Windows, or if PowerShell fails, alerts just log -- never raise into a worker.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

_log = logging.getLogger(__name__)

# Where the toast's click lands -- web.py serves here (overridable for a
# scratch server on another port).
BASE_URL = os.environ.get("BOOKVIEWER_BASE_URL", "http://127.0.0.1:4000")
# An arb that drops off and comes back within this long isn't re-announced.
REPEAT_SECONDS = 600.0
# Most arbs listed in one toast's body (Windows truncates long toasts anyway).
MAX_LINES = 3
# PowerShell's AUMID: already registered on every Windows install, so a toast
# raised under it shows without registering a Start-menu shortcut of our own.
_APP_ID = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
_CREATE_NO_WINDOW = 0x08000000
# The overlay polls every ~0.5s; past this long without a poll it's taken to be
# closed and alerts fall back to a toast.
OVERLAY_SEEN_SECONDS = 5.0
# How long an unacknowledged card stays in the feed (an overlay started later
# still shows it), and how many cards the feed holds at most.
FEED_KEEP_SECONDS = 1800.0
FEED_MAX = 300


@dataclass(frozen=True)
class Alert:
    """One live arb, as a caller sees it this cycle. `key` is its identity
    across cycles (e.g. race/runner/market/back book); `edge` orders a batch;
    `headline` is its title (e.g. "WIN #4 @ 5.50"); `line` is its one-line
    description; `detail` is the caller's own snapshot of it (racing: the
    back/lay prices), handed back by closed_unexplained() so the caller can
    say what changed when it closes; `path` is the page to open on click;
    `links` are the back book's race page to bet on (the overlay's Shift+Tab
    opens them)."""

    key: tuple
    edge: float
    line: str
    path: str
    links: tuple[str, ...] = ()
    headline: str = ""
    detail: tuple = ()


def _settings_path() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    root = Path(base) / "bookviewer" if base else Path(__file__).resolve().parent.parent / "logs"
    return root / "settings.json"


_lock = threading.Lock()
_enabled: bool | None = None  # lazily loaded from settings.json
_sound: bool | None = None  # ditto (alert sound on/off)
_last_alerted: dict[tuple, float] = {}  # alert key -> monotonic time it last fired
# The alert feed the overlay reads: one dict per announced arb, oldest first.
_feed: deque[dict] = deque(maxlen=FEED_MAX)
_next_id = 1
_overlay_seen = float("-inf")  # monotonic time the overlay last polled
_live_by_source: dict[str, set[tuple]] = {}  # each tracker's currently-live keys


def _load_settings() -> dict:
    try:
        return json.loads(_settings_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def enabled() -> bool:
    global _enabled
    with _lock:
        if _enabled is None:
            _enabled = bool(_load_settings().get("arb_alerts", True))
        return _enabled


def set_enabled(on: bool) -> None:
    global _enabled
    with _lock:
        _enabled = bool(on)
        _save_setting("arb_alerts", _enabled)


def sound_enabled() -> bool:
    """Whether alerts make a sound (the overlay's chime, the toast's own
    sound). Muting changes nothing else -- cards, toasts and the scan cadence
    are exactly as before."""
    global _sound
    with _lock:
        if _sound is None:
            _sound = bool(_load_settings().get("arb_alert_sound", True))
        return _sound


def set_sound_enabled(on: bool) -> None:
    global _sound
    with _lock:
        _sound = bool(on)
        _save_setting("arb_alert_sound", _sound)


def get_setting(name: str, default=None):
    """Any other page's persisted setting (same settings.json)."""
    with _lock:
        return _load_settings().get(name, default)


def set_setting(name: str, value) -> None:
    with _lock:
        _save_setting(name, value)


def _save_setting(name: str, value) -> None:
    """Write one key of settings.json (caller holds _lock)."""
    settings = _load_settings()
    settings[name] = value
    path = _settings_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(settings, indent=2), encoding="utf-8")
    except OSError:
        _log.warning("arb alerts: couldn't save the setting to %s", path, exc_info=True)


class AlertTracker:
    """Memory of which arbs were live last cycle (the racing recorder owns
    one), so "new" means new to that board. The repeat window
    (_last_alerted) is process-wide."""

    def __init__(self, source: str) -> None:
        self.source = source
        self._live: set[tuple] = set()

    def update(self, alerts: list[Alert], title: str, now: float | None = None) -> list[Alert]:
        """Record this cycle's live arbs; toast the ones that just appeared
        (when alerts are on). Returns what was announced."""
        now = time.monotonic() if now is None else now
        fresh = [a for a in alerts if a.key not in self._live]
        self._live = {a.key for a in alerts}
        with _lock:
            _live_by_source[self.source] = set(self._live)
            _refresh_cards({a.key: a for a in alerts}, self.source)
        if not fresh or not enabled():
            return []
        with _lock:
            fresh = [a for a in fresh if now - _last_alerted.get(a.key, -REPEAT_SECONDS) >= REPEAT_SECONDS]
            for a in fresh:
                _last_alerted[a.key] = now
            if len(_last_alerted) > 5000:  # old races/matches roll off
                for k, t in list(_last_alerted.items()):
                    if now - t >= REPEAT_SECONDS:
                        del _last_alerted[k]
        if not fresh:
            return []
        fresh.sort(key=lambda a: -a.edge)
        _publish(fresh, title, now, self.source)
        if now - _overlay_seen < OVERLAY_SEEN_SECONDS:
            _log.info("arb alert: %s -- %s", title, " | ".join(a.line for a in fresh))
            return fresh
        if len(fresh) == 1:
            heading = fresh[0].headline or f"{title}: new arb"
            lines = [fresh[0].line]
        else:
            heading = f"{title}: {len(fresh)} new arbs"
            lines = [f"{a.headline}  {a.line}" if a.headline else a.line for a in fresh[:MAX_LINES]]
        if len(fresh) > MAX_LINES:
            lines.append(f"+{len(fresh) - MAX_LINES} more")
        _log.info("arb alert: %s -- %s", heading, " | ".join(a.line for a in fresh))
        toast(heading, "\n".join(lines), BASE_URL + fresh[0].path)
        return fresh


def _publish(fresh: list[Alert], title: str, now: float, source: str) -> None:
    """Append each newly announced arb to the overlay's feed."""
    global _next_id
    with _lock:
        for a in fresh:
            _feed.append(
                {
                    "id": _next_id, "ts": time.time(), "mono": now, "key": a.key, "acked": False,
                    "title": title, "edge": a.edge, "line": a.line, "url": BASE_URL + a.path,
                    "links": list(a.links), "headline": a.headline,
                    "source": source, "detail": a.detail, "change": None,
                }
            )
            _next_id += 1


def _refresh_cards(by_key: dict[tuple, Alert], source: str) -> None:
    """Bring every unacknowledged card whose arb is still live up to this
    cycle's prices (headline, line, edge, links, and the detail its close is
    diffed against). Caught live 2026-10-17: a card announced a Ladbrokes back
    at 51 and kept saying 51 while the arb stayed open and Ladbrokes came in
    to 46 then 41 -- the card read stale against the book's own site even
    though the board had the new price. Links too: a racing card follows its
    arb to whichever book now backs it best. Caller holds _lock."""
    for c in _feed:
        a = by_key.get(c["key"])
        if a is not None and c["source"] == source and not c["acked"]:
            c["edge"], c["line"], c["headline"], c["detail"] = a.edge, a.line, a.headline, a.detail
            c["links"] = list(a.links)


def feed(now: float | None = None) -> list[dict]:
    """The overlay's view: every unacknowledged card from the last
    FEED_KEEP_SECONDS, oldest first, each flagged `live` while its arb is still
    on the board. Calling this is what marks the overlay as running."""
    global _overlay_seen
    now = time.monotonic() if now is None else now
    with _lock:
        _overlay_seen = now
        live = set().union(*_live_by_source.values()) if _live_by_source else set()
        return [
            {
                "id": c["id"], "ts": c["ts"], "title": c["title"], "edge": c["edge"],
                "line": c["line"], "url": c["url"], "links": c["links"], "live": c["key"] in live,
                "headline": c["headline"], "change": c["change"],
            }
            for c in _feed
            if not c["acked"] and now - c["mono"] < FEED_KEEP_SECONDS
        ]


def closed_unexplained(source: str) -> list[tuple[int, tuple, tuple]]:
    """(id, key, detail) of every unacknowledged `source` card whose arb is no
    longer live and hasn't been told what changed yet -- the caller diffs
    `detail` against the board as it is now and hands the answer to
    set_change(). Asked right after update(), so "now" is the first cycle
    the arb was gone."""
    with _lock:
        live = _live_by_source.get(source, set())
        return [
            (c["id"], c["key"], c["detail"])
            for c in _feed
            if c["source"] == source and not c["acked"] and c["change"] is None and c["key"] not in live
        ]


def set_change(card_id: int, text: str) -> None:
    """Record what closed a card's arb (shown on its grey card). Set once."""
    with _lock:
        for c in _feed:
            if c["id"] == card_id and c["change"] is None:
                c["change"] = text


def ack(ids: list[int] | None = None) -> int:
    """Acknowledge the given cards (all of them when `ids` is None); returns
    how many were newly acknowledged."""
    wanted = None if ids is None else set(ids)
    n = 0
    with _lock:
        for c in _feed:
            if not c["acked"] and (wanted is None or c["id"] in wanted):
                c["acked"] = True
                n += 1
    return n


def toast(title: str, body: str, url: str | None = None) -> None:
    """Raise a Windows toast (fire-and-forget). Clicking it opens `url`."""
    if sys.platform != "win32":
        return
    launch = f" activationType=\"protocol\" launch={quoteattr(url)}" if url else ""
    texts = "".join(f"<text>{escape(t)}</text>" for t in [title, *body.split("\n")[:3]])
    audio = "" if sound_enabled() else '<audio silent="true"/>'
    xml = f"<toast{launch}><visual><binding template=\"ToastGeneric\">{texts}</binding></visual>{audio}</toast>"
    script = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null\n"
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null\n"
        "$x = New-Object Windows.Data.Xml.Dom.XmlDocument\n"
        f"$x.LoadXml(@'\n{xml}\n'@)\n"
        "$t = New-Object Windows.UI.Notifications.ToastNotification $x\n"
        f"[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{_APP_ID}').Show($t)\n"
    )
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    try:
        subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=_CREATE_NO_WINDOW,
        )
    except OSError:
        _log.warning("arb alert: couldn't launch powershell for the toast", exc_info=True)

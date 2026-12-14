"""Watch the +EV recording and push to ntfy (https://ntfy.sh) when it stops.

Run by scripts/racing.ps1's supervisor next to the server (its own process:
a watchdog inside the server can't report the server being down or hung).
Every CHECK_SECONDS it reads /api/ev/health (no database reads server-side)
and the history DB's WAL size, and raises an incident when:

  * server     -- /api/ev/health unanswered for SERVER_DOWN_SECONDS (a
                  restart takes ~1 min, so a restart never alerts);
  * recorder   -- the recorder thread died, or no cycle has finished for
                  RECORDER_STALL_SECONDS (caught live 2026-11-06: deadlocked
                  12 hours on the depth child's pipe, nothing recorded);
  * depth      -- the Polymarket depth child is dead, or hasn't answered a
                  status request for DEPTH_STALL_SECONDS;
  * depth-flap -- the depth child crashed DEPTH_FLAP_PER_HOUR+ times in an hour
                  (each is restarted within a cycle, so "dead" alone is brief);
  * wal        -- ev_history's WAL is over WAL_ALERT_BYTES (checkpoints not
                  keeping up; it reached 5.3GB on 2026-11-06).

One push when an incident starts, again every REPEAT_SECONDS while it lasts,
and one when it clears. An incident listed in PERSIST_SECONDS must last
that long first: a restart reads "not recording" for 1-3 min while the old
server flushes and the new one starts, and a crashed depth child is
restarted on the recorder's next cycle -- both were paging (2026-11-07). Each check gets STARTUP_GRACE after the server (or
the recorder) starts. NTFY_TOPIC (and optionally NTFY_SERVER) come from the
gitignored .env at the repo root -- the same topic the predictfun app pushes
to, so it lands on the same phone. No topic: it only logs.

    python scripts/ev_watchdog.py            # run (the supervisor does this)
    python scripts/ev_watchdog.py --test     # send one test push and exit
"""
from __future__ import annotations

import json
import logging
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE = os.environ.get("BOOKVIEWER_URL", "http://127.0.0.1:4000").rstrip("/")
CHECK_SECONDS = 60
SERVER_DOWN_SECONDS = 300
RECORDER_STALL_SECONDS = 900
DEPTH_STALL_SECONDS = 900
DEPTH_FLAP_PER_HOUR = 3  # child restarts an hour that count as a crash loop
STARTUP_GRACE = 600
WAL_ALERT_BYTES = 2 * 1024 ** 3
REPEAT_SECONDS = 3600
# {incident key: seconds it must persist before it's pushed}.
PERSIST_SECONDS = {"recording": SERVER_DOWN_SECONDS, "depth": 300}
HISTORY_WAL = Path(os.environ.get("BOOKVIEWER_EV_DB", r"G:\bookviewer\ev_history.sqlite3") + "-wal")

_log = logging.getLogger("ev_watchdog")


def load_env() -> None:
    """KEY=VALUE lines of the repo's .env into os.environ (as betfair.py's
    _load_dotenv; an already-set variable wins)."""
    p = ROOT / ".env"
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def push(title: str, body: str, priority: int = 5, tags=("warning",)) -> None:
    """ntfy JSON publish (as predictfun's account._push: JSON, not headers,
    so any text goes). Logged either way; a failed push is logged, not raised."""
    _log.warning("%s -- %s", title, body)
    topic = (os.environ.get("NTFY_TOPIC") or "").strip()
    if not topic:
        return
    server = (os.environ.get("NTFY_SERVER") or "https://ntfy.sh").rstrip("/")
    msg = {"topic": topic, "title": title, "message": body or title, "priority": priority, "tags": list(tags)}
    req = urllib.request.Request(server, data=json.dumps(msg).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            r.read()
    except (urllib.error.URLError, OSError) as e:
        _log.warning("ntfy push failed: %s", e)


def health() -> dict | None:
    try:
        with urllib.request.urlopen(f"{BASE}/api/ev/health", timeout=45) as r:
            return json.loads(r.read())
    except (urllib.error.URLError, OSError, ValueError):
        return None


def problems(h: dict | None, down_for: float) -> dict[str, str]:
    """{incident key: what's wrong} for one reading (pure, for the tests)."""
    out: dict[str, str] = {}
    if h is None:
        if down_for >= SERVER_DOWN_SECONDS:
            out["server"] = f"Bookviewer hasn't answered for {down_for / 60:.0f} min ({BASE})."
        return out
    if not h.get("recording"):
        out["recording"] = "The +EV recorder isn't running (no history database?)."
        return out
    up = h["now"] - (h.get("started_ts") or h["now"])
    if not h.get("recorder_alive"):
        out["recorder"] = "The +EV recorder thread has died: nothing is being recorded."
    elif up >= STARTUP_GRACE:
        age = h.get("last_cycle_age")
        if age is None or age >= RECORDER_STALL_SECONDS:
            out["recorder"] = (f"No +EV recorder cycle has finished for {(age or up) / 60:.0f} min: "
                               "history and tape are not being written.")
        elif (h.get("last_ok_age") or 0) >= RECORDER_STALL_SECONDS:
            out["recorder"] = f"Every +EV recorder cycle has failed for {h['last_ok_age'] / 60:.0f} min (see logs/web.log)."
    d = h.get("depth")
    if d is not None and up >= STARTUP_GRACE:
        if not d.get("alive"):
            out["depth"] = "The Polymarket depth process is dead (no order-book depth on the tape)."
        elif (d.get("status_age") or d.get("started_age") or 0) >= DEPTH_STALL_SECONDS:
            out["depth"] = (f"The Polymarket depth process hasn't answered for "
                            f"{(d.get('status_age') or d.get('started_age')) / 60:.0f} min (pipe stuck?).")
        if (d.get("restarts_1h") or 0) >= DEPTH_FLAP_PER_HOUR:
            out["depth-flap"] = (f"The Polymarket depth process crashed {d['restarts_1h']}x in the last hour "
                                 "(gaps in order-book depth; see logs/web.log).")
    for name, c in (h.get("checkpoints") or {}).items():
        if not c.get("alive") and up >= STARTUP_GRACE:
            out[f"wal-{name}"] = f"The {name} checkpointer thread died: its WAL will grow without bound."
    return out


def due(key: str, first_seen: float, now: float) -> bool:
    """Has incident `key`, first seen at `first_seen`, lasted long enough to push?"""
    return now - first_seen >= PERSIST_SECONDS.get(key, 0)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        handlers=[logging.FileHandler(ROOT / "logs" / "ev_watchdog.log", encoding="utf-8"),
                                  logging.StreamHandler()])
    load_env()
    if "--test" in sys.argv:
        push("Bookviewer watchdog test", "If you can read this, recording alerts reach you.", priority=3,
             tags=("white_check_mark",))
        return
    _log.info("watching %s (ntfy %s)", BASE, "on" if os.environ.get("NTFY_TOPIC") else "OFF: no NTFY_TOPIC")
    open_: dict[str, tuple[float, float, str]] = {}  # key -> (since, last push, text)
    seen: dict[str, float] = {}  # key -> first reading it was found (pushed or not)
    last_ok = time.time()
    while True:
        now = time.time()
        h = health()
        if h is not None:
            last_ok = now
        found = problems(h, now - last_ok)
        try:
            wal = HISTORY_WAL.stat().st_size if HISTORY_WAL.exists() else 0
        except OSError:
            wal = 0
        if wal >= WAL_ALERT_BYTES:
            found["wal"] = f"ev_history's WAL is {wal / 1024 ** 3:.1f} GB: checkpoints aren't keeping up."
        for key in [k for k in seen if k not in found]:
            del seen[key]
        for key, text in found.items():
            first = seen.setdefault(key, now)
            if key not in open_ and not due(key, first, now):
                _log.info("not yet (%.0fs): %s", now - first, text)
                continue
            if key not in open_:
                open_[key] = (first, now, text)
                push("Bookviewer recording problem", text)
            elif now - open_[key][1] >= REPEAT_SECONDS:
                since = open_[key][0]
                open_[key] = (since, now, text)
                push("Bookviewer recording still down", f"{text} (since {time.strftime('%H:%M', time.localtime(since))})")
        # No reading = no news about the recorder/depth: only the server and
        # WAL incidents can clear while the server isn't answering.
        for key in [k for k in open_ if k not in found and (h is not None or k in ("server", "wal"))]:
            since, _, text = open_.pop(key)
            push("Bookviewer recording recovered",
                 f"OK again after {(now - since) / 60:.0f} min: {text}", priority=3, tags=("white_check_mark",))
        time.sleep(CHECK_SECONDS)


if __name__ == "__main__":
    main()

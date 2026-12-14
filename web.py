"""Run the Flask web version of Bookviewer:

    python web.py

Then open http://127.0.0.1:4000 in a browser. This is the only entrypoint:
an Overview grid and per-match detail sheets rendered in the browser, with the
odds/matching/arb logic and the background fetch/scan engine (web/datastore.py)
running server-side so heavy matching/counting never hitches the display.
"""
from __future__ import annotations

import argparse
import atexit
import ctypes
import logging
import os
import subprocess
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from bookviewer import notify
from bookviewer.web.app import (
    EV_SPORTS,
    create_app,
    get_racing_store,
    get_store,
    set_disabled_bookies,
    start_ev_recorder,
    stop_ev_recorder,
)

LOG_DIR = Path(__file__).resolve().parent / "logs"
LOG_FILE = LOG_DIR / "web.log"
# This process's id, so scripts/racing.ps1 can restart exactly this server
# (and not some other python) to pick up new code.
PID_FILE = LOG_DIR / "web.pid"


def _configure_logging() -> None:
    """Without this, bookie fetch/scan failures (network timeouts, parse
    errors -- see web/datastore.py's except blocks) are swallowed into the
    Overview's one-line status string and never reach the terminal: nothing
    here ever called logging.basicConfig, so only WARNING+ on loggers that
    happen to propagate to the root reach stderr via Python's zero-config
    last-resort handler, and even then with no timestamp/traceback and no
    record kept once the terminal scrolls. Attaching handlers to the
    "bookviewer" logger (parent of every bookviewer.* logger, including
    per-module ones like web.datastore and request_log's "bookviewer.requests")
    sends every one of them to both stdout and a rotating file, with the full
    traceback datastore.py's handlers now log via exc_info.
    """
    LOG_DIR.mkdir(exist_ok=True)
    logger = logging.getLogger("bookviewer")
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(fmt)
    logger.addHandler(stream_handler)

    # Sized for multi-day unattended runs: 10 x 20MB keeps days of history.
    file_handler = RotatingFileHandler(LOG_FILE, maxBytes=20_000_000, backupCount=10, encoding="utf-8")
    file_handler.setFormatter(fmt)
    logger.addHandler(file_handler)
    # Flask's per-request access lines ("GET /api/racing/overview 200") would be
    # most of the console output over a week of an open tab -- keep warnings only.
    logging.getLogger("werkzeug").setLevel(logging.WARNING)


# Bookies to leave switched off for this run. Their client code stays fully
# registered in bookies/__init__.py::ALL_CLIENTS -- this just skips starting
# them (no poll, no scan, no column).
#
# goldenbet + bet365: both only fed by a Firefox extension relaying the
# user's live browser session (extension/goldenbet-firefox/,
# extension/bet365-firefox/) -- decided against as a data source permanently
# (not "parked until convenient"): keeping either fresh needs near-continuous
# manual tab-babysitting, which doesn't hold up as an unattended feed. Left
# disabled here rather than deregistered/deleted so the extension + ingest
# code stays available for reference.
#
# picklebet: parked 2026-11-03. Its odds live in Firestore, which now answers
# every anonymous read with 403 PERMISSION_DENIED, and the site gates reads
# behind Firebase App Check (reCAPTCHA attestation) -- bot detection, not a
# key we can supply. Polling it only produced a 403 per sport per tick. Remove
# it from this set if Picklebet ever reopens a public read path.
DISABLED_BOOKIES: set[str] = {"goldenbet", "bet365", "picklebet"}


def _keep_awake() -> None:
    """Ask Windows not to SLEEP while this process runs (the display may still
    turn off) -- a sleeping machine stops every poller and leaves a hole in the
    racing history. Released automatically when the process exits."""
    if sys.platform != "win32":
        return
    ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
    if ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED):
        logging.getLogger("bookviewer").info("keep-awake on: Windows won't sleep while the server runs")


def _write_pid() -> None:
    PID_FILE.write_text(str(os.getpid()), encoding="ascii")

    def _clear() -> None:
        try:
            if PID_FILE.read_text(encoding="ascii").strip() == str(os.getpid()):
                PID_FILE.unlink()
        except OSError:
            pass

    atexit.register(_clear)


def _launch_overlay(port: int) -> None:
    """Start the arb overlay (bookviewer/overlay.py: arb cards on the side of
    the screen, double-Shift to acknowledge) as its own detached windowless
    process. It holds a named mutex, so when one is already running -- left
    over from before a restart -- this new copy just exits."""
    if sys.platform != "win32":
        return
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    exe = str(pythonw) if pythonw.exists() else sys.executable
    DETACHED_PROCESS, CREATE_NEW_PROCESS_GROUP = 0x00000008, 0x00000200
    try:
        subprocess.Popen(
            [exe, "-m", "bookviewer.overlay", "--url", f"http://127.0.0.1:{port}"],
            cwd=str(Path(__file__).resolve().parent),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
            close_fds=True,
        )
    except OSError:
        logging.getLogger("bookviewer").warning("couldn't start the arb overlay", exc_info=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the Bookviewer web app.")
    parser.add_argument("--keep-awake", action="store_true", help="stop Windows sleeping while running")
    parser.add_argument("--port", type=int, default=4000)
    parser.add_argument("--no-overlay", action="store_true", help="don't start the arb alert overlay")
    parser.add_argument(
        "--racing", action="store_true",
        help="also start the racing engine (pollers, Betfair stream, history recorder) at launch "
        "and the racing arb overlay; off by default -- the +EV board is the focus",
    )
    args = parser.parse_args()
    _configure_logging()
    _write_pid()
    if args.keep_awake:
        _keep_awake()
    app = create_app()
    set_disabled_bookies(DISABLED_BOOKIES)  # applies to every sport grid, whenever it starts
    # The +EV board (NBA/NFL) is the home screen: start those engines before
    # serving so prices are already landing when the page opens. Racing used to
    # start here unconditionally -- a dozen pollers, the Betfair stream and the
    # history recorder all competing for the GIL with the sports workers -- and
    # is now opt-in (--racing); opening /racing still starts it lazily.
    for sport in EV_SPORTS:
        get_store(sport)
    # Record every +EV price (and trace + closing odds for the +3% ones) to
    # the hard drive, whether or not the +EV page is open (ev_history.py).
    start_ev_recorder()
    notify.BASE_URL = f"http://127.0.0.1:{args.port}"  # where alert clicks open
    if args.racing:
        get_racing_store()
        if not args.no_overlay:
            _launch_overlay(args.port)
    # threaded=True: request handlers read a shared snapshot and the detail
    # route fans out concurrent prop fetches, so serve them off one thread each.
    # use_reloader=False: the reloader would fork a second process and start a
    # duplicate set of bookie threads.
    try:
        app.run(host="127.0.0.1", port=args.port, threaded=True, use_reloader=False, debug=False)
    finally:
        # Ctrl+C / a normal exit: flush the +EV recording (buffered traced
        # ticks, the tape's run row). racing.ps1 asks for this over
        # /api/admin/shutdown instead, since Stop-Process can't be caught.
        stop_ev_recorder("exit")


if __name__ == "__main__":
    main()

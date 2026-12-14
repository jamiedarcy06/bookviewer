"""scripts/ev_watchdog.py: which health readings are incidents (pure)."""
from __future__ import annotations

import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "ev_watchdog", Path(__file__).resolve().parents[1] / "scripts" / "ev_watchdog.py")
wd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wd)

NOW = 1_800_000_000.0


def h(**kw):
    base = {"recording": True, "now": NOW, "recorder_alive": True, "started_ts": NOW - 3600,
            "last_cycle_age": 60.0, "last_ok_age": 60.0,
            "depth": {"alive": True, "status_age": 70.0, "started_age": 3000.0},
            "checkpoints": {"checkpoint-history": {"alive": True}}}
    base.update(kw)
    return base


def test_healthy_is_quiet():
    assert wd.problems(h(), 0) == {}


def test_server_down_only_after_the_restart_window():
    assert wd.problems(None, 120) == {}  # a restart takes ~1 min
    assert set(wd.problems(None, wd.SERVER_DOWN_SECONDS)) == {"server"}


def test_recorder_stalled_dead_or_failing():
    assert set(wd.problems(h(last_cycle_age=wd.RECORDER_STALL_SECONDS + 1), 0)) == {"recorder"}
    assert set(wd.problems(h(recorder_alive=False), 0)) == {"recorder"}
    assert set(wd.problems(h(last_ok_age=wd.RECORDER_STALL_SECONDS + 1), 0)) == {"recorder"}


def test_startup_grace():
    young = h(started_ts=NOW - 60, last_cycle_age=None, depth={"alive": True, "status_age": None, "started_age": 50})
    assert wd.problems(young, 0) == {}
    old = h(last_cycle_age=None)
    assert set(wd.problems(old, 0)) == {"recorder"}


def test_depth_dead_or_not_answering():
    assert set(wd.problems(h(depth={"alive": False}), 0)) == {"depth"}
    stuck = {"alive": True, "status_age": wd.DEPTH_STALL_SECONDS + 1, "started_age": 9999}
    assert set(wd.problems(h(depth=stuck), 0)) == {"depth"}
    assert wd.problems(h(depth=None), 0) == {}  # no tape: nothing to watch


def test_dead_checkpointer():
    assert set(wd.problems(h(checkpoints={"checkpoint-history": {"alive": False}}), 0)) == {"wal-checkpoint-history"}


def test_not_recording_is_its_own_incident():
    assert set(wd.problems({"recording": False, "now": NOW}, 0)) == {"recording"}


def test_restart_blips_must_persist_before_a_push():
    # A restart reads "not recording" for 1-3 min; a crashed depth child is
    # back on the next cycle. Neither pages unless it lasts.
    assert not wd.due("recording", NOW - 180, NOW)
    assert wd.due("recording", NOW - wd.SERVER_DOWN_SECONDS, NOW)
    assert not wd.due("depth", NOW - 60, NOW)
    assert wd.due("depth", NOW - 300, NOW)
    assert wd.due("recorder", NOW, NOW)  # a stall already waited RECORDER_STALL_SECONDS


def test_depth_crash_loop():
    flapping = {"alive": True, "status_age": 30.0, "started_age": 30.0, "restarts_1h": wd.DEPTH_FLAP_PER_HOUR}
    assert set(wd.problems(h(depth=flapping), 0)) == {"depth-flap"}
    assert wd.problems(h(depth={**flapping, "restarts_1h": 1}), 0) == {}

"""Price a fair-model experiment off the replay tape and score it.

The tape (backend/internal/tape, `tape build`) holds the journal's market
views once; pricing it under a model takes ~15-20 minutes per journal day on
12 cores, where the archive's journal replay takes ~5 hours per day. An experiment is a config patch (any fair.Config field but
max_age_ns) and/or edited fair code (rebuild the tape binary first):

    python research/experiment.py run NAME [--patch JSON | --patch-file F]
                                  [--rules JSON | --rules-file F] [--force]
    python research/experiment.py score NAME [--rules ...]   # re-score only
    python research/experiment.py list
    python research/experiment.py status          # how far the tape reaches

`run` first extends the tape through the journal (unless --no-catch-up or the
backfill holds it), prices the whole tape into DATA/research/experiments/NAME/cache (the
archive's own file format), publishes it like the archive page's archive
(NAME/archive.json + parts, settled against the live results.json; its
settlements go to NAME/settlements.json, seeded from the live one -- the live
file is never written), then prints the backtest under the rules (default:
the page's DefaultRules) next to the same rules on the "baseline" experiment
(the recorded configs, priced the same way: run it once with no patch).
Everything under experiments/ is derived and safe to delete.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from research import cache  # noqa: E402

DEFAULT_DATA = os.environ.get("BOOKVIEWER_GO_DATA", "G:/bookviewer-go/recordings")
TAPE_EXE = ROOT / "backend/bin/tape-managed.exe"
RESEARCH_EXE = ROOT / "backend/bin/research-managed.exe"
FLAGS = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)


def paths(data, name):
    root = Path(data) / "research" / "experiments" / name
    return {"root": root, "cache": root / "cache", "archive": root / "archive.json",
            "state": root / "publish_state.json", "settlements": root / "settlements.json",
            "meta": root / "experiment.json"}


def json_arg(inline, file):
    if inline and file:
        raise SystemExit("give the JSON inline or as a file, not both")
    if file:
        return json.loads(Path(file).read_text(encoding="utf-8"))
    return json.loads(inline) if inline else None


def tape_catch_up(data):
    """Extend the tape through the journal as it stands (seconds when it is
    current). If another builder holds it (the backfill), price what is
    sealed."""
    tape_dir = Path(data) / "research" / "tape"
    out = subprocess.run([str(TAPE_EXE), "build", "-data", str(data), "-dir", str(tape_dir)],
                         capture_output=True, text=True, creationflags=FLAGS)
    if out.returncode:
        if "is held by another process" in out.stderr:
            print(json.dumps({"stage": "tape", "note": "another builder holds the tape (backfill?): pricing its sealed segments"}),
                  flush=True)
            return None
        raise SystemExit(f"tape build failed: {out.stderr.strip()[-2000:]}")
    summary = json.loads(out.stdout.strip().splitlines()[-1])
    print(json.dumps({"stage": "tape", **{k: summary[k] for k in ("seq", "at", "frames", "seconds")}}), flush=True)
    return summary


def tape_run(data, name, patch, force):
    p = paths(data, name)
    if p["root"].exists():
        if not force:
            raise SystemExit(f"experiment {name} exists (--force replaces it)")
        shutil.rmtree(p["root"])
    p["root"].mkdir(parents=True)
    tape_dir = Path(data) / "research" / "tape"
    args = [str(TAPE_EXE), "run", "-tape", str(tape_dir), "-out", str(p["cache"]), "-profile", f"x-{name}"]
    if patch:
        args += ["-patch", json.dumps(patch)]
    began = time.time()
    out = subprocess.run(args, capture_output=True, text=True, creationflags=FLAGS)
    if out.returncode:
        raise SystemExit(f"tape run failed: {out.stderr.strip()[-2000:]}")
    summary = json.loads(out.stdout.strip().splitlines()[-1])
    p["meta"].write_text(json.dumps({"name": name, "patch": patch, "run": summary, "started": began}, indent=1),
                         encoding="utf-8")
    return summary


def publish(data, name, summary):
    p = paths(data, name)
    live = Path(data) / "research" / "settlements.json"
    if live.exists() and not p["settlements"].exists():
        shutil.copyfile(live, p["settlements"])
    results = Path(data) / "research" / "results.json"
    return cache.publish_settled(RESEARCH_EXE, p["cache"], p["archive"], results, p["settlements"], p["state"],
                                 profile=f"x-{name}", floor=0.0, summary=summary)


def score(data, name, rules):
    manifest = paths(data, name)["archive"]
    if not manifest.exists():
        return None
    args = [str(TAPE_EXE), "backtest", "-manifest", str(manifest)]
    if rules:
        args += ["-rules", json.dumps(rules)]
    out = subprocess.run(args, capture_output=True, text=True, creationflags=FLAGS)
    if out.returncode:
        raise SystemExit(f"backtest failed: {out.stderr.strip()[-2000:]}")
    return json.loads(out.stdout.strip().splitlines()[-1])


def show(name, res):
    s = res["summary"]
    def pct(x):
        return "-" if x is None else f"{100 * x:+.2f}%"
    print(f"{name:>16}: {s['entries']} bets ({s['settled']} settled, {s['pending']} pending) on {s['games']} games  "
          f"stake {s['stake']:.0f}  profit {s['profit']:+.1f} (expected {s['expected']:+.1f}, sd {s['sigma']:.1f})  "
          f"ROI {pct(s['roi'])}  avg EV {pct(s['avg_ev'])}  avg CLV {pct(s['avg_clv'])}  "
          f"beat close {pct(s['beat_close'])}  drawdown {s['drawdown']:.1f}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", default=DEFAULT_DATA)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("name")
    r.add_argument("--patch")
    r.add_argument("--patch-file")
    r.add_argument("--rules")
    r.add_argument("--rules-file")
    r.add_argument("--force", action="store_true")
    r.add_argument("--no-catch-up", action="store_true", help="price the tape as it is, without extending it first")
    s = sub.add_parser("score")
    s.add_argument("name")
    s.add_argument("--rules")
    s.add_argument("--rules-file")
    sub.add_parser("list")
    sub.add_parser("status")
    a = ap.parse_args()
    if a.cmd == "status":
        tape = Path(a.data) / "research" / "tape"
        state = tape / "state.json.zst"
        if not state.exists():
            raise SystemExit(f"no tape at {tape} yet (backend/bin/tape-managed.exe build -data DATA -dir {tape})")
        import re
        import zstandard
        # The checkpoint leads with version/seq/at/segments (Go writes the
        # fields in order); the replay working set after them is large.
        with open(state, "rb") as f:
            head = zstandard.ZstdDecompressor().stream_reader(f).read(4 << 20).decode("utf-8", "replace")
        seq = re.search(r'"seq":(\d+)', head)
        at = re.search(r'"at":"([^"]+)"', head)
        segs = re.search(r'"segments":\[([^\]]*)\]', head)
        n = len(re.findall(r'"[^"]+"', segs.group(1))) if segs else "?"
        size = sum(p.stat().st_size for p in tape.glob("*.tape.zst"))
        print(f"tape: {n} segments, {size / 2**30:.1f} GiB, through frame {seq.group(1) if seq else '?'} "
              f"({at.group(1) if at else '?'})")
        return
    if a.cmd == "list":
        root = Path(a.data) / "research" / "experiments"
        for meta in sorted(root.glob("*/experiment.json")):
            m = json.loads(meta.read_text(encoding="utf-8"))
            print(f"{m['name']:>16}: patch={json.dumps(m['patch'])}  frames={m['run']['frames']}  {m['run']['seconds']}s")
        return
    rules = json_arg(a.rules, a.rules_file)
    if a.cmd == "run":
        if not a.name.replace("-", "").replace("_", "").isalnum():
            raise SystemExit("experiment names are letters, digits, - and _")
        patch = json_arg(a.patch, a.patch_file)
        began = time.time()
        if not a.no_catch_up:
            tape_catch_up(a.data)
        summary = tape_run(a.data, a.name, patch, a.force)
        print(json.dumps({"stage": "priced", **summary}), flush=True)
        pub = publish(a.data, a.name, summary)
        print(json.dumps({"stage": "published", "positions": pub["positions"], "groups": pub["groups"],
                          "seconds": pub["seconds"]}), flush=True)
        print(f"total {time.time() - began:.0f}s", flush=True)
    res = score(a.data, a.name, rules)
    if res is None:
        raise SystemExit(f"experiment {a.name} has no published archive")
    show(a.name, res)
    if a.name != "baseline":
        base = score(a.data, "baseline", rules)
        if base is not None:
            show("baseline", base)
            mine, theirs = paths(a.data, a.name)["meta"], paths(a.data, "baseline")["meta"]
            if mine.exists() and theirs.exists():
                s1 = json.loads(mine.read_text(encoding="utf-8"))["run"]["seq"]
                s2 = json.loads(theirs.read_text(encoding="utf-8"))["run"]["seq"]
                if s1 != s2:
                    print(f"WARNING: priced through different frames ({a.name} {s1}, baseline {s2}): "
                          f"re-run baseline (--force) to compare like with like")
        else:
            print("(no baseline experiment yet: `run baseline` once to compare against the recorded configs)")


if __name__ == "__main__":
    main()

"""Archive publisher over the Go archive cache -- no SQLite index.

The Go builder (`research build`, internal/archive) replays the journal in
order, checkpointed, and writes each finished game's bettable stretches at or
above the EV floor to DATA/research/cache/<profile>/days/<day>/*.json.zst, and
still-open games to open.json.zst. This module runs it, settles bets against
DATA/research/results.json (fetching finished games from ESPN), and has the Go
publisher (`research publish`, internal/archivepub) write the archive page's
manifest + content-addressed parts; settlements it computes are cached in
DATA/research/settlements.json (derived: deleting it re-settles).
Everything here lives on the recording drive and is derived: deleting the
cache rebuilds it from the journal (results.json is the one thing kept).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Source that decides what the archive contains. Editing any of it is a new
# profile (a full rebuild); editing feeds, the UI or the server is not.
MODEL_SOURCES = ("backend/internal/archive", "backend/internal/research", "backend/internal/fair",
                 "backend/internal/engine", "backend/internal/domain", "backend/internal/journal")
LIMITATIONS = [
    "Only stretches at or above the archive's EV floor are kept; rules below it are refused.",
    "Entry times are journal availability times; restarts and gaps over 30 seconds break continuity.",
    "Each stretch carries the bet book's ladder (up to 5 levels) and its fair value's sources; liquidity and confidence rules read them.",
    "Closing values are the last valid pre-start observation, with its timestamp; no future values select an entry.",
    "Missing depth remains unknown. Resolution is recorded frames; unrecorded intraframe changes cannot be recovered.",
]


def dumps(value):
    return json.dumps(value, separators=(",", ":"), allow_nan=False)


def profile_id(floor):
    """Fingerprint of the model source and the floor."""
    digest = hashlib.sha256(f"floor={float(floor)!r}".encode())
    for folder in MODEL_SOURCES:
        for path in sorted((ROOT / folder).rglob("*.go")):
            if path.name.endswith("_test.go"):
                continue
            digest.update(path.relative_to(ROOT).as_posix().encode())
            digest.update(path.read_bytes().replace(b"\r\n", b"\n"))
    return "p-" + digest.hexdigest()[:16]


# Profiles whose cache a later profile continues instead of rebuilding from
# the journal: {old: new}, each declared only for a change verified to leave
# the archive's content identical. Exact pairs, so any other edit to
# MODEL_SOURCES still rebuilds.
COMPATIBLE_PREDECESSORS = {
    # 2026-11-14: compact checkpoint intervals + resident builder
    # (internal/archive run.go/builder.go). Old and new builders replayed
    # the same live checkpoint over the same frames to identical open games.
    "p-22bf7a72e50afdc2": "p-ee7dd4b2fea38555",
    # 2026-11-15: CPU/memory pass (research fasthash.go, archive intern.go +
    # memoised ids, domain.BookID fast path). Old and new builders replayed the
    # same live checkpoint over the same 6000 frames: open.json byte-identical,
    # state equal up to replay record order.
    "p-ee7dd4b2fea38555": "p-bfe5c2adbc5c1f34",
    # 2026-11-15: journal group commit (Writer.run only; the builder reads the
    # journal). Replayed the same checkpoint over the same 3000 frames: open.json
    # byte-identical, state equal up to replay record order.
    "p-bfe5c2adbc5c1f34": "p-dcf6e8d68199df0d",
    # 2026-11-18: replay split into View + Pricer (research/replay.go) and the
    # archive builder into Ingest + Consume (archive/builder.go) for the
    # replay tape (internal/tape, docs/replay_tape.txt); no output change.
    # Old and new builders replayed the same live checkpoint over the same
    # 512,413 frames (to seq 810000, through 12 Nov's games flushing): all 7
    # game files (3,707 bets) and open.json byte-identical, state equal up to
    # replay record order.
    # 2026-11-19: + exact replay checkpoints (research.State v2: expires,
    # market_fixture, last_prune; a v2 restore no longer re-reads every
    # market). From a v1 checkpoint old and new builders replayed the same
    # 20,000 frames to byte-identical open.json and equal state; a v2 build
    # stopped at frame 28400 and resumed matched an uninterrupted one to
    # 40000 (open.json + state). p-41c06 (the split alone) never ran live.
    "p-1806c1e9bbb49b4e": "p-bc5b5254d2ab880b",
    "p-41c06da0e109eada": "p-bc5b5254d2ab880b",
}


BUILDER_MEMORY = int(2.5 * 2**30)  # resident builder's soft heap limit (bytes)


class ResidentBuilder:
    """The archive builder kept running between passes (`research build
    -serve`, archive.Session), below normal CPU priority. Until 2026-11-14
    every pass was a fresh process that decoded and rewrote the whole ~1.7 GB
    checkpoint (~50 s of each ~80 s pass, peaks to 22 GB uncapped). Resident,
    it checkpoints every 10 minutes and on close; closing its stdin (also
    what happens if this process dies) checkpoints and exits."""

    def __init__(self, executable, data, cache, profile, floor, budget, stop=None):
        self.args = [str(executable), "build", "-serve", "-data", str(data), "-cache", str(cache), "-profile", profile,
                     "-floor", repr(float(floor)), "-budget", f"{int(budget)}s", *(["-stop", str(stop)] if stop else []),
                     # Caught up, the resident state is ~1 GB live; under the
                     # builder's 6 GiB default each pass let RSS drift to
                     # ~3.6 GB (2026-11-27). Soft: a bigger NFL-Sunday live set
                     # still works, the GC just runs more.
                     "-memory", str(BUILDER_MEMORY)]
        self.process = None

    def step(self):
        """One pass; returns its summary. A dead builder is restarted."""
        if self.process is None or self.process.poll() is not None:
            flags = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
            # stderr is ours (the research log): the builder's own lines and errors.
            # Async preemption off: on Windows every GC cycle suspended each
            # running thread under one runtime lock (~12% of a sharded build's
            # CPU, 2026-11-21); +5-8% frames/s without it.
            env = {**os.environ, "GODEBUG": ",".join(filter(None, [os.environ.get("GODEBUG", ""), "asyncpreemptoff=1"]))}
            self.process = subprocess.Popen(self.args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                            creationflags=flags, env=env)
        try:
            self.process.stdin.write("step\n")
            self.process.stdin.flush()
            line = self.process.stdout.readline()
        except OSError as error:
            self.close()
            raise RuntimeError(f"archive builder died: {error}") from error
        if not line:
            code = self.process.wait()
            self.process = None
            raise RuntimeError(f"archive builder exited ({code}); see its error above")
        return json.loads(line)

    def close(self, timeout=100):
        """Checkpoint and exit."""
        p, self.process = self.process, None
        if p is None or p.poll() is not None:
            return
        try:
            p.stdin.close()
        except OSError:
            pass
        try:
            p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()


# The archive's model is PINNED (user's call, 2026-11-22: a ~40 h rebuild
# after every model edit was far too much). DATA/research/model.json names the
# profile the archive is built under and a frozen copy of the builder binary
# that builds it (DATA/research/builders/<profile>.exe), so editing or
# redeploying the model source no longer changes what the archive replays:
# it keeps building with its frozen builder, under the live pricing settings
# each run recorded (pricing.json), until a rebuild is asked for (`python
# scripts/go_operations.py rebuild-archive`: rebuilds the binary from the
# current source and writes DATA/research/rebuild.request, which the next
# research start honours -- staging and promotion as before).
# build_status.json says when the source has moved on (model_behind).


def model_path(data):
    return Path(data) / "research" / "model.json"


def rebuild_request_path(data):
    return Path(data) / "research" / "rebuild.request"


def request_rebuild(data):
    """Ask the next research start to rebuild under the current model source."""
    path = rebuild_request_path(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"requested": time.time()}), encoding="utf-8")


def read_model(data):
    try:
        return json.loads(model_path(data).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def pin(data, profile, floor, executable):
    """Pin the archive to `profile`, built by a frozen copy of `executable`."""
    from research.bookviewer_go import write_json_atomic
    builders = Path(data) / "research" / "builders"
    builders.mkdir(parents=True, exist_ok=True)
    frozen = builders / (profile + Path(executable).suffix)
    if not frozen.exists():
        tmp = frozen.with_name(frozen.name + ".tmp")
        shutil.copyfile(executable, tmp)
        os.replace(tmp, frozen)
    model = {"profile": profile, "floor": float(floor), "builder": str(frozen), "pinned_at": time.time()}
    write_json_atomic(model_path(data), model)
    return model


def pinned_model(data, floor, executable):
    """The model the archive builds under: the pinned one, unless a rebuild
    was requested, the floor changed, or nothing is pinned yet (then the
    current source, with `executable` frozen as its builder). A pinned model
    whose frozen builder is gone is an error, never a silent rebuild."""
    model = read_model(data)
    request = rebuild_request_path(data)
    requested = request.exists()
    if model is not None and not requested and float(model.get("floor", 0.0)) == float(floor):
        if not Path(model["builder"]).is_file():
            raise RuntimeError(f"the archive's frozen builder {model['builder']} is missing; restore it, or rebuild "
                               "the archive under the current model with: python scripts/go_operations.py rebuild-archive")
        return model
    model = pin(data, profile_id(floor), floor, executable)
    if requested:
        request.unlink(missing_ok=True)
    return model


def drop_other_builders(data, keep):
    """Frozen builders of profiles no longer kept."""
    for path in (Path(data) / "research" / "builders").glob("p-*"):
        if path.is_file() and path.stem not in keep and re.fullmatch(r"p-[0-9a-f]{16}", path.stem):
            path.unlink(missing_ok=True)


def adopt_predecessor(executable, root, profile):
    """Continue a compatible predecessor's cache (COMPATIBLE_PREDECESSORS)
    instead of rebuilding: rename its checkpoint's profile, then its folder.
    Returns the adopted profile, or None."""
    if (Path(root) / profile).exists():
        return None
    for old, new in COMPATIBLE_PREDECESSORS.items():
        source = Path(root) / old
        # state.json.zst = one builder; shards.json.zst = a sharded build
        # (backend/internal/archive/shard.go, 2026-11-21).
        if new != profile or not any((source / f).exists() for f in ("state.json.zst", "shards.json.zst")):
            continue
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        out = subprocess.run([str(executable), "adopt", "-cache", str(source), "-from", old, "-to", new],
                             capture_output=True, text=True, creationflags=flags)
        if out.returncode:
            raise RuntimeError(f"adopting {old} failed: {out.stderr.strip()[-2000:]}")
        source.rename(Path(root) / profile)
        return old
    return None


def drop_other_profiles(root, keep):
    """Superseded profiles are derived and never read again. `keep` is a
    profile or a set of them (the one building + the one the page serves)."""
    keep = {keep} if isinstance(keep, str) else set(keep)
    dropped = []
    for path in Path(root).glob("p-*"):
        if path.is_dir() and path.name not in keep and re.fullmatch(r"p-[0-9a-f]{16}", path.name):
            shutil.rmtree(path, ignore_errors=True)
            dropped.append(path.name)
    return dropped


def refresh_results(results_path, fixtures, checks_path, now=None):
    """Fetch results for started games without one (100 per pass, least
    recently tried first) and merge them into the permanent results file."""
    from research.bookviewer_go import fetch_results, write_json_atomic, timestamp
    now = time.time() if now is None else now
    results = json.loads(Path(results_path).read_text(encoding="utf-8")) if Path(results_path).exists() else {}
    checks = json.loads(Path(checks_path).read_text(encoding="utf-8")) if Path(checks_path).exists() else {}
    wanted = sorted((checks.get(fid, 0), -timestamp(f["start"]), fid) for fid, f in fixtures.items()
                    if fid not in results and timestamp(f["start"]) <= now - 900)
    batch = {fid: fixtures[fid] for _, _, fid in wanted[:100]}
    if not batch:
        return results, 0
    for fid in batch:
        checks[fid] = now
    write_json_atomic(checks_path, checks)
    found = fetch_results(None, None, batch)
    if found:
        results.update(found)
        write_json_atomic(results_path, results)
    return results, len(found)


def publish_native(executable, cache, output, results_path, settlements_path, state_path, *, profile, floor,
                   summary, results_error=""):
    """One publication by the Go publisher (`research publish`,
    internal/archivepub): streams the cache one game at a time and keeps every
    unchanged game's parts unopened. Replaced the Python publisher on 2026-11-14 --
    that one json.loads()ed the whole ~1 GB open.json each pass (a 4 GB
    resident / 10 GB peak process). Returns its summary: positions, fixtures
    (rebuilt games), missing ({fid: {rd, keys}}: games with a result whose
    bets still need settling)."""
    config = {"cache": str(cache), "out": str(output), "state": str(state_path), "results": str(results_path),
              "settlements": str(settlements_path), "profile": profile, "floor": float(floor),
              "seq": summary["seq"], "at": summary["at"], "results_error": results_error,
              "limitations": LIMITATIONS}
    flags = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    out = subprocess.run([str(executable), "publish"], input=dumps(config), capture_output=True, text=True,
                         creationflags=flags)
    if out.returncode:
        raise RuntimeError(f"archive publisher failed: {out.stderr.strip()[-2000:]}")
    return json.loads(out.stdout.strip().splitlines()[-1])


def settle_missing(missing, results, settlements_path):
    """Settle the bets the publisher reported unsettled into settlements.json
    ({fid: {rd, s: {sportmarketoutcome: settlement}}}; a fid's entry
    restarts whenever its result changes). Returns how many were added."""
    sys.path.insert(0, str(ROOT))
    from research.epl import settle
    from research.bookviewer_go import write_json_atomic
    path = Path(settlements_path)
    settlements = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    added = 0
    for fid, m in missing.items():
        result = results.get(fid)
        if result is None:
            continue
        entry = settlements.get(fid)
        if not entry or entry.get("rd") != m["rd"]:
            entry = settlements[fid] = {"rd": m["rd"], "s": {}}
        for sport, market, outcome in m["keys"]:
            entry["s"]["".join((sport, market, outcome))] = settle(sport, market, outcome, result)
            added += 1
    if added:
        write_json_atomic(path, settlements)
    return added


BET_LOG_SETTLE_EVERY = 120  # s; the watch loop spins at once while catching up
BET_LOG_FINAL = {"won": "won", "lost": "lost", "void": "void", "push": "void"}


def settle_bet_log(data, results_path, checks_path, fetch=True, now=None):
    """Auto-settle the user's real-money bet log (DATA/bet-log.json, owned and
    written only by the Go server; read here, never written). Every open bet
    placed from a market (it carries fixture_id + team codes + its entry
    snapshot's start) gets its game's ESPN result -- fetched like the
    archive's, also for games the archive never recorded -- and
    research.epl.settle's verdict on its (sport, market, selection), the same
    grading the archive uses. Verdicts go to DATA/research/betlog_settlements.json
    ({request_id or "id:N": settlement + the bet's identity}); the server
    (httpapi/betlog_settle.go) moves a still-open bet to won/lost/void (push =
    void) and leaves pending/unsettled ones open. Returns how many are final."""
    sys.path.insert(0, str(ROOT))
    from research.epl import settle
    from research.bookviewer_go import write_json_atomic, timestamp
    data = Path(data)
    log_path = data / "bet-log.json"
    if not log_path.exists():
        return 0
    bets = json.loads(log_path.read_text(encoding="utf-8")).get("bets") or []
    now = time.time() if now is None else now
    wanted = {}
    for b in bets:
        if b.get("status") != "open" or not b.get("fixture_id") or not b.get("team_a") or not b.get("team_b"):
            continue
        try:
            start = json.loads(b.get("entry_snapshot") or "{}")["market"]["fixture"]["start"]
        except (KeyError, TypeError, ValueError):
            continue
        if timestamp(start) > now - 900:
            continue
        wanted[b["fixture_id"]] = {"sport": b["sport"], "team_a": b["team_a"], "team_b": b["team_b"], "start": start}
    if not wanted:
        return 0
    results = json.loads(Path(results_path).read_text(encoding="utf-8")) if Path(results_path).exists() else {}
    if fetch and any(fid not in results for fid in wanted):
        results, _ = refresh_results(results_path, {f: x for f, x in wanted.items() if f not in results}, checks_path, now)
    path = data / "research" / "betlog_settlements.json"
    out = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    final = 0
    for b in bets:
        fid = b.get("fixture_id")
        if b.get("status") != "open" or fid not in wanted or results.get(fid) is None:
            continue
        s = settle(b["sport"], b["market"], b["selection"], results[fid])
        key = b.get("request_id") or "id:" + b["id"]
        out[key] = {**s, "id": b["id"], "fixture_id": fid, "market": b["market"], "selection": b["selection"],
                    "bookie": b["bookie"], "at": now}
        final += s["status"] in BET_LOG_FINAL
    write_json_atomic(path, out)
    return final


def publish_settled(executable, cache, output, results_path, settlements_path, state_path, **kw):
    """Publish; when games with a result have unsettled bets, settle them and
    publish again (only those games rebuild)."""
    pub = publish_native(executable, cache, output, results_path, settlements_path, state_path, **kw)
    if pub["missing"]:
        results = json.loads(Path(results_path).read_text(encoding="utf-8")) if Path(results_path).exists() else {}
        if settle_missing(pub["missing"], results, settlements_path):
            fixtures = pub["fixtures"]
            pub = publish_native(executable, cache, output, results_path, settlements_path, state_path, **kw)
            pub["fixtures"] = {**fixtures, **pub["fixtures"]}
    return pub


def watch(data, output, results_path, executable, *, floor=0.0, interval=300, fetch=True, budget=1200, once=False):
    """The supervisor's research child: build, publish, fetch results, repeat.
    While catching up it loops at once; caught up, it waits `interval`."""
    from research.bookviewer_go import archive_lock
    data = Path(data)
    root = data / "research" / "cache"
    stop = data / "operations" / "research.stop.request"
    if archive_off(data):
        return _settle_only(data, results_path, fetch, once, stop)
    model = pinned_model(data, floor, executable)
    profile, build_exe = model["profile"], Path(model["builder"])
    current = profile_id(floor)
    if current != profile:
        print(json.dumps({"model_pinned": profile, "source_now": current,
                          "note": "the archive keeps its pinned model; rebuild-archive to move it"}), file=sys.stderr, flush=True)
    model_info = {"model_current": current, "model_behind": current != profile, "pinned_at": model.get("pinned_at")}
    cache = root / profile
    output = Path(output)
    # A new profile replays the whole journal (~40 h for 9 days, 2026-11-20).
    # Until it catches up, the page keeps the archive it already had: the new
    # one publishes to research/staging/ and is promoted once caught up. Until
    # 2026-11-20 the old cache was deleted and the live archive overwritten at
    # once, which blanked the archive page for the whole rebuild (37,874 bets
    # gone for ~40 h after a fair.go edit).
    serving = served_profile(output)
    adopted = adopt_predecessor(build_exe, root, profile)
    if adopted:
        print(json.dumps({"adopted_profile": adopted, "as": profile}), file=sys.stderr, flush=True)
    dropped = drop_other_profiles(root, {profile, serving} - {None})
    drop_other_builders(data, {profile, serving} - {None})
    if dropped:
        print(json.dumps({"dropped_profiles": dropped}), file=sys.stderr, flush=True)
    stage = Staging(output) if serving is not None and serving != profile else None
    if stage:
        print(json.dumps({"staging": profile, "serving": serving}), file=sys.stderr, flush=True)
    elif Staging(output).root.exists():
        shutil.rmtree(Staging(output).root, ignore_errors=True)  # an abandoned profile's staging
    state_path = data / "research" / "publish_state.json"
    checks_path = data / "research" / "results_checks.json"
    pending_path = data / "research" / "results_pending.json"
    settlements_path = data / "research" / "settlements.json"
    # The frozen builder replays; the publisher (archivepub, not a model
    # source) is the current binary.
    builder = ResidentBuilder(build_exe, data, cache, profile, floor, budget, stop)
    with archive_lock(output):
        try:
            _watch_loop(builder, data, output, results_path, executable, cache, profile, floor, interval, fetch, once,
                        stop, state_path, checks_path, pending_path, settlements_path, stage=stage, serving=serving,
                        model_info=model_info)
        finally:
            builder.close()


def served_profile(output):
    """The profile of the archive the page is serving now, or None."""
    try:
        return json.loads(Path(output).read_text(encoding="utf-8")).get("profile")
    except (OSError, ValueError, AttributeError):
        return None


def parts_dir(out):
    """Where the Go publisher puts a manifest's parts (archive.json -> archive.parts)."""
    return Path(out).with_suffix(".parts")


class Staging:
    """Where a new profile publishes while the page still serves the old one."""

    def __init__(self, output):
        self.root = Path(output).parent / "staging"
        self.out = self.root / Path(output).name
        self.state = self.root / "publish_state.json"


def promote(stage, output, state_path):
    """Copy the staged parts + publisher state beside the live archive. The
    caller then publishes to the live paths: the state's profile matches, so
    every group keeps its copied parts, and the manifest swap is atomic (the
    old archive's parts are retired by that publish, swept an hour later)."""
    manifest = json.loads(stage.out.read_text(encoding="utf-8"))
    src, dst = parts_dir(stage.out), parts_dir(output)
    dst.mkdir(parents=True, exist_ok=True)
    for partition in manifest["partitions"]:
        for ref in partition["parts"]:
            target = dst / ref["file"]
            if not target.exists():
                tmp = dst / (ref["file"] + ".promote")
                shutil.copyfile(src / ref["file"], tmp)
                os.replace(tmp, target)
    tmp = Path(str(state_path) + ".promote")
    shutil.copyfile(stage.state, tmp)
    os.replace(tmp, state_path)


def journal_head(data):
    """Approximate newest journal sequence: the newest segment's first frame
    (segments are named by it), for the rebuild's progress."""
    days = sorted(p for p in Path(data).iterdir() if p.is_dir() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", p.name))
    for day in reversed(days):
        seqs = [int(m.group(1)) for p in day.iterdir() if (m := re.match(r"(\d{20})\.", p.name))]
        if seqs:
            return max(seqs)
    return None


def write_build_status(output, status):
    """research/build_status.json: what the archive page shows about a rebuild."""
    from research.bookviewer_go import write_json_atomic
    try:
        write_json_atomic(Path(output).parent / "build_status.json", status)
    except Exception as error:
        print(f"build status not written: {error}", file=sys.stderr, flush=True)


# How often open games' provisional archive rows are republished (finished
# games publish on the pass that writes them).
OPEN_REFRESH = 900


def archive_off(data):
    """DATA/research/archive.off switches the archive + backtest off (user's
    call, 2026-11-27: the builder and the server's backtest index cost too
    much RAM/CPU). The journal keeps recording; this child then only fetches
    results and settles the real bet log (whose closing lines the server now
    tracks itself, httpapi/betlog_close.go). Delete the file and restart the
    research child to resume: the pinned builder continues from its checkpoint."""
    return (Path(data) / "research" / "archive.off").exists()


def _settle_only(data, results_path, fetch, once, stop):
    checks_path = Path(data) / "research" / "results_checks.json"
    print(json.dumps({"archive": "off", "note": "research/archive.off present: bet-log settlement only"}),
          file=sys.stderr, flush=True)
    while True:
        try:
            settled = settle_bet_log(data, results_path, checks_path, fetch=fetch)
            if settled:
                print(json.dumps({"bet_log_settled": settled}), file=sys.stderr, flush=True)
        except Exception as error:
            print(f"Bet log settlement failed: {error}", file=sys.stderr, flush=True)
        if once:
            return
        wake = time.monotonic() + BET_LOG_SETTLE_EVERY
        while not stop.exists() and time.monotonic() < wake:
            time.sleep(1)
        if stop.exists():
            return


class _Deferred(Exception):
    """This pass built but left publishing to a later one."""


def _watch_loop(builder, data, output, results_path, executable, cache, profile, floor, interval, fetch, once,
                stop, state_path, checks_path, pending_path, settlements_path, stage=None, serving=None, model_info=None):
    from research.bookviewer_go import write_json_atomic, timestamp
    last_publish = None
    last_bet_log = float("-inf")
    started, first_seq = time.time(), None
    while True:
        caught_up = True
        # While staging, this profile publishes beside the live archive.
        out, st = (stage.out, stage.state) if stage else (output, state_path)
        try:
            summary = builder.step()
            caught_up = summary["caught_up"]
            if first_seq is None:
                first_seq = summary["seq"] - summary["frames"]
            print(json.dumps({"stage": "built", **{k: summary[k] for k in ("seq", "frames", "seconds", "open_games", "caught_up")}}),
                  file=sys.stderr, flush=True)
            write_build_status(output, {
                "profile": profile, "serving": serving if stage else profile, "staging": stage is not None,
                "seq": summary["seq"], "head": journal_head(data), "replayed_through": summary["at"],
                "caught_up": caught_up, "updated": time.time(), "process_started": started, "first_seq": first_seq,
                **(model_info or {})})
            # Publishing rebuilds every open game (all of them move each pass)
            # and the server then re-reads their parts: ~110 s + ~55 s a pass
            # on a busy slate (2026-11-15). A finished game publishes at once;
            # open games' provisional rows refresh every OPEN_REFRESH. A
            # staged profile that just caught up publishes at once (promotion).
            if (last_publish is not None and not summary.get("written") and not once
                    and not (stage and caught_up)
                    and time.monotonic() - last_publish < OPEN_REFRESH):
                print(json.dumps({"stage": "publish deferred", "next_in": round(OPEN_REFRESH - (time.monotonic() - last_publish))}),
                      file=sys.stderr, flush=True)
                raise _Deferred()
            last_publish = time.monotonic()
            kw = dict(profile=profile, floor=floor, summary=summary)
            pub = publish_settled(executable, cache, out, results_path, settlements_path, st, **kw)
            print(json.dumps({"stage": "published", "staging": stage is not None, **{k: pub[k] for k in ("groups", "rebuilt", "seconds")}}),
                  file=sys.stderr, flush=True)
            results = json.loads(Path(results_path).read_text(encoding="utf-8")) if Path(results_path).exists() else {}
            # Games awaiting a result: any just (re)published, kept until
            # found or 14 days past kickoff.
            pending = json.loads(pending_path.read_text(encoding="utf-8")) if pending_path.exists() else {}
            pending.update({fid: f for fid, f in pub["fixtures"].items() if fid not in results})
            pending = {fid: f for fid, f in pending.items()
                       if fid not in results and timestamp(f["start"]) > time.time() - 14 * 86400}
            write_json_atomic(pending_path, pending)
            if fetch and pending:
                try:
                    results, fetched = refresh_results(results_path, pending, checks_path)
                    if fetched:
                        pub = publish_settled(executable, cache, out, results_path, settlements_path, st, **kw)
                except Exception as error:
                    message = f"ESPN refresh failed; cached settlements only: {error}"
                    print(message, file=sys.stderr, flush=True)
                    pub = publish_settled(executable, cache, out, results_path, settlements_path, st,
                                          results_error=message, **kw)
            if stage and caught_up:
                promote(stage, output, state_path)
                pub = publish_settled(executable, cache, output, results_path, settlements_path, state_path, **kw)
                print(json.dumps({"promoted": profile, "replaced": serving}), file=sys.stderr, flush=True)
                shutil.rmtree(stage.root, ignore_errors=True)
                stage = None
                dropped = drop_other_profiles(cache.parent, profile)
                drop_other_builders(data, {profile})
                if dropped:
                    print(json.dumps({"dropped_profiles": dropped}), file=sys.stderr, flush=True)
                write_build_status(output, {
                    "profile": profile, "serving": profile, "staging": False, "seq": summary["seq"],
                    "head": journal_head(data), "replayed_through": summary["at"], "caught_up": True,
                    "updated": time.time(), "process_started": started, "first_seq": first_seq, **(model_info or {})})
            print(json.dumps({"archive_bets": pub["positions"], "sequence": summary["seq"], "profile": profile,
                              "staging": stage is not None}), flush=True)
        except _Deferred:
            pass
        except Exception as error:
            if once:
                raise
            caught_up = True
            print(f"Archive pass failed; last publication remains available: {error}", file=sys.stderr, flush=True)
        # Real bet log: independent of the archive pass (a failed or deferred
        # publish must not hold up settling the user's own bets).
        if once or time.monotonic() - last_bet_log >= BET_LOG_SETTLE_EVERY:
            last_bet_log = time.monotonic()
            try:
                settled = settle_bet_log(data, results_path, checks_path, fetch=fetch)
                if settled:
                    print(json.dumps({"bet_log_settled": settled}), file=sys.stderr, flush=True)
            except Exception as error:
                print(f"Bet log settlement failed: {error}", file=sys.stderr, flush=True)
        if once:
            return
        wake = time.monotonic() + (1 if not caught_up else interval)
        while not stop.exists() and time.monotonic() < wake:
            time.sleep(min(1, max(0, wake - time.monotonic())))
        if stop.exists():
            return


def main(argv=None):
    """`pin --profile P --builder EXE` pins the archive to an existing profile
    and the binary that builds it (the bootstrap: the profile already
    building, before its source changes); `status` prints the pinned model
    and whether the source moved on; `request-rebuild` asks the next research
    start to rebuild (go_operations.py rebuild-archive also builds the binary
    and restarts the research child)."""
    import argparse
    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument("action", choices=["pin", "status", "request-rebuild"])
    parser.add_argument("--data", default=os.environ.get("BOOKVIEWER_GO_DATA", "G:/bookviewer-go/recordings"))
    parser.add_argument("--profile")
    parser.add_argument("--builder")
    parser.add_argument("--floor", type=float, default=0.0)
    a = parser.parse_args(argv)
    if a.action == "pin":
        if not a.profile or not a.builder or not re.fullmatch(r"p-[0-9a-f]{16}", a.profile):
            parser.error("pin needs --profile p-<16 hex> and --builder")
        print(json.dumps(pin(a.data, a.profile, a.floor, a.builder)))
    elif a.action == "request-rebuild":
        request_rebuild(a.data)
        print("rebuild requested; it starts when the research child next starts")
    else:
        model = read_model(a.data)
        current = profile_id(a.floor)
        print(json.dumps({"pinned": model, "source_now": current,
                          "behind": model is not None and model.get("profile") != current,
                          "rebuild_requested": rebuild_request_path(a.data).exists()}, indent=2))


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    main()

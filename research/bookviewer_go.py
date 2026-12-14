"""Read and backtest the fresh Go journal. No dependency on the live Python app.

    python research/bookviewer_go.py inspect --data PATH
    python research/bookviewer_go.py export --data PATH --kind quote --out quotes.jsonl
    python research/bookviewer_go.py fetch-results --data PATH --out results.json
    python research/bookviewer_go.py backtest --data PATH --results results.json

Only explicitly enabled result fetching accesses the network. Settlement reuses the archived pure
settlement rules; collection, matching, pricing and recording run in Go.
"""
from __future__ import annotations
import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sys
import time
import math
from contextlib import contextmanager
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()

def frames(directory):
    """Verify original record bytes, including Go's HTML escaping, without reencoding."""
    from research.segments import paths as segment_paths, open_segment
    paths = segment_paths(directory)
    previous = 0
    decoder = json.JSONDecoder()
    for index, path in enumerate(paths):
        with open_segment(path) as stream:
            for line in stream:
                if not line.endswith(b"\n"):
                    if index != len(paths) - 1:
                        raise ValueError(f"Incomplete sealed segment: {path}")
                    break  # concurrent append or a recoverable crash tail
                text = line.decode("utf-8")
                frame = json.loads(text)
                if frame["version"] != 1 or frame["seq"] <= previous:
                    raise ValueError(f"Unsupported schema or sequence: {path}")
                start = text.index('"records":') + len('"records":')
                while text[start].isspace():
                    start += 1
                _, end = decoder.raw_decode(text, start)
                digest = hashlib.sha256(text[start:end].encode("utf-8")).hexdigest()
                if digest != frame["sha256"]:
                    raise ValueError(f"Checksum failed: {path}, frame {frame['seq']}")
                previous = frame["seq"]
                yield frame

def records(directory):
    for frame in frames(directory):
        for record in frame["records"]:
            yield {**record, "seq": frame["seq"], "available_at": frame["at"]}

def market_state(directory, at):
    """Reconstruct normalized markets using only frames committed by `at`."""
    fixtures, markets, depths = {}, {}, {}
    for frame in frames(directory):
        if timestamp(frame["at"]) > at:
            break
        for r in frame["records"]:
            kind, mid = r["kind"], r.get("id")
            if kind == "fixture":
                fixtures[mid] = r["data"]
            elif kind == "quote":
                markets.setdefault(mid, {})[r["venue"]] = r["data"]
            elif kind == "seen":
                if r["venue"] in markets.get(mid, {}):
                    markets[mid][r["venue"]]["observed"] = r["at"]
            elif kind == "withdraw":
                markets.get(mid, {}).pop(r["venue"], None)
            elif kind == "depth":
                d = r["data"]
                depths[d["venue"], d["ref"]] = d
    return {"fixtures": fixtures, "markets": markets, "depth": depths}

def fetch_results(directory, output, fixtures=None):
    # Reuse business rules, not the old database or running service.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from bookviewer.ev_results import parse_scoreboard_event, parse_box, VOID_STATUSES, SCOREBOARD_QUERIES
    import requests
    if fixtures is None:
        fixtures = {}
        for r in records(directory):
            if r["kind"] == "fixture":
                fixtures[r["id"]] = r["data"]
    target = Path(output) if output else None
    results = json.loads(target.read_text()) if target and target.exists() else {}
    leagues = {"nba": "basketball/nba", "nfl": "football/nfl", "ncaab": "basketball/mens-college-basketball", "ncaaf": "football/college-football", "epl":"soccer/eng.1", "ucl":"soccer/uefa.champions", "laliga":"soccer/esp.1"}
    cache, summary_cache = {}, {}
    now = datetime.now(timezone.utc).timestamp()
    with requests.Session() as session:
        for fid, fixture in fixtures.items():
            if fid in results or timestamp(fixture["start"]) > now - 900:
                continue
            sport = fixture["sport"]
            date = datetime.fromtimestamp(timestamp(fixture["start"]), ZoneInfo("America/New_York"))
            days = [date]
            if sport == "ncaaf":
                days = [date + timedelta(days=d) for d in (-1, 0, 1)]
            matches = []
            for day in days:
                key = sport, day.strftime("%Y%m%d")
                if key not in cache:
                    # ESPN rejects a comma-separated college group (HTTP 400).
                    # Read FBS and FCS independently, as the verified collector does.
                    board = []
                    for query in ([{}] if sport in ("epl", "ucl", "laliga") else SCOREBOARD_QUERIES[sport]):
                        params = {"dates": key[1], "limit": 1000, **query}
                        response = session.get(f"https://site.api.espn.com/apis/site/v2/sports/{leagues[sport]}/scoreboard", params=params, timeout=20)
                        response.raise_for_status()
                        parser = parse_scoreboard_event
                        if sport in ("epl", "ucl", "laliga"):
                            from research.epl import scoreboard
                            parser = lambda league, e: scoreboard(e, league)
                        board.extend(r for e in response.json().get("events", []) if (r := parser(sport, e)))
                    cache[key] = board
                for result in cache[key]:
                    if {result["home"], result["away"]} != {fixture["team_a"], fixture["team_b"]} or result["status"] not in ("final", *VOID_STATUSES):
                        continue
                    tolerance = 36 * 3600 if sport == "ncaaf" else 3 * 3600
                    if result["start_ts"] is not None and abs(result["start_ts"] - timestamp(fixture["start"])) <= tolerance:
                        matches.append(result)
            unique = {r["espn_id"]: r for r in matches}
            if len(unique) != 1:
                continue
            result = next(iter(unique.values())).copy()
            if result["status"] == "final" and sport not in ("epl", "ucl", "laliga"):
                key = sport, result["espn_id"]
                if key not in summary_cache:
                    response = session.get(f"https://site.api.espn.com/apis/site/v2/sports/{leagues[sport]}/summary", params={"event": result["espn_id"]}, timeout=20)
                    response.raise_for_status()
                    summary_cache[key] = parse_box(sport, response.json())
                result["players"] = summary_cache[key]
            results[fid] = result
    if target is None:
        return results
    write_json_atomic(target, results)
    return {"fixtures": len(fixtures), "final_results": len(results)}

def opportunity_paths(directory):
    """Replay observed +EV intervals. One entry per market/side/book, fixed
    reference bankroll; no result, CLV or future spell duration is an entry rule.
    A restart or recording gap >30s terminates an interval conservatively.
    Research below the live model's 0% recording threshold requires Go replay.
    """
    active, paths, fixtures, markets = {}, defaultdict(list), {}, {}
    fixture_aliases, opportunity_aliases = {}, {}
    last_frame = None
    last_seq = 0
    for frame in frames(directory):
        available = timestamp(frame["at"])
        if last_frame is not None and available - last_frame > 30:
            for oid in active: paths[oid].append((last_frame, None))
            active.clear()
        for r in frame["records"]:
            kind = r["kind"]
            if kind == "fixture":
                f = r["data"]
                fid = fixture_aliases.get(r["id"])
                if fid is None:
                    tolerance = 30*3600 if f["sport"] == "ncaaf" else 3*3600
                    candidates = [key for key, known in fixtures.items()
                                  if (known["sport"], known["team_a"], known["team_b"]) == (f["sport"], f["team_a"], f["team_b"])
                                  and abs(timestamp(known["start"])-timestamp(f["start"])) <= tolerance]
                    # Ambiguous repeat fixtures never get a first-wins merge.
                    fid = candidates[0] if len(candidates) == 1 else r["id"]
                    fixture_aliases[r["id"]] = fid
                fixtures[fid] = {**f, "id": fid}
            elif kind == "quote": markets[r["id"]] = r["data"]
            elif kind in ("run", "run_stop"):
                for oid in active: paths[oid].append((available, None))
                active.clear()
                markets.clear()
                opportunity_aliases.clear()
            elif kind == "opportunity":
                row = r["data"]
                # Store the fixture identity at observation time, never a future label/start.
                raw_fid = markets.get(row["market_id"], {}).get("fixture")
                fid = fixture_aliases.get(raw_fid, raw_fid)
                if fid is None:
                    continue  # no known identity; never infer it from a future quote
                economic_market = hashlib.sha256(json.dumps([fid, row["market"], row.get("subject", ""), row.get("line")], separators=(",", ":")).encode()).hexdigest()[:24]
                oid = hashlib.sha256(f'{economic_market}|{row["side"]}|{row["venue"]}'.encode()).hexdigest()[:24]
                row = {**row, "fixture_id": fid, "recorded_market_id": row["market_id"], "market_id": economic_market, "id": oid}
                opportunity_aliases[r["id"]] = oid
                active[oid] = row
                paths[oid].append((available, row))
            elif kind == "opportunity_end":
                oid = opportunity_aliases.get(r["id"])
                if oid is not None:
                    paths[oid].append((available, None))
                    active.pop(oid, None)
        last_frame = available
        last_seq = frame["seq"]
    for oid in active: paths[oid].append((last_frame, None))
    return paths, fixtures, {"recorded_through": last_frame, "sequence": last_seq}


def build_archive(directory, results):
    """Materialize intervals, not selected bets. All browser entry rules use the
    snapshot known at that interval; settlement is attached only as an output.
    No old database is read and no live process is invoked.
    """
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from research.epl import settle
    paths, fixtures, coverage = opportunity_paths(directory)
    bets = []
    for oid, path in paths.items():
        intervals = []
        first = None
        segment = 0
        for (opened, row), (end, _) in zip(path, path[1:]):
            if row is None:
                segment += 1
                continue
            if end <= opened:
                continue
            # Start can move as books replace TBA placeholders. Preserve the
            # contemporaneous start in each interval, not the final fixture's.
            if first is None: first = row
            intervals.append({"from": opened, "to": end, "segment": segment, **{k: row[k] for k in
                              ("start", "odds", "net", "fair", "ev", "depth", "kelly", "observed", "computed") if k in row}})
        if not intervals:
            continue
        result = results.get(first.get("fixture_id"))
        graded = settle(first["sport"], first["market"], first["outcome"], result)
        bets.append({"id": oid, "fixture_id": first.get("fixture_id"),
                     "sport": first["sport"], "match": first["match"],
                     "market": first["market"], "market_id": first["market_id"],
                     "subject": first.get("subject", ""), "line": first.get("line"),
                     "side": first["side"], "outcome": first["outcome"],
                     "venue": first["venue"], "settlement": graded, "path": intervals})
    return {"version": 1, "generated_at": datetime.now(timezone.utc).isoformat(),
            **coverage, "fixtures": fixtures, "bets": bets,
            "limitations": ["Entries use recorded positive-EV intervals, at commit availability time.",
                             "Restarts and gaps over 30 seconds break intervals. No interpolation across outages.",
                             "Missing depth stays unknown. Prices include venue fees; stakes are a fixed reference bankroll.",
                             "Closing fair and CLV are not yet materialized. No future result or closing price is an entry rule."]}


def write_json_atomic(output, value):
    target = Path(output)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(target.suffix + ".tmp")
    with temp.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, separators=(",", ":"), allow_nan=False)
        stream.flush()
        import os
        os.fsync(stream.fileno())
    temp.replace(target)


@contextmanager
def archive_lock(output):
    """Only one materializer may publish a given snapshot. OS releases this
    advisory lock even after a crash; a stale PID file never blocks recovery.
    """
    path = Path(output).with_suffix(".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        lock.seek(0, 2)
        if lock.tell() == 0:
            lock.write(b" "); lock.flush()
        lock.seek(0)
        if sys.platform == "win32":
            import msvcrt
            try: msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc: raise RuntimeError("Another archive worker owns this output") from exc
        else:
            import fcntl
            try: fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc: raise RuntimeError("Another archive worker owns this output") from exc
        try:
            yield
        finally:
            lock.seek(0)
            if sys.platform == "win32": msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else: fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def backtest(directory, results, *, threshold=.03, hours=4, minutes=0, bankroll=1000, fraction=.5, delay=0, min_depth=0, books=None, paths=None, flat_stake=0):
    if not math.isfinite(threshold) or threshold < -1:
        raise ValueError("EV threshold must be finite and at least -1")
    if any(not math.isfinite(v) or v < 0 for v in (hours, minutes, bankroll, fraction, delay, min_depth, flat_stake)):
        raise ValueError("Rules must be finite and nonnegative")
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from research.epl import settle
    if paths is None:
        paths, _, _ = opportunity_paths(directory)
    bets = []
    for oid, path in paths.items():
        signal_since = None
        for i, (opened, row) in enumerate(path[:-1]):
            if row is None or row["ev"] < threshold or books and row["venue"] not in books:
                signal_since = None
                continue
            start = timestamp(row["start"])
            end = min(path[i+1][0], start - minutes * 60)
            window_open = max(opened, start - hours * 3600)
            if window_open >= end:
                signal_since = None
                continue
            depth = row.get("depth")
            if min_depth > 0 and (depth is None or depth < min_depth):
                signal_since = None
                continue
            if signal_since is None: signal_since = window_open
            entry = max(signal_since + delay, window_open)
            if entry >= end: continue
            stake = min(bankroll, flat_stake if flat_stake else max(0, row["kelly"] * bankroll * fraction))
            if depth is not None: stake = min(stake, depth)
            if stake <= 0: continue
            result = results.get(row.get("fixture_id"))
            graded = row.get("settlement") or settle(row["sport"], row["market"], row["outcome"], result)
            status = graded["status"]
            profit = stake*(row["net"]-1) if status=="won" else -stake if status=="lost" else 0 if status in ("push","void") else None
            bets.append({**row,"entry_ts":entry,"stake":stake,"status":status,"profit":profit})
            break
    settled = [b for b in bets if b["profit"] is not None]
    return {"bets": bets, "summary": {"entries":len(bets),"settled":len(settled),"unsettled":len(bets)-len(settled),"stake":sum(b["stake"] for b in settled),"profit":sum(b["profit"] for b in settled),"rules":{"threshold":threshold,"hours":hours,"minutes":minutes,"bankroll":bankroll,"kelly_fraction":fraction,"delay_seconds":delay,"min_depth":min_depth,"flat_stake":flat_stake}}}

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("command",choices=("inspect","export","fetch-results","backtest","archive","index","replay","detail"))
    p.add_argument("--data",required=True);p.add_argument("--out");p.add_argument("--kind");p.add_argument("--results")
    p.add_argument("--min-ev",type=float,default=.03);p.add_argument("--hours",type=float,default=4);p.add_argument("--minutes",type=float,default=0)
    p.add_argument("--bankroll",type=float,default=1000);p.add_argument("--kelly",type=float,default=.5);p.add_argument("--delay",type=float,default=0);p.add_argument("--min-depth",type=float,default=0);p.add_argument("--books")
    p.add_argument("--watch", type=float, default=0, help="archive rebuild interval in seconds (0 = once)")
    p.add_argument("--fetch-results", action="store_true", help="archive: explicitly enable ESPN result fetching")
    p.add_argument("--native", help="offline Go research executable (default: backend/bin/research.exe)")
    p.add_argument("--recorded", action="store_true", help="use recorded positive-EV intervals instead of native raw replay")
    p.add_argument("--profile", help="independent replay profile name; defaults to a code/settings fingerprint")
    p.add_argument("--config", help="JSON fair settings override (cutoffs, max_age_ns, bettable, source_weights)")
    p.add_argument("--database", help="research index path (default DATA/research/index.sqlite3; use SSD)")
    p.add_argument("--cache", action="store_true", help="archive: build from the Go archive cache on the recording drive (no SQLite index)")
    p.add_argument("--floor", type=float, default=0.0, help="archive --cache: keep stretches with EV at or above this fraction")
    p.add_argument("--market", help="detail: recorded market id")
    p.add_argument("--at", help="detail: point-in-time ISO timestamp")
    p.add_argument("--flat-stake", type=float, default=0, help="fixed dollar stake instead of Kelly (supports negative-EV research)")
    p.add_argument("--from-day", help="native backtest: first kickoff day, YYYY-MM-DD (default latest 7 days)")
    p.add_argument("--until-day", help="native backtest: last kickoff day, YYYY-MM-DD")
    a=p.parse_args()
    if a.recorded and (a.config or a.native):
        p.error("--recorded cannot use native model overrides")
    for value in (a.from_day, a.until_day):
        if value:
            try: datetime.strptime(value, "%Y-%m-%d")
            except ValueError: p.error("kickoff days must be YYYY-MM-DD")
    if a.from_day and a.until_day and a.from_day > a.until_day:
        p.error("--from-day must not follow --until-day")
    if a.command=="inspect":
        counts=Counter();n=0
        for frame in frames(a.data):
            n+=1;counts.update(r["kind"] for r in frame["records"])
        print(json.dumps({"valid":True,"frames":n,"records":counts},indent=2))
    elif a.command=="export":
        if not a.out: p.error("export requires --out")
        with Path(a.out).open("w",encoding="utf8") as f:
            for r in records(a.data):
                if not a.kind or r["kind"]==a.kind:f.write(json.dumps(r,separators=(",",":"))+"\n")
    elif a.command=="fetch-results":
        if not a.out:p.error("fetch-results requires --out")
        print(json.dumps(fetch_results(a.data,a.out),indent=2))
    elif a.command in ("archive", "replay", "index", "detail"):
        # Script execution and import execution both resolve the local package.
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from research.storage import ResearchStore
        config = json.loads(Path(a.config).read_text(encoding="utf-8")) if a.config else None
        executable = None if a.recorded or a.command == "index" else Path(a.native) if a.native else Path(__file__).resolve().parents[1]/"backend"/"bin"/("research.exe" if sys.platform == "win32" else "research")
        if executable and not executable.is_file():
            p.error("Build the offline replay helper first: cd backend; go build -o bin/research.exe ./cmd/research (or use --recorded for live positive-EV intervals only)")
        if a.command == "archive" and a.cache:
            # The supervisor's mode since 2026-11-11: Go builds the cache on the
            # recording drive; no index, no SSD. research/cache.py.
            if a.config or a.recorded or a.profile or not executable or not a.out or not a.results:
                p.error("archive --cache needs --native, --out and --results, and no --config/--recorded/--profile")
            if not math.isfinite(a.floor) or a.floor < -1:
                p.error("--floor must be a finite fraction >= -1")
            from research.cache import watch
            watch(a.data, a.out, a.results, executable, floor=a.floor, interval=a.watch or 300,
                  fetch=a.fetch_results, once=not a.watch)
            return
        if a.command == "index":
            with ResearchStore(a.data, a.database) as store:
                print(json.dumps({"indexed_frames": store.ingest()}))
            return
        if a.command == "detail":
            if not a.market or not a.at or not executable:
                p.error("detail requires --market, --at and native replay")
            with ResearchStore(a.data, a.database) as store:
                store.ingest()
                detail = store.inspect(executable, a.market, timestamp(a.at), config)
                if a.out: write_json_atomic(a.out, detail)
                else: print(json.dumps(detail, indent=2))
            return
        if not a.out:p.error("archive requires --out")
        if not math.isfinite(a.watch) or a.watch < 0 or 0 < a.watch < 60:p.error("--watch must be 0 or at least 60 seconds")
        fingerprint = hashlib.sha256(json.dumps(config, sort_keys=True).encode())
        if executable: fingerprint.update(executable.read_bytes())
        profile = a.profile or ("raw-"+fingerprint.hexdigest()[:16] if executable else "recorded")
        with archive_lock(a.out):
            with ResearchStore(a.data, a.database) as store:
                if not a.profile and executable:
                    # Each rebuilt replay binary is a new automatic profile
                    # that replays from frame 0; the superseded ones are never
                    # read again but kept every row (2026-11-11). Named
                    # --profile comparisons and CLI backtests are untouched.
                    dropped = store.drop_profiles(keep=profile, pattern=r"raw-[0-9a-f]{16}")
                    if dropped:
                        print(json.dumps({"dropped_profiles": dropped}), file=sys.stderr, flush=True)
                next_publication = 0
                stop_request = Path(a.data) / 'operations/research.stop.request'
                while True:
                    if a.watch and stop_request.exists():
                        break
                    catching_up = False
                    try:
                        # A first import can lag an actively growing journal
                        # indefinitely. Publish bounded, durable progress rather
                        # than waiting for ingestion and replay to catch up fully.
                        budget = 30 if a.watch else None
                        stage_started = time.monotonic()
                        indexed = store.ingest(time_budget=budget)
                        catching_up = budget is not None and time.monotonic() - stage_started >= budget
                        print(json.dumps({"stage": "indexed", "frames": indexed}), file=sys.stderr, flush=True)
                        if a.watch and stop_request.exists():
                            break
                        stage_started = time.monotonic()
                        processed = store.materialize(profile, executable, config, time_budget=budget)
                        catching_up |= budget is not None and time.monotonic() - stage_started >= budget
                        print(json.dumps({"stage": "replayed", "frames": processed}), file=sys.stderr, flush=True)
                        if a.watch and stop_request.exists():
                            break
                        store.import_results(a.results)
                        results_error = ""
                        if a.fetch_results:
                            try:
                                store.refresh_results(a.results)
                            except Exception as error:
                                results_error = f"ESPN refresh failed; cached settlements only: {error}"
                                print(results_error, file=sys.stderr, flush=True)
                        # Catch-up passes run continuously, but publishing the
                        # same growing days each pass multiplies disk writes.
                        if not a.watch or time.monotonic() >= next_publication:
                            archive = store.publish(a.out, None, profile, results_error)
                            next_publication = time.monotonic() + a.watch
                            print(json.dumps({"archive_bets": archive["positions"], "sequence": archive["sequence"], "indexed": indexed, "replayed": processed, "profile": profile, "out": a.out}), flush=True)
                    except Exception as error:
                        if not a.watch: raise
                        catching_up = False
                        print(f"Archive pass failed; last successful publication remains available: {error}", file=sys.stderr, flush=True)
                    if not a.watch: break
                    wake = time.monotonic() + (1 if catching_up else a.watch)
                    while not stop_request.exists() and time.monotonic() < wake:
                        time.sleep(min(1, max(0, wake-time.monotonic())))
    else:
        if not a.results and not a.native:p.error("recorded backtest requires --results (use {} for an explicitly unsettled report)")
        results = json.loads(Path(a.results).read_text()) if a.results else {}
        paths = None
        if a.native:
            sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
            from research.storage import ResearchStore
            config = json.loads(Path(a.config).read_text()) if a.config else None
            profile = a.profile or "backtest-"+hashlib.sha256(Path(a.native).read_bytes()+json.dumps(config, sort_keys=True).encode()).hexdigest()[:16]
            with ResearchStore(a.data, a.database) as store:
                store.ingest(); store.materialize(profile, a.native, config)
                until = a.until_day or store.db.execute("SELECT max(day) FROM positions WHERE profile=?", (profile,)).fetchone()[0]
                first = a.from_day or ((datetime.fromisoformat(until)-timedelta(days=6)).date().isoformat() if until else None)
                archive = store.archive(results if a.results else None, profile, first, until)
            paths = {}
            for bet in archive["bets"]:
                path = []
                previous = None
                for point in bet["path"]:
                    if previous and (point["from"] != previous["to"] or point["segment"] != previous["segment"]):
                        path.append((previous["to"], None))
                    path.append((point["from"], {**bet, **point}))
                    previous = point
                if previous:
                    path.append((previous["to"], None))
                # Adjacent intervals with the same segment remain continuous.
                paths[bet["id"]] = path
        result=backtest(a.data,results,threshold=a.min_ev,hours=a.hours,minutes=a.minutes,bankroll=a.bankroll,fraction=a.kelly,delay=a.delay,min_depth=a.min_depth,books=set(a.books.split(",")) if a.books else None,paths=paths,flat_stake=a.flat_stake)
        if a.native:
            # Attach explanatory data after selecting entries. Historical
            # closing fair and results never participate in entry selection.
            with ResearchStore(a.data, a.database) as store:
                # One shared pass over the journal answers every inspection.
                wanted = []
                for bet in result["bets"]:
                    wanted.append((bet, "entry_detail", bet["recorded_market_id"], bet["entry_ts"]))
                    close = bet.get("closing")
                    bet["clv"] = bet["net"]*close["fair"]-1 if close and not close["provisional"] else None
                    if close:
                        wanted.append((bet, "closing_detail", close["recorded_market_id"], close["at"]))
                answers = store.inspect_many(a.native, [(market, at) for _, _, market, at in wanted], config)
                for (bet, key, _, _), answer in zip(wanted, answers):
                    bet[key] = answer
                    if answer["found"]:
                        detail = answer["detail"]
                        answer["target_fair"] = detail["by_venue"].get(bet["venue"], detail["fair"])
        if a.out:Path(a.out).write_text(json.dumps(result,separators=(",",":")),encoding="utf8")
        print(json.dumps(result["summary"],indent=2))

if __name__=="__main__":main()

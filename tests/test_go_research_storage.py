"""Incrementality, transactional resume and native historical replay."""
from datetime import timedelta
import hashlib
import gzip
import json
from pathlib import Path
import pytest

from research.bookviewer_go import build_archive, frames
from research.storage import ResearchStore
from .test_go_research import NOW, iso, journal, record, example


def append(path, seq, seconds, records, frame_at=None):
    raw = json.dumps(records, separators=(",", ":"))
    frame = {"version": 1, "seq": seq, "at": frame_at or iso(seconds), "records": records,
             "sha256": hashlib.sha256(raw.encode()).hexdigest()}
    with path.open("ab") as stream:
        stream.write((json.dumps(frame, separators=(",", ":"))+"\n").encode())


@pytest.fixture
def native():
    path = Path(__file__).resolve().parents[1]/"backend"/"bin"/"research.exe"
    if not path.exists():
        pytest.skip("Build backend/cmd/research to backend/bin/research.exe for native integration tests")
    return path


def test_incremental_recorded_archive_matches_reference_and_reuses_parts(tmp_path, monkeypatch):
    results = example(tmp_path, changed=True)
    reference = build_archive(tmp_path, results)
    output = tmp_path/"research"/"archive.json"
    with ResearchStore(tmp_path) as store:
        assert store.ingest() == 5
        assert store.materialize() == 5
        actual = store.archive(results)
        assert [{k:v for k,v in p.items() if k!='recorded_market_id'} for p in actual["bets"][0]["path"]] == reference["bets"][0]["path"]
        first = store.publish(output, results)
        assert store.ingest() == store.materialize() == 0
        # An unchanged day must not even load its historical intervals again.
        monkeypatch.setattr(store, "archive", lambda *a, **k: pytest.fail("unchanged day rebuilt"))
        second = store.publish(output, results)
        assert first["partitions"] == second["partitions"]
    with ResearchStore(tmp_path) as store:
        assert store.ingest() == store.materialize() == 0
        assert [{k:v for k,v in p.items() if k!='recorded_market_id'} for p in store.archive(results)["bets"][0]["path"]] == reference["bets"][0]["path"]


def test_partial_tail_is_not_consumed_and_corruption_rolls_back(tmp_path):
    path = journal(tmp_path, [(0, [record("cycle", {})])])
    with ResearchStore(tmp_path) as store:
        assert store.ingest() == 1
        good = path.read_bytes()
        with path.open("ab") as stream:
            stream.write(b'{"incomplete":')
        assert store.ingest() == 0
        path.write_bytes(good)
        append(path, 2, 10, [record("cycle", {}, seconds=10)])
        assert store.ingest() == 1
        cursor = store.db.execute("SELECT offset FROM sources").fetchone()[0]
        append(path, 3, 20, [record("cycle", {}, seconds=20)])
        path.write_bytes(path.read_bytes()[:-2] + b'0\n')
        with pytest.raises((ValueError, json.JSONDecodeError)):
            store.ingest()
        assert store.db.execute("SELECT max(seq) FROM frames").fetchone()[0] == 2
        assert store.db.execute("SELECT offset FROM sources").fetchone()[0] == cursor


def test_budgeted_ingest_and_replay_publish_then_resume_exactly(tmp_path, monkeypatch):
    results = example(tmp_path, changed=True)
    reference = build_archive(tmp_path, results)
    # Each completed frame exhausts the stage's budget. This models an import
    # slower than the live writer without depending on machine speed.
    clock = iter(range(100))
    monkeypatch.setattr("research.storage.time.monotonic", lambda: next(clock))
    output = tmp_path / "research" / "archive.json"
    with ResearchStore(tmp_path) as store:
        assert store.ingest(time_budget=1) == 1
        assert store.materialize(time_budget=1) == 1
        assert store.publish(output, results)["sequence"] == 1
    # Durable cursors and replay checkpoints survive closing between passes.
    with ResearchStore(tmp_path) as store:
        assert store.ingest(time_budget=1) == 1
        assert store.materialize(time_budget=1) == 1
        assert store.publish(output, results)["sequence"] == 2
        assert store.ingest() == store.materialize() == 3
        actual = store.archive(results)
        assert [{k: v for k, v in p.items() if k != "recorded_market_id"}
                for p in actual["bets"][0]["path"]] == reference["bets"][0]["path"]


def test_budgeted_native_replay_checkpoints_complete_frames(tmp_path, native):
    native_journal(tmp_path)
    with ResearchStore(tmp_path) as store:
        store.ingest()
        assert store.materialize("budgeted", native, time_budget=0) == 1
        assert store.db.execute("SELECT sequence FROM profiles WHERE name='budgeted'").fetchone()[0] == 1
    with ResearchStore(tmp_path) as store:
        assert store.materialize("budgeted", native) == 1
        store.materialize("full", native)
        assert store.archive({}, "budgeted")["bets"] == store.archive({}, "full")["bets"]


def test_rewritten_consumed_tail_rejected(tmp_path):
    path = journal(tmp_path, [(0, [record("cycle", {})])])
    with ResearchStore(tmp_path) as store:
        store.ingest()
        path.write_bytes(path.read_bytes().replace(b'"cycle"', b'"other"'))
        with pytest.raises(ValueError, match="rewritten/truncated"):
            store.ingest()


def test_resume_preserves_gap_segments(tmp_path):
    example(tmp_path)
    with ResearchStore(tmp_path) as store:
        store.ingest(); store.materialize()
    path = next(tmp_path.glob("*/*.jsonl"))
    initial = list(frames(tmp_path))[0]["records"][2]["data"]
    append(path, 6, 50, [record("opportunity", initial, seconds=50)])
    append(path, 7, 60, [record("cycle", {}, seconds=60)])
    with ResearchStore(tmp_path) as store:
        assert store.ingest() == store.materialize() == 2
        intervals = store.archive({})["bets"][0]["path"]
        assert intervals[0]["segment"] != intervals[-1]["segment"]
        assert intervals[-1]["from"] == NOW.timestamp()+50


def native_journal(tmp_path):
    fixture = {"id":"f","sport":"nba","team_a":"BOS","team_b":"NYK","name_a":"Boston Celtics","name_b":"New York Knicks","start":iso(120)}
    def quote(odds):
        return {"fixture":"f","market":"match_winner","ev_eligible":True,"observed":iso(),
                "legs":[{"label":"Boston Celtics","odds":odds[0],"ref":"boston"},
                        {"label":"New York Knicks","odds":odds[1],"ref":"newyork"}]}
    pin = {**record("quote", quote([2,2]), oid="m"), "venue":"pinnacle"}
    soft = record("quote", quote([2.2,1.9]), oid="m")
    path = journal(tmp_path, [(0,[record("fixture",fixture,oid="f"), pin, soft]),(10,[record("cycle",{},seconds=10)])])
    return path, pin, soft


def test_native_replay_negative_ev_resume_and_point_in_time_inspection(tmp_path, native):
    path, pin, soft = native_journal(tmp_path)
    with ResearchStore(tmp_path) as store:
        assert store.ingest() == store.materialize("raw", native) == 2
        bets = store.archive({}, "raw")["bets"]
        assert len(bets) == 2 and any(b["path"][0]["ev"] < 0 for b in bets)
        assert not store.inspect(native, "m", NOW.timestamp()-1)["found"]
        detail = store.inspect(native, "m", NOW.timestamp()+5)["detail"]
        assert len(detail["market"]["quotes"]) == 2
        assert detail["by_venue"]["sportsbet"]["prob"] == [.5,.5]
        assert detail["by_venue"]["sportsbet"]["sources"][0]["weight"][0] > 0
    append(path, 3, 20, [record("cycle", {}, seconds=20)])
    with ResearchStore(tmp_path) as store:
        assert store.ingest() == store.materialize("raw", native) == 1
        path = store.archive({}, "raw")["bets"][0]["path"]
        assert len(path) == 1 and path[0]["to"] == NOW.timestamp()+20


def test_closing_replay_does_not_scan_unrelated_positions(tmp_path, native):
    native_journal(tmp_path)
    with ResearchStore(tmp_path) as store:
        store.ingest()
        # A full overnight profile makes SQLite prefer the day index for the
        # grouped dirty-day update unless the market lookup is constrained.
        with store.db:
            store.db.executemany("INSERT INTO positions VALUES(?,?,?,?,?)", [
                ("raw", str(i), "2026-11-01", "unrelated",
                 json.dumps({"market_id": "unrelated", "venue": "sportsbet"}))
                for i in range(10000)])
        calls = 0
        def limit_work():
            nonlocal calls
            calls += 1
            return calls > 300
        # Count SQLite VM work rather than wall time; a scan of these JSON
        # rows exceeds 30k instructions even though none belongs to the market.
        store.db.set_progress_handler(limit_work, 100)
        try:
            assert store.materialize("raw", native) == 2
        finally:
            store.db.set_progress_handler(None, 0)


def test_native_alternate_settings_are_isolated_and_fingerprinted(tmp_path, native):
    native_journal(tmp_path)
    with ResearchStore(tmp_path) as store:
        store.ingest(); store.materialize("raw", native)
        store.materialize("disabled", native, {"source_weights":{"pinnacle":0}})
        assert not store.archive({}, "disabled")["bets"]
        assert len(store.archive({}, "raw")["bets"]) == 2
        with pytest.raises(ValueError, match="different code/settings"):
            store.materialize("raw", native, {"max_spread":.01})


def test_closing_survives_pull_and_matures_without_active_positions(tmp_path, native):
    path, pin, _ = native_journal(tmp_path)
    pin["data"]["legs"][0]["odds"] = 2.1
    pin["data"]["legs"][1]["odds"] = 1.9
    pin["data"]["observed"] = iso(20)
    append(path, 3, 20, [pin])
    append(path, 4, 30, [{**record("withdraw", seconds=30, oid="m"), "venue":"pinnacle"}])
    output = tmp_path/"research"/"archive.json"
    with ResearchStore(tmp_path) as store:
        store.ingest(); store.materialize("raw", native)
        archive = store.archive({}, "raw")
        assert all(b["closing"]["at"] == NOW.timestamp()+20 for b in archive["bets"])
        assert all(b["closing"]["provisional"] for b in archive["bets"])
        initial = store.publish(output, {}, "raw")
    append(path, 5, 130, [record("cycle", {}, seconds=130)])
    with ResearchStore(tmp_path) as store:
        store.ingest(); store.materialize("raw", native)
        final = store.publish(output, {}, "raw")
        assert final["partitions"] != initial["partitions"]
        assert all(not b["closing"]["provisional"] for b in store.archive({}, "raw")["bets"])
        # A future pull must not alter an earlier inspection.
        assert store.inspect(native,"m",NOW.timestamp()+25)["detail"]["fair"]["confident"]
        assert not store.inspect(native,"m",NOW.timestamp()+35)["detail"]["fair"]["confident"]


def test_point_depth_is_available_only_after_its_frame(tmp_path, native):
    path, _, _ = native_journal(tmp_path)
    depth = {"venue":"sportsbet","ref":"boston","at":iso(10),"asks":[[1/2.2,100]],"bids":[]}
    append(path, 3, 20, [record("depth",depth,seconds=10,oid="d")])
    with ResearchStore(tmp_path) as store:
        store.ingest()
        before = store.inspect(native,"m",NOW.timestamp()+15)["detail"]["market"]["quotes"]["sportsbet"]["legs"][0]
        after = store.inspect(native,"m",NOW.timestamp()+25)["detail"]["market"]["quotes"]["sportsbet"]["legs"][0]
        assert not before.get("levels")
        assert after["levels"][0]["stake"] == pytest.approx(100/2.2)


def test_result_refresh_rebuilds_only_affected_day(tmp_path):
    results = example(tmp_path)
    with ResearchStore(tmp_path) as store:
        store.ingest(); store.materialize()
        target = tmp_path/"research"/"archive.json"
        pending = store.publish(target, {})
        settled = store.publish(target, results)
        assert pending["partitions"] != settled["partitions"]
        file = settled["partitions"][0]["parts"][0]["file"]
        assert json.loads(gzip.decompress((target.with_suffix(".parts")/file).read_bytes()))["bets"][0]["settlement"]["status"] == "won"


def test_indexed_settlement_results_do_not_require_monolithic_json(tmp_path, monkeypatch):
    results=example(tmp_path)
    with ResearchStore(tmp_path) as store:
        store.ingest();store.materialize()
        monkeypatch.setattr("research.storage.time.time",lambda:NOW.timestamp()+10000)
        monkeypatch.setattr("research.bookviewer_go.fetch_results",lambda directory,output,fixtures:results)
        assert store.refresh_results()==1
        assert store.archive(None)["bets"][0]["settlement"]["status"]=="won"
        assert store.refresh_results()==0


def test_fetched_results_outlive_a_deleted_index(tmp_path, monkeypatch):
    # The index is derived and disposable; fetched results are not. They are
    # kept in DATA/research/results.json and a rebuilt index never refetches.
    results = example(tmp_path)
    keep = tmp_path/"research"/"results.json"
    monkeypatch.setattr("research.storage.time.time", lambda: NOW.timestamp()+10000)
    monkeypatch.setattr("research.bookviewer_go.fetch_results", lambda directory, output, fixtures: results)
    with ResearchStore(tmp_path, tmp_path/"first.sqlite3") as store:
        store.ingest()
        assert store.refresh_results(keep) == 1
        store.import_results(keep)  # own write is not re-imported
    assert json.loads(keep.read_text()) == results
    def refetch(*_):
        raise AssertionError("refetched a kept result")
    monkeypatch.setattr("research.bookviewer_go.fetch_results", refetch)
    with ResearchStore(tmp_path, tmp_path/"rebuilt.sqlite3") as store:
        store.ingest(); store.materialize()
        store.import_results(keep)
        assert store.refresh_results(keep) == 0
        assert store.archive(None)["bets"][0]["settlement"]["status"] == "won"


def test_native_backtest_exports_contemporaneous_source_breakdown(tmp_path, native, monkeypatch):
    from research.bookviewer_go import main
    native_journal(tmp_path)
    result_file=tmp_path/"results.json";result_file.write_text("{}")
    output=tmp_path/"backtest.json"
    monkeypatch.setattr("sys.argv",["bookviewer_go.py","backtest","--data",str(tmp_path),"--results",str(result_file),"--native",str(native),"--out",str(output),"--min-ev","-0.1","--flat-stake","10"])
    main()
    exported=json.loads(output.read_text())
    assert len(exported["bets"])==2
    for bet in exported["bets"]:
        assert bet["stake"]==10
        assert bet["entry_detail"]["found"]
        assert len(bet["entry_detail"]["detail"]["market"]["quotes"])==2


def test_historical_fair_continues_after_bet_book_pulls(tmp_path,native):
    path,pin,_=native_journal(tmp_path)
    append(path,3,20,[record("withdraw",oid="m",seconds=20)])
    pin["data"]["observed"]=iso(30)
    pin["data"]["legs"][0]["odds"]=2.1
    pin["data"]["legs"][1]["odds"]=1.9
    append(path,4,30,[pin])
    with ResearchStore(tmp_path) as store:
        store.ingest();store.materialize("raw",native)
        for bet in store.archive({},"raw")["bets"]:
            assert bet["closing"]["at"]==NOW.timestamp()+30
            assert bet["closing"]["price_at"]==NOW.timestamp()


def test_failed_native_replay_rolls_back_intervals_and_checkpoint(tmp_path,native,monkeypatch):
    from research.storage import NativeReplay
    native_journal(tmp_path)
    real=NativeReplay.call
    def fail(self,**request):
        if request.get("op")=="frame" and request["frame"]["seq"]==2:
            raise RuntimeError("simulated crash before checkpoint")
        return real(self,**request)
    with ResearchStore(tmp_path) as store:
        store.ingest()
        monkeypatch.setattr(NativeReplay,"call",fail)
        with pytest.raises(RuntimeError,match="simulated crash"):
            store.materialize("raw",native)
        assert store.db.execute("SELECT count(*) FROM positions").fetchone()[0]==0
        assert store.db.execute("SELECT count(*) FROM profiles").fetchone()[0]==0
        assert store.db.execute("SELECT count(*) FROM frames").fetchone()[0]==2
        monkeypatch.setattr(NativeReplay,"call",real)
        assert store.materialize("raw",native)==2
        assert len(store.archive({},"raw")["bets"])==2


def test_native_crash_after_committed_batch_resumes_exactly(tmp_path,native,monkeypatch):
    from research.storage import NativeReplay
    path,_,_=native_journal(tmp_path)
    for seq in range(3,1006):
        seconds = 10 + (seq-2)/10
        append(path,seq,seconds,[record("cycle",{},seconds=seconds)])
    real=NativeReplay.call
    def crash(self,**request):
        if request.get("op")=="frame" and request["frame"]["seq"]==1003:
            raise RuntimeError("checkpoint crash")
        return real(self,**request)
    with ResearchStore(tmp_path) as store:
        store.ingest()
        monkeypatch.setattr(NativeReplay,"call",crash)
        with pytest.raises(RuntimeError,match="checkpoint crash"):
            store.materialize("raw",native)
        assert store.db.execute("SELECT sequence FROM profiles WHERE name='raw'").fetchone()[0]==1000
        monkeypatch.setattr(NativeReplay,"call",real)
        assert store.materialize("raw",native)==5
        bets=store.archive({},"raw")["bets"]
        assert len(bets)==2
        assert all(len(b["path"])==1 and b["path"][0]["to"]==pytest.approx(NOW.timestamp()+110.3) for b in bets)


def test_partitioned_publication_splits_long_paths_without_losing_intervals(tmp_path):
    example(tmp_path)
    path=next(tmp_path.glob("*/*.jsonl"))
    initial=list(frames(tmp_path))[0]["records"]
    row=initial[2]["data"]
    path.write_bytes(b"")
    append(path,1,0,initial)
    for seconds in range(1,1006):
        append(path,seconds+1,seconds,[record("opportunity",{**row,"ev":.1+seconds*.00001},seconds=seconds)])
    append(path,1007,1006,[record("opportunity_end",seconds=1006)])
    with ResearchStore(tmp_path) as store:
        store.ingest();store.materialize()
        output=tmp_path/"research"/"archive.json"
        published=store.publish(output,{})
        split=[]
        for part in published["partitions"][0]["parts"]:
            assert part["bytes"]<8*1024*1024
            split.extend(json.loads(gzip.decompress((output.with_suffix(".parts")/part["file"]).read_bytes()))["bets"])
        assert len(split)==2 and split[0]["id"]==split[1]["id"]
        merged=[interval for bet in split for interval in bet["path"]]
        assert len(merged)==1006
        assert all(a["to"]==b["from"] and a["segment"]==b["segment"] for a,b in zip(merged,merged[1:]))


def test_generated_chunk_cleanup_keeps_current_chunks_and_raw_history(tmp_path):
    import os
    example(tmp_path)
    output=tmp_path/"research"/"archive.json"
    parts=output.with_suffix(".parts");parts.mkdir(parents=True)
    orphan=parts/("a"*64+".json");orphan.write_text("{}");os.utime(orphan,(0,0))
    with ResearchStore(tmp_path) as store:
        store.ingest();store.materialize()
        published=store.publish(output,{})
        assert not orphan.exists()
        assert all((parts/p["file"]).exists() for day in published["partitions"] for p in day["parts"])
        assert len(list(frames(tmp_path)))==5


def test_compressed_exports_and_cleanup_run_during_catchup(tmp_path, monkeypatch):
    import os
    example(tmp_path)
    output = tmp_path/'research/archive.json'
    with ResearchStore(tmp_path) as store:
        store.ingest(); store.materialize()
        published = store.publish(output, {})
        parts = output.with_suffix('.parts')
        for day in published['partitions']:
            for part in day['parts']:
                raw = gzip.decompress((parts/part['file']).read_bytes())
                assert len(raw) == part['bytes']
                assert json.loads(raw)['version'] == 1
        # A prior hourly sweep must not postpone eligible cleanup another hour.
        orphan = parts/('b'*64+'.json.gz')
        orphan.write_bytes(b'old generated export')
        os.utime(orphan, (0, 0))
        key = str(output.resolve())
        store.db.execute('UPDATE maintenance SET at=at-61 WHERE name=?', (key,))
        store.db.commit()
        store.publish(output, {})
        assert not orphan.exists()


def test_reader_grace_starts_at_retirement_of_long_reused_chunk(tmp_path):
    import os
    import time
    results = example(tmp_path)
    output = tmp_path/'research/archive.json'
    with ResearchStore(tmp_path) as store:
        store.ingest(); store.materialize()
        before = store.publish(output, {})
        previous = output.with_suffix('.parts')/before['partitions'][0]['parts'][0]['file']
        os.utime(previous, (1, 1))
        after = store.publish(output, results)
        assert before['partitions'] != after['partitions']
        assert previous.exists()
        assert previous.stat().st_mtime >= time.time()-10


def test_native_worker_is_reused_between_budgeted_passes(tmp_path, native):
    path, _, _ = native_journal(tmp_path)
    with ResearchStore(tmp_path) as store:
        store.ingest(); store.materialize('raw', native)
        replay = store._replays['raw'][1]
        append(path, 3, 20, [record('cycle', {}, seconds=20)])
        store.ingest(); store.materialize('raw', native)
        assert store._replays['raw'][1] is replay
        assert len(store.archive({}, 'raw')['bets'][0]['path']) == 1
    assert replay.process.poll() == 0


def test_watch_shutdown_wakes_idle_worker_and_closes_replay(tmp_path, native):
    import subprocess
    import sys
    import time
    native_journal(tmp_path)
    output = tmp_path/'research/archive.json'
    stop = tmp_path/'operations/research.stop.request'
    stop.parent.mkdir()
    command = [sys.executable, 'research/bookviewer_go.py', 'archive', '--data', str(tmp_path),
               '--out', str(output), '--native', str(native), '--watch', '300']
    with (tmp_path/'worker.log').open('wb') as log:
        process = subprocess.Popen(command, stdout=log, stderr=log,
                                   creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        try:
            deadline = time.monotonic()+15
            while not output.exists() and process.poll() is None and time.monotonic()<deadline:
                time.sleep(.1)
            assert output.exists()
            stop.write_text('stop\n')
            assert process.wait(timeout=10) == 0
        finally:
            if process.poll() is None:
                process.terminate(); process.wait(timeout=10)


def test_offline_cli_runs_independently_and_second_pass_is_incremental(tmp_path,native):
    import subprocess
    import sys
    native_journal(tmp_path)
    script=Path(__file__).resolve().parents[1]/"research"/"bookviewer_go.py"
    output=tmp_path/"research"/"archive.json"
    command=[sys.executable,str(script),"replay","--data",str(tmp_path),"--native",str(native),"--out",str(output)]
    first=subprocess.run(command,capture_output=True,text=True,check=True)
    assert json.loads(first.stdout)["replayed"]==2
    second=subprocess.run(command,capture_output=True,text=True,check=True)
    status=json.loads(second.stdout)
    assert status["indexed"]==status["replayed"]==0
    assert json.loads(output.read_text())["positions"]==2


def test_nanosecond_availability_never_rounds_an_entry_before_its_frame(tmp_path,native):
    path,_,soft=native_journal(tmp_path)
    soft["data"]["legs"][0]["odds"]=2.3
    append(path,3,20,[soft],frame_at="2026-11-07T00:00:20.0000009Z")
    append(path,4,21,[record("cycle",{},seconds=21)])
    with ResearchStore(tmp_path) as store:
        store.ingest();store.materialize("raw",native)
        old=store.inspect(native,"m",NOW.timestamp()+20)["detail"]
        assert old["market"]["quotes"]["sportsbet"]["legs"][0]["odds"]==2.2
        bet=next(b for b in store.archive({},"raw")["bets"] if b["side"]==0)
        entry=bet["path"][-1]["from"]
        assert entry>NOW.timestamp()+20
        assert store.inspect(native,"m",entry)["found"]


def test_v1_index_copying_the_journal_is_refused(tmp_path):
    import sqlite3
    old = tmp_path/"old.sqlite3"
    with sqlite3.connect(old) as db:
        db.execute("PRAGMA user_version=1")
    with pytest.raises(ValueError, match="delete it to rebuild"):
        ResearchStore(tmp_path, old)


def test_index_keeps_no_copy_of_records_and_batched_inspection_matches(tmp_path, native):
    # Frames are read back from the journal (also once compressed); one
    # batched pass answers exactly as one inspection at a time, across
    # segments, depth, a heartbeat, a withdraw and a process restart.
    from research.segments import compact
    path, pin, soft = native_journal(tmp_path)
    depth = {"venue":"sportsbet","ref":"boston","at":iso(15),"asks":[[1/2.2,100]],"bids":[]}
    append(path, 3, 20, [record("depth", depth, seconds=15, oid="d")])
    append(path, 4, 30, [{**record("withdraw", seconds=30, oid="m"), "venue":"pinnacle"}])
    later = path.parent/"00000000000000000005.jsonl"
    append(later, 5, 40, [record("seen", seconds=40, oid="m")])
    append(later, 6, 50, [{"kind":"run","at":iso(50),"data":{"engine":"go"}}])
    fresh = {**soft, "at": iso(55), "data": {**soft["data"], "observed": iso(55)}}
    # The live engine re-sends its fixtures after a restart; so does this.
    fixture = {"id":"f","sport":"nba","team_a":"BOS","team_b":"NYK","name_a":"Boston Celtics","name_b":"New York Knicks","start":iso(120)}
    append(later, 7, 55, [record("fixture", fixture, seconds=55, oid="f"), fresh])
    append(later, 8, 60, [record("cycle", {}, seconds=60)])
    with ResearchStore(tmp_path) as store:
        assert store.ingest() == 8
        tables = {r[0] for r in store.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "observations" not in tables
        before = list(store.frames_after(0))
        assert [f["seq"] for f in before] == list(range(1, 9))
        times = [NOW.timestamp()+s for s in (-1, 5, 25, 35, 45, 52, 58)]
        single = [store.inspect(native, "m", t) for t in times]
        assert store.inspect_many(native, [("m", t) for t in times]) == single
        found = [r["found"] for r in single]
        assert found == [False, True, True, True, True, False, True]  # restart at 50 clears until 55
        quotes = [r["detail"]["market"]["quotes"] if r["found"] else None for r in single]
        assert set(quotes[2]) == {"pinnacle", "sportsbet"} and set(quotes[3]) == {"sportsbet"}
        assert not quotes[1]["sportsbet"]["legs"][0].get("levels")
        assert quotes[2]["sportsbet"]["legs"][0]["levels"][0]["stake"] == pytest.approx(100/2.2)
        assert quotes[4]["sportsbet"]["observed"] == iso(40)  # heartbeat
        assert not quotes[6]["sportsbet"]["legs"][0].get("levels")  # depth predates the restart
        compact(tmp_path, now=NOW.timestamp()+10**9)
        assert (path.parent/(path.name+".zst")).exists() and later.exists()
        assert list(store.frames_after(0)) == before
        assert store.inspect_many(native, [("m", t) for t in times]) == single


def test_superseded_automatic_profiles_are_dropped_named_ones_kept(tmp_path):
    example(tmp_path)
    with ResearchStore(tmp_path) as store:
        store.ingest()
        old, current = "raw-" + "a"*16, "raw-" + "b"*16
        for name in (old, current, "compare-me"):
            store.materialize(name)
        counts = lambda name: [store.db.execute(f"SELECT count(*) FROM {t} WHERE profile=?", (name,)).fetchone()[0]
                               for t in ("positions", "intervals")]
        assert all(counts(n)[0] for n in (old, current, "compare-me"))
        assert store.drop_profiles(keep=current, pattern=r"raw-[0-9a-f]{16}") == [old]
        assert counts(old) == [0, 0] and store.db.execute("SELECT count(*) FROM profiles WHERE name=?", (old,)).fetchone()[0] == 0
        assert counts(current)[0] and counts("compare-me")[0]
        assert store.drop_profiles(keep=current, pattern=r"raw-[0-9a-f]{16}") == []

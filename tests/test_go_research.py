"""Fresh-journal research: integrity, availability time and entry rules."""
from datetime import datetime, timedelta, timezone
import hashlib
import gzip
import json
from pathlib import Path
import pytest
from research.bookviewer_go import frames, market_state, backtest, build_archive, write_json_atomic, archive_lock

NOW = datetime(2026, 11, 7, 0, 0, tzinfo=timezone.utc)
def iso(seconds=0): return (NOW+timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")
def journal(tmp_path, batches):
    directory=tmp_path/"2026-11-07";directory.mkdir()
    path=directory/"00000000000000000001.jsonl"
    with path.open("wb") as f:
        for seq,(seconds,rs) in enumerate(batches,1):
            raw=json.dumps(rs,separators=(",",":"))
            frame={"version":1,"seq":seq,"at":iso(seconds),"records":rs,"sha256":hashlib.sha256(raw.encode()).hexdigest()}
            f.write((json.dumps(frame,separators=(",",":"))+"\n").encode())
    return path
def record(kind,data=None,seconds=0,oid="o"):
    return {"kind":kind,"id":oid,"venue":"sportsbet","at":iso(seconds),"data":data}
def example(tmp_path,changed=False):
    fixture={"id":"f","sport":"nba","team_a":"BOS","team_b":"NYK","name_a":"Boston Celtics","name_b":"New York Knicks","start":iso(7200)}
    row={"id":"o","market_id":"m","sport":"nba","match":"Boston Celtics v New York Knicks","start":iso(7200),"market":"match_winner","outcome":"Boston Celtics","side":0,"venue":"sportsbet","odds":2.2,"net":2.2,"fair":.5,"ev":.1,"kelly":.1,"observed":iso(),"computed":iso()}
    initial=[record("fixture",fixture,oid="f"),record("quote",{"fixture":"f"},oid="m"),record("opportunity",row)]
    batches=[(0,initial),(10,[record("opportunity",{**row,"odds":2.3,"net":2.3,"ev":.15},seconds=10)] if changed else [record("cycle",{},seconds=10)]),(20,[record("cycle",{},seconds=20)]),(30,[record("cycle",{},seconds=30)]),(40,[record("opportunity_end",seconds=40)])]
    journal(tmp_path,batches)
    result={"status":"final","home":"BOS","away":"NYK","home_score":120,"away_score":100,"periods":{"BOS":[30,30,30,30],"NYK":[25,25,25,25]},"players":{}}
    return {"f":result}
def test_checksums_and_partial_tail(tmp_path):
    p=journal(tmp_path,[(0,[record("test",{"html":"<&>"})])])
    with p.open("ab") as f:f.write(b'{"partial":')
    assert len(list(frames(tmp_path)))==1
    p.write_bytes(p.read_bytes().replace(b'"kind":"test"',b'"kind":"fake"'))
    with pytest.raises(ValueError,match="Checksum"):list(frames(tmp_path))


def test_college_results_fetches_fbs_and_fcs_separately(tmp_path, monkeypatch):
    from research.bookviewer_go import fetch_results
    from collections import defaultdict
    calls = defaultdict(list)
    class Response:
        def raise_for_status(self): pass
        def json(self): return {"events": []}
    class Session:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def get(self, url, params, timeout):
            assert url.endswith("/scoreboard")
            calls[params["dates"]].append(params["groups"])
            return Response()
    monkeypatch.setattr("requests.Session", Session)
    assert fetch_results(tmp_path, None, {
        "f": {"sport": "ncaaf", "start": iso(-86400), "team_a": "X", "team_b": "Y"}
    }) == {}
    assert len(calls) == 3
    assert all(groups == [80, 81] for groups in calls.values())
def test_availability_time_prevents_lookahead(tmp_path):
    journal(tmp_path,[(10,[record("quote",{"fixture":"f","observed":iso()},oid="m")])])
    assert not market_state(tmp_path,NOW.timestamp()+5)["markets"]
    assert market_state(tmp_path,NOW.timestamp()+10)["markets"]
def test_settlement_and_kelly(tmp_path):
    results=example(tmp_path)
    b=backtest(tmp_path,results)
    assert b["summary"]["entries"]==1
    assert b["bets"][0]["status"]=="won"
    assert b["summary"]["profit"]==pytest.approx(60)
def test_delay_uses_quote_known_at_entry(tmp_path):
    results=example(tmp_path,changed=True)
    b=backtest(tmp_path,results,delay=15)
    assert b["bets"][0]["entry_ts"]==NOW.timestamp()+15
    assert b["bets"][0]["odds"]==2.3
def test_unknown_depth_filter_and_short_interval(tmp_path):
    results=example(tmp_path)
    assert backtest(tmp_path,results,min_depth=10)["summary"]["entries"]==0
    assert backtest(tmp_path,results,delay=50)["summary"]["entries"]==0

def test_archive_materializes_intervals_and_settlement_separately(tmp_path):
    results=example(tmp_path,changed=True)
    a=build_archive(tmp_path,results)
    assert a["sequence"]==5
    assert a["recorded_through"]==NOW.timestamp()+40
    b=a["bets"][0]
    assert b["settlement"]["status"]=="won"
    assert [(p["from"]-NOW.timestamp(),p["to"]-NOW.timestamp()) for p in b["path"]]==[(0,10),(10,40)]
    assert [p["odds"] for p in b["path"]]==[2.2,2.3]
    assert build_archive(tmp_path,{})["bets"][0]["path"]==b["path"]

@pytest.mark.parametrize("boundary",["run","run_stop","gap"])
def test_archive_breaks_intervals_at_outages(tmp_path,boundary):
    example(tmp_path)
    p=next(tmp_path.glob("*/*.jsonl"))
    existing=list(frames(tmp_path))
    batches=[(0,existing[0]["records"]),(10,[record("cycle",{})])]
    if boundary=="gap":batches.append((100,[record("cycle",{})]))
    else:batches.extend([(20,[record(boundary,{})]),(25,[record("cycle",{})])])
    p.unlink();p.parent.rmdir();journal(tmp_path,batches)
    intervals=build_archive(tmp_path,{})["bets"][0]["path"]
    assert intervals[0]["to"]==NOW.timestamp()+(10 if boundary=="gap" else 20)

def test_archive_preserves_contemporaneous_kickoff(tmp_path):
    example(tmp_path)
    p=next(tmp_path.glob("*/*.jsonl"))
    batches=[(int(timestamp_offset),frame["records"]) for timestamp_offset,frame in zip((0,10,20,30,40),frames(tmp_path))]
    fixture={**batches[0][1][0]["data"],"start":iso(14400)}
    batches[1][1].append(record("fixture",fixture,seconds=10,oid="f"))
    p.unlink();p.parent.rmdir();journal(tmp_path,batches)
    a=build_archive(tmp_path,{})
    assert a["fixtures"]["f"]["start"]==iso(14400)
    assert a["bets"][0]["path"][0]["start"]==iso(7200)

def test_atomic_archive_publication(tmp_path):
    target=tmp_path/"research"/"archive.json"
    write_json_atomic(target,{"version":1,"bets":[]})
    assert json.loads(target.read_text())["version"]==1
    with pytest.raises(ValueError):write_json_atomic(target,{"bad":float("nan")})
    assert json.loads(target.read_text())["version"]==1

def test_archive_worker_output_lock(tmp_path):
    target=tmp_path/"archive.json"
    with archive_lock(target):
        with pytest.raises(RuntimeError,match="Another archive worker"):
            with archive_lock(target):pass
    with archive_lock(target):pass

def test_restart_fixture_hour_changes_do_not_duplicate_positions(tmp_path):
    results=example(tmp_path)
    p=next(tmp_path.glob("*/*.jsonl"))
    initial=list(frames(tmp_path))[0]["records"]
    changed_fixture={**initial[0]["data"],"id":"f2","start":iso(10800)}
    changed_row={**initial[2]["data"],"id":"o2","market_id":"m2","start":iso(10800)}
    batches=[(0,initial),(10,[record("cycle",{})]),(20,[record("run",{}),record("fixture",changed_fixture,oid="f2"),record("quote",{"fixture":"f2"},oid="m2"),record("opportunity",changed_row,oid="o2")]),(30,[record("cycle",{})]),(40,[record("opportunity_end",oid="o2")])]
    p.unlink();p.parent.rmdir();journal(tmp_path,batches)
    a=build_archive(tmp_path,results)
    assert len(a["bets"])==1
    b=a["bets"][0]
    assert b["fixture_id"]=="f"
    assert [p["segment"] for p in b["path"]]==[0,1]
    assert [p["start"] for p in b["path"]]==[iso(7200),iso(10800)]
    assert backtest(tmp_path,results)["summary"]["entries"]==1

def test_failed_result_refresh_still_publishes_recorded_intervals(tmp_path,monkeypatch):
    import research.bookviewer_go as research
    example(tmp_path)
    def offline(*args):raise RuntimeError("test ESPN outage")
    monkeypatch.setattr(research,"fetch_results",offline)
    monkeypatch.setattr("research.storage.time.time",lambda:NOW.timestamp()+10000)
    output=tmp_path/"research"/"archive.json"
    monkeypatch.setattr("sys.argv",["bookviewer_go.py","archive","--data",str(tmp_path),"--results",str(tmp_path/"results.json"),"--out",str(output),"--fetch-results","--recorded"])
    research.main()
    archive=json.loads(output.read_text())
    assert archive["version"]==2 and archive["positions"]==1
    chunk=json.loads(gzip.decompress((output.with_suffix(".parts")/archive["partitions"][0]["parts"][0]["file"]).read_bytes()))
    assert chunk["bets"][0]["settlement"]["status"]=="pending"
    assert "test ESPN outage" in archive["results_error"]

@pytest.mark.parametrize("status",["postponed","canceled","cancelled","forfeit"])
def test_archive_void_results_are_not_guessed_as_losses(tmp_path,status):
    results=example(tmp_path)
    results["f"]["status"]=status
    archive=build_archive(tmp_path,results)
    assert archive["bets"][0]["settlement"]["status"]=="void"

"""The archive publisher over the Go archive cache (research/cache.py)."""
import gzip
import json
import subprocess
from pathlib import Path

import pytest
import zstandard

from research import cache
from .test_go_research import NOW, iso, journal, record


def pin_clock(monkeypatch):
    # The test journal is dated NOW (2026-11-07); the publisher stops chasing
    # results 14 days after kickoff, so its clock reads two days after NOW.
    monkeypatch.setattr(cache.time, "time", lambda: NOW.timestamp() + 2 * 86400)

RESULT = {"status": "final", "home": "BOS", "away": "NYK", "home_score": 120, "away_score": 100,
          "periods": {"BOS": [30, 30, 30, 30], "NYK": [25, 25, 25, 25]}, "players": {}}


def write_game(directory, day, name, bets, fixture_id="f"):
    path = Path(directory, "days", day, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    fixture = {"id": fixture_id, "sport": "nba", "team_a": "BOS", "team_b": "NYK", "start": iso(3600)}
    raw = json.dumps({"version": 1, "profile": "p", "day": day, "fixture": fixture, "final": True, "cutoff": 0, "bets": bets})
    path.write_bytes(zstandard.ZstdCompressor().compress(raw.encode()))
    return path


def bet(bid="a", path=None, closing_at=1.0, fixture_id="f"):
    return {"id": bid, "fixture_id": fixture_id, "sport": "nba", "match": "Boston Celtics v New York Knicks",
            "market": "match_winner", "market_id": "mid", "side": 0, "outcome": "Boston Celtics", "venue": "sportsbet",
            "recorded_market_id": "m", "subject": "", "line": None,
            "path": path or [{"from": 0, "to": 10, "segment": 0, "start": iso(3600), "odds": 2.2, "net": 2.2, "fair": .5, "ev": .1}],
            "closing": {"at": closing_at, "fair": .5, "provisional": False, "recorded_market_id": "m", "sources": [], "odds": 2.2, "price_at": 1.0}}


def chunks(output, manifest):
    parts = Path(output).with_suffix(".parts")
    return [b for d in manifest["partitions"] for p in d["parts"]
            for b in json.loads(gzip.decompress((parts / p["file"]).read_bytes()))["bets"]]


def publish(builder, tmp_path, results=None, open_files=None, summary=None):
    """One native publication over tmp_path/c; returns (manifest, summary)."""
    c, out = tmp_path / "c", tmp_path / "archive.json"
    c.mkdir(exist_ok=True)
    results_path = tmp_path / "results.json"
    results_path.write_text(json.dumps(results or {}))
    if open_files is not None:
        (c / "open.json.zst").write_bytes(zstandard.ZstdCompressor().compress(json.dumps(open_files).encode()))
    pub = cache.publish_settled(builder, c, out, results_path, tmp_path / "settlements.json", tmp_path / "state.json",
                                profile="p", floor=0.0, summary=summary or {"seq": 9, "at": 123.0})
    return json.loads(out.read_text()), pub


def test_publish_settles_reuses_unchanged_games_and_states_the_floor(tmp_path, builder):
    c = tmp_path / "c"
    write_game(c, "2026-11-07", "f.1.json.zst", [bet()])
    write_game(c, "2026-11-06", "g.1.json.zst", [bet("b", fixture_id="g")], fixture_id="g")
    manifest, pub = publish(builder, tmp_path)
    assert manifest["ev_floor"] == 0.0 and manifest["positions"] == 2 and set(pub["fixtures"]) == {"f", "g"}
    assert [d["day"] for d in manifest["partitions"]] == ["2026-11-07", "2026-11-06"]
    assert manifest["limitations"] == cache.LIMITATIONS and manifest["sequence"] == 9
    assert {b["settlement"]["status"] for b in chunks(tmp_path / "archive.json", manifest)} == {"pending"}
    # Nothing changed: no game is rebuilt.
    again, pub = publish(builder, tmp_path)
    assert again["partitions"] == manifest["partitions"] and pub["rebuilt"] == 0 and pub["fixtures"] == {}
    # A result for one game rebuilds only that game, settled.
    settled, pub = publish(builder, tmp_path, results={"f": RESULT})
    assert set(pub["fixtures"]) == {"f"} and pub["missing"] == {}
    statuses = {b["id"]: b["settlement"]["status"] for b in chunks(tmp_path / "archive.json", settled)}
    assert statuses == {"a": "won", "b": "pending"}
    assert settled["partitions"][1] == manifest["partitions"][1]
    # Settlements are cached: the next pass rebuilds nothing.
    _, pub = publish(builder, tmp_path, results={"f": RESULT})
    assert pub["rebuilt"] == 0 and pub["missing"] == {}
    # A changed result re-settles that game.
    lost = {**RESULT, "home_score": 90, "periods": {"BOS": [20, 20, 25, 25], "NYK": [25, 25, 25, 25]}}
    changed, pub = publish(builder, tmp_path, results={"f": lost})
    assert {b["id"]: b["settlement"]["status"] for b in chunks(tmp_path / "archive.json", changed)} == {"a": "lost", "b": "pending"}


def test_postponed_game_files_merge_by_position(tmp_path, builder):
    c = tmp_path / "c"
    first = bet(path=[{"from": 0, "to": 10, "segment": 0, "start": iso(3600), "odds": 2.2, "net": 2.2, "fair": .5, "ev": .1}], closing_at=1.0)
    later = bet(path=[{"from": 50, "to": 60, "segment": 1, "start": iso(90000), "odds": 2.3, "net": 2.3, "fair": .5, "ev": .15}], closing_at=5.0)
    write_game(c, "2026-11-07", "f.1.json.zst", [first])
    write_game(c, "2026-11-07", "f.900.json.zst", [later])
    manifest, _ = publish(builder, tmp_path)
    [merged] = chunks(tmp_path / "archive.json", manifest)
    assert [p["from"] for p in merged["path"]] == [0, 50] and merged["closing"]["at"] == 5.0


def test_open_games_publish_and_change_with_each_build(tmp_path, builder):
    open_files = [{"version": 1, "profile": "p", "day": "2026-11-08", "fixture": {"id": "h", "start": iso(99999)},
                   "final": False, "cutoff": 5, "bets": [bet("o", fixture_id="h")]}]
    manifest, _ = publish(builder, tmp_path, open_files=open_files)
    assert [d["day"] for d in manifest["partitions"]] == ["2026-11-08"] and manifest["positions"] == 1
    # Only the cutoff moved: the game keeps its parts.
    open_files[0]["cutoff"] = 9
    same, pub = publish(builder, tmp_path, open_files=open_files)
    assert same["partitions"] == manifest["partitions"] and pub["rebuilt"] == 0
    open_files[0]["bets"][0]["path"][0]["to"] = 20
    moved, pub = publish(builder, tmp_path, open_files=open_files)
    assert moved["partitions"] != manifest["partitions"] and pub["rebuilt"] == 1


def test_long_positions_split_into_pieces(tmp_path, builder):
    c = tmp_path / "c"
    path = [{"from": i, "to": i + 1, "segment": 0, "start": iso(3600), "odds": 2.2, "net": 2.2, "fair": .5, "ev": .1}
            for i in range(2500)]
    write_game(c, "2026-11-07", "f.1.json.zst", [bet(path=path), bet("b")])
    manifest, _ = publish(builder, tmp_path)
    pieces = chunks(tmp_path / "archive.json", manifest)
    assert [(p["id"], len(p["path"])) for p in pieces] == [("a", 1000), ("a", 1000), ("a", 500), ("b", 1)]
    assert manifest["positions"] == 2


def test_profile_tracks_model_source_and_floor():
    assert cache.profile_id(0.0) == cache.profile_id(0.0)
    assert cache.profile_id(0.0) != cache.profile_id(0.03)


@pytest.fixture
def builder():
    import os
    path = Path(os.environ.get("BOOKVIEWER_TEST_BUILDER") or Path(__file__).resolve().parents[1] / "backend" / "bin" / "research-managed.exe")
    if not path.exists() or "build" not in subprocess.run([str(path), "build", "-h"], capture_output=True, text=True).stderr \
            or "init required" in subprocess.run([str(path), "publish"], input="{}", capture_output=True, text=True).stderr:
        pytest.skip("Build backend/cmd/research (with the build + publish commands) to backend/bin/research-managed.exe")
    return path


def test_watch_once_builds_publishes_and_never_touches_an_index(tmp_path, builder, monkeypatch):
    fixture = {"id": "f", "sport": "nba", "team_a": "BOS", "team_b": "NYK", "name_a": "Boston Celtics", "name_b": "New York Knicks", "start": iso(3600)}
    def quote(venue, odds, seconds=0):
        return {**record("quote", {"fixture": "f", "market": "match_winner", "ev_eligible": True, "observed": iso(seconds),
                                   "legs": [{"label": "Boston Celtics", "odds": odds[0]}, {"label": "New York Knicks", "odds": odds[1]}]},
                         seconds=seconds, oid="m"), "venue": venue}
    journal(tmp_path, [(0, [record("fixture", fixture, oid="f"), quote("pinnacle", [2, 2]), quote("sportsbet", [2.2, 1.9])]),
                       (30, [record("cycle", {}, seconds=30)]), (3600 + 6 * 3600 + 60, [record("cycle", {}, seconds=3600 + 6 * 3600 + 60)])])
    monkeypatch.setattr("research.bookviewer_go.fetch_results", lambda directory, output, fixtures: {"f": RESULT})
    pin_clock(monkeypatch)
    out, results = tmp_path / "research" / "archive.json", tmp_path / "research" / "results.json"
    cache.watch(tmp_path, out, results, builder, floor=0.0, once=True)
    manifest = json.loads(out.read_text())
    assert manifest["ev_floor"] == 0.0 and manifest["positions"] == 1
    [b] = chunks(out, manifest)
    assert b["venue"] == "sportsbet" and b["side"] == 0 and b["settlement"]["status"] == "won"
    assert json.loads(results.read_text()) == {"f": RESULT}
    assert not list(tmp_path.rglob("*.sqlite3"))


def test_a_declared_predecessor_is_adopted_not_rebuilt(tmp_path, builder, monkeypatch):
    fixture = {"id": "f", "sport": "nba", "team_a": "BOS", "team_b": "NYK", "name_a": "Boston Celtics", "name_b": "New York Knicks", "start": iso(3600)}
    journal(tmp_path, [(0, [record("fixture", fixture, oid="f")]), (30, [record("cycle", {}, seconds=30)])])
    root = tmp_path / "research" / "cache"
    old, new = "p-" + "a" * 16, "p-" + "b" * 16
    first = cache.ResidentBuilder(builder, tmp_path, root / old, old, 0.0, 60)
    assert first.step()["seq"] == 2
    first.close()
    monkeypatch.setattr(cache, "COMPATIBLE_PREDECESSORS", {old: new})
    # Only the exact declared successor adopts.
    assert cache.adopt_predecessor(builder, root, "p-" + "c" * 16) is None and (root / old).exists()
    assert cache.adopt_predecessor(builder, root, new) == old
    # One builder (state.json.zst) or a sharded build (shards.json.zst, 2026-11-21).
    assert not (root / old).exists() and any((root / new / f).exists() for f in ("state.json.zst", "shards.json.zst"))
    resident = cache.ResidentBuilder(builder, tmp_path, root / new, new, 0.0, 60)
    s = resident.step()
    assert s["seq"] == 2 and s["frames"] == 0  # continued, not rebuilt
    resident.close()


def test_resident_builder_restarts_after_dying(tmp_path, builder):
    journal(tmp_path, [(0, [record("cycle", {})])])
    resident = cache.ResidentBuilder(builder, tmp_path, tmp_path / "c", "p-" + "a" * 16, 0.0, 60)
    assert resident.step()["seq"] == 1
    resident.process.kill()
    resident.process.wait()
    assert resident.step()["seq"] == 1  # a fresh builder from the checkpoint
    resident.close()


def test_a_new_profile_stages_until_caught_up_then_replaces_the_served_archive(tmp_path, builder, monkeypatch):
    # 2026-11-20: a fair.go edit made a new profile, which deleted the old
    # cache and overwrote the live archive at once -- the page was empty for
    # the whole ~40 h replay. The served archive must stay until the new one
    # has caught up.
    fixture = {"id": "f", "sport": "nba", "team_a": "BOS", "team_b": "NYK", "name_a": "Boston Celtics", "name_b": "New York Knicks", "start": iso(3600)}
    def quote(venue, odds):
        return {**record("quote", {"fixture": "f", "market": "match_winner", "ev_eligible": True, "observed": iso(0),
                                   "legs": [{"label": "Boston Celtics", "odds": odds[0]}, {"label": "New York Knicks", "odds": odds[1]}]},
                         oid="m"), "venue": venue}
    journal(tmp_path, [(0, [record("fixture", fixture, oid="f"), quote("pinnacle", [2, 2]), quote("sportsbet", [2.2, 1.9])]),
                       (30, [record("cycle", {}, seconds=30)]), (3600 + 6 * 3600 + 60, [record("cycle", {}, seconds=3600 + 6 * 3600 + 60)])])
    monkeypatch.setattr("research.bookviewer_go.fetch_results", lambda directory, output, fixtures: {"f": RESULT})
    pin_clock(monkeypatch)
    research = tmp_path / "research"
    out, results, root = research / "archive.json", research / "results.json", research / "cache"
    old, new = "p-" + "a" * 16, "p-" + "b" * 16
    monkeypatch.setattr(cache, "profile_id", lambda floor: old)
    cache.watch(tmp_path, out, results, builder, floor=0.0, once=True)
    served = json.loads(out.read_text())
    assert served["profile"] == old and served["positions"] == 1

    # The source moving on changes nothing until a rebuild is asked for
    # (pinned model, 2026-11-22): same profile, its frozen builder, and the
    # status says the archive is behind.
    monkeypatch.setattr(cache, "profile_id", lambda floor: new)
    cache.watch(tmp_path, out, results, builder, floor=0.0, once=True)
    assert json.loads(out.read_text())["profile"] == old and not (root / new).exists()
    assert not (research / "staging").exists()
    status = json.loads((research / "build_status.json").read_text())
    assert status["profile"] == old and status["model_behind"] and status["model_current"] == new
    assert cache.read_model(tmp_path)["builder"].endswith(old + builder.suffix)
    served = json.loads(out.read_text())

    # A rebuild requested, not yet caught up: publishes to staging only.
    cache.request_rebuild(tmp_path)
    real_step = cache.ResidentBuilder.step
    monkeypatch.setattr(cache.ResidentBuilder, "step", lambda self: {**real_step(self), "caught_up": False})
    cache.watch(tmp_path, out, results, builder, floor=0.0, once=True)
    assert json.loads(out.read_text()) == served
    assert (root / old).exists() and (root / new).exists()
    staged = json.loads((research / "staging" / "archive.json").read_text())
    assert staged["profile"] == new
    status = json.loads((research / "build_status.json").read_text())
    assert status["staging"] and status["serving"] == old and status["profile"] == new and not status["caught_up"]
    assert not status["model_behind"] and not cache.rebuild_request_path(tmp_path).exists()
    assert (research / "builders" / (old + builder.suffix)).exists() and (research / "builders" / (new + builder.suffix)).exists()
    # A restart while staging keeps the served profile's cache.
    cache.watch(tmp_path, out, results, builder, floor=0.0, once=True)
    assert json.loads(out.read_text())["profile"] == old and (root / old).exists()

    # Caught up: promoted, staging and the old cache gone.
    monkeypatch.setattr(cache.ResidentBuilder, "step", real_step)
    cache.watch(tmp_path, out, results, builder, floor=0.0, once=True)
    live = json.loads(out.read_text())
    assert live["profile"] == new and live["positions"] == 1
    [b] = chunks(out, live)
    assert b["venue"] == "sportsbet" and b["settlement"]["status"] == "won"
    assert not (research / "staging").exists() and not (root / old).exists() and (root / new).exists()
    assert not (research / "builders" / (old + builder.suffix)).exists()
    status = json.loads((research / "build_status.json").read_text())
    assert not status["staging"] and status["serving"] == new and status["caught_up"]
    assert json.loads((research / "publish_state.json").read_text())["profile"] == new


def test_journal_head_is_the_newest_segment(tmp_path):
    for day, names in {"2026-11-11": ["00000000000000000001.jsonl.zst"],
                       "2026-11-12": ["00000000000000000500.jsonl.zst", "00000000000000000900.jsonl", "00000000000000000950.jsonl.zst.tmp"]}.items():
        (tmp_path / day).mkdir()
        for n in names:
            (tmp_path / day / n).write_text("")
    (tmp_path / "research").mkdir()
    assert cache.journal_head(tmp_path) == 950


def test_a_pinned_model_without_its_builder_refuses_rather_than_rebuilding(tmp_path, builder):
    cache.pin(tmp_path, "p-" + "a" * 16, 0.0, builder)
    Path(cache.read_model(tmp_path)["builder"]).unlink()
    with pytest.raises(RuntimeError, match="frozen builder"):
        cache.pinned_model(tmp_path, 0.0, builder)
    # An explicit rebuild request re-pins the current source.
    cache.request_rebuild(tmp_path)
    model = cache.pinned_model(tmp_path, 0.0, builder)
    assert model["profile"] == cache.profile_id(0.0) and Path(model["builder"]).is_file()
    assert not cache.rebuild_request_path(tmp_path).exists()

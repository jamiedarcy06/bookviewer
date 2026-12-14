"""Operational failure handling without network requests or live processes."""
import gzip
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from research.bookviewer_go import frames
from research.segments import compact, paths
from research.storage import ResearchStore
from scripts.go_operations import Alerts, Child, disk_failures, health_failures, parse_sports
from .test_go_research_storage import append


def test_sports_configuration_validation():
    import argparse
    assert parse_sports(' NFL, nba, NFL ') == 'nfl,nba'
    assert parse_sports('nba,nfl,ncaab,ncaaf') == 'nba,nfl,ncaab,ncaaf'
    for value in ('', 'nba,', 'nba,mlb'):
        with pytest.raises(argparse.ArgumentTypeError):
            parse_sports(value)


def test_disabled_bestbook_is_not_a_feed_incident():
    h = {'recording': {'last_commit': '2026-11-09T00:00:00Z'},
         'snapshot_at': '2026-11-09T00:00:00Z',
         'feeds': [{'venue': 'bestbook', 'sport': 'nba', 'disabled': True}],
         'bestbook_stream': {'enabled': False, 'games': 2, 'streams': 0}}
    from datetime import datetime
    now = datetime.fromisoformat('2026-11-09T00:00:01+00:00').timestamp()
    assert health_failures(h, now, ['bestbook'], ['nba']) == {}


def segment(root, seq):
    directory = root / '2026-11-01'
    directory.mkdir(exist_ok=True)
    path = directory / f'{seq:020d}.jsonl'
    append(path, seq, seq, [{'kind': 'cycle', 'at': '2026-11-01T00:00:00Z', 'data': {}}])
    os.utime(path, (1, 1))
    return path


def test_compression_preserves_history_cursors_and_fresh_rebuild(tmp_path):
    first = segment(tmp_path, 1)
    second = segment(tmp_path, 2)
    latest = segment(tmp_path, 3)
    before = list(frames(tmp_path))
    with ResearchStore(tmp_path) as store:
        assert store.ingest() == 3
        assert compact(tmp_path, now=100000)['segments'] == 2
        assert not first.exists() and not second.exists()
        assert latest.exists()  # never compress newest, even when old
        assert list(frames(tmp_path)) == before
        assert store.ingest() == 0
        fourth = segment(tmp_path, 4)
        assert store.ingest() == 1
    with ResearchStore(tmp_path, tmp_path/'fresh.sqlite3') as fresh:
        assert fresh.ingest() == 4
    assert [f['seq'] for f in frames(tmp_path)] == [1, 2, 3, 4]


def test_compression_has_no_eight_segment_ceiling_and_needs_no_index_lock(tmp_path):
    from research.bookviewer_go import archive_lock
    for i in range(1, 14):
        segment(tmp_path, i)
    with archive_lock(str(tmp_path/'research/index.sqlite3')+'.writer'):
        result = compact(tmp_path, now=100000)
    assert result['segments'] == 12
    assert len(list(frames(tmp_path))) == 13


def test_research_stop_requests_a_durable_drain(tmp_path):
    child = Child('research', [], tmp_path)
    class Process:
        def poll(self): return None
        def wait(self, timeout):
            assert timeout == 120
            assert (tmp_path/'research.stop.request').read_text() == 'stop\n'
    child.process = Process()
    child.stop(tmp_path)
    assert child.process is None


def test_ingest_survives_compression_after_directory_listing(tmp_path, monkeypatch):
    first = segment(tmp_path, 1)
    segment(tmp_path, 2)
    real_paths = paths
    def race(root):
        listed = real_paths(root)
        with monkeypatch.context() as context:
            context.setattr('research.segments.paths', real_paths)
            compact(root, now=100000)
        return listed
    monkeypatch.setattr('research.segments.paths', race)
    with ResearchStore(tmp_path) as store:
        assert store.ingest() == 2
        assert not first.exists()
        assert store.ingest() == 0


def test_failed_compression_never_removes_original(tmp_path, monkeypatch):
    first = segment(tmp_path, 1)
    segment(tmp_path, 2)
    original = first.read_bytes()
    def fail(*args):
        raise OSError('disk full')
    monkeypatch.setattr('research.segments.os.replace', fail)
    with pytest.raises(OSError, match='disk full'):
        compact(tmp_path, now=100000)
    assert first.read_bytes() == original
    assert len(list(frames(tmp_path))) == 2


def test_crash_after_gzip_publication_does_not_duplicate_frames(tmp_path):
    first = segment(tmp_path, 1)
    segment(tmp_path, 2)
    with gzip.open(str(first)+'.gz', 'wb') as stream:
        stream.write(first.read_bytes())
    assert len(paths(tmp_path)) == 2
    assert [f['seq'] for f in frames(tmp_path)] == [1, 2]
    compact(tmp_path, now=100000)
    assert [f['seq'] for f in frames(tmp_path)] == [1, 2]


def test_alerts_debounce_repeat_recover_and_retry_delivery():
    messages = []
    alerts = Alerts(lambda title, message: messages.append((title, message)) or True)
    alerts.check({'disk': 'low'}, 0)
    alerts.check({'disk': 'low'}, 299)
    assert messages == []
    alerts.check({'disk': 'low'}, 300)
    alerts.check({'disk': 'low'}, 301)
    assert len(messages) == 1
    alerts.check({'disk': 'low'}, 3900)
    assert len(messages) == 2
    alerts.check({}, 3901)
    assert 'recovered' in messages[-1][0]
    assert not alerts.incidents
    failed = Alerts(lambda *args: False, persistence=0)
    failed.check({'recording': 'error'}, 0)
    assert failed.incidents['recording'][1] is None


def test_health_requires_commit_progress_and_expected_feed_coverage():
    stamp = '2026-11-07T00:00:00Z'
    from scripts.go_operations import epoch
    now = epoch(stamp)
    h = {'snapshot_at': stamp, 'recording': {'last_commit': stamp},
         'feeds': [{'venue': 'test', 'sport': 'nba', 'last_success': stamp}],
         'bestbook_stream': {'games': 2, 'streams': 1, 'last_message': stamp}}
    assert not health_failures(h, now, ['test'], ['nba'])
    assert 'feed test/nfl' in health_failures(h, now, ['test'], ['nba', 'nfl'])
    assert 'recording' in health_failures(h, now+121, ['test'], ['nba'])
    h['recording']['last_error'] = 'disk full'
    assert health_failures(h, now, ['test'], ['nba'])['recording'] == 'disk full'


def test_unset_go_times_are_unhealthy_without_crashing_windows_monitor():
    h = {'snapshot_at': '0001-01-01T00:00:00Z',
         'recording': {'last_commit': '0001-01-01T00:00:00Z'},
         'feeds': [{'venue': 'test', 'sport': 'nba', 'last_success': '0001-01-01T00:00:00Z'}]}
    failures = health_failures(h, 1_000_000, ['test'], ['nba'])
    assert {'pricing', 'recording', 'feed test/nba'} <= failures.keys()


def test_pto_monitor_checks_stopped_and_raw_topic_coverage():
    from scripts.go_operations import epoch
    stamp = '2026-11-07T00:00:00Z'
    now = epoch(stamp)
    h = {'snapshot_at': stamp, 'recording': {'last_commit': stamp},
         'picktheodds_stream': {'subscriptions': 108, 'ready_subscriptions': 108,
                               'catalog_at': stamp, 'last_message': stamp}}
    assert not health_failures(h, now, [], [])
    h['picktheodds_stream']['stopped'] = True
    assert 'picktheodds_stream' in health_failures(h, now, [], [])
    h['picktheodds_stream']['stopped'] = False
    h['picktheodds_stream']['ready_subscriptions'] = 107
    assert 'picktheodds_stream' in health_failures(h, now+121, [], [])


def test_disk_checks_bytes_and_percentage(monkeypatch, tmp_path):
    monkeypatch.setattr('scripts.go_operations.shutil.disk_usage', lambda _: SimpleNamespace(total=1000, free=40))
    assert disk_failures({'recordings': tmp_path}, 20)
    monkeypatch.setattr('scripts.go_operations.shutil.disk_usage', lambda _: SimpleNamespace(total=1000, free=100))
    assert disk_failures({'recordings': tmp_path}, 200)
    assert not disk_failures({'recordings': tmp_path}, 50)


def test_disk_monitor_failure_is_reported_instead_of_stopping_supervision(monkeypatch, tmp_path):
    def fail(_): raise OSError('volume unavailable')
    monkeypatch.setattr('scripts.go_operations.shutil.disk_usage', fail)
    assert disk_failures({'recordings': tmp_path}, 50) == {'disk recordings': 'volume unavailable'}


def test_crash_backoff_and_graceful_stop(tmp_path, monkeypatch):
    started = []
    class Process:
        pid = 123
        returncode = None
        def poll(self): return self.returncode
        def wait(self, timeout):
            assert (tmp_path/'shutdown.request').exists()
            self.returncode = 0
    def popen(*args, **kwargs):
        p = Process()
        started.append(p)
        return p
    monkeypatch.setattr('scripts.go_operations.subprocess.Popen', popen)
    child = Child('backend', ['unused'], tmp_path)
    child.tick(100)
    started[-1].returncode = 1
    child.tick(101)
    assert child.process is None
    child.tick(105)
    assert len(started) == 1
    child.tick(106)
    assert len(started) == 2
    child.stop(tmp_path)
    assert child.process is None


def test_compaction_writes_verified_zstd_and_reads_legacy_gzip(tmp_path):
    # Sealed segments become .jsonl.zst; pre-2026-11-11 .jsonl.gz stay readable.
    from research.segments import open_segment
    for i in range(1, 5):
        segment(tmp_path, i)
    before = list(frames(tmp_path))
    legacy = tmp_path/'2026-11-01'/f'{1:020d}.jsonl'
    with gzip.open(str(legacy)+'.gz', 'wb') as stream:
        stream.write(legacy.read_bytes())
    legacy.unlink()
    with ResearchStore(tmp_path) as store:
        assert store.ingest() == 4
        result = compact(tmp_path, now=100000)
        assert result['segments'] == 2 and result['level'] == 19
        names = sorted(p.name for p in (tmp_path/'2026-11-01').iterdir())
        assert names == [f'{1:020d}.jsonl.gz', f'{2:020d}.jsonl.zst', f'{3:020d}.jsonl.zst', f'{4:020d}.jsonl']
        assert list(frames(tmp_path)) == before
        assert store.ingest() == 0
        assert [f['seq'] for f in store.frames_after(0)] == [1, 2, 3, 4]
    with open_segment(tmp_path/'2026-11-01'/f'{2:020d}.jsonl') as stream:  # logical path resolves
        assert stream.read().startswith(b'{"version":1,"seq":2,')
    with ResearchStore(tmp_path, tmp_path/'fresh.sqlite3') as fresh:
        assert fresh.ingest() == 4


def test_compaction_backlog_uses_fast_level_first(tmp_path):
    from research import segments
    for i in range(1, segments.CATCHUP_BACKLOG + 3):
        segment(tmp_path, i)
    assert compact(tmp_path, now=100000, limit=1)['level'] == segments.CATCHUP_LEVEL
    assert len(list(frames(tmp_path))) == segments.CATCHUP_BACKLOG + 2


def test_crash_after_zstd_publication_does_not_duplicate_frames(tmp_path):
    from research.segments import _compressor
    first = segment(tmp_path, 1)
    segment(tmp_path, 2)
    with open(str(first)+'.zst', 'wb') as out, _compressor(3).stream_writer(out, closefd=False) as z:
        z.write(first.read_bytes())
    assert len(paths(tmp_path)) == 2
    assert [f['seq'] for f in frames(tmp_path)] == [1, 2]
    compact(tmp_path, now=100000)
    assert [f['seq'] for f in frames(tmp_path)] == [1, 2]


def test_storage_budget_counts_recent_bytes_index_and_backlog(tmp_path):
    from scripts.go_operations import storage_usage, storage_failures
    day = tmp_path/'2026-11-11'
    day.mkdir()
    for i, name in enumerate(['1.jsonl.zst', '2.jsonl', '3.jsonl', '4.jsonl']):
        (day/name).write_bytes(b'x' * 1000)
    old = day/'1.jsonl.zst'
    os.utime(old, (1, 1))  # written long ago: outside the 24h window
    index = tmp_path/'index.sqlite3'
    index.write_bytes(b'x' * 500)
    Path_ = type(tmp_path)
    Path_(str(index)+'-journal').write_bytes(b'x' * 100)
    usage = storage_usage(tmp_path, index, now=os.path.getmtime(day/'2.jsonl'))
    assert usage == {'journal_24h_bytes': 3000, 'index_bytes': 600, 'raw_backlog': 2}
    assert storage_failures(usage, 3000, 600, max_backlog=2) == {}
    failures = storage_failures(usage, 2999, 599, max_backlog=1)
    assert set(failures) == {'storage growth', 'research index size', 'compression backlog'}


def test_compaction_sweeps_orphaned_temps_but_not_fresh_ones(tmp_path):
    import time as clock
    first = segment(tmp_path, 1)
    segment(tmp_path, 2)
    old = Path(str(first)+'.gz.tmp'); old.write_bytes(b'partial')
    os.utime(old, (clock.time()-3600,)*2)
    fresh = tmp_path/'2026-11-01'/f'{2:020d}.jsonl.zst.tmp'; fresh.write_bytes(b'partial')
    compact(tmp_path, now=100000)
    assert not old.exists() and fresh.exists()
    assert [f['seq'] for f in frames(tmp_path)] == [1, 2]


def test_sleep_window_lifecycle(tmp_path):
    import json as _json
    from scripts import go_operations as ops
    assert ops.sleep_window(tmp_path, 1000) is None
    (tmp_path / ops.SLEEP_FILE).write_text(_json.dumps({'from': 2000, 'until': 5000}))
    assert not ops.asleep(tmp_path, 1000)          # scheduled, not started
    assert ops.asleep(tmp_path, 2000)
    assert ops.asleep(tmp_path, 4999)
    assert not ops.asleep(tmp_path, 5000)          # ended: file removed
    assert not (tmp_path / ops.SLEEP_FILE).exists()

"""Independent supervisor/watchdog for Go collection and Python research.

Use backend/operations.ps1 to build and start. No legacy Flask/SQLite activity.
"""
from __future__ import annotations
import argparse
import ctypes
from datetime import datetime, timedelta, timezone
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from research.bookviewer_go import archive_lock


def epoch(value):
    if not value:
        return 0
    # Go's unset time is year 1, outside Windows timestamp()'s range.
    return (datetime.fromisoformat(value.replace('Z', '+00:00')) - datetime(1970, 1, 1, tzinfo=timezone.utc)).total_seconds()


def load_env():
    path = ROOT / '.env'
    if path.exists():
        for line in path.read_text(encoding='utf-8-sig').splitlines():
            key, sep, value = line.partition('=')
            if sep and not key.lstrip().startswith('#'):
                os.environ.setdefault(key.strip(), value.strip().strip('\"\''))


def publish(title, message):
    topic = os.environ.get('NTFY_TOPIC')
    if not topic:
        return True  # Local logging remains enabled.
    try:
        payload = json.dumps({'topic': topic, 'title': title, 'message': message}).encode()
        request = Request(os.environ.get('NTFY_SERVER', 'https://ntfy.sh').rstrip('/'),
                          data=payload, headers={'Content-Type': 'application/json'})
        with urlopen(request, timeout=10) as response:
            response.read(1024)
        return True
    except Exception:
        logging.exception('Alert delivery failed; retrying on next check')
        return False


class Alerts:
    def __init__(self, send=publish, persistence=300, repeat=3600):
        self.send, self.persistence, self.repeat = send, persistence, repeat
        self.incidents = {}

    def check(self, failures, now):
        for key in list(self.incidents):
            if key not in failures:
                first, sent = self.incidents[key]
                if sent is not None:
                    logging.warning('Recovered: %s', key)
                    if not self.send('Bookviewer Go recovered', key):
                        continue
                del self.incidents[key]
        for key, message in failures.items():
            first, sent = self.incidents.setdefault(key, (now, None))
            if now - first >= self.persistence and (sent is None or now - sent >= self.repeat):
                logging.error('%s: %s', key, message)
                if self.send('Bookviewer Go: ' + key, message):
                    self.incidents[key] = (first, now)


# Feeds kept out of the per-feed incident alerts. 4codds (a delayed fair-value
# screen, never bettable) has Cloudflare-banned this IP since 2026-11-18; each
# time its 30min->4h backoff pause expired the feed's error cleared for a moment,
# so it pushed "failed"/"recovered" for nba AND nfl all day plus hourly repeats
# (user: stop them -- but do say when it comes back). QuietWatch sends just the
# real transitions instead, one push per venue each way.
QUIET_VENUES = {'fourcodds'}


class QuietWatch:
    """One push when a quiet venue really comes back (a successful sweep newer
    than its outage -- a pause expiring is not one) and one when it goes down
    and stays down `persistence` seconds. No repeats, no per-sport duplicates.
    A supervisor restart while it's down stays silent until it's back."""

    def __init__(self, send=publish, persistence=300, fresh=900):
        self.send, self.persistence, self.fresh = send, persistence, fresh
        self.state = {}       # venue -> 'up' | 'down'
        self.down_since = {}  # venue -> first down observation not yet announced

    def check(self, h, now, venues, sports):
        feeds = {(f['venue'], f['sport']): f for f in h.get('feeds', [])}
        for venue in venues:
            if venue not in QUIET_VENUES:
                continue
            fs = [feeds[(venue, s)] for s in sports if (venue, s) in feeds and not feeds[(venue, s)].get('disabled')]
            if not fs:
                continue
            fresh = [now - epoch(f.get('last_success')) <= self.fresh for f in fs]
            errored = [bool(f.get('error')) for f in fs]
            if any(fresh) and not any(errored):
                observed = 'up'
            elif not any(fresh):
                observed = 'down'
            else:
                continue  # mixed: keep the current state
            prev = self.state.get(venue)
            if observed == 'up':
                self.down_since.pop(venue, None)
                if prev == 'down':
                    logging.warning('Quiet venue back: %s', venue)
                    if not self.send(f'{venue} is back', f'{venue} is fetching again'):
                        continue
                self.state[venue] = 'up'
            elif prev is None:
                self.state[venue] = 'down'  # already down at startup: say nothing until it's back
            elif prev == 'up':
                first = self.down_since.setdefault(venue, now)
                if now - first >= self.persistence:
                    error = next((f.get('error') for f in fs if f.get('error')), None) or 'no successful sweep for 15 minutes'
                    logging.error('Quiet venue down: %s: %s', venue, error)
                    if self.send(f'{venue} is down', f'{error} (one alert; next push when it is back)'):
                        self.state[venue] = 'down'
                        self.down_since.pop(venue, None)


def health_failures(h, now, venues, sports):
    failures = {}
    recording = h.get('recording', {})
    if h.get('recording_error') or recording.get('last_error'):
        failures['recording'] = str(h.get('recording_error') or recording['last_error'])
    elif now - epoch(recording.get('last_commit')) > 120:
        failures['recording'] = 'No durable recording commit for more than 2 minutes'
    if now - epoch(h.get('snapshot_at')) > 120:
        failures['pricing'] = 'Pricing snapshot has not advanced for more than 2 minutes'
    feeds = {(f['venue'], f['sport']): f for f in h.get('feeds', [])}
    for venue in venues:
        if venue in QUIET_VENUES:
            continue
        for sport in sports:
            f = feeds.get((venue, sport), {})
            if f.get('disabled'):
                continue
            if f.get('error') or now - epoch(f.get('last_success')) > 900:
                failures[f'feed {venue}/{sport}'] = f.get('error') or 'No successful sweep for 15 minutes'
    for name in ('polymarket_stream', 'fourcasters_stream', 'bestbook_stream'):
        stream = h.get(name)
        if not stream:
            continue
        if stream.get('enabled') is False:
            continue
        if name == 'polymarket_stream':
            if stream.get('wanted', 0) and (stream.get('uncovered', 0) or stream.get('connected', 0) < stream.get('shards', 0)
                                            or stream.get('booked', 0) < 0.95 * stream.get('subscribed', 0)):
                failures[name] = f"Depth stream coverage: {stream}"
        elif stream.get('games', 0) and ((not stream.get('streams') if name == 'bestbook_stream' else not stream.get('connected')) or now - epoch(stream.get('last_message')) > 900):
            failures[name] = 'Stream disconnected or no messages for 15 minutes'
    if h.get('picktheodds_error'):
        failures['picktheodds_stream'] = h['picktheodds_error']
    pto = h.get('picktheodds_stream')
    if pto:
        if pto.get('stopped') or pto.get('error'):
            failures['picktheodds_stream'] = pto.get('error') or 'PTO feed stopped'
        elif pto.get('subscriptions') and (now - epoch(pto.get('last_message')) > 120 or
                pto.get('ready_subscriptions', 0) < pto['subscriptions'] and now - epoch(pto.get('catalog_at')) > 120):
            failures['picktheodds_stream'] = 'PTO raw subscription coverage incomplete or heartbeat stale'
    return failures


def disk_failures(paths, minimum):
    failures = {}
    for name, path in paths.items():
        try:
            usage = shutil.disk_usage(path)
        except OSError as exc:
            failures['disk ' + name] = str(exc)
            continue
        if usage.free < minimum or usage.free / usage.total < .05:
            failures['disk ' + name] = f'{path}: {usage.free / 2**30:.1f} GiB free ({usage.free / usage.total:.1%})'
    return failures


def storage_usage(data, index, now):
    """Bytes the journal recorded in the last 24h (segment files last written
    then, at their on-disk, i.e. compressed, size), the research index's size,
    and how many sealed segments still wait uncompressed. Only the last three
    day directories are listed, so the check stays cheap as history grows."""
    days = sorted(p for p in Path(data).glob('[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]') if p.is_dir())[-3:]
    day_bytes, raw = 0, []
    for day in days:
        for path in day.iterdir():
            if not path.name.endswith(('.jsonl', '.jsonl.zst', '.jsonl.gz')):
                continue
            try:
                stat = path.stat()
            except FileNotFoundError:
                continue  # compressed meanwhile
            if now - stat.st_mtime <= 86400:
                day_bytes += stat.st_size
            if path.name.endswith('.jsonl'):
                raw.append(path.name)
    index_bytes = 0
    for suffix in ('', '-journal', '-wal'):
        try:
            index_bytes += Path(str(index) + suffix).stat().st_size
        except FileNotFoundError:
            pass
    # The newest raw segment is the active one, never compressed.
    return {'journal_24h_bytes': day_bytes, 'index_bytes': index_bytes, 'raw_backlog': max(0, len(raw) - 1)}


def storage_failures(usage, max_day_bytes, max_index_bytes, max_backlog=20):
    """The recording storage budget (docs/recording_storage_plan.txt): growth
    over budget, an index outgrowing its cap (v1 reached 149GB unnoticed,
    2026-11-11) or a compressor falling behind are incidents."""
    failures = {}
    if usage['journal_24h_bytes'] > max_day_bytes:
        failures['storage growth'] = (f"Recorded {usage['journal_24h_bytes']/2**30:.1f} GiB in 24h, "
                                      f"over the {max_day_bytes/2**30:.1f} GiB/day budget")
    if usage['index_bytes'] > max_index_bytes:
        failures['research index size'] = (f"Research index is {usage['index_bytes']/2**30:.1f} GiB, "
                                           f"over the {max_index_bytes/2**30:.1f} GiB cap")
    if usage['raw_backlog'] > max_backlog:
        failures['compression backlog'] = f"{usage['raw_backlog']} sealed segments are still uncompressed"
    return failures


class Child:
    def __init__(self, name, command, directory):
        self.name, self.command, self.directory = name, command, directory
        self.process = None
        self.next_start = self.started = 0
        self.failures = 0
        self.restarts = []

    def tick(self, now):
        if self.process is not None and self.process.poll() is not None:
            logging.error('%s exited: %s', self.name, self.process.returncode)
            self.failures = self.failures + 1 if now - self.started < 300 else 1
            self.next_start = now + min(120, 5 * 2 ** min(self.failures - 1, 5))
            self.process = None
        if self.process is None and now >= self.next_start:
            if self.name == 'research':
                (self.directory / 'research.stop.request').unlink(missing_ok=True)
            # Rotate console output between runs, bounded even in a crash loop.
            log = self.directory / (self.name + '.log')
            if log.exists() and log.stat().st_size > 8 * 1024 * 1024:
                os.replace(log, log.with_suffix('.previous.log'))
            try:
                with log.open('ab') as output:
                    self.process = subprocess.Popen(self.command, cwd=ROOT, stdout=output,
                                                    stderr=subprocess.STDOUT,
                                                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            except OSError:
                logging.exception('Could not start %s', self.name)
                self.next_start = now + 120
                self.restarts.append(now)
                return
            self.started = now
            self.restarts.append(now)
            logging.info('Started %s PID %s', self.name, self.process.pid)
        self.restarts = [t for t in self.restarts if now - t < 3600]

    def stop(self, data, drain=360):
        p = self.process
        if p is None or p.poll() is not None:
            self.process = None
            return
        if self.name == 'backend':
            (data / 'shutdown.request').write_text('stop\n')
            try:
                p.wait(timeout=drain)
            except subprocess.TimeoutExpired:
                logging.error('Backend drain exceeded %ss; forcing exit, pending frames may be lost', drain)
                p.kill()
                p.wait(timeout=15)
        elif self.name == 'research':
            # Let Python commit its bounded stage and close the persistent Go
            # helper before replacing its executable on Windows.
            (self.directory / 'research.stop.request').write_text('stop\n')
            try:
                p.wait(timeout=120)
            except subprocess.TimeoutExpired:
                logging.error('Research drain exceeded 120s; retaining last durable checkpoint')
                p.terminate()
                p.wait(timeout=30)
        else:
            # Research transactions/atomic publication survive forced exit.
            p.terminate()
            p.wait(timeout=30)
        self.process = None


# Sleep (2026-12-06, user's call: "schedule turning bookviewer off for a number
# of hours; it should do nothing but get CLV for lines we care about"). The
# `sleep` action writes operations/sleep.json ({"from", "until"} epochs); while
# now is inside it the backend runs with -clv-only (feeds/gate.go: only the
# games of open bet-log/mock bets are collected) and the public gateway is
# stopped. Entering or leaving the window restarts only the backend; the file
# is deleted once it ends. `wake` deletes it early.
SLEEP_FILE = 'sleep.json'
# Feed/stream coverage alerts mean nothing while asleep (most feeds list no
# game at all); server, recording and process failures still alert.
SLEEP_QUIET_PREFIXES = ('feed ', 'polymarket_stream', 'fourcasters_stream', 'bestbook_stream', 'picktheodds_stream')


def sleep_window(operations, now):
    """(from, until) of the scheduled sleep, or None. An ended one is removed."""
    path = operations / SLEEP_FILE
    try:
        w = json.loads(path.read_text())
        start, until = float(w['from']), float(w['until'])
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError):
        logging.exception('Unreadable %s; ignoring it', path)
        return None
    if now >= until:
        path.unlink(missing_ok=True)
        logging.info('Sleep window ended')
        return None
    return start, until


def asleep(operations, now):
    w = sleep_window(operations, now)
    return w is not None and w[0] <= now < w[1]


def supervise(args):
    data = Path(args.data).resolve()
    operations = data / 'operations'
    operations.mkdir(parents=True, exist_ok=True)
    load_env()
    with archive_lock(operations / 'supervisor.owner'):
        logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s',
                            handlers=[RotatingFileHandler(operations / 'operations.log', maxBytes=8*1024*1024, backupCount=3)])
        # Refuse to attach/restart an unrelated existing listener.
        from urllib.parse import urlparse
        address = urlparse(args.url)
        try:
            connection = socket.create_connection((address.hostname, address.port), timeout=5)
        except OSError:
            pass
        else:
            connection.close()
            raise RuntimeError('A backend is already listening; stop it gracefully before starting supervision')
        with archive_lock(data / 'writer.lock'):
            pass
        with archive_lock(data / 'research/archive.json'):
            pass
        backend_command = [args.binary, '-live', '-data', str(data), '-addr', args.url.split('://', 1)[1],
                           '-venues', args.venues, '-sports', args.sports]
        backend = Child('backend', backend_command, operations)
        research = Child('research', [sys.executable, '-u', str(ROOT/'research/bookviewer_go.py'), 'archive',
                                      '--data', str(data), '--out', str(data/'research/archive.json'),
                                      '--results', str(data/'research/results.json'),
                                      '--native', args.replay_binary, '--fetch-results', '--watch', '300',
                                      # The archive is built by Go on the recording drive (research/cache.py);
                                      # the SSD index is only for the CLI's detail/backtest.
                                      '--cache', '--floor', str(args.ev_floor)], operations)
        compactor = Child('compactor', [sys.executable, '-u', str(ROOT/'research/segments.py'),
                                      '--data', str(data), '--age', str(args.compact_after_hours*3600)], operations)
        # The public +EV board's gateway (scripts/public_share.py): Tailscale
        # Funnel forwards https://your-machine.your-tailnet.ts.net to it. Read-only, and
        # it waits (not exits) while another copy holds its port.
        public = Child('public', [sys.executable, '-u', str(ROOT/'scripts/public_share.py'), 'serve'], operations)
        children = [backend, research, compactor, public]
        alerts = Alerts()
        quiet = QuietWatch()
        started = time.time()
        next_check = 0
        sick_since = None
        maintenance = {}
        if sys.platform == 'win32':
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)
        try:
            while not (operations / 'stop.request').exists():
                now = time.time()
                if (operations / 'restart.request').exists():
                    (operations / 'restart.request').unlink()
                    for child in children:
                        child.stop(data)
                    logging.info('Requested restart completed; relaunching')
                # rebuild-archive: only the research child restarts (it then
                # honours research/rebuild.request, research/cache.py).
                if (operations / 'research-restart.request').exists():
                    (operations / 'research-restart.request').unlink()
                    research.stop(data)
                    logging.info('Research child restarted on request')
                sleeping = asleep(operations, now)
                want = backend_command + (['-clv-only'] if sleeping else [])
                if backend.command != want:
                    logging.info('%s: restarting the backend %s', 'Sleep started' if sleeping else 'Sleep over',
                                 'in CLV-only mode' if sleeping else 'in full mode')
                    backend.stop(data)
                    backend.command = want
                if sleeping and public.process is not None:
                    public.stop(data)
                for child in children:
                    if child is public and sleeping:
                        continue
                    child.tick(now)
                if now >= next_check:
                    next_check = now + 60
                    disks = {'recordings/research': data}
                    if args.research_db:
                        disks['research index'] = Path(args.research_db).parent
                    failures = disk_failures(disks, args.min_free_gb * 2**30)
                    try:
                        usage = storage_usage(data, args.research_db or data / 'research/index.sqlite3', now)
                        failures.update(storage_failures(usage, args.max_gb_per_day * 2**30, args.max_index_gb * 2**30))
                    except OSError as exc:
                        usage = None
                        failures['storage usage'] = str(exc)
                    h = None
                    try:
                        with urlopen(args.url.rstrip('/') + '/api/health', timeout=10) as response:
                            h = json.load(response)
                        failures.update(health_failures(h, now, args.venues.split(','), args.sports.split(',')))
                    except Exception as exc:
                        failures['server'] = str(exc)
                    for child in children:
                        if child is public and sleeping:
                            continue
                        if child.process is None or child.process.poll() is not None:
                            failures[child.name + ' process'] = 'Process is down; supervisor is retrying with backoff'
                        if len(child.restarts) >= 4:
                            failures[child.name + ' restarts'] = f'{len(child.restarts)} starts in the last hour'
                    # A new model publishes to research/staging/ while the page
                    # keeps the previous archive (research/cache.py): either counts.
                    published = [m.stat().st_mtime for m in (data / 'research/archive.json',
                                 data / 'research/staging/archive.json') if m.exists()]
                    # research/archive.off (research/cache.py archive_off): switched off, never publishes.
                    if not (data / 'research/archive.off').exists() and (not published or now - max(published) > 1800):
                        failures['research publication'] = 'Research archive has not published for 30 minutes'
                    if maintenance.get('error'):
                        failures['compaction'] = maintenance['error']
                    compact_status = operations / 'compaction.json'
                    if compact_status.exists():
                        try:
                            maintenance = json.loads(compact_status.read_text())
                            if maintenance.get('error'):
                                failures['compaction'] = maintenance['error']
                            elif now - maintenance['at'] > 180:
                                failures['compaction'] = 'Compression worker has not completed a pass for 3 minutes'
                        except (OSError, ValueError, KeyError):
                            failures['compaction'] = 'Cannot read compression worker progress'
                    # A stale feed never triggers a backend restart. Restart only
                    # a hung backend, after ample time to finish a slow disk drain.
                    sick = h is None or now - epoch(h.get('snapshot_at')) > 120 or now - epoch(h.get('recording', {}).get('last_commit')) > 120
                    sick_since = (sick_since or now) if sick else None
                    if sick_since and now - sick_since > 900:
                        logging.error('Backend stalled for 15 minutes; requesting drained restart')
                        backend.stop(data)
                        sick_since = None
                    if sleeping:
                        failures = {k: v for k, v in failures.items() if not k.startswith(SLEEP_QUIET_PREFIXES)}
                    if now - started > 600:
                        alerts.check(failures, now)
                        # After the grace: at startup every feed's last_success is
                        # still empty, which would read as down-then-back.
                        if h is not None and not sleeping:
                            quiet.check(h, now, args.venues.split(','), args.sports.split(','))
                    status = {'at': datetime.now(timezone.utc).isoformat(), 'pid': os.getpid(),
                              'alerts_enabled': bool(os.environ.get('NTFY_TOPIC')), 'failures': failures,
                              'startup_grace': now - started <= 600,
                              'sleep': sleep_window(operations, now),
                              'data': str(data), 'venues': args.venues.split(','), 'sports': args.sports.split(','),
                              'children': {c.name: c.process.pid if c.process and c.process.poll() is None else None for c in children},
                              'maintenance': maintenance, 'storage': usage}
                    temp = operations / 'status.tmp'
                    try:
                        temp.write_text(json.dumps(status, indent=2))
                        os.replace(temp, operations / 'status.json')
                    except OSError:
                        logging.exception('Could not publish status; monitoring continues')
                time.sleep(2)
        finally:
            for child in children:
                child.stop(data)
            (operations / 'stop.request').unlink(missing_ok=True)
            if sys.platform == 'win32':
                ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)
            logging.info('Supervisor stopped')


def parse_sports(value):
    sports = list(dict.fromkeys(s.strip().lower() for s in value.split(',')))
    if any(s not in ('nba', 'nfl', 'ncaab', 'ncaaf', 'epl', 'ucl', 'laliga', 'tennis') for s in sports):
        raise argparse.ArgumentTypeError('sports must be a nonempty comma-separated list of nba,nfl,ncaab,ncaaf,epl,ucl,laliga,tennis')
    return ','.join(sports)


def go_build(output, package):
    go = shutil.which('go') or str(ROOT/'.tools/go/bin/go.exe')
    env = {**os.environ, 'GOCACHE': str(ROOT/'.tools/gocache'), 'GOPATH': str(ROOT/'.tools/gopath')}
    Path(output).parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([go, 'build', '-trimpath', '-o', output, package], cwd=ROOT/'backend', env=env, check=True)


def rebuild_archive(args, data, directory):
    """Rebuild the archive under the current model source (research/cache.py
    pins it otherwise, 2026-11-22). Builds the research binary from the tree,
    asks for the rebuild and restarts only the research child, which freezes
    that binary as the new profile's builder and replays the journal into
    research/staging/ -- the page keeps the current archive until the new one
    catches up (~40 h for 9 days of journal, 2026-11-20)."""
    from research import cache
    model = cache.read_model(data)
    current = cache.profile_id(args.ev_floor)
    if model and model.get('profile') == current:
        print(f'The archive is already on the current model ({current}); nothing to rebuild.')
        return
    # The publisher runs this binary for a few seconds every pass; Windows
    # refuses to overwrite a running executable, so retry a while.
    for attempt in range(30):
        try:
            go_build(args.replay_binary, './cmd/research')
            break
        except subprocess.CalledProcessError:
            if attempt == 29:
                raise
            time.sleep(10)
    cache.request_rebuild(data)
    (directory / 'research-restart.request').write_text('rebuild')
    print(f"Rebuild requested: {model.get('profile') if model else 'none'} -> {current}. "
          'The research child restarts within seconds if the supervisor is running (else at its next start); '
          'progress shows on the archive page.')


def schedule_sleep(args, directory, parser):
    if not args.hours or args.hours <= 0:
        parser.error('sleep needs --hours > 0')
    now = datetime.now().astimezone()
    start = now
    if args.at:
        try:
            hh, mm = (int(x) for x in args.at.split(':'))
            start = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        except ValueError:
            parser.error('--at must be HH:MM')
        if start <= now:
            start += timedelta(days=1)
    until = start + timedelta(hours=args.hours)
    temp = directory / (SLEEP_FILE + '.tmp')
    temp.write_text(json.dumps({'from': start.timestamp(), 'until': until.timestamp(),
                                'from_local': start.isoformat(timespec='minutes'),
                                'until_local': until.isoformat(timespec='minutes')}, indent=2))
    os.replace(temp, directory / SLEEP_FILE)
    print(f"Sleep scheduled {start:%a %H:%M} -> {until:%a %H:%M}: the backend collects only open bets' games "
          f"(closing lines); full mode resumes automatically. Cancel: go_operations.py wake")


def main():
    load_env()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['start', 'run', 'stop', 'restart', 'status', 'rebuild-archive', 'sleep', 'wake'])
    parser.add_argument('--data', default=os.environ.get('BOOKVIEWER_GO_DATA', str(Path(os.environ.get('LOCALAPPDATA', ROOT/'backend/data'))/'bookviewer-go/recordings')))
    parser.add_argument('--url', default='http://127.0.0.1:4100')
    parser.add_argument('--binary', default=str(ROOT/'backend/bin/bookviewer-managed.exe'))
    parser.add_argument('--replay-binary', default=str(ROOT/'backend/bin/research-managed.exe'))
    parser.add_argument('--venues', default='pinnacle,polymarket_us,kalshi,polymarket,novig,betfair,ladbrokes,sportsbet,pointsbet,tab,tabtouch,betr,unibet,fourcasters')
    parser.add_argument('--sports', type=parse_sports, default=os.environ.get('BOOKVIEWER_SPORTS') or 'nba,nfl,ncaab,ncaaf,epl,ucl,laliga')
    # The research index takes scattered writes: keep it on an SSD even when
    # the append-only recordings live on a hard drive.
    parser.add_argument('--research-db', default=os.environ.get('BOOKVIEWER_RESEARCH_DB'))
    # The archive keeps price stretches at or above this EV (user's call, 2026-11-11: 0%).
    parser.add_argument('--ev-floor', type=float, default=0.0)
    parser.add_argument('--min-free-gb', type=float, default=20)
    # Expected ~1 GiB/day for NBA+NFL with zstd segments (2026-11-11 benchmark).
    parser.add_argument('--max-gb-per-day', type=float, default=float(os.environ.get('BOOKVIEWER_MAX_GB_PER_DAY') or 4))
    parser.add_argument('--max-index-gb', type=float, default=float(os.environ.get('BOOKVIEWER_MAX_INDEX_GB') or 5))
    parser.add_argument('--compact-after-hours', type=float, default=5/60)
    parser.add_argument('--build', action='store_true', help='Build managed binaries before a new start')
    parser.add_argument('--hours', type=float, help='sleep: how long to collect only open bets\' games (CLV)')
    parser.add_argument('--at', help='sleep: local start time HH:MM (next occurrence; default now)')
    args = parser.parse_args()
    if args.min_free_gb <= 0 or args.compact_after_hours < 0:
        parser.error('Positive free space and nonnegative compaction age required')
    if args.max_gb_per_day <= 0 or args.max_index_gb <= 0:
        parser.error('Positive storage budgets required')
    # Keep all control/health traffic local.
    from urllib.parse import urlparse
    import ipaddress
    parsed = urlparse(args.url)
    if parsed.scheme != 'http' or not ipaddress.ip_address(parsed.hostname).is_loopback or parsed.path not in ('', '/') or not parsed.port:
        parser.error('--url must be an HTTP loopback IP and explicit port')
    data = Path(args.data).resolve()
    directory = data / 'operations'
    directory.mkdir(parents=True, exist_ok=True)
    if args.action == 'run':
        return supervise(args)
    if args.action == 'rebuild-archive':
        return rebuild_archive(args, data, directory)
    if args.action == 'sleep':
        return schedule_sleep(args, directory, parser)
    if args.action == 'wake':
        removed = (directory / SLEEP_FILE).exists()
        (directory / SLEEP_FILE).unlink(missing_ok=True)
        print('Sleep cancelled; the backend restarts in full mode within seconds' if removed else 'No sleep scheduled')
        return
    running = False
    try:
        with archive_lock(directory / 'supervisor.owner'):
            pass
    except RuntimeError:
        running = True
    if args.action == 'status':
        print('Supervisor running' if running else 'Supervisor stopped')
        status = directory / 'status.json'
        if status.exists():
            print(status.read_text())
        return
    if args.action in ('stop', 'restart'):
        if not running:
            raise RuntimeError('Supervisor is not running')
        (directory / (args.action + '.request')).write_text(args.action)
        print('Requested ' + args.action + '; backend drains before exit (up to 6 minutes)')
        return
    if running:
        print('Supervisor already running')
        return
    if args.build:
        # The research binary built here only publishes: the archive builds
        # with its pinned, frozen builder until rebuild-archive.
        for output, package in ((args.binary, './cmd/bookviewer'), (args.replay_binary, './cmd/research')):
            go_build(output, package)
    for executable in (args.binary, args.replay_binary):
        if not Path(executable).is_file():
            raise RuntimeError(f'Missing binary: {executable}; use backend/operations.ps1 start to build')
    (directory / 'stop.request').unlink(missing_ok=True)
    (directory / 'restart.request').unlink(missing_ok=True)
    command = [sys.executable, str(Path(__file__).resolve()), 'run', *sys.argv[2:]]
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
    with (directory / 'startup.log').open('ab') as output:
        process = subprocess.Popen(command, cwd=ROOT, stdout=output, stderr=subprocess.STDOUT, creationflags=flags)
    time.sleep(2)
    if process.poll() is not None:
        raise RuntimeError('Supervisor failed to start; see operations/startup.log')
    print(f'Started supervisor PID {process.pid}; status: backend/operations.ps1 status')


if __name__ == '__main__':
    main()

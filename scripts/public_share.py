"""Public, read-only +EV board at https://jamiedarcy06.github.io/bookviewer/

    python scripts/public_share.py serve    # the gateway (go_operations' supervisor runs it as child 'public')
    python scripts/public_share.py setup    # one-off: Tailscale Funnel -> gateway, and the GitHub Pages page
    python scripts/public_share.py status

Path: GitHub Pages copy of the real UI (+EV and the odds screen; publish_site, its API reads
through scripts/pages_shim.js) -> Tailscale Funnel (https://your-machine.your-tailnet.ts.net, a
fixed hostname; `funnel --bg` persists in tailscaled across reboots) -> this
gateway on 127.0.0.1:4110 -> the collector on :4100. The hostname never
changes, so the Pages page is written once, not re-committed per tunnel.
Networks that block *.ts.net (office proxies) get the snapshot the gateway
force-pushes to the orphan branch bookviewer-data instead (board + health
every minute, every +EV market's inspector every 3 min, the odds screen one
file per match every 5 min).

Cost to the collector is bounded by the gateway, never by the visitor count:
every upstream path is fetched at most once per its TTL, and only while
someone is asking for it (no visitors = no upstream requests). Visitors are
served from memory, gzipped once per fetch; a stale copy is served while one
background refresh runs (never one fetch per visitor, never a global lock
held across an upstream request). At most UPSTREAM_WORKERS requests to the
collector are in flight at once.

Public: the +EV board, the odds screen and the market inspector. The odds
screen runs paged (<html data-paged="1">, app.js PAGED): the fixture list from
/api/fixtures and only the shown match's markets (/api/markets?fixture=) --
the whole board is ~40k markets, ~150MB JSON / ~12MB gzipped, and is never
forwarded.
"""
from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import gzip
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import threading
import time
from urllib.error import HTTPError
from urllib.parse import parse_qsl, urlsplit
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = 'http://127.0.0.1:4100'
GATEWAY = ('127.0.0.1', 4110)
TAILSCALE = r'C:\Program Files\Tailscale\tailscale.exe'
PAGES_REPO = 'jamiedarcy06/jamiedarcy06.github.io'
PAGES_URL = 'https://jamiedarcy06.github.io/bookviewer/'
PAGES_ORIGIN = 'https://jamiedarcy06.github.io'
MARKER = '<!-- bookviewer-public-share -->'
PUBLIC_HOST = re.compile(r'https://[a-z0-9-]+\.[a-z0-9-]+\.ts\.net')
# The Pages copy of the board (publish_site): the real UI files with a fetch
# shim (scripts/pages_shim.js) that reads the live gateway when the visitor's
# network reaches it, else the snapshot below -- force-pushed as the only
# commit of an orphan branch (history never grows; Pages builds only from
# main). Office networks block *.ts.net -- the old iframe page showed "content
# is blocked" (2026-12-08) -- but not GitHub.
PAGES_DIR = 'bookviewer'
DATA_BRANCH = 'bookviewer-data'
DATA_URL = f'https://raw.githubusercontent.com/{PAGES_REPO}/{DATA_BRANCH}/'
SNAPSHOT_EVERY = 60        # ev.json + health.json
MARKETS_EVERY = 180        # markets.json.gz: every +EV market's inspector (~0.5MB gzipped)
ODDS_EVERY = 300           # fixtures.json + odds/{fixture}.json.gz: the odds screen, one file a match
                           # (an NBA game ~1MB gzipped, a college game ~15KB); unchanged matches not re-uploaded
SITE_CHECK_EVERY = 1800    # re-sync the Pages copy of the UI (a Go deploy changes it)
# Hidden on Pages: every workspace but +EV and the odds screen, sleep, and every write or private
# control in the inspector (logging a bet, mock bets, main-line rebuilds, the
# Polymarket link, which goes through the private server).
PAGES_CSS = b'''nav button:not([data-view="ev"]):not([data-view="markets"]), #sleep, .detail-mock, details.main-line, .bet-picker, #bet-slip, .venue-link { display: none !important; }
#pages-mode { position: fixed; left: 50%; bottom: 12px; transform: translateX(-50%); z-index: 1000; padding: 6px 12px; border-radius: 6px; font: 13px system-ui, sans-serif; background: #c98a00; color: #fff; box-shadow: 0 2px 8px #0004; }
#pages-mode[hidden] { display: none; }
'''

UI = ROOT / 'backend/internal/httpapi/ui'
ASSETS = {'/' + p.relative_to(UI).as_posix() for p in UI.rglob('*') if p.is_file()} if UI.is_dir() else set()
# Hide every workspace but +EV, the inspector's mock-bet button and its
# main-line comparison (/api/inspect/main-line rebuilds a ladder: not public).
PUBLIC_CSS = b'''nav button:not([data-view="ev"]):not([data-view="markets"]), .detail-mock, details.main-line { display: none !important; }
'''
HEALTH_FIELDS = ('mode', 'ready', 'markets', 'snapshot_at', 'picktheodds_books')
SPORTS = {'', 'nba', 'nfl', 'ncaab', 'ncaaf', 'epl', 'ucl', 'laliga', 'tennis'}

TTL = {'ev': 10, 'health': 30, 'fixtures': 15, 'match': 15, 'market': 5, 'asset': 300}
MAX_STALE = 120          # older than this, a visitor waits for a fresh copy
UPSTREAM_WORKERS = 2     # requests in flight to the collector, at most
MAX_QUEUED = 16          # cold misses beyond this are refused (503), not queued
FORGET_AFTER = 600       # cache entries nobody asked for in 10 min are dropped
COMPRESSIBLE = ('text/', 'application/json', 'application/javascript', 'image/svg')


def route(path):
    """(cache key, upstream path, kind) for a public request, else None.
    An allowlist: a new collector route stays private unless added here."""
    u = urlsplit(path)
    q = dict(parse_qsl(u.query))
    if u.path in ('/', '/index.html'):
        return '/', '/', 'asset'
    if u.path in ASSETS:
        return u.path, u.path, 'asset'
    if u.path == '/api/ev':
        # The board filters by league client-side, so every visitor shares one
        # snapshot; min_ev is pinned (the page asks for 0).
        if q.get('sport', '') not in SPORTS:
            return None
        return '/api/ev?min_ev=0', '/api/ev?min_ev=0', 'ev'
    if u.path == '/api/health':
        return '/api/health', '/api/health', 'health'
    if u.path == '/api/fixtures':
        return '/api/fixtures', '/api/fixtures', 'fixtures'
    if u.path == '/api/markets':
        # One match only: the whole board is never forwarded.
        fixture = q.get('fixture', '')
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', fixture):
            return None
        p = '/api/markets?fixture=' + fixture
        return p, p, 'match'  # ~15MB raw / ~1MB gzipped per NBA match
    m = re.fullmatch(r'/api/market/([A-Za-z0-9_.%:-]{1,200})', u.path)
    if m and '..' not in m.group(1):
        # Only `exclude` is forwarded: never `wake` (it re-fetches a book now)
        # or any future control flag.
        exclude = q.get('exclude', '')
        if not re.fullmatch(r'[a-z0-9_]{0,40}', exclude):
            return None
        p = u.path + '?exclude=' + exclude
        return p, p, 'market'
    return None


def transform(path, content_type, body):
    if path == '/api/health':
        h = json.loads(body)
        return json.dumps({k: h[k] for k in HEALTH_FIELDS if k in h}).encode()
    if path == '/':
        body = body.replace(b'<html lang="en">', b'<html lang="en" data-paged="1">', 1)
        return body.replace(b'</head>', b'<link rel="stylesheet" href="/public.css"></head>', 1)
    return body


class Entry:
    __slots__ = ('status', 'ctype', 'body', 'gz', 'at', 'wanted', 'refreshing', 'ready')

    def __init__(self):
        self.status, self.ctype, self.body, self.gz = 0, '', b'', None
        self.at = 0.0
        self.wanted = time.monotonic()
        self.refreshing = False
        self.ready = threading.Event()


class Cache:
    """Stale-while-revalidate, one refresh per key at a time."""

    def __init__(self, origin=ORIGIN, fetch=None):
        self.origin = origin
        self.fetch_upstream = fetch or self._fetch
        self.entries: dict[str, Entry] = {}
        self.lock = threading.Lock()
        self.pool = ThreadPoolExecutor(UPSTREAM_WORKERS, thread_name_prefix='upstream')
        self.queued = 0
        self.stats = {'requests': 0, 'upstream': 0, 'bytes_out': 0, 'refused': 0}

    def _fetch(self, path):
        req = Request(self.origin + path, headers={'Accept-Encoding': 'identity'})
        try:
            with urlopen(req, timeout=25) as r:
                return r.status, r.headers.get('Content-Type', 'application/octet-stream'), r.read()
        except HTTPError as e:
            return e.code, 'text/plain; charset=utf-8', b'Not available.'

    def _refresh(self, key, upstream):
        try:
            self.stats['upstream'] += 1
            status, ctype, body = self.fetch_upstream(upstream)
            if status == 200:
                body = transform(key, ctype, body)
            gz = gzip.compress(body, 5) if len(body) > 1024 and ctype.startswith(COMPRESSIBLE) else None
            ok = True
        except Exception as e:  # collector down, bad JSON, ...
            logging.warning('upstream %s: %s', upstream, e)
            ok = False
        with self.lock:
            self.queued -= 1
            e = self.entries.get(key)
            if e is None:
                return
            if ok:
                e.status, e.ctype, e.body, e.gz, e.at = status, ctype, body, gz, time.monotonic()
            elif not e.at:
                e.status, e.ctype, e.body, e.gz = 502, 'text/plain; charset=utf-8', \
                    b'The live board is temporarily offline. Please retry shortly.', None
            e.refreshing = False
            e.ready.set()

    def get(self, key, upstream, kind):
        """(status, content type, body, gzipped body or None)."""
        now = time.monotonic()
        with self.lock:
            self.stats['requests'] += 1
            e = self.entries.get(key)
            if e is None:
                if len(self.entries) > 2000:
                    self._forget(now)
                e = self.entries[key] = Entry()
            e.wanted = now
            age = now - e.at if e.at else None
            if (age is None or age >= TTL[kind]) and not e.refreshing:
                # Static files are free for the collector (embedded) and a
                # first page view asks for ~80 icons at once: never refused.
                if self.queued >= MAX_QUEUED and age is None and kind != 'asset':
                    self.stats['refused'] += 1
                    del self.entries[key]
                    return 503, 'text/plain; charset=utf-8', b'Busy; retrying shortly.', None
                e.refreshing = True
                e.ready.clear()
                self.queued += 1
                self.pool.submit(self._refresh, key, upstream)
            usable = age is not None and (age < MAX_STALE or kind == 'asset')
            if usable or (e.at and e.status != 200):
                return e.status, e.ctype, e.body, e.gz
        # Cold (or too stale): wait for the refresh already in flight.
        e.ready.wait(30)
        with self.lock:
            if not e.at and e.status == 0:
                return 504, 'text/plain; charset=utf-8', b'The live board is slow to respond; retrying.', None
            return e.status, e.ctype, e.body, e.gz

    def _forget(self, now):
        for k in [k for k, e in self.entries.items() if now - e.wanted > FORGET_AFTER and not e.refreshing]:
            del self.entries[k]

    def sweep(self):
        with self.lock:
            self._forget(time.monotonic())


class Gateway(ThreadingHTTPServer):
    daemon_threads = True
    # Windows lets two sockets bind one port with SO_REUSEADDR (two copies
    # would split visitors silently): bind exclusively instead.
    allow_reuse_address = False
    # socketserver's default listen backlog is 5: a page load opens ~16
    # connections at once through Funnel and the overflow came back as empty
    # 502s from tailscaled (lost app.js -> page stuck on "Connecting...").
    request_queue_size = 256

    def __init__(self, address=GATEWAY, cache=None):
        self.cache = cache or Cache()
        super().__init__(address, Handler)

    def server_bind(self):
        if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class Handler(BaseHTTPRequestHandler):
    # HTTP/1.0: one request per connection, so tailscaled (Funnel) never holds
    # idle keep-alive connections that a gateway restart would leave dead. A
    # local connect costs nothing (the 502s seen live were the backlog, above).
    protocol_version = 'HTTP/1.0'
    server_version = 'bookviewer'
    sys_version = ''

    def reply(self, status, ctype, body, gz=None, kind='api'):
        if gz is not None and 'gzip' in self.headers.get('Accept-Encoding', ''):
            body = gz
            encoded = True
        else:
            encoded = False
        self.send_response(status)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        if encoded:
            self.send_header('Content-Encoding', 'gzip')
        self.send_header('Vary', 'Accept-Encoding')
        self.send_header('Cache-Control', 'public, max-age=300' if kind == 'asset' and status == 200 else 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        # The Pages copy of the board reads the API directly (read-only, public).
        self.send_header('Access-Control-Allow-Origin', PAGES_ORIGIN)
        self.send_header('Referrer-Policy', 'no-referrer')
        # Embeddable by the GitHub Pages page only (the collector itself sends
        # frame-ancestors 'none').
        self.send_header('Content-Security-Policy', "default-src 'self'; img-src 'self' data:; script-src 'self'; "
                         "style-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors " + PAGES_ORIGIN)
        self.end_headers()
        if self.command != 'HEAD':
            try:
                self.wfile.write(body)
                self.server.cache.stats['bytes_out'] += len(body)
            except OSError:
                pass

    def do_GET(self):
        if len(self.path) > 2048:
            return self.reply(414, 'text/plain', b'Request too long.')
        if self.path == '/public.css':
            return self.reply(200, 'text/css', PUBLIC_CSS, kind='asset')
        if urlsplit(self.path).path == '/api/mockbets':
            return self.reply(200, 'application/json', b'[]')
        r = route(self.path)
        if r is None:
            return self.reply(404, 'text/plain', b'Not part of the public board.')
        key, upstream, kind = r
        self.reply(*self.server.cache.get(key, upstream, kind), kind=kind)

    do_HEAD = do_GET

    def do_POST(self):
        self.reply(403, 'text/plain', b'The public board is read-only.')

    do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_POST

    def log_message(self, fmt, *args):
        pass  # no visitor IPs or queried markets are kept


def serve():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    while True:
        try:
            server = Gateway()
            break
        except OSError as e:
            # Another copy holds the port: wait for it rather than crash-loop
            # under the supervisor.
            logging.warning('port %s busy (%s); retrying in 30s', GATEWAY[1], e)
            time.sleep(30)
    logging.info('public gateway on http://%s:%s -> %s', *GATEWAY, ORIGIN)

    def report():
        while True:
            time.sleep(600)
            server.cache.sweep()
            s = server.cache.stats
            logging.info('last 10 min: %(requests)d requests, %(upstream)d upstream fetches, '
                         '%(bytes_out)d bytes out, %(refused)d refused', s)
            for k in s:
                s[k] = 0
    threading.Thread(target=report, daemon=True).start()
    odds = OddsSnapshot(server.cache.fetch_upstream)
    threading.Thread(target=odds.loop, daemon=True, name='odds-snapshot').start()
    threading.Thread(target=snapshot_loop, args=(server.cache, odds), daemon=True, name='snapshot').start()
    server.serve_forever()


def git_blob_sha(data):
    return hashlib.sha1(b'blob %d\0' % len(data) + data).hexdigest()


def site_files(url):
    """{path under PAGES_DIR: bytes}: the real UI, as the gateway serves it
    publicly (data-paged), with relative paths, the fetch shim and PAGES_CSS."""
    if not PUBLIC_HOST.fullmatch(url):
        raise ValueError('unexpected public hostname')
    files = {p.relative_to(UI).as_posix(): p.read_bytes() for p in UI.rglob('*') if p.is_file()}
    index = files['index.html'].decode('utf-8')
    index = index.replace('<!doctype html>', '<!doctype html>\n' + MARKER, 1)
    index = index.replace('<html lang="en">', '<html lang="en" data-paged="1">', 1)
    index = re.sub(r'(href|src)="/(?!/)', r'\1="', index)
    csp = ("default-src 'self'; img-src 'self' data:; script-src 'self'; style-src 'self'; "
           f"connect-src 'self' {url} https://raw.githubusercontent.com; base-uri 'none'")
    index = index.replace('</title>', '</title><meta name="robots" content="noindex">'
                          f'<meta http-equiv="Content-Security-Policy" content="{csp}">', 1)
    index = index.replace('</head>', '<link rel="stylesheet" href="pages.css"></head>', 1)
    index = index.replace('<script ', '<script src="shim.js"></script><script ', 1)
    files['index.html'] = index.encode()
    files['app.js'] = files['app.js'].replace(b"src=\"/icons/", b"src=\"icons/").replace(b"'/icons/", b"'icons/")
    shim = (ROOT / 'scripts/pages_shim.js').read_text(encoding='utf-8')
    files['shim.js'] = shim.replace('__LIVE__', url).replace('__DATA__', DATA_URL).encode()
    files['pages.css'] = PAGES_CSS
    return files


def publish_site(url):
    """Commit the Pages copy of the board to main, only the files that differ.
    Returns the commit sha, or None when already current."""
    repo = f'repos/{PAGES_REPO}'
    head = gh_api(f'{repo}/git/refs/heads/main')['object']['sha']
    base_tree = gh_api(f'{repo}/git/commits/{head}')['tree']['sha']
    have = {e['path']: e['sha'] for e in gh_api(f'{repo}/git/trees/{base_tree}?recursive=1')['tree'] if e['type'] == 'blob'}
    index = PAGES_DIR + '/index.html'
    if index in have:
        current = base64.b64decode(gh_api(f'{repo}/git/blobs/{have[index]}')['content'])
        if MARKER.encode() not in current:
            raise RuntimeError(f'{index} is not managed by this script; refusing to overwrite it')
    changed = []
    for path, data in sorted(site_files(url).items()):
        full = PAGES_DIR + '/' + path
        if have.get(full) == git_blob_sha(data):
            continue
        sha = gh_api(f'{repo}/git/blobs', 'POST', {'content': base64.b64encode(data).decode(), 'encoding': 'base64'})['sha']
        changed.append({'path': full, 'mode': '100644', 'type': 'blob', 'sha': sha})
    if not changed:
        return None
    tree = gh_api(f'{repo}/git/trees', 'POST', {'base_tree': base_tree, 'tree': changed})['sha']
    commit = gh_api(f'{repo}/git/commits', 'POST', {'message': 'Bookviewer: public +EV board (%d files)' % len(changed),
                                                    'tree': tree, 'parents': [head]})['sha']
    gh_api(f'{repo}/git/refs/heads/main', 'PATCH', {'sha': commit})
    return commit


def market_bundle(cache, ev):
    """Every +EV market's inspector response ('main' dropped: hidden on Pages),
    keyed "id|exclude" as the inspector asks for it. A row's own book is
    excluded from the fair only where it is a fair source; elsewhere the
    unexcluded read is the same, so it is stored once under "id|"."""
    out = {}
    for mid, venue in sorted({(r['market_id'], r['venue']) for r in ev.get('rows') or [] if r.get('market_id')}):
        for ex in ('', venue):
            key = mid + '|' + ex
            if key in out or (ex and venue not in {x.get('venue') for x in (out.get(mid + '|') or {}).get('fair', {}).get('sources') or []}):
                continue
            r = route(f'/api/market/{mid}?exclude={ex}')
            if r is None:
                continue
            status, _, body, _ = cache.get(*r)
            if status == 200:
                d = json.loads(body)
                d.pop('main', None)
                out[key] = d
    return gzip.compress(json.dumps(out, separators=(',', ':')).encode(), 6)


def publish_snapshot(files, keep=None):
    """Replace the data branch with one parentless commit: `files` {name: text}
    inline, `keep` {name: blob sha} carried over. Returns the tree's entries'
    shas by name."""
    repo = f'repos/{PAGES_REPO}'
    entries = [{'path': n, 'mode': '100644', 'type': 'blob', 'content': t} for n, t in files.items()]
    entries += [{'path': n, 'mode': '100644', 'type': 'blob', 'sha': sha} for n, sha in (keep or {}).items()]
    tree = gh_api(f'{repo}/git/trees', 'POST', {'tree': entries})
    commit = gh_api(f'{repo}/git/commits', 'POST', {'message': 'Bookviewer +EV snapshot', 'tree': tree['sha'],
                                                    'parents': []})['sha']
    try:
        gh_api(f'{repo}/git/refs/heads/{DATA_BRANCH}', 'PATCH', {'sha': commit, 'force': True})
    except RuntimeError as e:
        if 'Reference does not exist' not in str(e) and '404' not in str(e) and '422' not in str(e):
            raise
        gh_api(f'{repo}/git/refs', 'POST', {'ref': f'refs/heads/{DATA_BRANCH}', 'sha': commit})


class OddsSnapshot:
    """The odds screen for the snapshot: fixtures.json and one gzipped
    /api/markets?fixture= file per match, refreshed every ODDS_EVERY on its own
    thread (a full pass reads ~20MB per NBA match off the collector; one
    request at a time, never through the visitor cache, so nothing that size
    stays resident). A match whose markets didn't change keeps its blob."""

    def __init__(self, fetch):
        self.fetch = fetch
        self.lock = threading.Lock()
        self.fixtures = None          # fixtures.json text
        self.blobs = {}               # 'odds/{id}.json.gz' -> blob sha
        self._seen = {}               # fixture id -> (body digest, blob sha)

    def current(self):
        with self.lock:
            return self.fixtures, dict(self.blobs)

    def refresh(self):
        repo = f'repos/{PAGES_REPO}'
        status, _, body = self.fetch('/api/fixtures')
        if status != 200:
            raise RuntimeError(f'/api/fixtures {status}')
        fixtures = [f for f in json.loads(body) if re.fullmatch(r'[A-Za-z0-9_-]{1,64}', f.get('id') or '')]
        blobs, seen = {}, {}
        for f in fixtures:
            fid = f['id']
            status, _, body = self.fetch('/api/markets?fixture=' + fid)
            if status != 200:
                continue
            digest = hashlib.sha1(body).hexdigest()
            prev = self._seen.get(fid)
            sha = prev[1] if prev and prev[0] == digest else None
            if sha is None:
                gz = gzip.compress(body, 6, mtime=0)
                sha = gh_api(f'{repo}/git/blobs', 'POST', {'content': base64.b64encode(gz).decode(), 'encoding': 'base64'})['sha']
            seen[fid] = (digest, sha)
            blobs[f'odds/{fid}.json.gz'] = sha
        listed = json.dumps([f for f in fixtures if f['id'] in seen], separators=(',', ':'))
        with self.lock:
            self.fixtures, self.blobs, self._seen = listed, blobs, seen

    def loop(self):
        failing_since = None
        while True:
            started = time.monotonic()
            try:
                self.refresh()
                failing_since = None
            except Exception as e:
                if failing_since is None or time.monotonic() - failing_since > 3600:
                    logging.warning('odds snapshot failed: %s', e)
                    failing_since = time.monotonic()
            time.sleep(max(30.0, ODDS_EVERY - (time.monotonic() - started)))


def snapshot_loop(cache, odds=None):
    repo = f'repos/{PAGES_REPO}'
    failing_since, site_at, markets_at, markets_sha = None, 0.0, 0.0, None
    while True:
        try:
            now = time.monotonic()
            if now - site_at > SITE_CHECK_EVERY:
                commit = publish_site(public_url())
                if commit:
                    logging.info('Pages copy of the board updated (%s)', commit[:7])
                site_at = now
            status, _, ev_body, _ = cache.get('/api/ev?min_ev=0', '/api/ev?min_ev=0', 'ev')
            hs, _, health_body, _ = cache.get('/api/health', '/api/health', 'health')
            if status == 200:
                files = {'ev.json': ev_body.decode('utf-8')}
                if hs == 200:
                    files['health.json'] = health_body.decode('utf-8')
                if markets_sha is None or now - markets_at > MARKETS_EVERY:
                    gz = market_bundle(cache, json.loads(ev_body))
                    markets_sha = gh_api(f'{repo}/git/blobs', 'POST', {'content': base64.b64encode(gz).decode(),
                                                                       'encoding': 'base64'})['sha']
                    markets_at = now
                keep = {'markets.json.gz': markets_sha}
                if odds is not None:
                    fixtures, blobs = odds.current()
                    if fixtures is not None:
                        files['fixtures.json'] = fixtures
                        keep.update(blobs)
                publish_snapshot(files, keep)
            if failing_since:
                logging.info('snapshot publishing recovered')
            failing_since = None
        except Exception as e:
            if failing_since is None or time.monotonic() - failing_since > 3600:
                logging.warning('snapshot publish failed (gh auth?): %s', e)
                failing_since = time.monotonic()
        time.sleep(SNAPSHOT_EVERY)


# ---- one-off setup -------------------------------------------------------

def public_url():
    out = subprocess.run([TAILSCALE, 'status', '--json'], capture_output=True, text=True, timeout=30, check=True).stdout
    url = 'https://' + json.loads(out)['Self']['DNSName'].rstrip('.')
    if not PUBLIC_HOST.fullmatch(url):
        raise RuntimeError('unexpected Tailscale hostname ' + url)
    return url


def gh_api(path, method='GET', payload=None):
    cmd = ['gh', 'api', '--hostname', 'github.com', path, '--method', method]
    if payload is not None:
        cmd += ['--input', '-']
    r = subprocess.run(cmd, input=json.dumps(payload) if payload is not None else None,
                       capture_output=True, text=True, timeout=60)
    if r.returncode:
        raise RuntimeError(r.stderr.strip())
    return json.loads(r.stdout) if r.stdout.strip() else {}


def setup():
    r = subprocess.run([TAILSCALE, 'funnel', '--bg', str(GATEWAY[1])], capture_output=True, text=True, timeout=60)
    print((r.stdout + r.stderr).strip())
    if r.returncode or 'not enabled' in (r.stdout + r.stderr):
        raise SystemExit('Funnel is not on yet: enable it at the link above, then re-run setup.')
    url = public_url()
    commit = publish_site(url)
    print(f'{PAGES_URL} -> {url}/ ' + (f'(committed {commit[:7]}; Pages takes a minute or two)' if commit else '(already current)'))


def status():
    try:
        with urlopen(f'http://{GATEWAY[0]}:{GATEWAY[1]}/api/health', timeout=35) as r:
            print('gateway: up', json.load(r))
    except Exception as e:
        print('gateway: DOWN', e)
    r = subprocess.run([TAILSCALE, 'funnel', 'status'], capture_output=True, text=True, timeout=30)
    print((r.stdout + r.stderr).strip())


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('action', choices=['serve', 'setup', 'status'])
    action = parser.parse_args().action
    return {'serve': serve, 'setup': setup, 'status': status}[action]()


if __name__ == '__main__':
    main()

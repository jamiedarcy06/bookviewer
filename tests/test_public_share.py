"""The internet-facing gateway: private routes stay private, and the
collector's load is bounded by the gateway, not by the number of visitors."""
import gzip
import importlib.util
from html.parser import HTMLParser
import json
import re
from pathlib import Path
import threading
import time
from urllib.request import Request, urlopen
from urllib.error import HTTPError

import pytest

spec = importlib.util.spec_from_file_location('public_share', Path(__file__).resolve().parents[1] / 'scripts/public_share.py')
share = importlib.util.module_from_spec(spec)
spec.loader.exec_module(share)


@pytest.mark.parametrize('path', [
    '/api/feeds/bestbook', '/api/backtest?reload=1', '/api/markets', '/api/markets?sport=nba',
    '/api/markets?fixture=', '/api/markets?fixture=a/b', '/api/markets?fixture=' + 'x' * 65,
    '/api/inspect/main-line?x=1', '/api/history', '/api/pto/audit', '/api/admin/shutdown',
    '/.env', '/%2e%2e/.env', '/api/market/../../health', '/api/market/a..b',
    '/api/ev?sport=invalid', '/api/market/abc?exclude=../x',
])
def test_private_routes_are_not_forwarded(path):
    assert share.route(path) is None


def test_routes_pin_and_strip_parameters():
    # wake would make the collector re-fetch a book on a visitor's click.
    assert share.route('/api/market/abc%3Adef?wake=kalshi&exclude=novig&reload=1')[1] == '/api/market/abc%3Adef?exclude=novig'
    # Every visitor shares one +EV snapshot, whatever they ask for.
    assert share.route('/api/ev?min_ev=-100&sport=nba')[:2] == ('/api/ev?min_ev=0', '/api/ev?min_ev=0')
    assert share.route('/api/ev?min_ev=0')[0] == share.route('/api/ev?sport=nfl')[0]
    assert share.route('/app.js?ignored=1') == ('/app.js', '/app.js', 'asset')
    # The odds screen: one match at a time, never the whole board.
    assert share.route('/api/markets?fixture=a1de74dea7f7&sport=nba')[1] == '/api/markets?fixture=a1de74dea7f7'
    assert share.route('/api/fixtures?x=1')[1] == '/api/fixtures'


def test_health_is_trimmed_and_index_gets_public_css():
    body = json.dumps({'mode': 'live', 'markets': 3, 'sources': [{'secret': 1}], 'recording': {}}).encode()
    assert json.loads(share.transform('/api/health', 'application/json', body)) == {'mode': 'live', 'markets': 3}
    page = share.transform('/', 'text/html', b'<html lang="en"><head></head></html>')
    assert b'/public.css' in page and b'data-paged="1"' in page


class Upstream:
    def __init__(self, delay=0.0):
        self.calls = []
        self.delay = delay
        self.lock = threading.Lock()

    def __call__(self, path):
        with self.lock:
            self.calls.append(path)
        time.sleep(self.delay)
        return 200, 'application/json', json.dumps({'rows': [], 'n': len(self.calls), 'pad': 'x' * 4000}).encode()


def test_many_visitors_cost_one_upstream_fetch():
    up = Upstream(delay=0.2)
    cache = share.Cache(fetch=up)
    results = []
    threads = [threading.Thread(target=lambda: results.append(cache.get('/api/ev?min_ev=0', '/api/ev?min_ev=0', 'ev')))
               for _ in range(30)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert up.calls == ['/api/ev?min_ev=0']
    assert {r[0] for r in results} == {200}
    # Within the TTL: served from memory, no new fetch.
    cache.get('/api/ev?min_ev=0', '/api/ev?min_ev=0', 'ev')
    assert len(up.calls) == 1


def test_stale_copy_is_served_while_one_refresh_runs(monkeypatch):
    up = Upstream(delay=0.3)
    cache = share.Cache(fetch=up)
    first = cache.get('k', 'k', 'ev')
    monkeypatch.setitem(share.TTL, 'ev', 0)
    t0 = time.monotonic()
    again = [cache.get('k', 'k', 'ev') for _ in range(5)]
    assert time.monotonic() - t0 < 0.2  # nobody waited on the collector
    assert all(r[2] == first[2] for r in again)
    time.sleep(0.5)
    assert len(up.calls) == 2  # exactly one background refresh


def test_slow_path_does_not_block_another():
    slow = threading.Event()

    def fetch(path):
        if path == 'slow':
            slow.wait(5)
        return 200, 'text/plain', path.encode()
    cache = share.Cache(fetch=fetch)
    threading.Thread(target=cache.get, args=('slow', 'slow', 'market'), daemon=True).start()
    time.sleep(0.05)
    t0 = time.monotonic()
    assert cache.get('fast', 'fast', 'market')[2] == b'fast'
    assert time.monotonic() - t0 < 1
    slow.set()


def test_collector_down_is_a_502_then_recovers():
    state = {'up': False}

    def fetch(path):
        if not state['up']:
            raise OSError('refused')
        return 200, 'application/json', b'{}'
    cache = share.Cache(fetch=fetch)
    assert cache.get('/api/health', '/api/health', 'health')[0] == 502
    state['up'] = True
    assert cache.get('/api/health', '/api/health', 'health')[0] == 200


def test_gateway_serves_gzip_and_refuses_writes():
    up = Upstream()
    server = share.Gateway(('127.0.0.1', 0), cache=share.Cache(fetch=up))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f'http://127.0.0.1:{server.server_address[1]}'
    try:
        with urlopen(Request(base + '/api/ev?min_ev=0', headers={'Accept-Encoding': 'gzip'})) as r:
            assert r.headers['Content-Encoding'] == 'gzip'
            assert 'frame-ancestors https://jamiedarcy06.github.io' in r.headers['Content-Security-Policy']
            assert json.loads(gzip.decompress(r.read()))['rows'] == []
        with urlopen(base + '/api/mockbets?keys=1') as r:
            assert json.load(r) == []
        for path, method in (('/api/markets', 'GET'), ('/api/ev', 'POST')):
            with pytest.raises(HTTPError) as e:
                urlopen(Request(base + path, method=method, data=b'' if method == 'POST' else None))
            assert e.value.code in (403, 404)
        assert up.calls == ['/api/ev?min_ev=0']
    finally:
        server.shutdown()
        server.server_close()


def test_pages_copy_is_the_real_ui_with_the_shim():
    url = 'https://your-machine.your-tailnet.ts.net'
    files = share.site_files(url)
    index = files['index.html'].decode()
    assert share.MARKER in index and 'data-paged="1"' in index
    assert '<script src="shim.js"></script>' in index and index.index('shim.js') < index.index('app.js')
    assert 'src="/' not in index and 'href="/' not in index
    assert f"connect-src 'self' {url} https://raw.githubusercontent.com" in index
    assert b'/icons/' not in files['app.js'] and b'icons/' in files['app.js']
    shim = files['shim.js'].decode()
    assert f"BASE = '{url}'" in shim and share.DATA_URL in shim and '__' + 'LIVE__' not in shim
    assert b'data-view="ev"' in files['pages.css']
    # Everything else is the UI byte for byte.
    for name, data in files.items():
        if name not in ('index.html', 'app.js', 'shim.js', 'pages.css'):
            assert data == (share.UI / name).read_bytes()


def test_pages_copy_rejects_untrusted_url():
    for bad in ('https://example.com', 'https://x.trycloudflare.com', 'https://a.b.ts.net/" onload="alert(1)'):
        with pytest.raises(ValueError):
            share.site_files(bad)


def test_git_blob_sha_matches_git():
    assert share.git_blob_sha(b'hello\n') == 'ce013625030ba8dba906f756967f9e9ca394464a'


def test_market_bundle_keys_excluded_reads_only_for_fair_sources():
    class Cache:
        def get(self, key, upstream, kind):
            mid, ex = re.match(r'/api/market/(\w+)\?exclude=(\w*)', upstream).groups()
            return 200, 'application/json', json.dumps({'id': mid, 'ex': ex, 'main': {'big': 1},
                                                        'fair': {'sources': [{'venue': 'polymarket'}]}}).encode(), None
    ev = {'rows': [{'market_id': 'm1', 'venue': 'tab'}, {'market_id': 'm1', 'venue': 'polymarket'},
                   {'market_id': 'm2', 'venue': 'sportsbet'}]}
    out = json.loads(gzip.decompress(share.market_bundle(Cache(), ev)))
    assert set(out) == {'m1|', 'm1|polymarket', 'm2|'}
    assert 'main' not in out['m1|'] and out['m1|polymarket']['ex'] == 'polymarket'


def test_a_burst_of_icons_is_never_refused():
    gate = threading.Event()

    def fetch(path):
        gate.wait(5)
        return 200, 'image/png', b'png'
    cache = share.Cache(fetch=fetch)
    results = []
    threads = [threading.Thread(target=lambda i=i: results.append(cache.get(f'/icons/{i}.png', f'/icons/{i}.png', 'asset')))
               for i in range(100)]
    for t in threads:
        t.start()
    time.sleep(0.1)
    gate.set()
    for t in threads:
        t.join()
    assert [r[0] for r in results] == [200] * 100

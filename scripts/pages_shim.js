// The real board (app.js, unchanged: +EV and the odds screen) on GitHub Pages. Its /api/ reads go to
// the live gateway when this network reaches it, else to the snapshot the
// gateway pushes to GitHub (office networks block *.ts.net, not GitHub).
// Written into the Pages copy by scripts/public_share.py (publish_site).
'use strict';
(() => {
  const BASE = '__LIVE__', DATA = '__DATA__';
  try { if (!['ev', 'markets'].includes(localStorage.getItem('bv-view'))) localStorage.setItem('bv-view', 'ev'); } catch {}
  const realFetch = window.fetch.bind(window);
  let mode = null, modeAt = 0, probing = null, snapAt = null;
  async function probe() {
    const c = new AbortController(), t = setTimeout(() => c.abort(), 5000);
    try { mode = (await realFetch(BASE + '/api/health', {signal: c.signal, cache: 'no-store'})).ok ? 'live' : 'snap'; }
    catch { mode = 'snap'; }
    finally { clearTimeout(t); }
    modeAt = Date.now();
    badge();
  }
  async function ensure() {
    if (!mode || Date.now() - modeAt > 300000) { probing = probing || probe().finally(() => { probing = null; }); await probing; }
  }
  // One download per file per 30s, shared by every caller.
  const cache = new Map();
  function snap(file) {
    const slot = Math.floor(Date.now() / 30000);
    let e = cache.get(file);
    if (!e || e.slot !== slot) {
      e = {slot, p: (async () => {
        const r = await realFetch(DATA + file + '?t=' + slot, {cache: 'no-store'});
        if (!r.ok) throw Error('snapshot ' + r.status);
        if (!file.endsWith('.gz')) return r.json();
        return new Response(r.body.pipeThrough(new DecompressionStream('gzip'))).json();
      })()};
      cache.set(file, e);
      e.p.catch(() => { if (cache.get(file) === e) cache.delete(file); });
    }
    return e.p;
  }
  const json = (o, status = 200) => new Response(JSON.stringify(o), {status, headers: {'Content-Type': 'application/json'}});
  function badge() {
    let b = document.getElementById('pages-mode');
    if (!b) { if (!document.body) return; b = document.createElement('div'); b.id = 'pages-mode'; document.body.append(b); }
    b.hidden = mode !== 'snap';
    if (mode === 'snap') b.textContent = 'Snapshot (your network blocks the live board)' +
      (snapAt ? ' · data from ' + new Date(snapAt).toLocaleTimeString([], {hour: 'numeric', minute: '2-digit'}) : '') + ' · refreshes every few minutes';
  }
  document.addEventListener('DOMContentLoaded', badge);
  window.fetch = async (input, init = {}) => {
    const url = typeof input === 'string' ? input : input.url;
    if (!url.startsWith('/api/')) return realFetch(input, init);
    if ((init.method || 'GET').toUpperCase() !== 'GET') return json({error: 'The public board is read-only.'}, 403);
    await ensure();
    if (mode === 'live') {
      try { return await realFetch(BASE + url, {...init, cache: 'no-store'}); }
      catch (e) { if (e.name === 'AbortError') throw e; mode = 'snap'; modeAt = Date.now(); badge(); }
    }
    const u = new URL(url, location.href), p = u.pathname;
    try {
      if (p === '/api/ev') { const d = await snap('ev.json'); snapAt = d.at; badge(); return json(d); }
      if (p === '/api/health') return json(await snap('health.json'));
      if (p === '/api/mockbets') return json([]);
      if (p === '/api/fixtures') return json(await snap('fixtures.json'));
      if (p === '/api/markets') {
        // One match a file (the odds screen is paged); a match that left the
        // snapshot shows as empty rather than an error.
        const id = u.searchParams.get('fixture') || '';
        if (!/^[A-Za-z0-9_-]{1,64}$/.test(id)) return json([]);
        try { return json(await snap('odds/' + id + '.json.gz')); } catch { return json([]); }
      }
      const m = p.match(/^\/api\/market\/([^/]+)$/);
      if (m) {
        const all = await snap('markets.json.gz'), id = decodeURIComponent(m[1]), ex = u.searchParams.get('exclude') || '';
        const d = all[id + '|' + ex] || all[id + '|'];
        return d ? json(d) : json({error: 'Not in the snapshot'}, 404);
      }
    } catch (e) { if (e.name === 'AbortError') throw e; return json({error: String(e.message || e)}, 502); }
    return json({error: 'Not part of the public board.'}, 404);
  };
})();

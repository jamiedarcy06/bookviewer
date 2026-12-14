// +EV history: recorded spells (bookviewer/ev_history.py). Click a traced
// (green) spell to see its price/fair trace.
//
// One page (PAGE spells, light columns) at a time; "Load older" pages back
// with `before`. The background refresh re-reads only as many as are shown,
// only while the tab is visible, and never while one is still in flight.
(function () {
  const PAGE = 300;
  const rowsEl = document.getElementById("rows");
  const statusEl = document.getElementById("status");
  const sportEl = document.getElementById("sport");
  const minEl = document.getElementById("min-peak");
  const hoursEl = document.getElementById("hours");
  const baseStatus = statusEl.textContent;
  const open = new Set();

  const moreEl = document.getElementById("more");
  let shown = [];
  // "-v2": the window default changed to 6h (2026-11-06); an older saved
  // 24h/all mustn't override it.
  for (const [el, k] of [[sportEl, "evh-sport"], [minEl, "evh-min"], [hoursEl, "evh-hours-v2"]]) {
    const v = localStorage.getItem(k);
    if (v !== null) el.value = v;
    el.addEventListener("change", () => { localStorage.setItem(k, el.value); shown = []; load(); });
  }

  const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const syd = (ts, opts) => new Date(ts * 1000).toLocaleString("en-AU", { timeZone: "Australia/Sydney", ...opts });
  const when = (ts) => syd(ts, { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", second: "2-digit" });
  const pct = (x) => x == null ? "" : `<span class="${x > 0 ? "ev-pos" : "ev-neg"}">${x > 0 ? "+" : ""}${(x * 100).toFixed(2)}%</span>`;
  const odds = (p) => p == null ? "" : (1 / p).toFixed(3);
  const dur = (s) => s < 60 ? `${Math.round(s)}s` : s < 3600 ? `${Math.round(s / 60)}m` : `${(s / 3600).toFixed(1)}h`;

  function spellRow(r, now) {
    const end = r.closed_ts ?? now;
    const live = r.closed_ts == null ? ' <span class="ev-pos">live</span>' : "";
    const traced = r.trace_ts != null;
    const book = r.url ? `<a href="${esc(r.url)}" target="_blank" rel="noopener">${esc(r.bookie)}</a>` : esc(r.bookie);
    const start = r.start_ts ? esc(syd(r.start_ts, { weekday: "short", hour: "2-digit", minute: "2-digit" })) : "";
    return `<tr class="spell ${traced ? "traced" : ""}" data-id="${r.id}" data-traced="${traced ? 1 : 0}">
      <td>${esc(when(r.opened_ts))}</td>
      <td>${dur(end - r.opened_ts)}${live}</td>
      <td>${esc(r.sport.toUpperCase())}</td>
      <td><a href="/match?sport=${esc(r.sport)}&key=${encodeURIComponent(r.match_key)}" target="_blank">${esc(r.match)}</a></td>
      <td>${start}${r.started ? ' <span class="muted">(started)</span>' : ""}</td>
      <td>${esc(r.market)}</td>
      <td><b>${esc(r.outcome)}</b></td>
      <td>${book}</td>
      <td class="num">${r.open_price.toFixed(2)} / ${odds(r.open_fair)} ${pct(r.open_ev)}</td>
      <td class="num">${pct(r.peak_ev)}${r.peak_price !== r.open_price ? ` <span class="muted">@ ${r.peak_price.toFixed(2)}</span>` : ""}</td>
      <td class="num">${r.close_price != null ? r.close_price.toFixed(2) : traced ? '<span class="muted">-</span>' : ""}</td>
      <td class="num">${r.close_fair != null ? odds(r.close_fair) : ""}</td>
      <td class="num">${pct(r.clv)}</td>
    </tr>${open.has(r.id) ? `<tr class="trace" data-for="${r.id}"><td colspan="13">Loading trace&hellip;</td></tr>` : ""}`;
  }

  async function loadTrace(id) {
    const cell = rowsEl.querySelector(`tr.trace[data-for="${id}"] td`);
    if (!cell) return;
    const res = await fetch(`/api/ev/history/${id}/ticks`);
    const ticks = (await res.json()).ticks || [];
    if (!ticks.length) { cell.innerHTML = '<span class="muted">No trace ticks.</span>'; return; }
    const t0 = ticks[0].ts;
    // `others` is stored only when a book moved (null = as before): carry it
    // forward, and bold the books whose price changed on that tick.
    let prev = {};
    const books = [...new Set(ticks.flatMap((t) => Object.keys(t.others || {})))].sort();
    const rows = ticks.map((t) => {
      const cur = t.others || prev;
      const cells = books.map((b) => {
        const p = cur[b];
        const moved = t.others && t !== ticks[0] && p !== prev[b];
        const txt = p == null ? '<span class="muted">-</span>' : p.toFixed(2);
        return `<td class="num">${moved ? `<b>${txt}</b>` : txt}</td>`;
      }).join("");
      prev = cur;
      return `<tr><td>${esc(syd(t.ts, { weekday: "short", hour: "2-digit", minute: "2-digit", second: "2-digit" }))}</td>
        <td class="num muted">${dur(t.ts - t0)}</td>
        <td class="num">${t.price == null ? '<span class="muted">pulled</span>' : t.price.toFixed(2)}</td>
        <td class="num">${odds(t.fair)}</td><td class="num">${pct(t.ev)}</td>
        <td class="muted">${esc(t.sources)}</td>${cells}</tr>`;
    });
    cell.innerHTML = `<table><tr><th>Time</th><th>+</th><th>Price</th><th>Fair</th><th>EV</th><th>Fair from</th>` +
      books.map((b) => `<th>${esc(b)}</th>`).join("") + `</tr>` + rows.join("") + "</table>";
  }

  let inflight = false;
  function query(extra) {
    return new URLSearchParams({ min_peak: minEl.value || "0", hours: hoursEl.value, sport: sportEl.value, ...extra });
  }
  function draw(data) {
    rowsEl.innerHTML = shown.length
      ? shown.map((r) => spellRow(r, data.now)).join("")
      : `<tr><td class="empty" colspan="13">${esc(data.error || "No spells match.")}</td></tr>`;
    for (const id of open) loadTrace(id);
    const rec = data.recorder;
    const withClv = shown.filter((r) => r.clv != null);
    const avg = withClv.length ? withClv.reduce((a, r) => a + r.clv, 0) / withClv.length : null;
    statusEl.innerHTML = `${esc(baseStatus)} &middot; ${shown.length} spells` +
      (avg != null ? ` &middot; avg CLV ${pct(avg)} over ${withClv.length}` : "") +
      (rec ? ` &middot; recorder: ${rec.open} open, ${rec.watched} traced, ${rec.rows} rows/cycle, ${rec.cycle_ms}ms` : "");
  }
  // The newest spells, as many as are already on screen (>= one page).
  async function load() {
    if (inflight) return;
    inflight = true;
    try {
      const res = await fetch(`/api/ev/history?${query({ limit: String(Math.min(2000, Math.max(PAGE, shown.length))) })}`);
      const data = await res.json();
      shown = data.rows || [];
      moreEl.hidden = !data.more;
      draw(data);
    } catch (e) {
      statusEl.textContent = "Server unreachable";
    } finally {
      inflight = false;
    }
  }
  async function loadOlder() {
    if (inflight || !shown.length) return;
    inflight = true;
    moreEl.disabled = true;
    try {
      const before = String(shown[shown.length - 1].opened_ts);
      const res = await fetch(`/api/ev/history?${query({ limit: String(PAGE), before })}`);
      const data = await res.json();
      shown = shown.concat(data.rows || []);
      moreEl.hidden = !data.more || shown.length >= 2000;
      draw(data);
    } catch (e) {
      statusEl.textContent = "Server unreachable";
    } finally {
      inflight = false;
      moreEl.disabled = false;
    }
  }
  moreEl.addEventListener("click", loadOlder);

  rowsEl.addEventListener("click", (e) => {
    if (e.target.closest("a")) return;
    const tr = e.target.closest("tr.spell");
    if (!tr || tr.dataset.traced !== "1") return;
    const id = Number(tr.dataset.id);
    if (open.has(id)) {
      open.delete(id);
      rowsEl.querySelector(`tr.trace[data-for="${id}"]`)?.remove();
    } else {
      open.add(id);
      tr.insertAdjacentHTML("afterend", `<tr class="trace" data-for="${id}"><td colspan="13">Loading trace&hellip;</td></tr>`);
      loadTrace(id);
    }
  });

  load();
  setInterval(() => { if (!document.hidden) load(); }, 30000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) load(); });
})();

// +EV board: polls /api/ev and renders every bettable price above the
// threshold. Pure display -- all maths is server-side (bookviewer/ev.py).
(function () {
  const rowsEl = document.getElementById("rows");
  const statusEl = document.getElementById("ev-status");
  const minEvEl = document.getElementById("min-ev");
  const POLL_MS = 3000;

  const savedMin = localStorage.getItem("ev-min");
  if (savedMin !== null) minEvEl.value = savedMin;
  minEvEl.addEventListener("change", () => { localStorage.setItem("ev-min", minEvEl.value); tick(); });
  document.querySelectorAll(".ev-sport").forEach((cb) => {
    const saved = localStorage.getItem("ev-sport-" + cb.value);
    if (saved !== null) cb.checked = saved === "1";
    cb.addEventListener("change", () => { localStorage.setItem("ev-sport-" + cb.value, cb.checked ? "1" : "0"); tick(); });
  });

  // Server-saved toggles (/api/settings/ev, settings.json): hours to start,
  // max odds, fair hold cutoff. Blank = off (the cutoff: its 10c default).
  const settingEls = [...document.querySelectorAll(".ev-setting")];
  function showSettings(st) {
    for (const el of settingEls) {
      if (document.activeElement === el) continue;
      const v = st[el.dataset.key];
      el.value = v === null || v === undefined ? "" : v;
    }
  }
  fetch("/api/settings/ev").then((r) => r.json()).then(showSettings).catch(() => {});
  settingEls.forEach((el) => el.addEventListener("change", async () => {
    try {
      const res = await fetch("/api/settings/ev", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ [el.dataset.key]: el.value === "" ? null : Number(el.value) }),
      });
      if (res.ok) { el.blur(); showSettings(await res.json()); }
    } catch (e) { /* next change retries */ }
    tick();
  }));

  const fmtTime = (iso) => new Date(iso).toLocaleString("en-AU", {
    timeZone: "Australia/Sydney", weekday: "short", hour: "2-digit", minute: "2-digit",
  });
  const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

  // Click a row (anywhere but its links) to drop open its breakdown under it
  // (ev_detail.js), refreshed with the board; click again to close.
  let shown = [];
  let open = null; // {id, sport, bookie, data}
  const COLS = 11;

  function mountDrop() {
    rowsEl.querySelectorAll("tr.ev-drop").forEach((tr) => tr.remove());
    if (!open) return;
    const i = shown.findIndex((r) => r.detail_id === open.id);
    const tr = i >= 0 && rowsEl.querySelector(`tr[data-i="${i}"]`);
    const r = shown[i];
    if (tr) tr.after(window.EvDetail.build(open.data, open.bookie, COLS,
      { sport: r.sport, key: r.key, align_key: r.align_key, source: "board" }));
  }

  async function loadDrop() {
    if (!open) return;
    const want = open;
    try {
      const res = await fetch(`/api/ev/detail?sport=${encodeURIComponent(want.sport)}&id=${encodeURIComponent(want.id)}`);
      if (res.ok && open === want) {
        want.data = await res.json();
        mountDrop();
      }
    } catch (e) { /* next tick retries */ }
  }

  rowsEl.addEventListener("click", (e) => {
    if (e.target.closest("a") || e.target.closest("tr.ev-drop")) return;
    const tr = e.target.closest("tr[data-i]");
    const r = tr && shown[Number(tr.dataset.i)];
    if (!r || !r.detail_id) return;
    open = open && open.id === r.detail_id ? null : { id: r.detail_id, sport: r.sport, bookie: r.bookie, data: null };
    mountDrop();
    loadDrop();
  });

  function render(data) {
    const rows = data.rows || [];
    shown = rows;
    if (!rows.length) {
      rowsEl.innerHTML = '<tr><td class="empty" colspan="11">No +EV prices at this threshold right now.</td></tr>';
    } else {
      rowsEl.innerHTML = rows.map((r, i) => {
        const pct = (r.ev * 100).toFixed(2);
        const others = Object.entries(r.other_prices || {})
          .sort((a, b) => b[1] - a[1]).slice(0, 6)
          .map(([b, p]) => `${esc(b === "fourcodds" ? "4codds" : b === "bestbook" ? "BestBook" : b === "fourcasters" ? "4casters" : b === "polymarket_us" ? "Poly US" : b)} ${p.toFixed(2)}`).join(", ");
        const book = r.url ? `<a href="${esc(r.url)}" target="_blank" rel="noopener">${esc(r.bookie)}</a>` : esc(r.bookie);
        const net = Math.abs(r.net_price - r.price) > 1e-9 ? ` <span class="muted">(net ${r.net_price.toFixed(3)})</span>` : "";
        return `<tr class="ev-clickable ${r.ev >= 0.03 ? "ev-big" : ""} ${open && open.id === r.detail_id ? "ev-open" : ""}" data-i="${i}">
          <td class="num ev-pos">+${pct}%</td>
          <td>${esc(r.sport.toUpperCase())}</td>
          <td><a href="/match?sport=${esc(r.sport)}&key=${encodeURIComponent(r.key)}" target="_blank">${esc(r.match)}</a></td>
          <td>${esc(fmtTime(r.start))}</td>
          <td>${esc(r.market)}</td>
          <td><b>${esc(r.outcome)}</b></td>
          <td>${book}</td>
          <td class="num">${r.price.toFixed(2)}${net}</td>
          <td class="num">${r.fair_price.toFixed(3)} <span class="muted">(${(r.fair_prob * 100).toFixed(1)}%)</span></td>
          <td class="src">${esc(r.sources.map((s) => (s === "fourcodds" ? "4codds" : s === "bestbook" ? "BestBook" : s === "fourcasters" ? "4casters" : s === "polymarket_us" ? "Poly US" : s)).join(", "))}</td>
          <td class="others">${others}</td>
        </tr>`;
      }).join("");
    }
    mountDrop();
    const parts = [];
    for (const [sport, st] of Object.entries(data.status || {})) {
      const books = Object.entries(st.books).map(([b, s]) => {
        const cls = s.error ? "bad" : (s.events ? "ok" : "idle");
        const age = s.age === null ? "" : ` ${s.age}s`;
        return `<span class="${cls}" title="${s.events} fixtures in window${s.error ? ", last fetch failed" : ""}">${esc(b)}:${s.events}${age}</span>`;
      }).join(" ");
      parts.push(`<b>${esc(sport.toUpperCase())}</b> ${st.matches} matched &middot; ${books}`);
    }
    statusEl.innerHTML = `${rows.length} +EV prices &middot; ` + parts.join(" &nbsp;|&nbsp; ");
  }

  let inflight = false;
  async function tick() {
    if (inflight) return;
    inflight = true;
    try {
      const sports = [...document.querySelectorAll(".ev-sport")].filter((c) => c.checked).map((c) => c.value);
      const res = await fetch(`/api/ev?min_ev=${encodeURIComponent(minEvEl.value || "0")}&sports=${sports.join(",")}`);
      if (res.ok) {
        render(await res.json());
        loadDrop();
      }
      else statusEl.textContent = `Server error ${res.status}`;
    } catch (e) {
      statusEl.textContent = "Server unreachable";
    } finally {
      inflight = false;
    }
  }
  tick();
  setInterval(tick, POLL_MS);
})();

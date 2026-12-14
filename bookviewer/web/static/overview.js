// Overview grid: polls /api/overview and repaints the live board. A row opens
// the match's detail sheet; the Polymarket cell (when the match lists on
// Polymarket) opens that match's live order book. The bottom bar shows each
// book's "Xs ago" refresh age, ticking live.
"use strict";

const REFRESH_MS = 2000;
const rowsEl = document.getElementById("rows");
const statusEl = document.getElementById("statusbar");
const loadLiveEl = document.getElementById("load-live");
const pctEl = document.getElementById("as-percentage");
const scanEnabledEl = document.getElementById("scan-horizon-enabled");
const scanHoursEl = document.getElementById("scan-horizon-hours");
const COLSPAN = window.BOOKIE_COUNT + 5;
const POLY_COL = window.POLY_COLUMN;

let lastBookies = [];
let lastMatched = 0;
let lastError = null;

loadLiveEl.checked = localStorage.getItem("load_live") === "1";
// Implied-probability view is on by default; only an explicit opt-out ("0")
// turns it off.
pctEl.checked = localStorage.getItem("as_percentage") !== "0";
// Scan horizon is on by default (matches DataStore.DEFAULT_SCAN_HORIZON_HOURS'
// server-side default); only an explicit opt-out ("0") turns it off.
scanEnabledEl.checked = localStorage.getItem("scan_horizon_enabled") !== "0";
scanHoursEl.value = localStorage.getItem("scan_horizon_hours") || "36";
loadLiveEl.addEventListener("change", () => {
  localStorage.setItem("load_live", loadLiveEl.checked ? "1" : "0");
  refresh();
});
pctEl.addEventListener("change", () => {
  localStorage.setItem("as_percentage", pctEl.checked ? "1" : "0");
});
scanEnabledEl.addEventListener("change", () => {
  localStorage.setItem("scan_horizon_enabled", scanEnabledEl.checked ? "1" : "0");
  refresh();
});
scanHoursEl.addEventListener("change", () => {
  localStorage.setItem("scan_horizon_hours", scanHoursEl.value);
  refresh();
});

function cell(text, className) {
  const td = document.createElement("td");
  td.textContent = text;
  if (className) td.className = className;
  return td;
}

function openDetail(key, ev) {
  const pct = pctEl.checked ? "1" : "0";
  const url = `/match?key=${encodeURIComponent(key)}&pct=${pct}&sport=${encodeURIComponent(window.SPORT)}`;
  // Ctrl/Cmd-click (or middle-click) opens the detail sheet in a new tab, like
  // a normal browser link; a plain click navigates in place.
  if (ev && (ev.ctrlKey || ev.metaKey || ev.button === 1)) {
    window.open(url, "_blank", "noopener");
  } else {
    window.location = url;
  }
}

// Wire a cell so a plain click navigates to the match detail, while
// Ctrl/Cmd-click or middle-click opens it in a new tab (middle-click fires
// "auxclick", not "click").
function bindOpenDetail(td, key) {
  td.addEventListener("click", (e) => openDetail(key, e));
  td.addEventListener("auxclick", (e) => {
    if (e.button === 1) openDetail(key, e);
  });
}

function openBook(eventId, title) {
  const url = `/book?event_id=${encodeURIComponent(eventId)}&title=${encodeURIComponent(title)}`;
  window.open(url, "_blank", "noopener");
}

function renderRows(rows) {
  const frag = document.createDocumentFragment();
  if (!rows.length) {
    const tr = document.createElement("tr");
    const td = cell("No matched games yet…", "empty");
    td.colSpan = COLSPAN;
    tr.appendChild(td);
    frag.appendChild(tr);
    rowsEl.replaceChildren(frag);
    return;
  }
  for (const r of rows) {
    const tr = document.createElement("tr");
    tr.className = "match-row";

    const matchTd = cell(r.match + r.scanned_suffix, "click");
    if (r.is_live) matchTd.classList.add("live");
    if (r.scan_disabled) {
      matchTd.classList.add("scan-disabled");
      matchTd.title = "Starts beyond the scan horizon -- background market scan skipped. Click to fetch its markets now.";
    }
    bindOpenDetail(matchTd, r.key);
    tr.appendChild(matchTd);

    const vol = cell(r.volume, "click");
    bindOpenDetail(vol, r.key);
    tr.appendChild(vol);
    const comp = cell(r.competition, "click");
    bindOpenDetail(comp, r.key);
    tr.appendChild(comp);

    r.bookie_flags.forEach((flag, i) => {
      const td = cell(flag, flag ? "bookie" : "center");
      if (flag && r.unmatched) td.classList.add("unmatched");
      if (i === POLY_COL && r.poly_event_id) {
        td.classList.add("poly-cell");
        td.title = "Open Polymarket order book";
        td.addEventListener("click", () => openBook(r.poly_event_id, r.match));
      } else {
        td.classList.add("click");
        bindOpenDetail(td, r.key);
      }
      tr.appendChild(td);
    });

    const arbTd = cell(r.arb_text, r.arb_tier || null);
    if (r.arb_tier) {
      arbTd.classList.add("click");
      arbTd.title = "Double-click for a staking plan";
      arbTd.addEventListener("dblclick", () =>
        openArbPlan({
          sport: window.SPORT,
          key: r.key,
          alignKey: "match_winner",
          arbMarketId: null,
          title: r.match,
        })
      );
    }
    tr.appendChild(arbTd);
    const starts = cell(r.starts, "click");
    bindOpenDetail(starts, r.key);
    tr.appendChild(starts);
    frag.appendChild(tr);
  }
  rowsEl.replaceChildren(frag);
}

function ago(epoch) {
  if (!epoch) return "…";
  const s = Math.max(0, Math.round(Date.now() / 1000 - epoch));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  return m < 60 ? `${m}m ${s % 60}s` : `${Math.floor(m / 60)}h ${m % 60}m`;
}

async function ackBook(id, span) {
  // Acknowledge this book's error for the session: it stays red, but the
  // server stops re-logging the failure (logs a one-line acknowledgement).
  try {
    await fetch(
      `/api/ack_error?sport=${encodeURIComponent(window.SPORT)}&bookie=${encodeURIComponent(id)}`,
      { method: "POST" }
    );
  } catch (_) {
    /* ignore -- the next poll reflects the acknowledged state anyway */
  }
  // Optimistic: update the tooltip now rather than waiting for the next poll.
  span.title = "Fetch failing — acknowledged (details in stdout/logs)";
}

function renderStatus() {
  const frag = document.createDocumentFragment();
  const matched = document.createElement("span");
  matched.className = "matched";
  matched.textContent = `${lastMatched} matched`;
  frag.appendChild(matched);
  // lastError is now only a client-side "couldn't reach the server" banner;
  // per-book fetch/scan errors are shown by painting the book's name red below.
  if (lastError) {
    const e = document.createElement("span");
    e.className = "err";
    e.textContent = lastError;
    frag.appendChild(e);
  }
  for (const b of lastBookies) {
    const span = document.createElement("span");
    span.className = "book";
    const age = ago(b.updated);
    // Flag a book that hasn't refreshed in a while (2x its ~15s cadence).
    const stale = b.updated && Date.now() / 1000 - b.updated > 40;
    if (stale) span.classList.add("stale");
    // A book currently failing its fetch/scan shows red; double-click to
    // acknowledge (keeps it red, quiets the repeated server log).
    if (b.error) {
      span.classList.add("error");
      span.title = b.acked
        ? "Fetch failing — acknowledged (details in stdout/logs)"
        : "Fetch failing — double-click to acknowledge (details in stdout/logs)";
      span.addEventListener("dblclick", () => ackBook(b.id, span));
    }
    const name = document.createElement("b");
    name.textContent = b.name;
    span.appendChild(name);
    span.appendChild(document.createTextNode(` ${b.events} · ${age}`));
    frag.appendChild(span);
  }
  statusEl.replaceChildren(frag);
}

async function refresh() {
  // A backgrounded tab keeps its interval running -- skip the network poll
  // while hidden so forgotten tabs stop hammering /api/overview. We repaint on
  // visibilitychange below, so returning to the tab refreshes immediately.
  if (document.hidden) return;
  const loadLive = loadLiveEl.checked ? "1" : "0";
  const scanEnabled = scanEnabledEl.checked ? "1" : "0";
  const scanHours = encodeURIComponent(scanHoursEl.value || "36");
  try {
    const resp = await fetch(
      `/api/overview?load_live=${loadLive}&sport=${encodeURIComponent(window.SPORT)}` +
      `&scan_horizon_enabled=${scanEnabled}&scan_horizon_hours=${scanHours}`
    );
    const data = await resp.json();
    renderRows(data.rows);
    lastBookies = data.bookies || [];
    lastMatched = data.matched_count || 0;
    lastError = null; // reached the server -- clear any prior connectivity banner
    renderStatus();
  } catch (err) {
    lastError = `refresh failed: ${err}`;
    renderStatus();
  }
}

refresh();
setInterval(refresh, REFRESH_MS);
setInterval(renderStatus, 1000); // tick the "Xs ago" ages between polls
// Repaint the moment the tab regains focus, rather than waiting up to
// REFRESH_MS for the next tick after skipping polls while hidden.
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) refresh();
});

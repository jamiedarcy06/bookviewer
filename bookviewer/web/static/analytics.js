// Request Log: a live view of every outbound request the server makes -- to
// which bookie, why (moneyline poll / market scan / board fetch / detail sheet
// / order book, each with its sport), for which match, and how it went (status,
// latency, the rolling req/60s rate). Polls /api/analytics incrementally: it
// sends the highest request id it holds and gets only newer ones back, so a
// steady poll ships just the new traffic. Includes the requests we deliberately
// DIDN'T send -- ones a 429 cooldown suppressed -- shown greyed.
//
// The board moves fast, so a row can be CLICKED to track it: it's pinned
// (highlighted) and the scroll position is anchored to it, so incoming rows
// don't slide it out from under you. Click it again (or press Esc) to release.
"use strict";

const REFRESH_MS = 1500;
const CLIENT_MAX = 3000;   // most requests we keep client-side
const RENDER_MAX = 700;    // most rows we paint at once (after filtering)

const rowsEl = document.getElementById("req-rows");
const summaryEl = document.getElementById("summary");
const filtersEl = document.getElementById("outcome-filters");
const statusEl = document.getElementById("statusbar");
const filterEl = document.getElementById("filter");
const liveEl = document.getElementById("live");
const wrapEl = document.querySelector(".table-wrap");

// Newest-first ring of traced requests. `sinceSeq` is the highest id we hold,
// sent back to the server so it only returns what's new.
let buffer = [];
let sinceSeq = 0;
let lastStats = null;
let lastUpdate = 0;
let outcomeFilter = "all";
let selectedSeq = null;    // the pinned/tracked request's seq, or null

// Outcome -> {label, row class}. The class colours the whole row using the
// same palette as the grid (red = failed/errored, yellow = throttled, grey =
// suppressed before it left the process).
const OUTCOMES = {
  ok:             { label: "OK",           cls: "out-ok" },
  "server-error": { label: "Server error", cls: "out-server-error" },
  "rate-limited": { label: "Rate limited", cls: "out-rate-limited" },
  error:          { label: "Error",        cls: "out-error" },
  suppressed:     { label: "Suppressed",   cls: "out-suppressed" },
};
const FILTER_CHIPS = [
  ["all", "All"],
  ["ok", "OK"],
  ["rate-limited", "Rate limited"],
  ["server-error", "Server error"],
  ["error", "Error"],
  ["suppressed", "Suppressed"],
];

function el(tag, className, text) {
  const e = document.createElement(tag);
  if (className) e.className = className;
  if (text !== undefined) e.textContent = text;
  return e;
}

function clockTime(epoch) {
  const d = new Date(epoch * 1000);
  const p = (n) => String(n).padStart(2, "0");
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

function ago(epoch) {
  if (!epoch) return "…";
  const s = Math.max(0, Math.round(Date.now() / 1000 - epoch));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  return m < 60 ? `${m}m` : `${Math.floor(m / 60)}h`;
}

function buildFilterChips() {
  const frag = document.createDocumentFragment();
  for (const [key, label] of FILTER_CHIPS) {
    const chip = el("span", "fchip", label);
    if (key === outcomeFilter) chip.classList.add("active");
    chip.dataset.key = key;
    chip.addEventListener("click", () => {
      outcomeFilter = key;
      buildFilterChips();
      render();
    });
    frag.appendChild(chip);
  }
  filtersEl.replaceChildren(frag);
}

function tile(k, v, sub, warn) {
  const t = el("div", "stat-tile" + (warn ? " warn" : ""));
  t.appendChild(el("div", "k", k));
  t.appendChild(el("div", "v", String(v)));
  if (sub) t.appendChild(el("div", "sub", sub));
  return t;
}

function breakdownLine(label, counts) {
  const line = el("div", "line");
  line.appendChild(el("span", "lbl", label));
  const entries = Object.entries(counts).sort((a, b) => b[1] - a[1]);
  if (!entries.length) {
    line.appendChild(el("span", "chip", "—"));
    return line;
  }
  for (const [name, n] of entries.slice(0, 12)) {
    const chip = el("span", "chip");
    chip.appendChild(document.createTextNode(name + " "));
    chip.appendChild(el("b", null, String(n)));
    line.appendChild(chip);
  }
  return line;
}

function renderSummary() {
  if (!lastStats) return;
  const s = lastStats;
  const o = s.per_outcome || {};
  const errors = (o["server-error"] || 0) + (o["error"] || 0);
  const cooldownBooks = Object.keys(s.cooldowns || {});
  const frag = document.createDocumentFragment();

  frag.appendChild(tile("req / 60s", s.windowed_total || 0));
  frag.appendChild(tile("ok", o.ok || 0));
  frag.appendChild(tile("errors", errors, "5xx + network", errors > 0));
  frag.appendChild(tile("rate limited", o["rate-limited"] || 0, null, (o["rate-limited"] || 0) > 0));
  frag.appendChild(tile("suppressed", o.suppressed || 0, "held mid-cooldown", (o.suppressed || 0) > 0));
  frag.appendChild(
    tile(
      "cooldowns",
      cooldownBooks.length,
      cooldownBooks.length ? cooldownBooks.join(", ") : "none parked",
      cooldownBooks.length > 0
    )
  );
  frag.appendChild(tile("buffered", `${s.buffered || 0}`, `cap ${s.capacity || 0}`));

  const breakdowns = el("div", "breakdowns");
  breakdowns.appendChild(breakdownLine("why", s.per_reason || {}));
  breakdowns.appendChild(breakdownLine("bookie", s.per_bookie || {}));
  frag.appendChild(breakdowns);

  summaryEl.replaceChildren(frag);
}

function matchesFilter(r) {
  if (outcomeFilter !== "all" && r.outcome !== outcomeFilter) return false;
  const q = filterEl.value.trim().toLowerCase();
  if (!q) return true;
  return (
    (r.bookie && r.bookie.toLowerCase().includes(q)) ||
    (r.bookie_label && r.bookie_label.toLowerCase().includes(q)) ||
    (r.reason && r.reason.toLowerCase().includes(q)) ||
    (r.event && r.event.toLowerCase().includes(q)) ||
    (r.url && r.url.toLowerCase().includes(q)) ||
    (r.method && r.method.toLowerCase().includes(q)) ||
    (r.status && String(r.status).includes(q))
  );
}

function statusText(r) {
  if (r.status) return String(r.status);
  if (r.outcome === "suppressed") return "—";
  if (r.outcome === "error") return "ERR";
  return "—";
}

// Click a row to pin/track it (or release it). Toggling re-renders so the
// highlight and scroll-anchoring apply immediately.
function toggleSelect(seq) {
  selectedSeq = selectedSeq === seq ? null : seq;
  render();
  renderStatus();
}

function renderRows(rows) {
  const frag = document.createDocumentFragment();
  if (!rows.length) {
    const tr = el("tr");
    const td = el("td", "empty", "No requests match.");
    td.colSpan = 9;
    tr.appendChild(td);
    frag.appendChild(tr);
    rowsEl.replaceChildren(frag);
    return;
  }
  for (const r of rows) {
    const meta = OUTCOMES[r.outcome] || { cls: "" };
    const tr = el("tr", meta.cls);
    tr.dataset.seq = r.seq;
    if (r.seq === selectedSeq) tr.classList.add("selected");
    if (r.detail) tr.title = r.detail;
    tr.addEventListener("click", () => toggleSelect(r.seq));

    tr.appendChild(el("td", "time", clockTime(r.ts)));
    tr.appendChild(el("td", "bk", r.bookie_label || r.bookie));
    tr.appendChild(el("td", "reason", r.reason));
    const ev = el("td", "event");
    if (r.event) ev.textContent = r.event;
    else ev.appendChild(el("span", "note", "—"));
    tr.appendChild(ev);
    tr.appendChild(el("td", "method", r.method));
    tr.appendChild(el("td", "center", statusText(r)));
    tr.appendChild(el("td", "num", r.elapsed_ms == null ? "—" : `${r.elapsed_ms} ms`));
    tr.appendChild(el("td", "num", r.rate == null ? "—" : String(r.rate)));

    const url = el("td", "url");
    url.appendChild(document.createTextNode(r.url));
    if (r.detail) {
      url.appendChild(document.createTextNode(" "));
      url.appendChild(el("span", "note", `(${r.detail})`));
    }
    tr.appendChild(url);
    frag.appendChild(tr);
  }
  rowsEl.replaceChildren(frag);
}

// -- scroll anchoring ---------------------------------------------------------
// New rows prepend at the top, which would shove everything down. To keep the
// view steady we pin it to a reference row across the re-render: the tracked
// row if one is selected, else (when the user has scrolled off the top) the
// topmost visible row. At the very top with nothing selected we don't anchor,
// so the newest request keeps showing.
function captureAnchor() {
  let anchorEl = null;
  if (selectedSeq != null) {
    anchorEl = rowsEl.querySelector(`tr[data-seq="${selectedSeq}"]`);
  }
  if (!anchorEl) {
    if (wrapEl.scrollTop <= 4) return null;  // following newest -- don't anchor
    const st = wrapEl.scrollTop;
    for (const tr of rowsEl.children) {
      if (tr.offsetTop + tr.offsetHeight > st) { anchorEl = tr; break; }
    }
  }
  if (!anchorEl || !anchorEl.dataset.seq) return null;
  return { seq: anchorEl.dataset.seq, viewportOffset: anchorEl.offsetTop - wrapEl.scrollTop };
}

function restoreAnchor(anchor) {
  if (!anchor) return;
  const elRow = rowsEl.querySelector(`tr[data-seq="${anchor.seq}"]`);
  if (elRow) wrapEl.scrollTop = elRow.offsetTop - anchor.viewportOffset;
}

function render() {
  const anchor = captureAnchor();
  const filtered = [];
  for (const r of buffer) {
    if (matchesFilter(r)) {
      filtered.push(r);
      if (filtered.length >= RENDER_MAX) break;
    }
  }
  renderRows(filtered);
  restoreAnchor(anchor);
}

function renderStatus() {
  const parts = [];
  if (selectedSeq != null) {
    const r = buffer.find((e) => e.seq === selectedSeq);
    if (r) {
      const who = `${r.bookie_label || r.bookie}${r.event ? " · " + r.event : ""}`;
      parts.push(`▶ tracking ${who} (click again or Esc to release)`);
    }
  }
  parts.push(`${buffer.length} in view`);
  if (lastStats) parts.push(`${lastStats.windowed_total || 0} req/60s`);
  parts.push(`updated ${ago(lastUpdate)} ago`);
  if (!liveEl.checked) parts.push("paused");
  statusEl.textContent = parts.join("  ·  ");
}

async function refresh() {
  if (!liveEl.checked || document.hidden) return;
  try {
    const resp = await fetch(`/api/analytics?since=${sinceSeq}`);
    const data = await resp.json();
    const fresh = data.requests || [];   // newest-first, all newer than sinceSeq
    if (fresh.length) {
      buffer = fresh.concat(buffer);
      if (buffer.length > CLIENT_MAX) buffer.length = CLIENT_MAX;
    }
    lastStats = data.stats || null;
    if (lastStats && lastStats.max_seq != null) sinceSeq = lastStats.max_seq;
    lastUpdate = Date.now() / 1000;
    renderSummary();
    render();
    renderStatus();
  } catch (err) {
    statusEl.textContent = `refresh failed: ${err}`;
  }
}

filterEl.addEventListener("input", render);
liveEl.addEventListener("change", () => {
  if (liveEl.checked) refresh();
  renderStatus();
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && selectedSeq != null) {
    selectedSeq = null;
    render();
    renderStatus();
  }
});
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) refresh();
});

buildFilterChips();
refresh();
setInterval(refresh, REFRESH_MS);
setInterval(renderStatus, 1000);

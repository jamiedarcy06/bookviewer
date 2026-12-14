// Racing overview: same layout as the two-sided grid -- one row per race, a
// "Y" flag per book, an Arb column (back-bookie / lay-Betfair), and the jump
// time. Row click opens the race's field sheet.
"use strict";

const REFRESH_MS = 4000;
const rowsEl = document.getElementById("rows");
const statusEl = document.getElementById("statusbar");
const COLSPAN = (window.BOOKIE_COUNT || 0) + 5;

function cell(text, className) {
  const td = document.createElement("td");
  td.textContent = text;
  if (className) td.className = className;
  return td;
}

function openDetail(key, ev) {
  const url = `/racing/race?key=${encodeURIComponent(key)}`;
  // Ctrl/Cmd-click (or middle-click) opens the field sheet in a new tab, like a
  // normal browser link; a plain click navigates in place.
  if (ev && (ev.ctrlKey || ev.metaKey || ev.button === 1)) {
    window.open(url, "_blank", "noopener");
  } else {
    window.location = url;
  }
}

// Wire a cell so a plain click navigates to the race detail, while
// Ctrl/Cmd-click or middle-click opens it in a new tab (middle-click fires
// "auxclick", not "click").
function bindOpenDetail(td, key) {
  td.addEventListener("click", (e) => openDetail(key, e));
  td.addEventListener("auxclick", (e) => {
    if (e.button === 1) openDetail(key, e);
  });
}

// A race stays on the board until a few minutes after it ACTUALLY goes off
// (Betfair), so a late one counts on into the negative ("-2m10s" = 2m10s past
// its time and not off yet); once off it reads "off".
function fmtCountdown(epoch, off) {
  if (off) return "off";
  let secs = epoch - Math.floor(Date.now() / 1000);
  const sign = secs < 0 ? "-" : "";
  secs = Math.abs(secs);
  const m = Math.floor(secs / 60), s = secs % 60;
  if (m >= 60) return `${sign}${Math.floor(m / 60)}h${m % 60}m`;
  return `${sign}${m}m${s < 10 ? "0" : ""}${s}s`;
}

function renderRows(rows) {
  const frag = document.createDocumentFragment();
  if (!rows.length) {
    const tr = document.createElement("tr");
    const td = cell("No races jumping soon.", "empty");
    td.colSpan = COLSPAN;
    tr.appendChild(td);
    frag.appendChild(tr);
    rowsEl.replaceChildren(frag);
    return;
  }
  for (const r of rows) {
    const tr = document.createElement("tr");
    tr.className = "race-row";

    // Race code (T/H/G) as a small badge, so the three codes are told apart at
    // a glance now that they share one board.
    const codeTd = cell(r.code || "", "click code-cell");
    if (r.race_type) codeTd.classList.add(`code-${r.race_type}`);
    bindOpenDetail(codeTd, r.key);
    tr.appendChild(codeTd);

    const raceTd = cell(r.match, "click");
    bindOpenDetail(raceTd, r.key);
    tr.appendChild(raceTd);

    const country = cell(r.country, "click");
    bindOpenDetail(country, r.key);
    tr.appendChild(country);

    r.bookie_flags.forEach((flag) => {
      const td = cell(flag, flag ? "bookie click" : "center click");
      if (flag && r.unmatched) td.classList.add("unmatched");
      bindOpenDetail(td, r.key);
      tr.appendChild(td);
    });

    const arbTd = cell(r.arb_text, r.arb_tier || null);
    arbTd.classList.add("click");
    bindOpenDetail(arbTd, r.key);
    tr.appendChild(arbTd);

    const starts = document.createElement("td");
    starts.className = "click";
    starts.textContent = r.starts + " ";
    const cd = document.createElement("span");
    cd.className = "cd";
    cd.dataset.epoch = r.start_epoch;
    if (r.off) cd.dataset.off = "1";
    cd.textContent = fmtCountdown(r.start_epoch, r.off);
    starts.appendChild(cd);
    bindOpenDetail(starts, r.key);
    tr.appendChild(starts);

    frag.appendChild(tr);
  }
  rowsEl.replaceChildren(frag);
}

function tickCountdowns() {
  document.querySelectorAll("span.cd").forEach((el) => {
    el.textContent = fmtCountdown(parseInt(el.dataset.epoch, 10), el.dataset.off === "1");
  });
}

function esc(s) {
  return String(s == null ? "" : s);
}

function renderStatus(count, bookies) {
  const frag = document.createDocumentFragment();
  const m = document.createElement("span");
  m.className = "matched";
  m.textContent = `${count} races`;
  frag.appendChild(m);
  for (const b of bookies) {
    const span = document.createElement("span");
    span.className = b.error ? "book error" : b.ok ? "book" : "book no-data";
    const name = document.createElement("b");
    name.textContent = esc(b.bookie);
    span.appendChild(name);
    span.appendChild(document.createTextNode(` ${b.races}`));
    frag.appendChild(span);
  }
  statusEl.replaceChildren(frag);
}

async function refresh() {
  if (document.hidden) return;
  try {
    const resp = await fetch("/api/racing/overview");
    const data = await resp.json();
    renderRows(data.rows || []);
    renderStatus(data.race_count || 0, data.bookies || []);
  } catch (_) {
    /* transient -- keep last render */
  }
}

refresh();
setInterval(refresh, REFRESH_MS);
setInterval(tickCountdowns, 1000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });

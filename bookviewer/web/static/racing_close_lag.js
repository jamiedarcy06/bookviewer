// Close lag: how long each book keeps taking bets after the off, from its own
// open/closed flag (history's book_close) against Betfair's jump. Rows come
// raw (one per race per book) and are summarised here so the filters -- code,
// and the max poll gap bracketing the close -- apply without a round trip.
"use strict";

const REFRESH_MS = 60000;
// "Open after" above this counts as still open after the off: Betfair's own off
// is only known to within its ~1.5s poll, and it can lag the start a second.
const AFTER_OFF_SECONDS = 2;
const WORST_ROWS = 60;
const summaryEl = document.getElementById("summary-rows");
const worstEl = document.getElementById("worst-rows");
const statusEl = document.getElementById("statusbar");
const gapEl = document.getElementById("max-gap");
const refEl = document.getElementById("reference");
const codeEls = { T: document.getElementById("code-T"), H: document.getElementById("code-H"), G: document.getElementById("code-G") };
let data = [];

function store(k, v) {
  try {
    localStorage.setItem(k, v);
  } catch (_) {
    /* not persisted -- fine */
  }
}
function load(k) {
  try {
    return localStorage.getItem(k);
  } catch (_) {
    return null;
  }
}

for (const [c, el] of Object.entries(codeEls)) {
  el.checked = load("close_lag_code_" + c) !== "0";
  el.addEventListener("change", () => {
    store("close_lag_code_" + c, el.checked ? "1" : "0");
    render();
  });
}
const savedGap = load("close_lag_max_gap");
if (savedGap != null && [...gapEl.options].some((o) => o.value === savedGap)) gapEl.value = savedGap;
gapEl.addEventListener("change", () => {
  store("close_lag_max_gap", gapEl.value);
  render();
});
const savedRef = load("close_lag_reference");
if (savedRef != null && [...refEl.options].some((o) => o.value === savedRef)) refEl.value = savedRef;
refEl.addEventListener("change", () => {
  store("close_lag_reference", refEl.value);
  render();
});

// Re-base every row on the field's close: the median book's first closed
// sighting on that race (needs 3+ books seen closed), so a race where
// Betfair suspended late doesn't make every book look slow.
function rebaseOnField(rows) {
  const byRace = new Map();
  for (const r of rows) {
    if (r.closed_by == null) continue;
    if (!byRace.has(r.key)) byRace.set(r.key, []);
    byRace.get(r.key).push(r.closed_by);
  }
  const out = [];
  for (const r of rows) {
    const closes = byRace.get(r.key) || [];
    if (closes.length < 3) continue;
    const ref = median(closes);
    out.push({
      ...r,
      open_after: r.open_after == null ? null : r.open_after - ref,
      closed_by: r.closed_by == null ? null : r.closed_by - ref,
    });
  }
  return out;
}

function cell(text, cls) {
  const td = document.createElement("td");
  if (cls) td.className = cls;
  td.textContent = text == null ? "" : text;
  return td;
}

function secs(v) {
  if (v == null) return "";
  return (v > 0 ? "+" : "") + v + "s";
}

function median(xs) {
  if (!xs.length) return null;
  const s = [...xs].sort((a, b) => a - b);
  const m = Math.floor(s.length / 2);
  return s.length % 2 ? s[m] : Math.round((s[m - 1] + s[m]) / 2);
}

function pct(n, d) {
  return d ? Math.round((100 * n) / d) + "%" : "";
}

// A row counts when the book was seen open (and, under a max gap, seen closed
// within that many seconds of its last open sighting -- the close is then
// pinned to that window).
function usable(r, maxGap) {
  if (r.open_after == null) return false;
  if (!maxGap) return true;
  return r.closed_by != null && r.closed_by - r.open_after <= maxGap;
}

function linkRow(tr, key) {
  const url = "/racing/history/race?key=" + encodeURIComponent(key);
  for (const td of tr.children) td.classList.add("click");
  tr.addEventListener("click", (e) => {
    if (e.ctrlKey || e.metaKey) window.open(url, "_blank", "noopener");
    else window.location = url;
  });
  tr.addEventListener("auxclick", (e) => {
    if (e.button === 1) window.open(url, "_blank", "noopener");
  });
}

function render() {
  const maxGap = Number(gapEl.value) || 0;
  const base = refEl.value === "field" ? rebaseOnField(data) : data;
  const rows = base.filter((r) => (codeEls[r.code] ? codeEls[r.code].checked : true) && usable(r, maxGap));

  const byBook = new Map();
  for (const r of rows) {
    if (!byBook.has(r.book)) byBook.set(r.book, []);
    byBook.get(r.book).push(r);
  }
  const books = [...byBook.entries()].map(([book, rs]) => {
    const after = rs.map((r) => r.open_after);
    const worst = rs.reduce((a, b) => (b.open_after > a.open_after ? b : a));
    return {
      book,
      n: rs.length,
      open: after.filter((v) => v > AFTER_OFF_SECONDS).length,
      ge10: after.filter((v) => v >= 10).length,
      ge30: after.filter((v) => v >= 30).length,
      medianAfter: median(after),
      medianClosed: median(rs.filter((r) => r.closed_by != null).map((r) => r.closed_by)),
      worst,
    };
  });
  books.sort((a, b) => b.open / b.n - a.open / a.n || (b.medianAfter ?? -1e9) - (a.medianAfter ?? -1e9));

  const sfrag = document.createDocumentFragment();
  if (!books.length) {
    const tr = document.createElement("tr");
    const td = cell("Nothing recorded yet -- races appear here once a book has been seen open and then closed around a recorded off.", "empty");
    td.colSpan = 8;
    tr.appendChild(td);
    sfrag.appendChild(tr);
  }
  for (const b of books) {
    const tr = document.createElement("tr");
    tr.className = "history-row";
    const share = cell(pct(b.open, b.n) + " (" + b.open + ")", "center");
    if (b.open / b.n >= 0.25) share.classList.add("lag-hot");
    tr.append(
      cell(b.book),
      cell(b.n, "center"),
      share,
      cell(pct(b.ge10, b.n), "center"),
      cell(pct(b.ge30, b.n), "center"),
      cell(secs(b.medianAfter), "center"),
      cell(secs(b.medianClosed), "center"),
      cell(secs(b.worst.open_after) + " · " + b.worst.race, "center")
    );
    tr.lastChild.title = b.worst.day + " " + b.worst.time;
    linkRow(tr, b.worst.key);
    sfrag.appendChild(tr);
  }
  summaryEl.replaceChildren(sfrag);

  const worst = rows
    .filter((r) => r.open_after > AFTER_OFF_SECONDS)
    .sort((a, b) => b.open_after - a.open_after)
    .slice(0, WORST_ROWS);
  const wfrag = document.createDocumentFragment();
  if (!worst.length) {
    const tr = document.createElement("tr");
    const td = cell("No book seen open after the off yet.", "empty");
    td.colSpan = 8;
    tr.appendChild(td);
    wfrag.appendChild(tr);
  }
  for (const r of worst) {
    const tr = document.createElement("tr");
    tr.className = "history-row";
    const code = cell(r.code, "code-cell");
    if (r.race_type) code.classList.add("code-" + r.race_type);
    tr.append(
      code,
      cell(r.race),
      cell(r.day + " " + r.time),
      cell(r.book),
      cell(secs(r.open_after), "center lag-hot"),
      cell(secs(r.closed_by), "center"),
      cell((r.open_status || "?") + " → " + (r.closed_status || "not seen closed")),
      cell(secs(r.late), "center")
    );
    linkRow(tr, r.key);
    wfrag.appendChild(tr);
  }
  worstEl.replaceChildren(wfrag);

  const races = new Set(rows.map((r) => r.key)).size;
  statusEl.textContent =
    races + " races with a recorded off · " + rows.length + " book closes counted" +
    (maxGap ? " (bracketed within " + maxGap + "s)" : "") +
    (refEl.value === "field" ? " · measured from the field's close" : " · measured from Betfair's off") +
    " · " + data.length + " recorded";
}

async function refresh() {
  if (document.hidden) return;
  try {
    const resp = await fetch("/api/racing/close-lag");
    data = (await resp.json()).rows || [];
    render();
  } catch (_) {
    /* transient -- keep the last render */
  }
}

refresh();
setInterval(refresh, REFRESH_MS);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) refresh();
});

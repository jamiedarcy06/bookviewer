// Arb durations: how long each arb stays open, from the history's arb spells
// (one per continuous stretch, timed to the live-arb pass). Rows come raw and
// are summarised here so the filters apply without a round trip.
"use strict";

const REFRESH_MS = 30000;
const RECENT_ROWS = 100;
const summaryEl = document.getElementById("summary-rows");
const recentEl = document.getElementById("recent-rows");
const statusEl = document.getElementById("statusbar");
const groupEl = document.getElementById("group-by");
const groupHeadEl = document.getElementById("group-head");
const marketEl = document.getElementById("market");
const gapEl = document.getElementById("max-gap");
const checks = {
  green: document.getElementById("green-only"),
  stale: document.getElementById("drop-stale"),
  atOff: document.getElementById("drop-at-off"),
};
const codeEls = { T: document.getElementById("code-T"), H: document.getElementById("code-H"), G: document.getElementById("code-G") };
const MARKET_LABEL = { win: "Win", place: "Place", win_post_off: "After off" };
// Which side moved to close the spell (racing_history.close_moved): the back
// book was the stale quote, or Betfair's lay was.
const CLOSED_BY_LABEL = {
  back: "Back book moved",
  lay: "Betfair moved",
  both: "Both moved",
  neither: "Neither moved",
  off: "Race went off",
  gone: "Race left board",
};
const CLOSED_BY_ORDER = [...Object.values(CLOSED_BY_LABEL), "Still open", "Not recorded"];

function closedBy(r) {
  if (r.close_moved) return CLOSED_BY_LABEL[r.close_moved] || r.close_moved;
  return r.duration == null ? "Still open" : "Not recorded";
}

function money(v) {
  return v == null ? "?" : "$" + (v >= 100 ? Math.round(v) : v.toFixed(2));
}

// The stale-quote evidence recorded when the spell opened.
function evidence(r) {
  if (r.back_moved_age == null && r.lay_moved_age == null && r.lay_size == null && r.bf_matched_60s == null) return "";
  const parts = [
    "Back price last moved " + (r.back_moved_age == null ? "not since start" : secs(r.back_moved_age) + " before"),
    "Betfair lay last moved " + (r.lay_moved_age == null ? "not since start" : secs(r.lay_moved_age) + " before"),
    "Lay size " + money(r.lay_size),
    "Betfair matched " + (r.bf_matched_60s == null ? "? (no stream)" : money(r.bf_matched_60s)) + " on it in the minute before",
  ];
  if (r.bf_last_trade_price != null) parts.push("Last trade @" + r.bf_last_trade_price + ", " + secs(r.bf_last_trade_age) + " before");
  return "At open:\n" + parts.join("\n");
}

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

for (const [name, el] of [...Object.entries(checks), ...Object.entries(codeEls).map(([c, el]) => ["code_" + c, el])]) {
  const saved = load("arb_dur_" + name);
  if (saved != null) el.checked = saved === "1";
  el.addEventListener("change", () => {
    store("arb_dur_" + name, el.checked ? "1" : "0");
    render();
  });
}
for (const [name, el] of [["group", groupEl], ["market", marketEl], ["gap", gapEl]]) {
  const saved = load("arb_dur_" + name);
  if (saved != null && [...el.options].some((o) => o.value === saved)) el.value = saved;
  el.addEventListener("change", () => {
    store("arb_dur_" + name, el.value);
    render();
  });
}

function cell(text, cls) {
  const td = document.createElement("td");
  if (cls) td.className = cls;
  td.textContent = text == null ? "" : text;
  return td;
}

function secs(v) {
  if (v == null) return "";
  if (v >= 120) return Math.floor(v / 60) + "m " + String(Math.round(v % 60)).padStart(2, "0") + "s";
  return (v < 10 ? v.toFixed(1) : Math.round(v)) + "s";
}

function edge(v) {
  return v == null ? "" : (v * 100).toFixed(1) + "%";
}

function quantile(sorted, q) {
  if (!sorted.length) return null;
  const pos = (sorted.length - 1) * q;
  const lo = Math.floor(pos);
  const hi = Math.ceil(pos);
  return sorted[lo] + (sorted[hi] - sorted[lo]) * (pos - lo);
}

function pct(n, d) {
  return d ? Math.round((100 * n) / d) + "%" : "";
}

function edgeBucket(e) {
  if (e < 0.005) return "< 0.5%";
  if (e < 0.01) return "0.5–1%";
  if (e < 0.02) return "1–2%";
  if (e < 0.05) return "2–5%";
  return "≥ 5%";
}

function leadBucket(s) {
  if (s == null) return "off not recorded";
  if (s < 60) return "< 1 min";
  if (s < 300) return "1–5 min";
  if (s < 1800) return "5–30 min";
  return "30+ min";
}

const GROUPS = {
  book: { head: "Book", key: (r) => r.book },
  market: { head: "Market", key: (r) => MARKET_LABEL[r.market] || r.market },
  edge: { head: "Peak edge", key: (r) => edgeBucket(r.peak_edge), order: ["< 0.5%", "0.5–1%", "1–2%", "2–5%", "≥ 5%"] },
  code: { head: "Code", key: (r) => r.code || "?" },
  closed: { head: "Closed by", key: closedBy, order: CLOSED_BY_ORDER },
  lead: {
    head: "Opened before off",
    key: (r) => leadBucket(r.before_off),
    order: ["< 1 min", "1–5 min", "5–30 min", "30+ min", "off not recorded"],
  },
};

function filtered() {
  const m = marketEl.value;
  const maxGap = Number(gapEl.value) || 0;
  return data.filter((r) => {
    if (m === "pre" ? r.market === "win_post_off" : r.market !== m) return false;
    if (r.code && codeEls[r.code] && !codeEls[r.code].checked) return false;
    if (checks.green.checked && !r.green) return false;
    if (checks.stale.checked && r.stale) return false;
    if (checks.atOff.checked && r.at_off && m !== "win_post_off") return false;
    if (maxGap && (r.resolution == null || r.resolution > maxGap)) return false;
    return true;
  });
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

function summaryRow(label, rs) {
  const ds = rs.map((r) => r.duration).sort((a, b) => a - b);
  const gaps = rs.map((r) => r.resolution).filter((g) => g != null).sort((a, b) => a - b);
  const longest = rs.reduce((a, b) => (b.duration > a.duration ? b : a));
  const tr = document.createElement("tr");
  tr.className = "history-row";
  tr.append(
    cell(label),
    cell(rs.length, "center"),
    cell(secs(ds.reduce((a, b) => a + b, 0) / ds.length), "center"),
    cell(secs(quantile(ds, 0.5)), "center"),
    cell(secs(quantile(ds, 0.75)), "center"),
    cell(secs(quantile(ds, 0.9)), "center"),
    cell(pct(ds.filter((d) => d <= 2).length, ds.length), "center"),
    cell(pct(ds.filter((d) => d <= 5).length, ds.length), "center"),
    cell(pct(ds.filter((d) => d <= 10).length, ds.length), "center"),
    cell(secs(quantile(gaps, 0.5)), "center"),
    cell(secs(longest.duration) + " · " + longest.race, "center")
  );
  tr.lastChild.title = longest.day + " " + longest.time + " · #" + longest.number + " " + (longest.runner || "") + " · " + longest.book;
  linkRow(tr, longest.key);
  return tr;
}

function render() {
  const rows = filtered();
  const timed = rows.filter((r) => r.duration != null && !r.censored);
  const group = GROUPS[groupEl.value] || GROUPS.book;
  groupHeadEl.textContent = group.head;

  const byKey = new Map();
  for (const r of timed) {
    const k = group.key(r);
    if (!byKey.has(k)) byKey.set(k, []);
    byKey.get(k).push(r);
  }
  let keys = [...byKey.keys()];
  if (group.order) keys.sort((a, b) => group.order.indexOf(a) - group.order.indexOf(b));
  else keys.sort((a, b) => byKey.get(b).length - byKey.get(a).length);

  const sfrag = document.createDocumentFragment();
  if (!timed.length) {
    const tr = document.createElement("tr");
    const td = cell("No arb spells match yet -- they're recorded as arbs open and close on the live board.", "empty");
    td.colSpan = 11;
    tr.appendChild(td);
    sfrag.appendChild(tr);
  } else {
    sfrag.appendChild(summaryRow("All", timed));
    sfrag.lastChild.classList.add("arb-dur-total");
    for (const k of keys) sfrag.appendChild(summaryRow(k, byKey.get(k)));
  }
  summaryEl.replaceChildren(sfrag);

  const rfrag = document.createDocumentFragment();
  for (const r of rows.slice(0, RECENT_ROWS)) {
    const tr = document.createElement("tr");
    tr.className = "history-row";
    const code = cell(r.code, "code-cell");
    if (r.race_type) code.classList.add("code-" + r.race_type);
    const lasted =
      r.duration != null ? secs(r.duration) + (r.censored ? "+" : "") : "open " + secs(r.seen_for) + "+";
    const lastedCell = cell(lasted, "center");
    if (r.censored) lastedCell.title = "Already open when the server started -- lasted at least this long";
    else if (r.duration == null) lastedCell.title = "Still open, or never seen closing (server stopped)";
    const books = r.books.length > 1 ? r.books.join(" → ") : r.book;
    tr.append(
      code,
      cell(r.race),
      cell(r.day + " " + r.time),
      cell("#" + r.number + " " + (r.runner || "")),
      cell(MARKET_LABEL[r.market] || r.market),
      cell(books + (r.stale ? " (stale)" : "")),
      cell(r.back != null ? r.back.toFixed(2) + " / " + r.lay.toFixed(2) : "", "center"),
      cell(edge(r.peak_edge), "center" + (r.green ? " arb-dur-green" : "")),
      lastedCell,
      cell(secs(r.resolution), "center"),
      cell(r.before_off == null ? "" : secs(Math.abs(r.before_off)) + (r.before_off < 0 ? " after" : ""), "center"),
      cell(closedBy(r), "center")
    );
    const why = evidence(r);
    if (why) tr.lastChild.title = why;
    linkRow(tr, r.key);
    rfrag.appendChild(tr);
  }
  recentEl.replaceChildren(rfrag);

  statusEl.textContent =
    timed.length + " timed spells counted · " + (rows.length - timed.length) + " still open / already open at start · " +
    data.length + " recorded";
}

async function refresh() {
  if (document.hidden) return;
  try {
    const resp = await fetch("/api/racing/arb-durations");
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

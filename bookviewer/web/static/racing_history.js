// Racing History list: every recorded race over the retention window, newest
// first, grouped by day -- result, what the winner paid, and the arbs the board
// showed. Filters are client-side (the list is a few hundred rows a day).
// Row click opens the race's history sheet.
"use strict";

const REFRESH_MS = 60000;
const rowsEl = document.getElementById("rows");
const statusEl = document.getElementById("statusbar");
const filterEl = document.getElementById("filter");
const arbsOnlyEl = document.getElementById("arbs-only");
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

arbsOnlyEl.checked = load("history_arbs_only") === "1";
for (const [c, el] of Object.entries(codeEls)) {
  el.checked = load("history_code_" + c) !== "0";
  el.addEventListener("change", () => {
    store("history_code_" + c, el.checked ? "1" : "0");
    render();
  });
}
arbsOnlyEl.addEventListener("change", () => {
  store("history_arbs_only", arbsOnlyEl.checked ? "1" : "0");
  render();
});
filterEl.addEventListener("input", render);

function cell(text, cls) {
  const td = document.createElement("td");
  if (cls) td.className = cls;
  td.textContent = text == null ? "" : text;
  return td;
}

function price(v) {
  return v == null ? "" : Number(v).toFixed(2);
}

function placingsCell(r) {
  const td = cell("", "placings");
  if (!r.placings || !r.placings.length) {
    td.textContent = r.result_status === "abandoned" ? "Abandoned" : "awaiting result";
    td.classList.add("muted");
    return td;
  }
  r.placings.forEach((pos, i) => {
    if (i) td.appendChild(document.createTextNode("  ·  "));
    pos.forEach((p, j) => {
      if (j) td.appendChild(document.createTextNode(" = "));
      const b = document.createElement("b");
      b.textContent = p.number;
      td.appendChild(b);
      td.appendChild(document.createTextNode(" " + (p.name || "")));
    });
  });
  if (r.result_status === "interim") td.appendChild(document.createTextNode("  (interim)"));
  return td;
}

function render() {
  const q = filterEl.value.trim().toLowerCase();
  const rows = data.filter(
    (r) =>
      (!arbsOnlyEl.checked || r.arb_count > 0) &&
      (!codeEls[r.code] || codeEls[r.code].checked) &&
      (!q || r.race.toLowerCase().includes(q))
  );
  const frag = document.createDocumentFragment();
  if (!rows.length) {
    const tr = document.createElement("tr");
    const td = cell(data.length ? "No races match the filters." : "Nothing recorded yet -- races appear here once they've jumped.", "empty");
    td.colSpan = 12;
    tr.appendChild(td);
    frag.appendChild(tr);
  }
  let day = null;
  for (const r of rows) {
    if (r.day !== day) {
      day = r.day;
      const tr = document.createElement("tr");
      tr.className = "day-row";
      const td = cell(day);
      td.colSpan = 12;
      tr.appendChild(td);
      frag.appendChild(tr);
    }
    const tr = document.createElement("tr");
    tr.className = "history-row";
    const code = cell(r.code, "code-cell");
    if (r.race_type) code.classList.add("code-" + r.race_type);
    tr.append(
      code,
      cell(r.race),
      cell(r.country),
      cell(r.time),
      cell(r.books, "center"),
      placingsCell(r),
      cell(price(r.winner_fixed), "center"),
      cell(price(r.winner_tote), "center"),
      cell(price(r.winner_paid), "center"),
      cell(price(r.winner_bsp), "center"),
      cell(r.arb_count || "", "center")
    );
    const arb = cell(r.best_edge_text, r.arb_tier || null);
    tr.appendChild(arb);
    for (const td of tr.children) td.classList.add("click");
    const url = "/racing/history/race?key=" + encodeURIComponent(r.key);
    tr.addEventListener("click", (e) => {
      if (e.ctrlKey || e.metaKey) window.open(url, "_blank", "noopener");
      else window.location = url;
    });
    tr.addEventListener("auxclick", (e) => {
      if (e.button === 1) window.open(url, "_blank", "noopener");
    });
    frag.appendChild(tr);
  }
  rowsEl.replaceChildren(frag);
  const withArb = data.filter((r) => r.arb_count > 0).length;
  const resulted = data.filter((r) => r.placings && r.placings.length).length;
  statusEl.textContent =
    rows.length + " shown · " + data.length + " races recorded · " + resulted + " resulted · " + withArb + " with an arb";
}

async function refresh() {
  if (document.hidden) return;
  try {
    const resp = await fetch("/api/racing/history");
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

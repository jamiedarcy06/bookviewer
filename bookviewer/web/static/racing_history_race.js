// Racing History sheet for one race: the result and dividends, every arb the
// board showed, a price-movement chart for the selected runner, and the
// CLOSING price grid (last value each book quoted before the race left the
// board) laid out like the live sheet. Click a runner row to chart it.
"use strict";

const key = window.RACE_KEY || "";
const titleEl = document.getElementById("race-title");
const subEl = document.getElementById("race-sub");
const panelsEl = document.getElementById("panels");
const headEl = document.getElementById("sheet-head");
const rowsEl = document.getElementById("sheet-rows");
const statusEl = document.getElementById("statusbar");
const chartRoot = document.getElementById("chart-root");
const pctEl = document.getElementById("as-percentage");

let data = null;
let selected = null; // runner number being charted

try {
  pctEl.checked = localStorage.getItem("as_percentage") !== "0";
} catch (_) {
  pctEl.checked = true;
}
pctEl.addEventListener("change", () => {
  try {
    localStorage.setItem("as_percentage", pctEl.checked ? "1" : "0");
  } catch (_) {
    /* not persisted */
  }
  renderSheet();
});

const SYD = { timeZone: "Australia/Sydney", hour12: false };
function clock(ts, seconds) {
  return new Date(ts * 1000).toLocaleTimeString("en-AU", { ...SYD, hour: "2-digit", minute: "2-digit", second: seconds ? "2-digit" : undefined });
}
function fmtCell(v) {
  if (v == null) return "";
  const n = Number(v);
  const dec = n.toFixed(2);
  const pct = (100 / n).toFixed(1) + "%";
  return pctEl.checked ? pct + " (" + dec + ")" : dec + " (" + pct + ")";
}
// Single representation (no brackets) for the compact tote columns.
function fmtSingle(v) {
  if (v == null) return "";
  return pctEl.checked ? (100 / Number(v)).toFixed(1) + "%" : Number(v).toFixed(2);
}
function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}
function finishBadge(pos) {
  if (!pos) return null;
  return el("span", "finish p" + Math.min(pos, 4), String(pos));
}
// When the race actually went off, from Betfair's market leaving open (one poll's
// precision: it jumped after jump_after and by jump_epoch). Empty for races
// recorded before this was tracked.
function offText() {
  if (!data.jump_epoch) return "";
  if (!data.jump_after) return " · off by " + clock(data.jump_epoch, true);
  // Lateness off the window's lower bound, so it never overstates.
  const late = data.jump_after - data.start_epoch;
  return (
    " · off " + clock(data.jump_after, true) + "–" + clock(data.jump_epoch, true) +
    (late > 0 ? " (" + duration(0, late) + " late)" : "")
  );
}
// Closing line value: the back price vs Betfair's SP on that side (blank until
// Betfair reconciles the market).
function clvText(clv) {
  if (clv == null) return "";
  return (clv >= 0 ? "+" : "") + (clv * 100).toFixed(1) + "%";
}
function duration(a, b) {
  const s = Math.max(0, b - a);
  if (s < 60) return s + "s";
  const m = Math.floor(s / 60);
  return m < 60 ? m + "m" : Math.floor(m / 60) + "h " + (m % 60) + "m";
}

// -- panels: result, dividends, arbs, pools ----------------------------------

function panel(title) {
  const p = el("div", "hist-panel");
  p.appendChild(el("h3", null, title));
  panelsEl.appendChild(p);
  return p;
}

function tableOf(headers, rows) {
  const t = el("table");
  const hr = el("tr");
  for (const h of headers) hr.appendChild(el("th", null, h));
  t.appendChild(hr);
  for (const r of rows) {
    const tr = el("tr", r.cls || null);
    r.cells.forEach((c) => {
      const td = el("td", c.cls || null);
      if (c.node) td.appendChild(c.node);
      else td.textContent = c.text == null ? "" : c.text;
      tr.appendChild(td);
    });
    t.appendChild(tr);
  }
  return t;
}

function renderPanels() {
  panelsEl.replaceChildren();
  const d = data;

  const res = panel("Result");
  if (d.placings && d.placings.length) {
    res.appendChild(
      tableOf(
        ["Pos", "Runner"],
        d.placings.flatMap((pos, i) =>
          pos.map((p) => ({ cells: [{ node: finishBadge(i + 1) }, { text: p.number + " " + p.name }] }))
        )
      )
    );
    if (d.result_status === "interim") res.appendChild(el("div", "muted", "Interim result"));
  } else {
    res.appendChild(el("div", "muted", d.result_status === "abandoned" ? "Abandoned" : "Awaiting the official result."));
  }

  if (d.dividends && d.dividends.length) {
    const div = panel("Dividends (TAB, per $1)");
    div.appendChild(
      tableOf(
        ["Pool", "Runners", "$"],
        d.dividends.map((x) => ({
          cells: [{ text: x.label }, { text: x.selections.join(x.product === "quinella" || x.product === "duet" ? " & " : " – ") }, { text: x.amount.toFixed(2), cls: "num" }],
        }))
      )
    );
  }

  const arbs = panel("Arbs seen" + (d.arbs.length ? " (" + d.arbs.length + ")" : ""));
  if (d.arbs.length) {
    arbs.appendChild(
      tableOf(
        ["Runner", "Market", "Back", "Best", "Back @", "Lay @", "BSP", "CLV", "Last", "Seen", "For", "Back price age"],
        d.arbs.map((a) => ({
          cells: [
            { text: a.number + " " + a.runner },
            { text: a.market },
            { text: a.back_book },
            { text: a.best_edge_text, cls: a.tier },
            { text: a.best_back != null ? a.best_back.toFixed(2) : "", cls: "num" },
            { text: a.best_lay != null ? a.best_lay.toFixed(2) : "", cls: "num" },
            { text: a.bsp != null ? a.bsp.toFixed(2) : "", cls: "num" },
            { text: clvText(a.clv), cls: a.clv == null ? "num" : "num " + (a.clv >= 0 ? "clv-pos" : "clv-neg") },
            { text: a.last_edge_text, cls: "num" },
            { text: clock(a.first_ts, true) + "–" + clock(a.last_ts, true) },
            { text: duration(a.first_ts, a.last_ts) },
            {
              text:
                (a.back_age == null ? "" : duration(0, Math.round(a.back_age)) + (a.stale ? " — likely stale" : "")) +
                (a.at_off ? (a.back_age == null ? "" : " · ") + "appeared at the off — likely in-running" : ""),
              cls: a.stale || a.at_off ? "err" : null,
            },
          ],
        }))
      )
    );
  } else {
    arbs.appendChild(el("div", "muted", "No back/lay arb appeared on this race."));
  }

  // After the off: a book still showing a win price once the race was running,
  // against Betfair's in-running lay. Only real if that book was still taking
  // bets -- this is the record of which books don't close at the jump.
  if (d.post_off && d.post_off.length) {
    const po = panel("After the off (" + d.post_off.length + ")");
    po.appendChild(
      el("div", "muted", "A book still showing a price after the jump vs Betfair's in-running lay. Only an edge if that book was still taking bets.")
    );
    po.appendChild(
      tableOf(
        ["Runner", "Book", "Edge", "Back @", "In-running lay", "First seen", "After off", "Showing for"],
        d.post_off.map((a) => ({
          cells: [
            { text: a.number + " " + a.runner },
            { text: a.back_book },
            { text: a.best_edge_text },
            { text: a.best_back != null ? a.best_back.toFixed(2) : "", cls: "num" },
            { text: a.best_lay != null ? a.best_lay.toFixed(2) : "", cls: "num" },
            { text: clock(a.first_ts, true) },
            { text: a.after_off == null ? "" : "+" + duration(0, a.after_off) },
            { text: duration(a.first_ts, a.last_ts) },
          ],
        }))
      )
    );
  }

  // Each book's own open/closed flag around the off: when it stopped taking
  // bets relative to Betfair's jump (open after = lower bound, closed by =
  // upper bound -- see the Close lag page).
  if (d.book_close && d.book_close.some((b) => b.open_after != null || b.closed_by != null)) {
    const bc = panel("When each book closed");
    const rel = (v) => (v == null ? "" : (v > 0 ? "+" : "") + v + "s");
    bc.appendChild(
      tableOf(
        ["Book", "Open after off", "Closed by", "Status (open → closed)"],
        d.book_close.map((b) => ({
          cells: [
            { text: b.book },
            { text: rel(b.open_after), cls: b.open_after > 2 ? "num err" : "num" },
            { text: rel(b.closed_by), cls: "num" },
            { text: (b.open_status || "?") + " → " + (b.closed_status || "not seen closed") },
          ],
        }))
      )
    );
  }

  if (d.pools && d.pools.length) {
    const pools = panel("Pools at last sighting");
    pools.appendChild(
      tableOf(
        ["Pool", "Size"],
        d.pools.map((p) => ({ cells: [{ text: p.label }, { text: p.total != null ? "$" + Math.round(p.total).toLocaleString() : "", cls: "num" }] }))
      )
    );
  }
}

// -- closing price grid ------------------------------------------------------

function renderSheet() {
  const d = data;
  const books = d.books;
  headEl.replaceChildren(el("th", null, "Runner"));
  const toteCols = d.tote_cols || [];
  const paidHead = el("th", "tote-head", "Tote paid");
  paidHead.title = "The declared tote dividend (TAB's national pool -- every Australian tote product settles on it). 0 = didn't pay.";
  headEl.appendChild(paidHead);
  const bspHead = el("th", "tote-head", "BSP");
  bspHead.title = "Betfair Starting Price -- what a Betfair SP bet on this side was settled at. Blank until Betfair settles the market (a few minutes after the off).";
  headEl.appendChild(bspHead);
  for (const th of window.toteHeads(toteCols)) headEl.appendChild(th);
  for (const b of books) headEl.appendChild(el("th", "bookie-head center", b.label));

  const frag = document.createDocumentFragment();
  for (const m of d.markets) {
    const hdr = el("tr", "category");
    hdr.appendChild(el("td", null, m.label + " — closing"));
    hdr.appendChild(el("td"));
    hdr.appendChild(el("td"));
    for (let i = 0; i < toteCols.length; i++) hdr.appendChild(el("td"));
    for (const b of books) hdr.appendChild(el("td", "center product-tag", (m.products && m.products[b.name]) || ""));
    frag.appendChild(hdr);
    let i = 0;
    for (const r of m.rows) {
      const tr = el("tr", "runner-pick");
      if (i++ % 2) tr.classList.add("alt");
      if (r.finish === 1) tr.classList.add("winner-row");
      if (r.scratched) tr.classList.add("scratched-row");
      if (r.number === selected) tr.classList.add("selected");
      const label = el("td");
      const badge = finishBadge(r.finish);
      if (badge) label.appendChild(badge);
      label.appendChild(el("b", null, String(r.number)));
      label.appendChild(document.createTextNode(" "));
      label.appendChild(window.horseLink(key, r.number, r.name));
      if (r.scratched) label.appendChild(el("small", null, " SCR"));
      tr.appendChild(label);
      const paid = el("td", "tote-cell" + (r.tote_paid ? " tote-paid" : ""));
      if (r.tote_paid != null) paid.textContent = r.tote_paid ? Number(r.tote_paid).toFixed(2) : "–";
      tr.appendChild(paid);
      tr.appendChild(el("td", "tote-cell", r.bsp != null ? Number(r.bsp).toFixed(2) : ""));
      for (const c of window.toteCells(r.totes, toteCols, fmtSingle)) tr.appendChild(c);
      for (const b of books) {
        const c = r.cells[b.name];
        if (!c) {
          tr.appendChild(el("td", "center"));
          continue;
        }
        if (c.scratched) {
          tr.appendChild(el("td", "center muted", "SCR"));
          continue;
        }
        let text = fmtCell(c.price);
        if (c.lay != null) text = fmtCell(c.lay) + "@" + text;
        tr.appendChild(el("td", "center" + (c.is_best ? " best" : ""), text));
      }
      tr.title = "Click to chart #" + r.number + " " + r.name + " — click the name for its horse page";
      tr.addEventListener("click", (e) => {
        if (e.target.closest("a")) return; // the horse link navigates instead
        selected = r.number;
        renderSheet();
        renderChart();
      });
      frag.appendChild(tr);
    }
  }
  rowsEl.replaceChildren(frag);
}

// -- price-movement chart (shared: racing_chart.js) ------------------------

function renderChart() {
  const rows = data.markets.length ? data.markets[0].rows : [];
  const runner = rows.find((r) => r.number === selected);
  if (!runner) {
    chartRoot.hidden = true;
    return;
  }
  const ticks = {};
  for (const [m, byN] of Object.entries(data.ticks || {})) ticks[m] = byN[selected] || {};
  window.drawPriceChart(chartRoot, {
    ticks,
    startEpoch: data.start_epoch,
    jumpEpoch: data.jump_epoch,
    toteProducts: data.tote_products || {},
    title: "#" + runner.number + " " + runner.name,
    subtitle:
      "Sydney time · each line holds its price until the next change · pick a runner, or click one below",
    books: data.books,
    runners: rows.map((r) => ({ number: r.number, name: r.name, scratched: r.scratched })),
    runner: selected,
    onRunner: (n) => {
      selected = n;
      renderSheet();
      renderChart();
    },
  });
}

// -- load --------------------------------------------------------------------

async function load() {
  try {
    data = await (await fetch("/api/racing/history/race?key=" + encodeURIComponent(key))).json();
  } catch (_) {
    titleEl.textContent = "Couldn't load this race";
    return;
  }
  if (data.missing) {
    titleEl.textContent = "Race not in history";
    subEl.textContent = "Races are kept for a few days after they run.";
    return;
  }
  titleEl.textContent = data.venue + " R" + data.race_number + (data.country ? " (" + data.country + ")" : "");
  document.title = "Bookviewer -- " + data.venue + " R" + data.race_number + " history";
  subEl.textContent =
    data.race_type_label + " · Jump " + data.time + " Sydney, " + data.day + offText() + " · " + data.books.length + " books";
  if (selected == null) {
    // Chart the winner if resulted, else the favourite (shortest best win).
    const winner = data.placings && data.placings[0] && data.placings[0][0];
    if (winner) selected = winner.number;
    else if (data.markets.length) {
      let best = null;
      for (const r of data.markets[0].rows) {
        const ps = Object.values(r.cells).filter((c) => c && c.price && !c.scratched).map((c) => c.price);
        const p = ps.length ? Math.max(...ps) : null;
        if (p != null && (best == null || p < best.p)) best = { n: r.number, p };
      }
      selected = best ? best.n : null;
    }
  }
  renderPanels();
  renderSheet();
  renderChart();
  statusEl.textContent =
    "First seen " + clock(data.first_seen) + " · last seen " + clock(data.last_seen) + " · closing prices are each book's last quote before the off";
}

load();
// Keep a still-running race's record fresh; a finished one barely changes.
setInterval(() => {
  if (!document.hidden && data && !(data.placings && data.placings.length)) load();
}, 30000);
window.addEventListener("resize", () => data && renderChart());

// Race field sheet: presents odds exactly like the two-sided match detail
// sheet (detail.js) -- market sections (Win, Place) as a runner-row x
// book-column grid, best price highlighted, a Fair column (Betfair back/lay
// midpoint), Betfair showing lay@back, per-runner Arb column, and the same
// view chrome: an implied-probability-% toggle (on by default), collapse /
// arb-only / hide-Betfair-only filters, bookie "(N)" counts, zebra banding,
// arb-leg bolding, and a top-of-sheet arb digest. The odds only differ from a
// two-sided sheet in being an N-runner field rather than a two-outcome market.
"use strict";

const POLL_MS = 5000;
const key = window.RACE_KEY || "";
const headEl = document.getElementById("sheet-head");
const rowsEl = document.getElementById("sheet-rows");
const titleEl = document.getElementById("race-title");
const jumpedEl = document.getElementById("race-jumped"); // red "JUMPED" flag once off-time passes
const subEl = document.getElementById("race-sub");
const arbEl = document.getElementById("race-arb");
const statusEl = document.getElementById("status"); // top line: global "updated" stamp
const statusBarEl = document.getElementById("statusbar"); // bottom: per-book last-updated
const arbSummaryEl = document.getElementById("arb-summary");
const refreshBtn = document.getElementById("refresh");
const pctEl = document.getElementById("as-percentage");
const bfoEl = document.getElementById("hide-betfair-only");
const collapseEl = document.getElementById("collapse-markets");
const arbOnlyEl = document.getElementById("arb-only");

// Hover text on the extras market headers (market.kind from racing_render).
const MARKET_HINTS = {
  tote:
    "Tote: the pool's current APPROXIMATE dividend, settled at the declared " +
    "dividend after the race -- it moves until the jump and can't be locked or " +
    "arbed. Each column's product is named in this row.",
  fixed:
    "Fixed odds to finish in the top N. 'Fixed' = a standalone bet at that " +
    "book; 'SRM leg' = only offered as a leg of a same-race multi there.",
};

let books = []; // [{name, label}] -- the race's book columns, in column order
let toteCols = []; // [{id, bookie, product}] -- one per tote on offer (racing_render._tote_columns)
let lastData = null; // most recent payload, for instant re-paints on a toggle
let lastBookies = []; // per-book status for the bottom bar's live "Xs ago" ticks
// While "Collapse markets" is on, markets the user has clicked open (by key).
const expandedSections = new Set();

// Toggle state persisted under the SAME localStorage keys the two-sided detail
// sheet uses, so a preference set on either sheet carries across the whole app.
pctEl.checked = localStorage.getItem("as_percentage") !== "0"; // default on
bfoEl.checked = localStorage.getItem("hide_betfair_only") !== "0"; // default on
collapseEl.checked = localStorage.getItem("collapse_markets") === "1";
arbOnlyEl.checked = localStorage.getItem("arb_only") === "1";

// Toggles are pure render concerns here (odds are formatted client-side), so
// they just repaint the last payload -- no re-fetch, unlike the two-sided
// sheet whose server formats the % for it.
function repaint() {
  if (lastData) render(lastData);
}
pctEl.addEventListener("change", () => {
  localStorage.setItem("as_percentage", pctEl.checked ? "1" : "0");
  repaint();
});
bfoEl.addEventListener("change", () => {
  localStorage.setItem("hide_betfair_only", bfoEl.checked ? "1" : "0");
  repaint();
});
collapseEl.addEventListener("change", () => {
  localStorage.setItem("collapse_markets", collapseEl.checked ? "1" : "0");
  // Leaving collapse mode drops any per-market expansions so re-entering it
  // starts fresh (all collapsed) rather than remembering a stale open set.
  if (!collapseEl.checked) expandedSections.clear();
  repaint();
});
arbOnlyEl.addEventListener("change", () => {
  localStorage.setItem("arb_only", arbOnlyEl.checked ? "1" : "0");
  repaint();
});
refreshBtn.addEventListener("click", poll);

// A price cell: decimal with its implied percentage in brackets, or the
// reverse in % mode -- byte-for-byte the format the two-sided sheet uses (see
// props.format_price_number). NOT bolded: emphasis comes from the .best (green
// background) and .arb-leg (bold) classes, same as the two-sided sheet.
function fmtCell(v) {
  if (v == null) return "";
  const n = Number(v);
  const dec = n.toFixed(2);
  const pct = (100 / n).toFixed(1) + "%";
  return pctEl.checked ? pct + " (" + dec + ")" : dec + " (" + pct + ")";
}

// A single representation (no brackets), for the Fair column and the Betfair
// lay side -- matches the two-sided sheet's Fair cell (render._format_fair).
function fmtSingle(v) {
  if (v == null) return "";
  return pctEl.checked ? (100 / Number(v)).toFixed(1) + "%" : Number(v).toFixed(2);
}

// Plain decimal, for hover tooltips / arb-cell text that name the raw price.
function fmt(v) {
  return v == null ? "" : Number(v).toFixed(2);
}

function td(html, cls) {
  const el = document.createElement("td");
  if (cls) el.className = cls;
  el.innerHTML = html;
  return el;
}

function escapeHtml(s) {
  return String(s == null ? "" : s).replace(/[&<>"]/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c])
  );
}

// Books that quote a live (non-scratched) price for this runner -- drives the
// per-book "(N)" header counts and the Hide-Betfair-only filter.
function priceBooks(row) {
  const out = [];
  for (const b of books) {
    const c = row.cells[b.name];
    if (c && c.price != null && !c.scratched && !c.inferred_scratched) out.push(b.name);
  }
  return out;
}

function renderHead() {
  headEl.replaceChildren();
  headEl.appendChild(document.createElement("th")).textContent = "Runner";
  // Fair sits at the leftmost data column, same anchor the two-sided sheet
  // uses when a sport has no Polymarket column (racing never does).
  const fair = document.createElement("th");
  fair.className = "fair-head";
  fair.textContent = "Fair";
  fair.title = "Approximate fair value -- Betfair back/lay midpoint";
  headEl.appendChild(fair);
  // Tote columns sit beside Fair: one per (book, tote product) -- the win tote
  // on Win rows, the place tote on Place rows. Display-only, never arbed.
  for (const th of window.toteHeads(toteCols)) headEl.appendChild(th);
  for (const b of books) {
    const th = document.createElement("th");
    th.className = "bookie-head center";
    th.textContent = b.label;
    const cnt = document.createElement("span");
    cnt.className = "bookie-count";
    th.appendChild(cnt);
    headEl.appendChild(th);
  }
  const arb = document.createElement("th");
  arb.id = "arb-head";
  arb.textContent = "Arb";
  headEl.appendChild(arb);
  const bonus = document.createElement("th");
  bonus.id = "bonus-head";
  bonus.textContent = "Bonus";
  bonus.title =
    "Convert an SNR bonus bet: back this runner with the bonus at a corporate book " +
    "and lay it on Betfair. The figure is how much of the bonus's face value that " +
    "banks as guaranteed cash. Click for the per-book menu.";
  headEl.appendChild(bonus);
}

// -- Bonus column ----------------------------------------------------------
//
// A bonus bet converts on ANY runner with a Betfair lay to hedge against, not
// just the ones that arb -- and the best conversion is usually a long-priced
// runner that doesn't arb at all (retention rises with the back price; see
// racing.bonus_retention). So every eligible runner gets a button showing its
// BEST retention, the column is scannable top-to-bottom to pick the runner, and
// the button's menu picks the book -- which in practice is decided for you by
// whichever book actually issued the bonus, hence a menu rather than an
// auto-choice.

let openMenu = null; // the floating menu element while one is open, else null
// A poll landed while the menu was open, so its repaint was deferred. Repainting
// under an open menu would rebuild the row the menu is anchored to and leave it
// pointing at nothing (and shift prices mid-read), so the sheet is held still
// for the few seconds a menu is up and catches up on close.
let pendingRepaint = false;

// The menu is CREATED and REMOVED per open rather than hidden/shown -- a CSS
// rule that sets `display` unconditionally silently defeats the `hidden`
// attribute, which has cost this app a click-softlock before.
function closeBonusMenu() {
  if (openMenu) {
    openMenu.remove();
    openMenu = null;
    // The 5s poll's repaint is deferred while a menu is open (see render), so
    // catch up the moment it closes.
    if (pendingRepaint) {
      pendingRepaint = false;
      repaint();
    }
  }
}

document.addEventListener("click", (e) => {
  if (openMenu && !openMenu.contains(e.target) && !e.target.closest(".bonus-btn")) closeBonusMenu();
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") closeBonusMenu();
});
window.addEventListener("scroll", closeBonusMenu, true);

function openBonusMenu(btn, row, market, data) {
  closeBonusMenu();
  const menu = document.createElement("div");
  menu.className = "bonus-menu";

  const head = document.createElement("div");
  head.className = "bonus-menu-head";
  head.textContent = "Bonus on #" + row.number + " " + row.name + " — " + market.label;
  menu.appendChild(head);

  const sub = document.createElement("div");
  sub.className = "bonus-menu-sub";
  sub.textContent =
    "Back with the bonus, lay Betfair " + fmt(row.bonus[0].lay) +
    " (−" + ((data.commission || 0) * 100).toFixed(0) + "% comm)";
  menu.appendChild(sub);

  const held = data.bonus_by_bookie || {};
  // Books you actually hold an active bonus on come first -- the retention maths
  // is identical for every book, so the part that decides what you can place
  // today is which ones have credit sitting on them. Ties keep the server's
  // retention order.
  const options = row.bonus.slice().sort((a, b) => (held[b.bookie_key] ? 1 : 0) - (held[a.bookie_key] ? 1 : 0));

  for (const o of options) {
    const mine = held[o.bookie_key];
    const item = document.createElement("button");
    item.type = "button";
    item.className = "bonus-menu-item" + (mine ? " has-bonus" : "");
    const name = document.createElement("span");
    name.className = "bonus-menu-book";
    name.textContent = o.bookie;
    const price = document.createElement("span");
    price.className = "bonus-menu-price";
    price.textContent = "@ " + fmt(o.back);
    const ret = document.createElement("span");
    ret.className = "bonus-menu-ret";
    ret.textContent = o.retention_text;
    item.append(name, price, ret);
    if (mine) {
      // What this book's held bonus is worth, and what converting it banks --
      // the actual dollar answer, not just the rate.
      const have = document.createElement("span");
      have.className = "bonus-menu-have";
      have.textContent =
        "$" + Number(mine.amount).toFixed(0) + " bonus → $" +
        (Number(mine.amount) * o.retention).toFixed(2) +
        (mine.expires_at ? " · expires " + mine.expires_at : "");
      item.appendChild(have);
    }
    // Betfair's place lay can be thin -- a retention you can't actually match in
    // full is worth flagging rather than presenting as a done deal. The win
    // market carries no depth figure, so this only ever shows on Place.
    if (o.lay_size != null && o.lay_size < 50) {
      const thin = document.createElement("span");
      thin.className = "bonus-menu-thin";
      thin.textContent = "only $" + Number(o.lay_size).toFixed(0) + " to lay";
      item.appendChild(thin);
    }
    item.addEventListener("click", () => {
      closeBonusMenu();
      window.openRacingArb({
        title: market.label + ": #" + row.number + " " + row.name,
        market: market.label,
        runner: "#" + row.number + " " + row.name,
        backBookie: o.bookie,
        back: o.back,
        lay: o.lay,
        commission: data.commission || 0,
        edge: 0,
        // Open straight in bonus mode -- that's the whole point of this entry
        // point. Untick it in the window to see the same legs as a cash hedge.
        snr: true,
        // Prefill the face value of the bonus this book is actually holding, so
        // the staking plan is the real one rather than the last amount typed.
        // Undefined for a book with no logged bonus -- the window keeps its own
        // remembered figure then.
        bonusAmount: mine ? mine.amount : undefined,
        cashBack: (data.cash_by_bookie || {})[o.bookie_key],
        cashLay: (data.cash_by_bookie || {}).betfair,
      });
    });
    menu.appendChild(item);
  }

  document.body.appendChild(menu);
  // Anchor under the button, nudged back inside the viewport if it would spill.
  const r = btn.getBoundingClientRect();
  const top = r.bottom + window.scrollY + 4;
  const left = Math.max(
    8 + window.scrollX,
    Math.min(r.left + window.scrollX, window.scrollX + window.innerWidth - menu.offsetWidth - 8)
  );
  menu.style.top = top + "px";
  menu.style.left = left + "px";
  openMenu = menu;
}

function bonusCell(row, market, data, isBestInMarket) {
  if (!row.bonus || !row.bonus.length) return td("", "center");
  const cell = document.createElement("td");
  cell.className = "center bonus-cell";
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "bonus-btn" + (isBestInMarket ? " best" : "");
  const best = row.bonus[0];
  btn.textContent = best.retention_text + " ▾";
  btn.title =
    "Best conversion: back with the bonus at " + best.bookie + " " + fmt(best.back) +
    ", lay Betfair " + fmt(best.lay) + " → banks " + best.retention_text +
    " of the bonus. Click for every book.";
  btn.addEventListener("click", () => openBonusMenu(btn, row, market, data));
  cell.appendChild(btn);
  return cell;
}

function bookCell(cell, isArbLeg) {
  if (!cell) return td("", "center");
  if (cell.scratched) return td('<span class="muted">SCR</span>', "center");
  // Inferred scratch: this book still quotes the runner, but a majority of
  // books have it scratched (see racing.AlignedRunner). Shown as an italic
  // "Scr" so it reads as inferred, not this book's own report.
  if (cell.inferred_scratched) return td('<span class="muted"><i>Scr</i></span>', "center");
  let cls = "center";
  if (cell.is_best) cls += " best";
  // The one leg to back for an arb -- bolded (arb-leg) on top of any best
  // highlight, exactly as the two-sided sheet marks the price the arb rides on.
  if (isArbLeg) cls += " arb-leg";
  // A plain corporate price reads like a two-sided cell: "4.20 (23.8%)".
  // Betfair carries a lay side, so it's shown "lay@back" with each side in the
  // same bracketed form: "3.80 (26.3%)@4.20 (23.8%)".
  let text = fmtCell(cell.price);
  if (cell.lay != null) text = fmtCell(cell.lay) + "@" + fmtCell(cell.price);
  return td(text, cls);
}

function render(data) {
  // Hold the sheet still while a bonus menu is open (see pendingRepaint).
  if (openMenu) {
    pendingRepaint = true;
    return;
  }
  books = data.books || [];
  toteCols = data.tote_cols || [];

  titleEl.textContent = data.venue + " R" + data.race_number + (data.country ? " (" + data.country + ")" : "");
  document.title = "Bookviewer -- " + data.venue + " R" + data.race_number;
  subEl.textContent =
    (data.race_type_label ? data.race_type_label + " · " : "") +
    "Jump " + data.start_display + " Sydney · " + data.num_books + " books";
  renderJumpState();
  if (data.tier) {
    arbEl.className = "racing-note " + data.tier;
    arbEl.textContent = data.arb_text;
  } else {
    arbEl.className = "racing-note";
    arbEl.textContent = "no back/lay arb";
  }

  renderHead();
  const countEls = [...headEl.querySelectorAll("th.bookie-head .bookie-count")];
  const counts = new Array(books.length).fill(0);

  const frag = document.createDocumentFragment();
  for (const m of data.markets || []) {
    let rows = m.rows || [];
    // Hide runners only Betfair quotes -- they can't line up with (or arb
    // against) any other book, same rationale as the two-sided sheet.
    if (bfoEl.checked) {
      rows = rows.filter((r) => {
        const pb = priceBooks(r);
        return !(pb.length === 1 && pb[0] === "betfair");
      });
    }
    // "Only arbable markets": drop this market if no runner arbs.
    if (arbOnlyEl.checked) rows = rows.filter((r) => r.arb);
    if (!rows.length) continue;

    // The single best bonus conversion in this market, so the column highlights
    // which runner to put the bonus on -- read off the FILTERED rows, so the
    // highlight always marks the best of what's actually on screen.
    let bestBonus = 0;
    for (const r of rows) {
      if (r.bonus && r.bonus.length) bestBonus = Math.max(bestBonus, r.bonus[0].retention);
    }

    // Category header: bold label in col 0 with real (empty) cells beneath, so
    // the columns stay aligned (matching tr.category on the two-sided sheet).
    const collapsed = collapseEl.checked && !expandedSections.has(m.key);
    const hdr = document.createElement("tr");
    hdr.className = "category";
    const labelTd = td("");
    labelTd.textContent = m.label;
    if (m.kind) labelTd.title = MARKET_HINTS[m.kind] || "";
    if (collapseEl.checked) {
      hdr.classList.add("collapsible");
      labelTd.classList.add("disclosure");
      labelTd.classList.toggle("open", !collapsed);
      hdr.addEventListener("click", () => {
        if (expandedSections.has(m.key)) expandedSections.delete(m.key);
        else expandedSections.add(m.key);
        repaint();
      });
    }
    hdr.appendChild(labelTd);
    // Extras markets name each book's PRODUCT in its column ("Best Tote",
    // "Mid Tote", "SRM leg", ...) -- books sell different tote products, and a
    // Top-N price is a standalone bet at some books but only an SRM leg at
    // others, so the header says which you're looking at.
    hdr.appendChild(td("")); // Fair
    for (let i = 0; i < toteCols.length; i++) hdr.appendChild(td("")); // tote columns
    for (const b of books) {
      const p = m.products && m.products[b.name];
      const cell = td("", "center product-tag");
      if (p) cell.textContent = p;
      hdr.appendChild(cell);
    }
    hdr.appendChild(td("")); // Arb
    hdr.appendChild(td("")); // Bonus
    frag.appendChild(hdr);
    if (collapsed) continue;

    let ri = 0;
    for (const r of rows) {
      const tr = document.createElement("tr");
      // Zebra band every 2nd row within this market (restarts under each
      // header rather than drifting with global parity).
      if (ri++ % 2) tr.classList.add("alt");
      if (r.scratched) tr.classList.add("scratched-row");

      const nameTd = td("<b>" + r.number + "</b> ", r.arb ? "arb-leg" : null);
      nameTd.appendChild(window.horseLink(key, r.number, r.name));
      let extra = "";
      if (r.barrier) extra += ' <small>(b' + r.barrier + ")</small>";
      if (r.name_conflict) extra += ' <small class="err">name mismatch</small>';
      if (r.scratched) extra += " <small>SCR</small>";
      nameTd.insertAdjacentHTML("beforeend", extra);
      tr.appendChild(nameTd);

      tr.appendChild(td(r.fair != null ? fmtSingle(r.fair) : "", "fair-cell"));
      for (const c of window.toteCells(r.totes, toteCols, fmtSingle)) tr.appendChild(c);

      const legKey = r.arb ? r.arb.back_bookie_key : null;
      books.forEach((b, i) => {
        const c = r.cells[b.name];
        // The "(N)" header counts are fixed win/place lines, as before -- tote
        // and Top-N extras would otherwise inflate the books that carry them.
        if (!m.kind && c && c.price != null && !c.scratched && !c.inferred_scratched) counts[i]++;
        tr.appendChild(bookCell(c, b.name === legKey));
      });

      if (r.arb) {
        // Names the two legs to place, coloured by tier (green worthwhile /
        // yellow barely-there) like the two-sided sheet's Arb cell -- plain
        // text, not bold. Double-click opens the staking plan.
        const label = m.label + ": #" + r.number + " " + r.name;
        const text =
          "Back " + r.arb.back_bookie + " " + fmt(r.arb.back) +
          " / lay Betfair " + fmt(r.arb.lay) + "  [" + r.arb.edge + "]";
        const a = td(escapeHtml(text), (r.arb.tier || "green") + " click");
        a.title = "Double-click for a staking plan";
        a.addEventListener("dblclick", () =>
          window.openRacingArb({
            title: label,
            market: m.label,
            runner: "#" + r.number + " " + r.name,
            backBookie: r.arb.back_bookie,
            back: r.arb.back,
            lay: r.arb.lay,
            commission: data.commission || 0,
            edge: r.arb.edge_num || 0,
            tier: r.arb.tier || "green",
            // Cash on the back book and on Betfair, so the plan can flag a stake
            // (or a lay liability) that outruns the balance. undefined = unknown.
            cashBack: (data.cash_by_bookie || {})[r.arb.back_bookie_key],
            cashLay: (data.cash_by_bookie || {}).betfair,
          })
        );
        tr.appendChild(a);
      } else {
        tr.appendChild(td("", "center"));
      }

      tr.appendChild(
        bonusCell(r, m, data, !!(r.bonus && r.bonus.length && r.bonus[0].retention === bestBonus))
      );
      frag.appendChild(tr);
    }
  }
  rowsEl.replaceChildren(frag);
  countEls.forEach((el, i) => {
    el.textContent = " (" + counts[i] + ")";
  });

  buildArbSummary(data);
}

// Top-of-sheet arb digest: every arbing runner, most profitable first, so the
// edges are visible without scanning the board for coloured Arb cells. Mirrors
// the two-sided sheet's arb-summary; each line opens the same back/lay staking
// plan the row's Arb cell does. Deliberately ignores the view filters -- it's
// a summary of the whole race.
function buildArbSummary(data) {
  const entries = [];
  for (const m of data.markets || []) {
    for (const r of m.rows || []) {
      if (!r.arb) continue;
      entries.push({
        edge: r.arb.edge_num || 0,
        tier: r.arb.tier,
        market: m.label,
        runner: "#" + r.number + " " + r.name,
        backBookie: r.arb.back_bookie,
        backBookieKey: r.arb.back_bookie_key,
        back: r.arb.back,
        lay: r.arb.lay,
      });
    }
  }
  // Green above yellow, then edge descending within each tier.
  const tierRank = { green: 0, yellow: 1 };
  entries.sort((a, b) => (tierRank[a.tier] ?? 2) - (tierRank[b.tier] ?? 2) || b.edge - a.edge);
  if (!entries.length) {
    arbSummaryEl.hidden = true;
    arbSummaryEl.replaceChildren();
    return;
  }

  const frag = document.createDocumentFragment();
  const head = document.createElement("div");
  head.className = "arb-summary-head";
  head.textContent = entries.length + " arb" + (entries.length === 1 ? "" : "s");
  frag.appendChild(head);

  for (const e of entries) {
    const item = document.createElement("div");
    item.className = "arb-item " + (e.tier || "");
    const badge = document.createElement("span");
    badge.className = "arb-item-edge";
    badge.textContent = (e.edge * 100).toFixed(1) + "%";
    item.appendChild(badge);
    const market = document.createElement("span");
    market.className = "arb-item-market";
    market.textContent = e.market;
    item.appendChild(market);
    const legs = document.createElement("span");
    legs.className = "arb-item-legs";
    legs.textContent =
      e.runner + " → back " + e.backBookie + " " + fmt(e.back) + " / lay Betfair " + fmt(e.lay);
    item.appendChild(legs);
    item.classList.add("click");
    item.title = "Open the staking plan";
    item.addEventListener("click", () =>
      window.openRacingArb({
        title: e.market + ": " + e.runner,
        market: e.market,
        runner: e.runner,
        backBookie: e.backBookie,
        back: e.back,
        lay: e.lay,
        commission: data.commission || 0,
        edge: e.edge,
        tier: e.tier || "green",
        cashBack: (data.cash_by_bookie || {})[e.backBookieKey],
        cashLay: (data.cash_by_bookie || {}).betfair,
      })
    );
    frag.appendChild(item);
  }
  arbSummaryEl.replaceChildren(frag);
  arbSummaryEl.hidden = false;
}

// "Past arbs": every arb the history has recorded on this race (/api/racing/
// race/arbs -- the same rows as the History sheet's "Arbs seen"), including
// ones that have since closed. Peak edge first; one still on the board right
// now is tagged LIVE, closed ones are faded. Refetched every PAST_ARBS_MS while
// shown (the recorder logs arbs every ~10s).
const pastArbsEl = document.getElementById("past-arbs");
const pastToggleEl = document.getElementById("show-past-arbs");
const PAST_ARBS_MS = 10000;
let pastArbs = [];
try {
  pastToggleEl.checked = localStorage.getItem("racing_past_arbs") !== "0"; // default on
} catch (_) {
  /* default stays */
}
pastToggleEl.addEventListener("change", () => {
  try {
    localStorage.setItem("racing_past_arbs", pastToggleEl.checked ? "1" : "0");
  } catch (_) {
    /* not persisted */
  }
  if (pastToggleEl.checked) loadPastArbs();
  else renderPastArbs();
});

function sydClock(ts) {
  return new Date(ts * 1000).toLocaleTimeString("en-AU", {
    timeZone: "Australia/Sydney", hour12: false, hour: "2-digit", minute: "2-digit", second: "2-digit",
  });
}

function span(cls, text) {
  const s = document.createElement("span");
  s.className = cls;
  s.textContent = text;
  return s;
}

// market|number|back book of every arb on the board right now.
function liveArbKeys() {
  const keys = new Set();
  for (const m of (lastData && lastData.markets) || []) {
    for (const r of m.rows || []) {
      if (r.arb) keys.add(m.key + "|" + r.number + "|" + r.arb.back_bookie_key);
    }
  }
  return keys;
}

function renderPastArbs() {
  if (!pastToggleEl.checked) {
    pastArbsEl.hidden = true;
    return;
  }
  const frag = document.createDocumentFragment();
  frag.appendChild(span("arb-summary-head", "Past arbs" + (pastArbs.length ? " (" + pastArbs.length + ")" : "")));
  if (!pastArbs.length) {
    frag.appendChild(span("muted", "No arb seen on this race yet."));
  }
  const live = liveArbKeys();
  for (const a of pastArbs) {
    const isLive = live.has(a.market + "|" + a.number + "|" + a.back_book_key);
    const item = document.createElement("div");
    item.className = "arb-item " + (a.tier || "") + (isLive ? "" : " closed");
    item.appendChild(span("arb-item-edge", a.best_edge_text));
    item.appendChild(span("arb-item-market", a.market === "place" ? "Place" : "Win"));
    item.appendChild(
      span(
        "arb-item-legs",
        "#" + a.number + " " + a.runner + " → back " + a.back_book + " " + fmt(a.best_back) +
          " / lay Betfair " + fmt(a.best_lay)
      )
    );
    const dur = Math.max(0, a.last_ts - a.first_ts);
    item.appendChild(
      span(
        "arb-item-when",
        sydClock(a.first_ts) + "–" + sydClock(a.last_ts) + " (" + ago(Date.now() / 1000 - dur) + ")" +
          (a.last_edge_text ? " · last " + a.last_edge_text : "")
      )
    );
    if (isLive) item.appendChild(span("arb-item-live", "LIVE"));
    if (a.stale) item.appendChild(span("arb-item-flag", "back price likely stale"));
    if (a.at_off) item.appendChild(span("arb-item-flag", "at the off — likely in-running"));
    item.title = "Peak edge " + a.best_edge_text + " at back " + fmt(a.best_back) + " / lay " + fmt(a.best_lay);
    frag.appendChild(item);
  }
  pastArbsEl.replaceChildren(frag);
  pastArbsEl.hidden = false;
}

async function loadPastArbs() {
  if (!pastToggleEl.checked) return;
  try {
    const d = await (await fetch("/api/racing/race/arbs?key=" + encodeURIComponent(key))).json();
    pastArbs = d.arbs || [];
  } catch (_) {
    /* transient -- keep the last list */
  }
  renderPastArbs();
}

loadPastArbs();
setInterval(() => {
  if (!document.hidden) loadPastArbs();
}, PAST_ARBS_MS);

// Show the red "JUMPED" flag once the race has actually gone: Betfair's own
// off (lastData.off) when a book reports it -- races often go late, so the
// scheduled time alone says nothing -- else, with no book reporting, once the
// scheduled off-time passes (re-checked every second, no wait for the poll).
function renderJumpState() {
  const epoch = lastData && lastData.start_epoch;
  const off = lastData && lastData.off;
  jumpedEl.hidden = off != null ? !off : !(epoch && Date.now() / 1000 >= epoch);
}

function ago(epoch) {
  if (!epoch) return "…";
  const s = Math.max(0, Math.round(Date.now() / 1000 - epoch));
  if (s < 60) return s + "s";
  const m = Math.floor(s / 60);
  return m < 60 ? m + "m " + (s % 60) + "s" : Math.floor(m / 60) + "h " + (m % 60) + "m";
}

// Per-book status bar along the bottom, mirroring the two-sided sheet
// (detail.js::renderStatusBar): every racing-capable book, whether it prices
// this race and -- when it does -- how long ago its board last fetched. A book
// still standing on stale last-good data shows an age that climbs past the
// poll cadence, flagged .stale, so a frozen column is visible. Racing has no
// per-match "fetching" state (one whole-board poll per book), so only
// not_listed / ok are emitted by the server.
function renderStatusBar() {
  const frag = document.createDocumentFragment();
  for (const b of lastBookies) {
    const span = document.createElement("span");
    span.className = "book";
    const name = document.createElement("b");
    name.textContent = b.name;
    span.appendChild(name);
    if (b.state === "not_listed") {
      span.classList.add("not-listed");
      span.title = "Doesn't price this race";
      span.appendChild(document.createTextNode(" —"));
    } else {
      // Flag a book that hasn't refreshed in a while (>2x the ~20s board cadence).
      if (b.updated && Date.now() / 1000 - b.updated > 45) span.classList.add("stale");
      span.appendChild(document.createTextNode(" " + ago(b.updated)));
    }
    frag.appendChild(span);
  }
  statusBarEl.replaceChildren(frag);
}

async function poll() {
  try {
    const data = await (await fetch("/api/racing/race?key=" + encodeURIComponent(key))).json();
    if (data.missing) {
      titleEl.textContent = "Race no longer listed";
      rowsEl.replaceChildren();
      arbSummaryEl.hidden = true;
      lastBookies = [];
      renderStatusBar();
      return;
    }
    lastData = data;
    render(data);
    if (pastArbs.length) renderPastArbs(); // keep the LIVE tags in step with the board
    lastBookies = data.bookies || [];
    renderStatusBar();
    statusEl.textContent = "Updated " + new Date().toLocaleTimeString();
  } catch (_) {
    /* transient -- keep last render */
  }
}

poll();
setInterval(poll, POLL_MS);
setInterval(renderStatusBar, 1000); // tick the "Xs ago" ages between polls
setInterval(renderJumpState, 1000); // flip to "JUMPED" the second the off-time passes

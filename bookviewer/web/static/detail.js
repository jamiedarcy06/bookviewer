// Match detail sheet: fetches every market for one match and paints the
// category/outcome table. Category headers are bold
// text in the Market column with real (empty) cells beneath, so columns stay
// aligned. Double-clicking a Polymarket price cell opens that market's order
// book. Auto-refreshes every 15s plus a manual Refresh button.
//
// /api/match itself is always instant now (it renders from cache; each
// bookie's live fetch runs detached on the server -- see
// web/app.py::_trigger_detail_fetch) but doing its full market-formatting
// work (build_detail, over potentially hundreds of categories on a busy
// match) on every tick would be wasteful. So the cheap /api/match/status
// poll (STATUS_POLL_MS) is what actually runs often; the moment it sees a
// bookie's state/timestamp change -- its background fetch landed -- it
// triggers a full load() right then, instead of waiting for the next
// AUTO_REFRESH_MS tick. That's what makes a fast bookie's column update
// within a second or two of finishing, while a slow one (rate-limited,
// still fetching) just keeps showing its last-good data until it lands,
// without holding up anything else on the sheet.
"use strict";

const AUTO_REFRESH_MS = 15000;
const STATUS_POLL_MS = 1500;
const bodyEl = document.getElementById("sheet-rows");
const statusEl = document.getElementById("status");
const statusBarEl = document.getElementById("statusbar");
const removedBarEl = document.getElementById("removed-bar");
const arbSummaryEl = document.getElementById("arb-summary");
const arbHeadEl = document.getElementById("arb-head");
const refreshBtn = document.getElementById("refresh");
const pctEl = document.getElementById("as-percentage");
const bfoEl = document.getElementById("hide-betfair-only");
const collapseEl = document.getElementById("collapse-markets");
const arbOnlyEl = document.getElementById("arb-only");
const arbOnlyLabelEl = document.getElementById("arb-only-label");
const POLY_COL = window.POLY_COLUMN; // index within the bookie columns
// Fair has no bookie column of its own -- the template injects its <th>
// right before Polymarket's when this sport has one, else at the leftmost
// bookie column (see detail.html's fair_anchor; a sport without Polymarket
// still gets a Fair column, it just anchors differently). Mirrored here so
// the row splice below lands under the same header the template drew.
const FAIR_COL = POLY_COL !== -1 ? POLY_COL : 0;
const COLS = window.BOOKIE_COUNT + 3; // Market + Fair + bookies + Arb
const BOOKIE_KEYS = window.BOOKIE_KEYS || []; // raw keys, column order
const bookieCountEls = document.querySelectorAll("#sheet th.bookie-head .bookie-count");

let lastBookies = []; // per-bookie {name, updated} for the refresh-age bar
let lastDetail = null; // most recent rendered payload, for instant re-paints

// On by default; only an explicit "0" opts out.
pctEl.checked = localStorage.getItem("as_percentage") !== "0";
pctEl.addEventListener("change", () => {
  localStorage.setItem("as_percentage", pctEl.checked ? "1" : "0");
  load();
});

// Hide lines only Betfair quotes (its exchange floods deep AFL ladders). On by
// default; only an explicit "0" opts out.
bfoEl.checked = localStorage.getItem("hide_betfair_only") !== "0";
bfoEl.addEventListener("change", () => {
  localStorage.setItem("hide_betfair_only", bfoEl.checked ? "1" : "0");
  load();
});
// Collapse every market down to its category title, hiding the outcome rows
// beneath. Off by default; only an explicit "1" opts in. Purely a render
// concern, so toggling just re-paints the last payload -- no re-fetch.
collapseEl.checked = localStorage.getItem("collapse_markets") === "1";
collapseEl.addEventListener("change", () => {
  localStorage.setItem("collapse_markets", collapseEl.checked ? "1" : "0");
  // Leaving collapse mode drops any per-market expansions so re-entering it
  // starts fresh (all collapsed) rather than remembering a stale open set.
  if (!collapseEl.checked) expandedSections.clear();
  if (lastDetail) render(lastDetail);
});
// Show only markets that carry at least one arb leg. Purely a render filter;
// off by default, only an explicit "1" opts in.
arbOnlyEl.checked = localStorage.getItem("arb_only") === "1";
arbOnlyEl.addEventListener("change", () => {
  localStorage.setItem("arb_only", arbOnlyEl.checked ? "1" : "0");
  if (lastDetail) render(lastDetail);
});
// While "Collapse markets" is on, individual markets the user has clicked open
// are held here (by align_key) so an auto-refresh repaint keeps them expanded.
const expandedSections = new Set();
refreshBtn.addEventListener("click", load);

function cell(text, className) {
  const td = document.createElement("td");
  td.textContent = text;
  if (className) td.className = className;
  return td;
}

function openBook(book) {
  const params = new URLSearchParams({
    event_id: window.POLY_EVENT_ID,
    title: window.MATCH_TITLE,
  });
  if (book.condition_id) params.set("condition_id", book.condition_id);
  if (book.token_id) params.set("token_id", book.token_id);
  window.open(`/book?${params}`, "_blank", "noopener");
}

// Record/undo a dismissed cell, then repaint from the server's cache-rendered
// response (no network on the server side, so it's instant). The whole sheet
// comes back with the cell gone and the arb recounted.
async function postCells(body) {
  const pct = pctEl.checked ? "1" : "0";
  const bfo = bfoEl.checked ? "1" : "0";
  try {
    const resp = await fetch(`/api/match/cells?sport=${encodeURIComponent(window.SPORT)}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ key: window.MATCH_KEY, pct, bfo, ...body }),
    });
    const detail = await resp.json();
    if (detail.missing) return;
    applyDetail(detail);
  } catch (err) {
    statusEl.textContent = `failed to update: ${err}`;
  }
}

function removeCell(alignKey, label, bookie) {
  postCells({ action: "remove", align_key: alignKey, label, bookie });
}

// A stale price the user has judged to have moved: dismiss it (drops from the
// sheet and from all arb math) on double-click. Polymarket is always fresh, so
// its cells keep the order-book drill-down instead.
function renderRemovedBar(count) {
  if (!count) {
    removedBarEl.hidden = true;
    removedBarEl.replaceChildren();
    return;
  }
  removedBarEl.hidden = false;
  const label = document.createElement("span");
  label.textContent = `${count} cell${count === 1 ? "" : "s"} hidden`;
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "linkbtn";
  btn.textContent = "restore";
  btn.addEventListener("click", () => postCells({ action: "restore_all" }));
  removedBarEl.replaceChildren(label, document.createTextNode(" · "), btn);
}

// How many priced cells each bookie column actually has on this sheet -- the
// header's "(N)" so a book quoting only the moneyline reads differently from
// one with a deep board (e.g. Pinnacle (2) vs a book with 40 lines).
function updateBookieCounts(detail) {
  const counts = new Array(BOOKIE_KEYS.length).fill(0);
  for (const section of detail.sections) {
    for (const row of section.rows) {
      row.cells.forEach((c, i) => {
        if (c.text) counts[i]++;
      });
    }
  }
  bookieCountEls.forEach((el, i) => {
    el.textContent = ` (${counts[i]})`;
  });
}

// Top-of-sheet arbs digest: every arbing market on this match, most profitable
// first, so the edges are visible without scrolling the board looking for
// coloured Arb cells. Each of a market's outcome rows carries the same
// arb_market_id/edge/tier (see props.build_outcome_rows), so we fold them into
// one line per market that lists each leg to back. Green/yellow lines open the
// staking plan on click (same as double-clicking the row's Arb cell); red ones
// are offshore-only with no realisable plan, so they're shown but not clickable.
// Deliberately ignores the collapse / arb-only / betfair-only view filters --
// it's a summary of the whole match, not of what the table is currently showing.
function buildArbSummary(detail) {
  const byMarket = new Map();
  for (const section of detail.sections) {
    for (const row of section.rows) {
      if (!row.arb) continue;
      let entry = byMarket.get(row.arb_market_id);
      if (!entry) {
        entry = {
          market: section.label,
          alignKey: section.align_key,
          arbMarketId: row.arb_market_id,
          edge: row.arb_edge || 0,
          tier: row.arb_tier,
          legs: [],
        };
        byMarket.set(row.arb_market_id, entry);
      }
      // "Back Betr @1.95 (51.3%) [+2.3% edge]" -> "Betr @1.95"
      const leg = (row.arb_text || "").replace(/^Back\s+/, "").split(" (")[0];
      entry.legs.push({ outcome: row.label, leg });
    }
  }
  // Group by tier first (green above yellow above red -- a takeable arb should
  // never sort below an offshore-only one just because its edge is smaller),
  // then by edge descending within each tier.
  const tierRank = { green: 0, yellow: 1, red: 2 };
  const entries = [...byMarket.values()].sort(
    (a, b) => (tierRank[a.tier] ?? 3) - (tierRank[b.tier] ?? 3) || b.edge - a.edge
  );
  if (!entries.length) {
    arbSummaryEl.hidden = true;
    arbSummaryEl.replaceChildren();
    return;
  }

  const frag = document.createDocumentFragment();
  const head = document.createElement("div");
  head.className = "arb-summary-head";
  head.textContent = `${entries.length} arb${entries.length === 1 ? "" : "s"}`;
  frag.appendChild(head);

  for (const e of entries) {
    const item = document.createElement("div");
    item.className = `arb-item ${e.tier || ""}`;

    const badge = document.createElement("span");
    badge.className = "arb-item-edge";
    badge.textContent = `${(e.edge * 100).toFixed(1)}%`;
    item.appendChild(badge);

    const market = document.createElement("span");
    market.className = "arb-item-market";
    market.textContent = e.market;
    item.appendChild(market);

    const legs = document.createElement("span");
    legs.className = "arb-item-legs";
    legs.textContent = e.legs.map((l) => `${l.outcome} → ${l.leg}`).join("  ·  ");
    item.appendChild(legs);

    if (e.tier !== "red") {
      item.classList.add("click");
      item.title = "Open staking plan";
      item.addEventListener("click", () =>
        openArbPlan({
          sport: window.SPORT,
          key: window.MATCH_KEY,
          alignKey: e.alignKey,
          arbMarketId: e.arbMarketId,
          title: window.MATCH_TITLE,
        })
      );
    } else {
      item.title = "Offshore-only arb (needs a book you can't bet on) — no staking plan";
    }
    frag.appendChild(item);
  }
  arbSummaryEl.replaceChildren(frag);
  arbSummaryEl.hidden = false;
}

// US leagues (detail.mode === "ev"): the same digest, but of +EV prices --
// one line per outcome, best EV first (see render.py's ev_mode).
function buildEvSummary(detail) {
  const entries = [];
  for (const section of detail.sections) {
    for (const row of section.rows) {
      if (!row.ev_text) continue;
      const market = section.group_kind === "player" ? `${section.group} — ${section.label}` : section.label;
      const sectionKey = section.key || section.align_key;
      entries.push({ market, outcome: row.label, ev: row.ev || 0, text: row.ev_text, title: row.ev_title, detail: row.ev_detail,
                     sectionKey, key: `${sectionKey}|${row.label}` });
    }
  }
  entries.sort((a, b) => b.ev - a.ev);
  if (!entries.length) {
    arbSummaryEl.hidden = true;
    arbSummaryEl.replaceChildren();
    return;
  }
  const frag = document.createDocumentFragment();
  const head = document.createElement("div");
  head.className = "arb-summary-head";
  head.textContent = `${entries.length} +EV price${entries.length === 1 ? "" : "s"}`;
  frag.appendChild(head);
  for (const e of entries) {
    const item = document.createElement("div");
    item.className = "arb-item ev";
    if (e.title) item.title = e.title;
    if (e.detail) {
      item.classList.add("click");
      item.addEventListener("click", () => {
        openEvKey = e.key;
        expandedSections.add(e.sectionKey);
        render(lastDetail);
        const drop = bodyEl.querySelector("tr.ev-drop");
        if (drop) drop.scrollIntoView({ block: "center" });
      });
    }
    const badge = document.createElement("span");
    badge.className = "arb-item-edge";
    badge.textContent = `+${(e.ev * 100).toFixed(1)}%`;
    item.appendChild(badge);
    const market = document.createElement("span");
    market.className = "arb-item-market";
    market.textContent = e.market;
    item.appendChild(market);
    const legs = document.createElement("span");
    legs.className = "arb-item-legs";
    // "+3.1% TAB @11.00 (+1 more)" -> "TAB @11.00 (+1 more)"
    legs.textContent = `${e.outcome} → ${e.text.replace(/^\+[\d.]+%\s+/, "")}`;
    item.appendChild(legs);
    frag.appendChild(item);
  }
  arbSummaryEl.replaceChildren(frag);
  arbSummaryEl.hidden = false;
}

// The +EV row whose dropdown (ev_detail.js) is open, as "{section key}|{label}".
let openEvKey = null;

function render(detail) {
  const evMode = detail.mode === "ev";
  arbHeadEl.textContent = detail.arb_header;
  arbOnlyLabelEl.textContent = evMode ? " Only +EV markets" : " Only arbable markets";
  if (evMode) buildEvSummary(detail);
  else buildArbSummary(detail);
  updateBookieCounts(detail);
  const now = new Date().toLocaleTimeString();
  statusEl.textContent = `${detail.status} · updated ${now}`;
  const frag = document.createDocumentFragment();

  // Groups (a player, Line, ...) holding any +EV row, so the band goes green.
  const evGroups = new Set();
  if (evMode) {
    for (const section of detail.sections) {
      if (section.group && section.rows.some((r) => r.ev_text)) evGroups.add(section.group);
    }
  }

  let lastGroup = null;
  for (const section of detail.sections) {
    // "Only arbable markets": drop any category with no arbing leg. The same
    // check drives the "(A)" title marker below, so the marker always agrees
    // with what the filter keeps/drops. In +EV mode both read +EV rows instead.
    const hasArb = section.rows.some((r) => r.arb);
    const hasEv = evMode && section.rows.some((r) => r.ev_text);
    if (arbOnlyEl.checked && !(evMode ? hasEv : hasArb)) continue;

    // US leagues: an overarching group band (Moneyline / Line / Total Points /
    // 1x2 / Scores / one per player / unmatched) above its first shown market
    // (see us_layout.py). Emitted lazily so a filtered-out group leaves no band.
    if (section.group && section.group !== lastGroup) {
      lastGroup = section.group;
      const band = document.createElement("tr");
      band.className = section.group_kind === "player" ? "group-band player" : "group-band";
      const td = cell(section.group_kind === "player" ? `Player — ${section.group}` : section.group);
      if (evGroups.has(section.group)) td.classList.add("ev-hit");
      td.colSpan = COLS;
      band.appendChild(td);
      frag.appendChild(band);
    }

    // In collapse mode a market shows title-only until clicked open; the click
    // toggles this section's key in `expandedSections` and repaints. `key` is
    // unique per section (a player's slice of a stat shares its align_key).
    const sectionKey = section.key || section.align_key;
    const collapsed = collapseEl.checked && !expandedSections.has(sectionKey);

    // Category header: bold label in col 0, empty aligned cells for the rest
    // (not a full-width band -- that read as "going over" the price cells).
    const header = document.createElement("tr");
    header.className = "category";
    const labelTd = cell(!evMode && hasArb ? `${section.label} (A)` : section.label);
    if (hasEv) {
      labelTd.classList.add("ev-hit");
      labelTd.title = "Has a +EV price";
    }
    if (collapseEl.checked) {
      // Clickable disclosure: ▶ when collapsed, ▼ when this market is open.
      header.classList.add("collapsible");
      labelTd.classList.add("disclosure");
      labelTd.classList.toggle("open", !collapsed);
      header.addEventListener("click", () => {
        if (expandedSections.has(sectionKey)) expandedSections.delete(sectionKey);
        else expandedSections.add(sectionKey);
        render(lastDetail);
      });
    }
    header.appendChild(labelTd);
    for (let i = 1; i < COLS; i++) header.appendChild(cell(""));
    frag.appendChild(header);

    // Collapsed (and not individually expanded): show only the title, no rows.
    if (collapsed) continue;

    let ri = 0;
    for (const row of section.rows) {
      const tr = document.createElement("tr");
      // Zebra band every 2nd market row, counted within this category (so the
      // striping restarts under each header rather than drifting with parity).
      if (ri++ % 2) tr.classList.add("alt");
      // Bold the outcome label on an arb row too, matching the bolded leg cell
      // it points at (see render.py::_arb_back_bookie / .arb-leg).
      const labelTd = cell(row.label, row.arb ? "arb-leg" : row.ev_text ? "ev-label" : null);
      tr.appendChild(labelTd);
      // A +EV row's label and +EV cells toggle its dropdown (ev_detail.js)
      // under the row. Not the price cells -- their double-click hides a price.
      const evKey = `${sectionKey}|${row.label}`;
      const openEv = row.ev_detail
        ? () => {
            openEvKey = openEvKey === evKey ? null : evKey;
            render(lastDetail);
          }
        : null;
      if (openEv) {
        labelTd.classList.add("click");
        labelTd.addEventListener("click", openEv);
      }
      row.cells.forEach((c, i) => {
        if (i === FAIR_COL) {
          const fairTd = cell(row.fair_text, "fair-cell");
          if (row.fair_title) fairTd.title = row.fair_title;
          tr.appendChild(fairTd);
        }
        const td = cell(c.text, c.cls || null);
        if (i === POLY_COL && c.book && window.POLY_EVENT_ID) {
          td.classList.add("poly-cell");
          td.title = "Double-click for the Polymarket order book";
          td.addEventListener("dblclick", () => openBook(c.book));
        } else if (c.text) {
          // A priced cell on any other book: double-click dismisses it (a
          // stale price the user judges has moved). It comes back on its own
          // once that book's market fetches successfully again.
          td.classList.add("removable");
          td.title = "Double-click to hide this price (excludes it from arb)";
          td.addEventListener("dblclick", () => removeCell(section.align_key, row.label, BOOKIE_KEYS[i]));
        }
        tr.appendChild(td);
      });
      // Colour by tier (green/yellow/red), same as the Overview cell -- not a
      // flat green for any arb, which painted fee-erased (yellow) and
      // offshore-only (red) arbs the same green as a takeable one.
      if (evMode) {
        const evTd = cell(row.ev_text || "", row.ev_text ? "ev-cell" : null);
        if (row.ev_title) evTd.title = row.ev_title;
        if (openEv) {
          evTd.classList.add("click");
          evTd.addEventListener("click", openEv);
        }
        tr.appendChild(evTd);
        frag.appendChild(tr);
        if (openEv && openEvKey === evKey) {
          tr.classList.add("ev-open");
          frag.appendChild(window.EvDetail.build(row.ev_detail,
            (row.ev_detail.books.find((b) => b.bettable && b.ev > 0) || {}).bookie, COLS,
            { sport: window.SPORT, key: window.MATCH_KEY, align_key: section.align_key, source: "sheet" }));
        }
        continue;
      }
      const arbTd = cell(row.arb_text, row.arb_tier || null);
      // Only green/yellow arbs are realisable on usable books (see
      // arb_plan.plan_from_legs) -- a red row needs an offshore-only book,
      // so there's no staking plan to open for it.
      if (row.arb && row.arb_tier !== "red") {
        arbTd.classList.add("click");
        arbTd.title = "Double-click for a staking plan";
        arbTd.addEventListener("dblclick", () =>
          openArbPlan({
            sport: window.SPORT,
            key: window.MATCH_KEY,
            alignKey: section.align_key,
            arbMarketId: row.arb_market_id,
            title: window.MATCH_TITLE,
          })
        );
      }
      tr.appendChild(arbTd);
      frag.appendChild(tr);
    }
  }
  bodyEl.replaceChildren(frag);
}

function ago(epoch) {
  if (!epoch) return "…";
  const s = Math.max(0, Math.round(Date.now() / 1000 - epoch));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  return m < 60 ? `${m}m ${s % 60}s` : `${Math.floor(m / 60)}h ${m % 60}m`;
}

// Per-bookie status, mirroring the Overview's bottom bar but for every bookie
// registered (not just ones with data -- see /api/match's `bookies`, built by
// web/app.py::_bookie_status_list): whether it doesn't carry this fixture at
// all, is being fetched right now, has come back with nothing, or has data
// and how long ago. A book whose live fetch keeps failing keeps showing its
// last-good markets, so its age here climbs -- the cue that a column is
// stale rather than genuinely gone.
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
      span.title = "Doesn't list this match";
      span.appendChild(document.createTextNode(" —"));
    } else if (b.state === "fetching") {
      span.classList.add("fetching");
      // `updated` here is the last known age (cache stamp, or failing that
      // this bookie's last moneyline poll -- see _bookie_status_list), so a
      // long-running fetch still shows how stale what's on screen is.
      const suffix = b.updated ? ` (last: ${ago(b.updated)})` : "";
      span.appendChild(document.createTextNode(` fetching…${suffix}`));
    } else if (b.state === "no_data") {
      span.classList.add("no-data");
      span.title = "Lists this match but has no markets/prices for it right now";
      const suffix = b.updated ? ` (checked ${ago(b.updated)} ago)` : "";
      span.appendChild(document.createTextNode(` no data${suffix}`));
    } else {
      // Flag a book that hasn't refreshed in a while (>2x the ~15s cadence).
      if (b.updated && Date.now() / 1000 - b.updated > 40) span.classList.add("stale");
      span.appendChild(document.createTextNode(` ${ago(b.updated)}`));
    }
    frag.appendChild(span);
  }
  statusBarEl.replaceChildren(frag);
}

// A cheap fingerprint of the status list, so pollStatus can tell "nothing
// changed" from "a bookie's background fetch just landed" without a full
// deep-compare.
function bookiesSignature(bookies) {
  return bookies.map((b) => `${b.id}:${b.state}:${b.updated || ""}`).join("|");
}
let lastBookiesSignature = null; // null until the first successful poll

// Cheap, frequent poll for the bottom status bar (see STATUS_POLL_MS). Beyond
// just repainting the bar, a change here (a bookie's state or timestamp
// moved) is the signal that its background fetch landed -- see the header
// comment for why that triggers an immediate full load() rather than waiting
// for AUTO_REFRESH_MS.
async function pollStatus() {
  if (document.hidden) return;
  try {
    const resp = await fetch(
      `/api/match/status?key=${encodeURIComponent(window.MATCH_KEY)}&sport=${encodeURIComponent(window.SPORT)}`
    );
    const data = await resp.json();
    if (data.missing) return;
    lastBookies = data.bookies || [];
    renderStatusBar();
    const signature = bookiesSignature(lastBookies);
    const changed = lastBookiesSignature !== null && signature !== lastBookiesSignature;
    lastBookiesSignature = signature;
    if (changed) load();
  } catch (_) {
    /* transient -- the next poll retries; don't clobber the status line */
  }
}

// One fetch + paint. Always instant on the server side now (renders from
// cache; see web/app.py::api_match) -- there's no separate cached-vs-live
// distinction to ask for any more.
async function fetchAndRender() {
  const pct = pctEl.checked ? "1" : "0";
  const bfo = bfoEl.checked ? "1" : "0";
  const resp = await fetch(
    `/api/match?key=${encodeURIComponent(window.MATCH_KEY)}&pct=${pct}&bfo=${bfo}&sport=${encodeURIComponent(window.SPORT)}`
  );
  const detail = await resp.json();
  if (detail.missing) {
    statusEl.textContent = "This match is no longer on the board.";
    bodyEl.replaceChildren();
    return;
  }
  applyDetail(detail);
}

function applyDetail(detail) {
  lastDetail = detail;
  render(detail);
  renderRemovedBar(detail.removed_count || 0);
  lastBookies = detail.bookies || [];
  renderStatusBar();
}

let loadInFlight = false; // guards against overlap: pollStatus can trigger a
// load() of its own whenever a bookie's status changes, on top of the fixed
// AUTO_REFRESH_MS tick -- without this, an overlapping trigger while a load()
// is still awaiting its response would pile up redundant concurrent
// /api/match calls.

async function load() {
  // Skip the auto-refresh poll while the tab is backgrounded so forgotten tabs
  // stop hitting /api/match every 15s. The manual Refresh button and pct toggle
  // only fire while the tab is visible, so this never blocks them; we also
  // repaint on visibilitychange below when the tab regains focus.
  if (document.hidden || loadInFlight) return;
  loadInFlight = true;
  statusEl.textContent = "Loading markets…";
  try {
    await fetchAndRender();
  } catch (err) {
    statusEl.textContent = `failed to load markets: ${err}`;
  } finally {
    loadInFlight = false;
  }
}

load();
pollStatus();
setInterval(load, AUTO_REFRESH_MS);
setInterval(pollStatus, STATUS_POLL_MS);
setInterval(renderStatusBar, 1000); // tick the "Xs ago" ages between fetches
// Refresh the moment the tab regains focus, rather than waiting up to
// AUTO_REFRESH_MS for the next tick after skipping polls while hidden.
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) {
    load();
    pollStatus();
  }
});

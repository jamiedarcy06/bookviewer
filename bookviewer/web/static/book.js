// Polymarket order-book + trade-tape viewer. The server (book_api.py) sends
// the raw books and fills; direction / net-position / depth-ladder logic lives
// here so switching the viewed side (the Book select) re-orients the tape
// instantly. Colours are the exchange's own (green buyers, red sellers).
"use strict";

const MAX_LEVELS = 14;
const AUTO_REFRESH_MS = 3000;

const outcomeSel = document.getElementById("outcome");
const autoEl = document.getElementById("auto");
const refreshBtn = document.getElementById("refresh");
const statusEl = document.getElementById("status");
const headSub = document.getElementById("head-sub");
const bookHeading = document.getElementById("book-heading");
const bookRowsEl = document.getElementById("book-rows");
const tapeRowsEl = document.getElementById("tape-rows");

let data = null;      // latest /api/book payload
let initialised = false;

refreshBtn.addEventListener("click", load);
outcomeSel.addEventListener("change", () => { renderBook(); renderTape(); });
autoEl.addEventListener("change", () => {}); // read on each tick

// Cents, keeping sub-cent precision when the price has it (Polymarket ticks
// can be 0.001 = 0.1¢, and mids land on half-cents), but rendering whole-cent
// prices clean: 0.66 -> "66", 0.125 -> "12.5", 0.005 -> "0.5".
const cents = (p) => `${Number((p * 100).toFixed(2))}`;
const num = (n) => n.toLocaleString(undefined, { maximumFractionDigits: 0 });

function td(text, cls) {
  const el = document.createElement("td");
  if (text !== null && text !== undefined) el.textContent = text;
  if (cls) el.className = cls;
  return el;
}

function hhmmss(ts) {
  const d = new Date(ts * 1000);
  return d.toTimeString().slice(0, 8);
}

function surname(outcome) {
  if (outcome.includes("/")) return outcome;
  const tokens = outcome.split(/\s+/);
  if (tokens.length >= 2 && tokens[0] !== "Over" && tokens[0] !== "Under") return tokens[tokens.length - 1];
  return outcome;
}

// Taker's action vs a reference YES outcome, and whether it's net-long YES.
function direction(fill, yesIndex) {
  const hitYes = fill.outcome_index === yesIndex;
  const action = fill.side === "BUY" ? "Bought" : "Sold";
  const token = hitYes ? "YES" : "NO";
  const longYes = (fill.side === "BUY") === hitYes;
  return [`${action} ${token}`, longYes];
}

function netPositions(selected, activeCondition) {
  const net = {};
  for (const f of data.fills) {
    if (f.condition_id !== activeCondition) continue;
    const takerLong = (f.side === "BUY") === (f.outcome_index === selected);
    net[f.taker_wallet] = (net[f.taker_wallet] || 0) + (takerLong ? f.size : -f.size);
    net[f.maker_wallet] = (net[f.maker_wallet] || 0) + (takerLong ? -f.size : f.size);
  }
  return net;
}

function cumulative(levels) {
  let running = 0;
  return levels.map((l) => (running += l[1]));
}

function midSummary(book) {
  const parts = [];
  if (book.mid != null) parts.push(`mid ${cents(book.mid)}¢`);
  if (book.spread != null) parts.push(`spread ${(book.spread * 100).toFixed(1)}¢`);
  if (book.last != null) parts.push(`last ${cents(book.last)}¢`);
  return parts.length ? parts.join("   ·   ") : "no resting orders";
}

function bookRow(level, cum, maxCum, side) {
  const tr = document.createElement("tr");
  tr.className = side; // "ask" | "bid"
  tr.appendChild(td(cents(level[0])));
  tr.appendChild(td(num(level[1])));
  const total = document.createElement("td");
  total.className = "depth";
  const bar = document.createElement("div");
  bar.className = "bar";
  bar.style.width = `${(cum / maxCum) * 100}%`;
  bar.style.background = side === "ask" ? "rgba(220,110,100,0.27)" : "rgba(80,180,120,0.27)";
  const span = document.createElement("span");
  span.textContent = num(cum);
  total.appendChild(bar);
  total.appendChild(span);
  tr.appendChild(total);
  return tr;
}

function renderBook() {
  const idx = outcomeSel.selectedIndex;
  if (!data || !data.books || idx < 0 || idx >= data.books.length) return;
  const book = data.books[idx];
  const asks = book.asks.slice(0, MAX_LEVELS);
  const bids = book.bids.slice(0, MAX_LEVELS);
  const askCum = cumulative(asks);
  const bidCum = cumulative(bids);
  const maxCum = Math.max(...askCum, ...bidCum, 1);

  const frag = document.createDocumentFragment();
  // Asks worst-first (highest at the top) so the lowest ask sits above the mid.
  for (let i = asks.length - 1; i >= 0; i--) frag.appendChild(bookRow(asks[i], askCum[i], maxCum, "ask"));
  const mid = document.createElement("tr");
  mid.className = "mid";
  const midTd = td(midSummary(book));
  midTd.colSpan = 3;
  mid.appendChild(midTd);
  frag.appendChild(mid);
  for (let i = 0; i < bids.length; i++) frag.appendChild(bookRow(bids[i], bidCum[i], maxCum, "bid"));
  bookRowsEl.replaceChildren(frag);
}

function traderCell(name, wallet, net) {
  const rounded = Math.round(net);
  const el = document.createElement("td");
  el.className = "trader" + (rounded > 0 ? " trader-long" : rounded < 0 ? " trader-short" : "");
  const label = `${name} (${rounded > 0 ? "+" : ""}${rounded})`;
  if (wallet) {
    const a = document.createElement("a");
    a.textContent = label;
    a.href = data.profile_url.replace("{wallet}", wallet);
    a.target = "_blank";
    a.rel = "noopener";
    el.appendChild(a);
  } else {
    el.textContent = label;
  }
  return el;
}

function renderTape() {
  const selected = outcomeSel.selectedIndex < 0 ? 0 : outcomeSel.selectedIndex;
  const activeCondition = data.active ? data.active.condition_id : null;
  const net = netPositions(selected, activeCondition);
  const frag = document.createDocumentFragment();
  for (const f of data.fills) {
    const inActive = f.condition_id === activeCondition;
    const reference = inActive ? selected : 0;
    const [label, longYes] = direction(f, reference);
    const isSelPlayer = inActive && f.outcome_index === selected;
    const tr = document.createElement("tr");
    tr.appendChild(td(hhmmss(f.timestamp)));
    tr.appendChild(td(data.labels[f.condition_id] || "?"));
    tr.appendChild(td(label, longYes ? "dir-long" : "dir-short"));
    tr.appendChild(td(surname(f.outcome), isSelPlayer ? "player-sel" : "player-other"));
    tr.appendChild(td(cents(f.price), "num"));
    tr.appendChild(td(num(f.size), "num"));
    tr.appendChild(traderCell(f.taker, f.taker_wallet, net[f.taker_wallet] || 0));
    tr.appendChild(traderCell(f.maker, f.maker_wallet, net[f.maker_wallet] || 0));
    frag.appendChild(tr);
  }
  tapeRowsEl.replaceChildren(frag);
}

function initOutcomes() {
  outcomeSel.replaceChildren();
  const active = data.active;
  active.outcomes.forEach((name) => {
    const opt = document.createElement("option");
    opt.textContent = name;
    outcomeSel.appendChild(opt);
  });
  const wanted = active.token_ids.indexOf(window.TOKEN_ID);
  outcomeSel.selectedIndex = wanted >= 0 ? wanted : 0;
  headSub.textContent = ` — ${active.title || "Polymarket order book"}`;
  bookHeading.textContent = `Order book — ${active.short_label}`;
  initialised = true;
}

async function load() {
  const params = new URLSearchParams({ event_id: window.EVENT_ID });
  if (window.CONDITION_ID) params.set("condition_id", window.CONDITION_ID);
  if (window.TITLE) params.set("title", window.TITLE);  // labels the request in the trace
  try {
    const resp = await fetch(`/api/book?${params}`);
    const payload = await resp.json();
    if (payload.error) {
      statusEl.textContent = `Order book failed to load: ${payload.error}`;
      return;
    }
    data = payload;
    if (!initialised) initOutcomes();
    renderBook();
    renderTape();
    statusEl.textContent = `Updated ${new Date().toLocaleTimeString()}`;
  } catch (err) {
    statusEl.textContent = `Order book failed to load: ${err}`;
  }
}

load();
setInterval(() => { if (autoEl.checked) load(); }, AUTO_REFRESH_MS);

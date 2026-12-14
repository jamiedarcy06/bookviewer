// Bet Log: the personal record of deposits/withdrawals, bonus bets, and bets
// placed (see bet_log.py). Bets land here either typed in through the form
// below, or automatically the moment "Mark placed" is clicked in the arb
// modal (arb_modal.js posts to /api/bet_log/bets with source="arb_leg") --
// this page never distinguishes the two beyond the Source column. Resolving
// a bet win/lost, and entering its closing price, are always done here by
// hand; nothing settles or closes itself.
"use strict";

const REFRESH_MS = 5000;

const summaryEl = document.getElementById("summary");
const ledgerRowsEl = document.getElementById("ledger-rows");
const bonusRowsEl = document.getElementById("bonus-rows");
const betsRowsEl = document.getElementById("bets-rows");
const statusEl = document.getElementById("statusbar");

function el(tag, className, text) {
  const e = document.createElement(tag);
  if (className) e.className = className;
  if (text !== undefined) e.textContent = text;
  return e;
}

function tile(k, v, sub, warn) {
  const t = el("div", "stat-tile" + (warn ? " warn" : ""));
  t.appendChild(el("div", "k", k));
  t.appendChild(el("div", "v", String(v)));
  if (sub) t.appendChild(el("div", "sub", sub));
  return t;
}

// A per-bookie tile: "$cash_available [$pending] (pnl)" -- square brackets
// are the stake currently tied up in open bets, round brackets are realized
// P/L, coloured green/red by its sign so a bookie's headline cash figure
// doesn't have to double as the profit signal.
function bookieTile(bookie, cashAvailable, openStake, realizedProfit) {
  const t = el("div", "stat-tile");
  t.appendChild(el("div", "k", bookie));
  const v = el("div", "v");
  v.appendChild(document.createTextNode(`${money(cashAvailable)} `));
  v.appendChild(document.createTextNode(`[${money(openStake)}] `));
  v.appendChild(el("span", realizedProfit < 0 ? "pnl-neg" : "pnl-pos", `(${money(realizedProfit)})`));
  t.appendChild(v);
  return t;
}

function money(v) {
  const n = Number(v) || 0;
  return `${n < 0 ? "-" : ""}$${Math.abs(n).toFixed(2)}`;
}

function fmtTime(iso) {
  if (!iso) return "—";
  return new Date(iso).toLocaleString();
}

// datetime-local inputs read/write in the BROWSER's local time zone (no IANA
// zone support without a library) -- fine here since this is a personal,
// single-user desktop app and the browser's local zone is the user's own.
function toLocalInputValue(iso) {
  const d = new Date(iso);
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function capitalize(s) {
  return s ? s[0].toUpperCase() + s.slice(1) : s;
}

async function api(method, path, body) {
  const resp = await fetch(path, {
    method,
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) throw new Error(data.error || `request failed (${resp.status})`);
  return data;
}

// Balance shown as "$cash_available [$pending] (pnl)" -- the headline figure
// is cash actually free to withdraw/bet right now (open bet stakes already
// left it); [pending] is how much is tied up in still-open bets; (pnl) is
// realized profit/loss, coloured by sign.
function renderSummary(s, bookieBalances) {
  const frag = document.createDocumentFragment();
  frag.appendChild(tile("open stake", money(s.open_stake), `${s.bets_open} open bet(s)`));
  frag.appendChild(tile("realized P/L", money(s.realized_profit), `${s.bets_won}W / ${s.bets_lost}L`, s.realized_profit < 0));
  frag.appendChild(tile("deposited", money(s.total_deposited)));
  frag.appendChild(tile("withdrawn", money(s.total_withdrawn)));
  frag.appendChild(tile("net deposited", money(s.net_deposited)));
  frag.appendChild(tile("active bonus", money(s.active_bonus_value)));
  for (const b of bookieBalances || []) {
    frag.appendChild(bookieTile(b.bookie, b.cash_available, b.open_stake, b.realized_profit));
  }
  summaryEl.replaceChildren(frag);
}

// -- ledger -------------------------------------------------------------

function renderLedger(rows) {
  if (!rows.length) {
    const tr = el("tr");
    tr.appendChild(Object.assign(el("td", "empty", "No deposits or withdrawals logged."), { colSpan: 6 }));
    ledgerRowsEl.replaceChildren(tr);
    return;
  }
  const frag = document.createDocumentFragment();
  for (const r of rows) {
    const tr = el("tr");

    const timeTd = el("td");
    const timeInput = document.createElement("input");
    timeInput.type = "datetime-local";
    timeInput.value = toLocalInputValue(r.created_at);
    timeInput.addEventListener("change", async () => {
      if (!timeInput.value) return;
      timeInput.disabled = true;
      try {
        await api("POST", `/api/bet_log/ledger/${r.id}/time`, { created_at: new Date(timeInput.value).toISOString() });
        statusEl.textContent = "time updated";
      } catch (err) {
        statusEl.textContent = `time update failed: ${err.message}`;
      } finally {
        timeInput.disabled = false;
      }
    });
    timeTd.appendChild(timeInput);
    tr.appendChild(timeTd);

    tr.appendChild(el("td", null, r.bookie));
    tr.appendChild(el("td", null, capitalize(r.kind)));
    tr.appendChild(el("td", "num", money(r.amount)));
    tr.appendChild(el("td", null, r.notes || ""));
    const actionTd = el("td");
    const del = el("button", null, "Delete");
    del.type = "button";
    del.addEventListener("click", async () => {
      del.disabled = true;
      try {
        await api("DELETE", `/api/bet_log/ledger/${r.id}`);
        refresh();
      } catch (err) {
        statusEl.textContent = `delete failed: ${err.message}`;
        del.disabled = false;
      }
    });
    actionTd.appendChild(del);
    tr.appendChild(actionTd);
    frag.appendChild(tr);
  }
  ledgerRowsEl.replaceChildren(frag);
}

// -- bonus bets -----------------------------------------------------------

const BONUS_STATUS_LABEL = { active: "Active", expired: "Expired", redeemed: "Redeemed" };

function renderBonusBets(rows) {
  if (!rows.length) {
    const tr = el("tr");
    tr.appendChild(Object.assign(el("td", "empty", "No bonus bets logged."), { colSpan: 7 }));
    bonusRowsEl.replaceChildren(tr);
    return;
  }
  const frag = document.createDocumentFragment();
  for (const r of rows) {
    const tr = el("tr", `bonus-${r.status}`);
    tr.appendChild(el("td", null, fmtTime(r.created_at)));
    tr.appendChild(el("td", null, r.bookie));
    tr.appendChild(el("td", "num", money(r.amount)));
    tr.appendChild(el("td", null, r.expires_at || "—"));
    tr.appendChild(el("td", null, BONUS_STATUS_LABEL[r.status] || r.status));
    tr.appendChild(el("td", null, r.notes || ""));

    const actionTd = el("td", "logs-actions");
    if (!r.redeemed) {
      const redeem = el("button", null, "Mark redeemed");
      redeem.type = "button";
      redeem.addEventListener("click", async () => {
        redeem.disabled = true;
        try {
          await api("POST", `/api/bet_log/bonus_bets/${r.id}/redeem`, { redeemed: true });
          refresh();
        } catch (err) {
          statusEl.textContent = `update failed: ${err.message}`;
          redeem.disabled = false;
        }
      });
      actionTd.appendChild(redeem);
    }
    const del = el("button", null, "Delete");
    del.type = "button";
    del.addEventListener("click", async () => {
      del.disabled = true;
      try {
        await api("DELETE", `/api/bet_log/bonus_bets/${r.id}`);
        refresh();
      } catch (err) {
        statusEl.textContent = `delete failed: ${err.message}`;
        del.disabled = false;
      }
    });
    actionTd.appendChild(del);
    tr.appendChild(actionTd);
    frag.appendChild(tr);
  }
  bonusRowsEl.replaceChildren(frag);
}

// -- bets -------------------------------------------------------------

const STATUS_LABEL = { open: "Open", won: "Won", lost: "Lost" };

// A numeric cell that PATCHes bet_log on change -- used for Price/Stake so a
// typo'd figure (like the $50-vs-$50.01 form bug) can be fixed in place
// instead of deleting and re-adding the whole row.
function editableNumberTd(betId, field, value, step) {
  const td = el("td", "num");
  const input = document.createElement("input");
  input.type = "number";
  input.step = step || "any";
  input.className = "logs-inline-num";
  if (value !== null && value !== undefined) input.value = value;
  input.placeholder = "—";
  input.addEventListener("change", async () => {
    input.disabled = true;
    try {
      const body = {};
      body[field] = input.value === "" ? null : parseFloat(input.value);
      await api("PATCH", `/api/bet_log/bets/${betId}`, body);
      statusEl.textContent = `${field} updated`;
      refresh();
    } catch (err) {
      statusEl.textContent = `update failed: ${err.message}`;
    } finally {
      input.disabled = false;
    }
  });
  td.appendChild(input);
  return td;
}

const CLOSING_SOURCE_LABEL = { manual: "manual", auto: "auto", missed: "missed", history: "history" };

// Closing price + when it was captured, both independently editable -- for
// an arb_leg bet with live-board context, the price may already be here
// because _closing_line_worker (web/app.py) filled it in on its own ~2 min
// before kickoff; typing over it here always counts as a manual correction
// (see api_bet_log_update_bet).
function closingCellTd(bet) {
  const td = el("td", "closing-cell");

  async function save(body) {
    try {
      await api("PATCH", `/api/bet_log/bets/${bet.id}`, body);
      statusEl.textContent = "closing line updated";
      refresh();
    } catch (err) {
      statusEl.textContent = `update failed: ${err.message}`;
    }
  }

  const priceInput = document.createElement("input");
  priceInput.type = "number";
  priceInput.step = "0.001";
  priceInput.className = "logs-inline-num";
  priceInput.placeholder = "—";
  if (bet.closing_price !== null && bet.closing_price !== undefined) priceInput.value = bet.closing_price;
  if (!bet.match_key) priceInput.title = "Manual entry -- no live match reference to auto-fetch from";
  priceInput.addEventListener("change", () => {
    save({ closing_price: priceInput.value === "" ? null : parseFloat(priceInput.value) });
  });
  td.appendChild(priceInput);

  const timeWrap = el("div", "closing-time-wrap");
  if (bet.kickoff_at) {
    // Expressed relative to kickoff, not a calendar date -- that's the
    // number that actually matters for judging a closing line (how close to
    // the market closing this price was taken), and it's exactly what the
    // auto job itself is timed against.
    const minsInput = document.createElement("input");
    minsInput.type = "number";
    minsInput.step = "0.1";
    minsInput.className = "logs-inline-num closing-mins";
    minsInput.title = "Minutes before kickoff this price was captured (negative = after kickoff)";
    minsInput.placeholder = "min before";
    if (bet.closing_captured_at) {
      const mins = (new Date(bet.kickoff_at).getTime() - new Date(bet.closing_captured_at).getTime()) / 60000;
      minsInput.value = Math.round(mins * 10) / 10;
    }
    minsInput.addEventListener("change", () => {
      if (minsInput.value === "") return;
      const iso = new Date(new Date(bet.kickoff_at).getTime() - parseFloat(minsInput.value) * 60000).toISOString();
      save({ closing_captured_at: iso });
    });
    timeWrap.appendChild(minsInput);
    timeWrap.appendChild(el("span", "closing-mins-label", "min before"));
  } else {
    // No live kickoff reference (manual entry, or the lookup failed) -- fall
    // back to an absolute time, the only thing there's anything to be
    // relative to.
    const timeInput = document.createElement("input");
    timeInput.type = "datetime-local";
    timeInput.className = "logs-inline-time";
    timeInput.title = "When this closing price was captured (no kickoff time on record for this bet)";
    if (bet.closing_captured_at) timeInput.value = toLocalInputValue(bet.closing_captured_at);
    timeInput.addEventListener("change", () => {
      if (!timeInput.value) return;
      save({ closing_captured_at: new Date(timeInput.value).toISOString() });
    });
    timeWrap.appendChild(timeInput);
  }
  td.appendChild(timeWrap);

  if (bet.closing_source) {
    td.appendChild(el("div", `closing-source closing-${bet.closing_source}`, CLOSING_SOURCE_LABEL[bet.closing_source] || bet.closing_source));
  }
  return td;
}

let lastBets = [];
const betsBookieFilterEl = document.getElementById("bets-bookie-filter");

function applyBetsFilter(rows) {
  const bookie = betsBookieFilterEl.value;
  return bookie ? rows.filter((r) => r.bookie === bookie) : rows;
}

function renderBets(rows) {
  if (!rows.length) {
    const tr = el("tr");
    const msg = lastBets.length ? "No bets for this bookie." : "No bets logged yet.";
    tr.appendChild(Object.assign(el("td", "empty", msg), { colSpan: 17 }));
    betsRowsEl.replaceChildren(tr);
    return;
  }
  const frag = document.createDocumentFragment();
  for (const r of rows) {
    const tr = el("tr", r.status === "won" ? "bet-won" : r.status === "lost" ? "bet-lost" : "");
    tr.appendChild(el("td", null, fmtTime(r.created_at)));
    tr.appendChild(el("td", null, r.bookie));
    tr.appendChild(el("td", null, r.sport ? r.sport.toUpperCase() : ""));
    tr.appendChild(el("td", null, r.match));
    tr.appendChild(el("td", null, r.market));
    tr.appendChild(el("td", null, r.selection));
    tr.appendChild(editableNumberTd(r.id, "price", r.price, "0.001"));
    tr.appendChild(editableNumberTd(r.id, "stake", r.stake, "any"));
    tr.appendChild(editableNumberTd(r.id, "ev", r.ev, "any"));
    tr.appendChild(el("td", "num", money(r.payout)));
    tr.appendChild(closingCellTd(r));

    const snrTd = el("td");
    const snrInput = document.createElement("input");
    snrInput.type = "checkbox";
    snrInput.checked = !!r.snr_bonus;
    snrInput.title = "Stake-not-returned bonus bet";
    snrInput.addEventListener("change", async () => {
      snrInput.disabled = true;
      try {
        await api("PATCH", `/api/bet_log/bets/${r.id}`, { snr_bonus: snrInput.checked });
        refresh();
      } catch (err) {
        statusEl.textContent = `update failed: ${err.message}`;
        snrInput.disabled = false;
      }
    });
    snrTd.appendChild(snrInput);
    tr.appendChild(snrTd);

    tr.appendChild(el("td", null, r.source === "arb_leg" ? "arb" : "manual"));
    const vsTd = el("td", "note", r.other_legs || "");
    vsTd.title = r.other_legs || "";
    tr.appendChild(vsTd);
    tr.appendChild(el("td", null, STATUS_LABEL[r.status] || r.status));
    tr.appendChild(el("td", null, r.notes || ""));

    const actionTd = el("td", "logs-actions");
    if (r.status === "open") {
      const won = el("button", null, "Won");
      const lost = el("button", null, "Lost");
      won.type = "button";
      lost.type = "button";
      won.addEventListener("click", () => resolveBet(r.id, "won", [won, lost]));
      lost.addEventListener("click", () => resolveBet(r.id, "lost", [won, lost]));
      actionTd.appendChild(won);
      actionTd.appendChild(lost);
    } else {
      const reopen = el("button", null, "Reopen");
      reopen.type = "button";
      reopen.addEventListener("click", () => resolveBet(r.id, "open", [reopen]));
      actionTd.appendChild(reopen);
    }
    const del = el("button", null, "Delete");
    del.type = "button";
    del.addEventListener("click", async () => {
      del.disabled = true;
      try {
        await api("DELETE", `/api/bet_log/bets/${r.id}`);
        refresh();
      } catch (err) {
        statusEl.textContent = `delete failed: ${err.message}`;
        del.disabled = false;
      }
    });
    actionTd.appendChild(del);
    tr.appendChild(actionTd);
    frag.appendChild(tr);
  }
  betsRowsEl.replaceChildren(frag);
}

async function resolveBet(id, status, buttons) {
  buttons.forEach((b) => (b.disabled = true));
  try {
    await api("POST", `/api/bet_log/bets/${id}/resolve`, { status });
    refresh();
  } catch (err) {
    statusEl.textContent = `resolve failed: ${err.message}`;
    buttons.forEach((b) => (b.disabled = false));
  }
}

// -- performance chart ----------------------------------------------------
// Two cumulative curves sharing one time axis and one $ axis (never a dual
// y-axis): realized P/L (solid), stepped at each bet's resolution time, vs.
// logged EV (dashed), stepped at each bet's placement time. The two are
// allowed to diverge in event timing -- that's the point. EV tracks what a
// bet was worth (against fair, devigged prices) the moment it was placed;
// P/L tracks what actually landed once it resolved, which can be weeks
// later. The gap between the two curves over time is the whole reason to
// log EV at all: a healthy operation's P/L should wander around its EV
// curve, not drift steadily away from it.

const perfSvg = document.getElementById("perf-chart");
const perfLegendEl = document.getElementById("perf-chart-legend");
const perfTooltipEl = document.getElementById("perf-chart-tooltip");
const perfWrapEl = document.getElementById("perf-chart-wrap");

function svgEl(tag, attrs) {
  const e = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const k in attrs) e.setAttribute(k, attrs[k]);
  return e;
}

// Real cash P/L from one resolved bet -- mirrors bet_log.py::_bet_profit,
// read off the already fee/commission-net `payout` field the API sends
// (stake + net win profit) rather than re-deriving Betfair's per-sport
// commission client-side a second time.
function betRealizedProfit(r) {
  if (r.status !== "won") return r.snr_bonus ? 0 : -r.stake;
  return r.payout - r.stake;
}

// One P/L event per resolved bet -- EXCEPT arb legs that share the same
// (match_key, arb_market_id): those are legs of the same arb, resolved by
// clicking Won/Lost on each leg separately, often seconds or minutes apart.
// Plotting each leg the instant its own button is clicked makes the curve
// spike by the full win, then partly revert when the losing leg is resolved
// after it -- real and technically accurate, but reads as noise since the
// two clicks are really one economic event (the match finishing). So a
// same-arb group only contributes ONE point, at the time its LAST leg
// resolves, worth the group's combined profit -- if any leg in the group is
// still open, the whole group is held back rather than shown half-settled.
// A manual bet, or an arb leg with no match_key (logged before this field
// existed), is never grouped and still plots on its own.
function pnlEventsFromBets(bets) {
  const groups = new Map();
  const standalone = [];
  for (const r of bets) {
    if (r.source === "arb_leg" && r.match_key) {
      const key = `${r.match_key}|${r.arb_market_id ?? ""}`;
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(r);
    } else if (r.status === "won" || r.status === "lost") {
      standalone.push(r);
    }
  }
  const events = standalone.map((r) => ({
    t: new Date(r.resolved_at || r.created_at).getTime(),
    v: betRealizedProfit(r),
  }));
  for (const groupBets of groups.values()) {
    if (groupBets.some((r) => r.status === "open")) continue;
    const t = Math.max(...groupBets.map((r) => new Date(r.resolved_at || r.created_at).getTime()));
    const v = groupBets.reduce((sum, r) => sum + betRealizedProfit(r), 0);
    events.push({ t, v });
  }
  return events;
}

// Cumulative running-total series from a list of {t, v} events, sorted
// ascending by t.
function cumulativeSeries(events) {
  events.sort((a, b) => a.t - b.t);
  let running = 0;
  return events.map((e) => {
    running += e.v;
    return { t: e.t, v: running };
  });
}

// A step-function SVG path: the running total holds flat until the next bet
// event, then jumps -- the correct shape for a value that only changes at
// discrete events, not a smooth interpolation between them. Starts flat at
// 0 from x0, ends flat at the last value out to x1 (the right edge, usually
// "now").
function stepPath(points, x0, x1, scaleX, scaleY) {
  if (!points.length) return "";
  let d = `M ${scaleX(x0)} ${scaleY(0)}`;
  let prevV = 0;
  for (const p of points) {
    d += ` L ${scaleX(p.t)} ${scaleY(prevV)} L ${scaleX(p.t)} ${scaleY(p.v)}`;
    prevV = p.v;
  }
  d += ` L ${scaleX(x1)} ${scaleY(prevV)}`;
  return d;
}

function fmtDate(t) {
  return new Date(t).toLocaleString(undefined, {
    month: "short", day: "numeric", hour: "2-digit", minute: "2-digit",
  });
}

// Last known value of a step series at time t (0 before the first event) --
// what the crosshair tooltip reads off both curves at the hovered x.
function valueAt(series, t) {
  let v = 0;
  for (const p of series) {
    if (p.t > t) break;
    v = p.v;
  }
  return v;
}

function renderPerfChart(bets) {
  const evEvents = bets
    .filter((r) => r.ev !== null && r.ev !== undefined)
    .map((r) => ({ t: new Date(r.created_at).getTime(), v: r.ev }));
  const pnlEvents = pnlEventsFromBets(bets);

  if (!evEvents.length && !pnlEvents.length) {
    perfSvg.replaceChildren();
    perfLegendEl.replaceChildren();
    const msg = svgEl("text", { x: "50%", y: "50%", "text-anchor": "middle", class: "perf-chart-empty-text" });
    msg.textContent = "No EV or resolved bets logged yet.";
    perfSvg.setAttribute("width", "100%");
    perfSvg.setAttribute("height", 220);
    perfSvg.appendChild(msg);
    return;
  }

  const evSeries = cumulativeSeries(evEvents);
  const pnlSeries = cumulativeSeries(pnlEvents);

  const allT = [...evEvents, ...pnlEvents].map((e) => e.t);
  const x0 = Math.min(...allT);
  const x1 = Math.max(Date.now(), ...allT);
  const allV = [0, ...evSeries.map((p) => p.v), ...pnlSeries.map((p) => p.v)];
  let yMin = Math.min(...allV);
  let yMax = Math.max(...allV);
  if (yMin === yMax) {
    yMin -= 1;
    yMax += 1;
  }
  const pad = (yMax - yMin) * 0.1 || 1;
  yMin -= pad;
  yMax += pad;

  const rect = perfWrapEl.getBoundingClientRect();
  const W = Math.max(rect.width, 300);
  const H = 220;
  const M = { top: 12, right: 12, bottom: 22, left: 56 };
  perfSvg.setAttribute("width", W);
  perfSvg.setAttribute("height", H);
  perfSvg.replaceChildren();

  const plotW = Math.max(W - M.left - M.right, 1);
  const plotH = Math.max(H - M.top - M.bottom, 1);
  const scaleX = (t) => M.left + ((t - x0) / (x1 - x0 || 1)) * plotW;
  const scaleY = (v) => H - M.bottom - ((v - yMin) / (yMax - yMin || 1)) * plotH;

  // Zero baseline + min/max ticks -- muted hairline, solid (dashing is
  // reserved for the EV line's identity, never used for chrome).
  for (const v of [yMin + pad, 0, yMax - pad]) {
    if (v < yMin || v > yMax) continue;
    const y = scaleY(v);
    perfSvg.appendChild(svgEl("line", { x1: M.left, x2: W - M.right, y1: y, y2: y, class: "perf-grid" }));
    const label = svgEl("text", { x: M.left - 8, y: y + 3, "text-anchor": "end", class: "perf-axis-label" });
    label.textContent = money(v);
    perfSvg.appendChild(label);
  }

  // x-axis: first and last event date only -- a denser tick set would just
  // repeat what the crosshair tooltip already shows on hover.
  for (const t of [x0, x1]) {
    const label = svgEl("text", { x: scaleX(t), y: H - 4, "text-anchor": t === x0 ? "start" : "end", class: "perf-axis-label" });
    label.textContent = fmtDate(t);
    perfSvg.appendChild(label);
  }

  if (pnlSeries.length) {
    perfSvg.appendChild(svgEl("path", { d: stepPath(pnlSeries, x0, x1, scaleX, scaleY), class: "perf-line perf-line-pnl" }));
  }
  if (evSeries.length) {
    perfSvg.appendChild(svgEl("path", { d: stepPath(evSeries, x0, x1, scaleX, scaleY), class: "perf-line perf-line-ev" }));
  }

  // Crosshair + one shared tooltip that lists both series at the hovered x --
  // the pointer never has to land on a line to read a value (see dataviz
  // skill's interaction guidance).
  const crosshair = svgEl("line", { x1: M.left, x2: M.left, y1: M.top, y2: H - M.bottom, class: "perf-crosshair" });
  crosshair.style.display = "none";
  perfSvg.appendChild(crosshair);

  const hitRect = svgEl("rect", { x: M.left, y: M.top, width: plotW, height: plotH, class: "perf-hit-rect" });
  perfSvg.appendChild(hitRect);

  hitRect.addEventListener("mousemove", (ev) => {
    const svgRect = perfSvg.getBoundingClientRect();
    const px = ev.clientX - svgRect.left;
    const t = x0 + ((px - M.left) / plotW) * (x1 - x0);
    crosshair.setAttribute("x1", px);
    crosshair.setAttribute("x2", px);
    crosshair.style.display = "";
    const pnlV = valueAt(pnlSeries, t);
    const evV = valueAt(evSeries, t);
    const frag = document.createDocumentFragment();
    frag.appendChild(el("div", "perf-tooltip-date", fmtDate(t)));
    const pnlRow = el("div", "perf-tooltip-row");
    pnlRow.appendChild(el("span", "perf-tooltip-key perf-tooltip-key-pnl"));
    pnlRow.appendChild(el("span", null, `P/L ${money(pnlV)}`));
    frag.appendChild(pnlRow);
    const evRow = el("div", "perf-tooltip-row");
    evRow.appendChild(el("span", "perf-tooltip-key perf-tooltip-key-ev"));
    evRow.appendChild(el("span", null, `EV ${money(evV)}`));
    frag.appendChild(evRow);
    perfTooltipEl.replaceChildren(frag);
    perfTooltipEl.style.display = "block";
    perfTooltipEl.style.left = `${Math.min(Math.max(px - 40, 0), Math.max(W - 110, 0))}px`;
  });
  hitRect.addEventListener("mouseleave", () => {
    crosshair.style.display = "none";
    perfTooltipEl.style.display = "none";
  });

  const legendFrag = document.createDocumentFragment();
  const pnlKey = el("div", "perf-legend-item");
  pnlKey.appendChild(el("span", "perf-legend-swatch perf-legend-swatch-pnl"));
  pnlKey.appendChild(el("span", null, "Realized P/L"));
  legendFrag.appendChild(pnlKey);
  const evKey = el("div", "perf-legend-item");
  evKey.appendChild(el("span", "perf-legend-swatch perf-legend-swatch-ev"));
  evKey.appendChild(el("span", null, "Expected value (EV)"));
  legendFrag.appendChild(evKey);
  perfLegendEl.replaceChildren(legendFrag);
}

// True while an input inside one of the editable tables has focus -- the
// periodic refresh skips its render while this is true so it doesn't wipe a
// half-typed edit out from under the user (same guard arb_modal.js uses).
function isEditingTableInput() {
  const active = document.activeElement;
  if (!active || active.tagName !== "INPUT") return false;
  return ledgerRowsEl.contains(active) || betsRowsEl.contains(active);
}

async function refresh() {
  if (isEditingTableInput()) return;
  try {
    const data = await api("GET", "/api/bet_log");
    renderSummary(data.summary, data.bookie_balances);
    renderLedger(data.ledger);
    renderBonusBets(data.bonus_bets);
    lastBets = data.bets;
    renderBets(applyBetsFilter(lastBets));
    renderPerfChart(lastBets);
    statusEl.textContent =
      `${data.bets.length} bet(s) · ${data.ledger.length} ledger entr${data.ledger.length === 1 ? "y" : "ies"}` +
      ` · ${data.bonus_bets.length} bonus bet(s) · updated ${new Date().toLocaleTimeString()}`;
  } catch (err) {
    statusEl.textContent = `refresh failed: ${err.message}`;
  }
}

document.getElementById("ledger-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const statusEl2 = document.getElementById("ledger-form-status");
  const timeVal = document.getElementById("ledger-time").value;
  const body = {
    bookie: document.getElementById("ledger-bookie").value,
    kind: document.getElementById("ledger-kind").value,
    amount: parseFloat(document.getElementById("ledger-amount").value),
    notes: document.getElementById("ledger-notes").value,
    created_at: timeVal ? new Date(timeVal).toISOString() : null,
  };
  try {
    await api("POST", "/api/bet_log/ledger", body);
    document.getElementById("ledger-amount").value = "";
    document.getElementById("ledger-time").value = "";
    document.getElementById("ledger-notes").value = "";
    statusEl2.textContent = "";
    refresh();
  } catch (err) {
    statusEl2.textContent = err.message;
  }
});

document.getElementById("bonus-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const statusEl2 = document.getElementById("bonus-form-status");
  const body = {
    bookie: document.getElementById("bonus-bookie").value,
    amount: parseFloat(document.getElementById("bonus-amount").value),
    expires_at: document.getElementById("bonus-expires").value,
    notes: document.getElementById("bonus-notes").value,
  };
  try {
    await api("POST", "/api/bet_log/bonus_bets", body);
    document.getElementById("bonus-amount").value = "";
    document.getElementById("bonus-expires").value = "";
    document.getElementById("bonus-notes").value = "";
    statusEl2.textContent = "";
    refresh();
  } catch (err) {
    statusEl2.textContent = err.message;
  }
});

document.getElementById("bet-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const statusEl2 = document.getElementById("bet-form-status");
  const kickoffVal = document.getElementById("bet-kickoff").value;
  const body = {
    bookie: document.getElementById("bet-bookie").value,
    sport: document.getElementById("bet-sport").value,
    match: document.getElementById("bet-match").value,
    market: document.getElementById("bet-market").value,
    selection: document.getElementById("bet-selection").value,
    price: parseFloat(document.getElementById("bet-price").value),
    stake: parseFloat(document.getElementById("bet-stake").value),
    ev: document.getElementById("bet-ev").value === "" ? null : parseFloat(document.getElementById("bet-ev").value),
    notes: document.getElementById("bet-notes").value,
    snr_bonus: document.getElementById("bet-snr").checked,
    // A kickoff time (optional) lets the closing line for this manual bet be
    // entered as "minutes before kickoff", same as an auto-logged arb leg.
    kickoff_at: kickoffVal ? new Date(kickoffVal).toISOString() : null,
    source: "manual",
  };
  try {
    await api("POST", "/api/bet_log/bets", body);
    ["bet-match", "bet-market", "bet-selection", "bet-price", "bet-stake", "bet-ev", "bet-notes", "bet-kickoff"].forEach((id) => {
      document.getElementById(id).value = "";
    });
    document.getElementById("bet-snr").checked = false;
    statusEl2.textContent = "";
    refresh();
  } catch (err) {
    statusEl2.textContent = err.message;
  }
});

betsBookieFilterEl.addEventListener("change", () => renderBets(applyBetsFilter(lastBets)));

refresh();
setInterval(refresh, REFRESH_MS);

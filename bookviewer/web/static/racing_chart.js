// Shared racing price-movement chart (history race sheet + horse page).
//
// One runner, one market (picker: Win / Place / Top 2-4 -- MARKETS), step
// lines (a quoted price holds until the next change):
//   1 Best fixed      -- the max across every non-Betfair book at each moment
//   2 Betfair back    3 Betfair lay      (Win/Place only)
//   4 Tote            -- TAB's pool if it quotes, else the book with most points
//   5 a compared series (optional, dashed) -- any one book's fixed price, or
//     (Win/Place) any book's tote, headline or per product ("Ladbrokes NSW Tote")
// Fixed categorical slots, never cycled. Legend + direct end labels (identity
// never by colour alone), crosshair with a tooltip listing every series.
//
//   window.drawPriceChart(rootEl, {
//     ticks: {win: {book: [[ts, price], ...]}, lay: {...}, place: {...}, ...},
//     startEpoch, jumpEpoch,  // scheduled jump / actual off (Betfair), either optional
//     toteProducts: {book: label}, subtitle,
//     title: "#3 Name", titleSuffix: "Venue R5",  // " -- <market> price movement, " between
//     books: [{name, label}],   // offered in the compare picker
//     runners: [{number, name, scratched}], runner, onRunner(n),  // runner picker
//   })
//
// "Hide outliers" (on by default) is two robust-statistics passes, measured
// against the recorded history (2026-10): tote pools -- thin ones especially,
// hours out -- and Betfair's book throw one-off prices that snap straight back
// (a 8.2 tote reading 13.6 for one poll, a lay gapping to 250 for 35s).
//   1. despike(): per book series, before "best" is taken, a point that sits
//      off BOTH its neighbourhoods (median of up to SPIKE_K ticks either side,
//      log-price) in the same direction by more than max(SPIKE_FLOOR,
//      SPIKE_MAD x the robust MAD) and comes back within a short hold, is
//      dropped -- the previous price holds through it, as a step line would.
//      Drops ~2% of tote ticks, ~4% of Betfair lay ticks, ~0.2% of fixed.
//      Level shifts survive (one side's median moves with the point).
//   2. The y-axis fits only prices within FIT_RATIO of the best fixed price at
//      that moment, so a sustained wild line (a 250 lay, a 3x-off early tote)
//      runs along the edge, arrowed, instead of squashing everything flat.
//
// Zoom: drag across the plot to zoom the time axis to that stretch (repeatable,
// down to ZOOM_MIN seconds); the y-axis refits to what's visible, and the end
// labels read the prices at the right edge. Double-click or "Reset zoom" to
// undo. Remembered per chart for the page load, so polls/runner switches keep it.
"use strict";

(function () {
  const SERIES = [
    { id: "best", color: "--series-1" },
    { id: "bf_back", color: "--series-2" },
    { id: "bf_lay", color: "--series-3" },
    { id: "tote", color: "--series-4" },
    { id: "compare", color: "--series-5", dash: "5 3" },
  ];
  // History tick markets behind each chartable market (racing_history records them all).
  const MARKETS = [
    { id: "win", label: "Win", fixed: "win", lay: "lay", tote: "tote_win" },
    { id: "place", label: "Place", fixed: "place", lay: "place_lay", tote: "tote_place" },
    { id: "top2", label: "Top 2", fixed: "top2" },
    { id: "top3", label: "Top 3", fixed: "top3" },
    { id: "top4", label: "Top 4", fixed: "top4" },
  ];
  // Per page load, kept across runner switches and polls.
  let marketChoice = "win";
  const SVGNS = "http://www.w3.org/2000/svg";
  const SYD = { timeZone: "Australia/Sydney", hour12: false };
  // Remembered per page load, so re-rendering on a poll keeps the pick.
  const compareChoice = new WeakMap();
  const zoomChoice = new WeakMap(); // root -> [t0, t1] epoch seconds
  const ZOOM_MIN = 10;
  // "Hide outliers" -- see the header. On unless turned off; remembered across pages.
  function hideOutliers() {
    try {
      return localStorage.getItem("chart_hide_outliers") !== "0";
    } catch (_) {
      return true;
    }
  }
  const SPIKE_K = 3; // neighbours each side
  const SPIKE_FLOOR = Math.log(1.25); // never call a <25% blip a spike
  const SPIKE_MAD = 3 * 1.4826; // 3 sigma, MAD-estimated
  const SPIKE_HOLD = 900; // s; or 2.5x the local tick spacing (idle 30-min polls)
  const FIT_RATIO = Math.log(2);

  function median(a) {
    const s = [...a].sort((x, y) => x - y);
    const m = s.length >> 1;
    return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2;
  }
  // Returns [kept points, number dropped]. Null/<=1 prices are left alone.
  function despike(points) {
    const idx = [];
    for (let i = 0; i < points.length; i++) if (points[i][1] > 1) idx.push(i);
    const n = idx.length;
    if (n < 3) return [points, 0];
    const T = idx.map((i) => points[i][0]);
    const L = idx.map((i) => Math.log(points[i][1]));
    const drop = new Set();
    for (let i = 1; i < n - 1; i++) {
      const left = L.slice(Math.max(0, i - SPIKE_K), i);
      const right = L.slice(i + 1, i + 1 + SPIKE_K);
      const dl = L[i] - median(left);
      const dr = L[i] - median(right);
      if (dl * dr <= 0) continue; // between its neighbours, or a level shift
      const nb = left.concat(right);
      const m = median(nb);
      const thr = Math.max(SPIKE_FLOOR, SPIKE_MAD * median(nb.map((x) => Math.abs(x - m))));
      if (Math.min(Math.abs(dl), Math.abs(dr)) <= thr) continue;
      // The excursion lasts until a tick lands back near the neighbourhood.
      let j = i + 1;
      while (j < n && Math.abs(L[j] - m) > thr && (L[j] - m) * dl > 0) j++;
      const gaps = [];
      for (let q = Math.max(0, i - SPIKE_K); q < Math.min(n - 1, i + SPIKE_K); q++) gaps.push(T[q + 1] - T[q]);
      if (j < n && T[j] - T[i] <= Math.max(SPIKE_HOLD, 2.5 * median(gaps))) {
        for (let q = i; q < j; q++) drop.add(idx[q]);
      }
    }
    return [points.filter((_, i) => !drop.has(i)), drop.size];
  }

  function clock(ts, seconds) {
    return new Date(ts * 1000).toLocaleTimeString("en-AU", {
      ...SYD, hour: "2-digit", minute: "2-digit", second: seconds ? "2-digit" : undefined,
    });
  }
  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }
  function valueAt(points, t) {
    let v = null;
    for (const [ts, p] of points) {
      if (ts > t) break;
      v = p;
    }
    return v;
  }
  function niceTicks(lo, hi, count) {
    const step0 = (hi - lo || 1) / count;
    const mag = Math.pow(10, Math.floor(Math.log10(step0)));
    const step = [1, 2, 2.5, 5, 10].map((s) => s * mag).find((s) => s >= step0) || 10 * mag;
    const out = [];
    for (let v = Math.ceil(lo / step) * step; v <= hi + 1e-9; v += step) out.push(+v.toFixed(6));
    return out;
  }

  function drawPriceChart(root, opts) {
    const css = getComputedStyle(root);
    const color = (name) => css.getPropertyValue(name).trim();
    const svg = (tag, attrs) => {
      const e = document.createElementNS(SVGNS, tag);
      for (const [k, v] of Object.entries(attrs || {})) e.setAttribute(k, v);
      return e;
    };

    const ticks = opts.ticks || {};
    const clean = hideOutliers();
    const dropped = {}; // "market|book" -> spikes removed
    const tidy = (market) => {
      const byBook = ticks[market] || {};
      if (!clean) return byBook;
      const out = {};
      for (const [b, pts] of Object.entries(byBook)) [out[b], dropped[market + "|" + b]] = despike(pts);
      return out;
    };
    const hasData = (mk) =>
      [mk.fixed, mk.lay, mk.tote].some((m) => m && Object.values(ticks[m] || {}).some((pts) => pts.length));
    const mkt = MARKETS.find((m) => m.id === marketChoice && hasData(m)) || MARKETS.find(hasData) || MARKETS[0];
    const word = mkt.label.toLowerCase();
    const fixed = tidy(mkt.fixed);
    const lay = mkt.lay ? tidy(mkt.lay) : {};
    const tote = mkt.tote ? tidy(mkt.tote) : {};
    const corp = Object.entries(fixed).filter(([b]) => b !== "betfair");
    const toteBook = tote.tab ? "tab" : Object.keys(tote).sort((a, b) => tote[b].length - tote[a].length)[0];
    // Count only what feeds a drawn line: every fixed book (best / Betfair back /
    // compare), Betfair lay, and the one tote charted -- not the other books'
    // copies of the same national pool.
    let spikes = Object.keys(fixed).reduce((n, b) => n + (dropped[mkt.fixed + "|" + b] || 0), 0);
    spikes += (dropped[mkt.lay + "|betfair"] || 0) + (dropped[mkt.tote + "|" + toteBook] || 0);
    // Compare picker: "<tick market>|<book>" -> label, fixed books first, then
    // (Win/Place) every book's headline tote and each per-product tote column.
    const bookLabel = (name) => ((opts.books || []).find((b) => b.name === name) || {}).label || name;
    const has = (m, b) => ((ticks[m] || {})[b] || []).length > 0;
    const choices = { fixed: [], tote: [] };
    for (const b of opts.books || []) {
      if (b.name !== "betfair" && has(mkt.fixed, b.name)) choices.fixed.push([mkt.fixed + "|" + b.name, b.label]);
    }
    if (mkt.tote) {
      const side = mkt.id; // "win" | "place" -- per-product keys are "tote:<product>:<side>"
      for (const b of Object.keys(ticks[mkt.tote] || {}).sort()) {
        if (has(mkt.tote, b)) {
          const prod = (opts.toteProducts || {})[b];
          choices.tote.push([mkt.tote + "|" + b, bookLabel(b) + " tote" + (prod ? " (" + prod + ")" : "")]);
        }
      }
      for (const m of Object.keys(ticks).sort()) {
        const hit = /^tote:(.+):(win|place)$/.exec(m);
        if (!hit || hit[2] !== side) continue;
        for (const b of Object.keys(ticks[m]).sort()) {
          // The product a book headlines is already listed as "<book> tote (<product>)".
          if (has(m, b) && (opts.toteProducts || {})[b] !== hit[1]) choices.tote.push([m + "|" + b, bookLabel(b) + " " + hit[1]]);
        }
      }
    }
    const allChoices = new Map([...choices.fixed, ...choices.tote]);
    let compare = compareChoice.get(root) || "";
    if (compare && !allChoices.has(compare)) compare = "";
    let comparePts = [];
    if (compare) {
      const cut = compare.lastIndexOf("|");
      const [cm, cb] = [compare.slice(0, cut), compare.slice(cut + 1)];
      comparePts = (cm === mkt.fixed ? fixed : cm === mkt.tote ? tote : tidy(cm))[cb] || [];
      if (cm !== mkt.fixed && !(cm === mkt.tote && cb === toteBook)) spikes += dropped[cm + "|" + cb] || 0;
    }

    // Win: Betfair's in-running prices (history's ip_back/ip_lay, recorded only
    // once the race is in play) continue its back/lay lines past the Off line.
    const withInRunning = (pre, ipMarket) => {
      if (mkt.id !== "win" || !ticks[ipMarket]) return pre;
      const ip = tidy(ipMarket).betfair || [];
      return ip.length ? [...pre, ...ip].sort((a, b) => a[0] - b[0]) : pre;
    };
    const raw = {
      bf_back: withInRunning(fixed.betfair || [], "ip_back"),
      bf_lay: withInRunning(lay.betfair || [], "ip_lay"),
      tote: toteBook ? tote[toteBook] : [],
      compare: comparePts,
    };
    const times = new Set();
    for (const [, pts] of corp) for (const [ts] of pts) times.add(ts);
    for (const pts of Object.values(raw)) for (const [ts] of pts) times.add(ts);
    const xs = [...times].sort((a, b) => a - b);
    const values = {
      best: xs.map((x) => {
        let best = null;
        for (const [, pts] of corp) {
          const v = valueAt(pts, x);
          if (v != null && (best == null || v > best)) best = v;
        }
        return best;
      }),
    };
    for (const id of Object.keys(raw)) values[id] = xs.map((x) => valueAt(raw[id], x));
    const bfWord = mkt.id === "win" ? "" : word + " ";
    const labelOf = (def) => {
      if (def.id === "best") return "Best fixed " + word;
      if (def.id === "bf_back") return "Betfair " + bfWord + "back";
      if (def.id === "bf_lay") return "Betfair " + bfWord + "lay";
      if (def.id === "tote") return "Tote " + word + (toteBook ? " (" + ((opts.toteProducts || {})[toteBook] || toteBook) + ")" : "");
      const lbl = allChoices.get(compare) || compare;
      return compare.startsWith(mkt.fixed + "|") ? lbl + " fixed " + word : lbl + " " + word;
    };
    const active = SERIES.filter((def) => values[def.id].some((v) => v != null));

    root.replaceChildren();
    root.hidden = false;
    const head = el("div", "viz-head");
    const titles = el("div");
    const title = (opts.title ? opts.title + " — " : "") + mkt.label + " price movement";
    titles.appendChild(el("div", "viz-title", title + (opts.titleSuffix ? ", " + opts.titleSuffix : "")));
    let sub = opts.subtitle || "Sydney time · each line holds its price until the next change";
    if (spikes) sub += " · " + spikes + " spike" + (spikes === 1 ? "" : "s") + " hidden";
    const subEl = el("div", "viz-sub", sub);
    titles.appendChild(subEl);
    head.appendChild(titles);
    const runners = opts.runners || [];
    if (runners.length > 1 && opts.onRunner) {
      const pick = el("label", "viz-pick");
      pick.appendChild(document.createTextNode("Runner "));
      const sel = el("select");
      for (const r of runners) sel.appendChild(new Option("#" + r.number + " " + r.name + (r.scratched ? " (SCR)" : ""), r.number));
      sel.value = String(opts.runner);
      sel.addEventListener("change", () => opts.onRunner(Number(sel.value)));
      pick.appendChild(sel);
      head.appendChild(pick);
    }
    {
      const pick = el("label", "viz-pick");
      pick.appendChild(document.createTextNode("Market "));
      const sel = el("select");
      for (const m of MARKETS) {
        const o = new Option(m.label + (hasData(m) ? "" : " (none recorded)"), m.id);
        o.disabled = !hasData(m);
        sel.appendChild(o);
      }
      sel.value = mkt.id;
      sel.addEventListener("change", () => {
        marketChoice = sel.value;
        drawPriceChart(root, opts);
      });
      pick.appendChild(sel);
      head.appendChild(pick);
    }
    const fit = el("label", "viz-pick");
    const fitBox = el("input");
    fitBox.type = "checkbox";
    fitBox.checked = clean;
    fitBox.addEventListener("change", () => {
      try {
        localStorage.setItem("chart_hide_outliers", fitBox.checked ? "1" : "0");
      } catch (_) {
        /* not persisted -- still applies now */
      }
      drawPriceChart(root, opts);
    });
    fit.append(fitBox, document.createTextNode(" Hide outliers"));
    fit.title =
      "Drop one-off prices that snap straight back (thin tote pools, Betfair gaps), and fit the axis to " +
      "prices within 2x of the best fixed price -- anything further runs along the edge, arrowed";
    head.appendChild(fit);
    if (allChoices.size) {
      const pick = el("label", "viz-pick");
      pick.appendChild(document.createTextNode("Compare "));
      const sel = el("select");
      sel.appendChild(new Option("—", ""));
      for (const [group, list] of [["Fixed", choices.fixed], ["Tote", choices.tote]]) {
        if (!list.length) continue;
        const og = document.createElement("optgroup");
        og.label = group;
        for (const [v, lbl] of list) og.appendChild(new Option(lbl, v));
        sel.appendChild(og);
      }
      sel.value = compare;
      sel.addEventListener("change", () => {
        compareChoice.set(root, sel.value);
        drawPriceChart(root, opts);
      });
      pick.appendChild(sel);
      head.appendChild(pick);
    }
    root.appendChild(head);
    if (!xs.length || !active.length) {
      root.appendChild(el("div", "muted", "No price movement recorded for this runner yet."));
      return;
    }

    const legend = el("div", "viz-legend");
    for (const def of active) {
      const item = el("span");
      const key = el("i");
      key.style.background = color(def.color);
      if (def.dash) key.style.background = "repeating-linear-gradient(90deg," + color(def.color) + " 0 4px,transparent 4px 6px)";
      item.append(key, document.createTextNode(labelOf(def)));
      legend.appendChild(item);
    }
    root.appendChild(legend);

    const W = Math.max(320, root.clientWidth - 20);
    const H = 260;
    const M = { l: 40, r: 150, t: 10, b: 22 };
    const full0 = xs[0];
    const last = xs[xs.length - 1];
    const full1 = Math.max(last, Math.min(opts.startEpoch || last, last + 600), full0 + 60);
    // The visible time span: the full history, or the remembered zoom clamped to it.
    let zoom = zoomChoice.get(root);
    if (zoom && Math.min(zoom[1], full1) - Math.max(zoom[0], full0) < ZOOM_MIN) zoom = null;
    const x0 = zoom ? Math.max(zoom[0], full0) : full0;
    const x1 = zoom ? Math.min(zoom[1], full1) : full1;
    const resetZoom = () => {
      zoomChoice.delete(root);
      drawPriceChart(root, opts);
    };
    if (zoom) {
      const btn = el("button", "viz-zoom", "Reset zoom");
      btn.type = "button";
      btn.addEventListener("click", resetZoom);
      head.appendChild(btn);
      subEl.textContent += " · zoomed to " + clock(x0, x1 - x0 < 600) + "–" + clock(x1, x1 - x0 < 600) + ", double-click to reset";
    } else {
      subEl.textContent += " · drag across the chart to zoom";
    }
    // Visible ticks: iLo is the one whose price is held at the left edge, iHi
    // the one held at the right edge.
    let iLo = 0;
    let iHi = 0;
    for (let i = 0; i < xs.length; i++) {
      if (xs[i] <= x0) iLo = i;
      if (xs[i] <= x1) iHi = i;
    }
    // The axis is fitted to every visible price, or -- hiding outliers -- to those
    // within FIT_RATIO of the moment's reference: best fixed, else Betfair back,
    // else the median of whatever is quoted then.
    let all = active.flatMap((def) => values[def.id].slice(iLo, iHi + 1).filter((v) => v != null));
    if (!all.length) all = active.flatMap((def) => values[def.id].filter((v) => v != null));
    if (clean) {
      const near = [];
      for (let i = iLo; i <= iHi; i++) {
        const row = active.map((def) => values[def.id][i]).filter((v) => v != null);
        if (!row.length) continue;
        const ref = values.best[i] ?? values.bf_back[i] ?? median(row);
        for (const v of row) if (Math.abs(Math.log(v / ref)) <= FIT_RATIO) near.push(v);
      }
      if (near.length) all = near;
    }
    let lo = Math.min(...all);
    let hi = Math.max(...all);
    const pad = (hi - lo) * 0.08 || hi * 0.05 || 0.5;
    lo = Math.max(1, lo - pad);
    hi += pad;
    const X = (t) => M.l + ((t - x0) / (x1 - x0)) * (W - M.l - M.r);
    const Y = (v) => M.t + (1 - (v - lo) / (hi - lo)) * (H - M.t - M.b);

    const root2 = svg("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Price movement chart" });
    // Lines are pinned to (and clipped at) the plot area, so one off the fitted
    // axis runs along the edge instead of over the labels.
    const clipId = "plot-clip-" + Math.random().toString(36).slice(2);
    const defs = svg("defs");
    const clip = svg("clipPath", { id: clipId });
    clip.appendChild(svg("rect", { x: M.l, y: M.t, width: W - M.l - M.r, height: H - M.t - M.b }));
    defs.appendChild(clip);
    root2.appendChild(defs);
    for (const v of niceTicks(lo, hi, 5)) {
      root2.appendChild(svg("line", { x1: M.l, x2: W - M.r, y1: Y(v), y2: Y(v), stroke: color("--grid"), "stroke-width": 1 }));
      const tx = svg("text", { x: M.l - 6, y: Y(v) + 3, "text-anchor": "end" });
      tx.textContent = v.toFixed(v < 10 ? 2 : 1);
      root2.appendChild(tx);
    }
    const nT = 5;
    for (let i = 0; i <= nT; i++) {
      const t = x0 + ((x1 - x0) * i) / nT;
      const tx = svg("text", { x: X(t), y: H - 6, "text-anchor": i === 0 ? "start" : i === nT ? "end" : "middle" });
      // Seconds on the axis when the span is short, or minute labels repeat.
      tx.textContent = clock(Math.round(t), x1 - x0 < 600);
      root2.appendChild(tx);
    }
    if (opts.startEpoch && opts.startEpoch >= x0 && opts.startEpoch <= x1) {
      const jx = X(opts.startEpoch);
      root2.appendChild(svg("line", { x1: jx, x2: jx, y1: M.t, y2: H - M.b, stroke: color("--text-secondary"), "stroke-dasharray": "3 3", "stroke-width": 1 }));
      const jt = svg("text", { x: jx + 3, y: M.t + 9 });
      jt.textContent = "Jump";
      root2.appendChild(jt);
    }
    // The actual off (Betfair suspending / turning in-play), when recorded and far
    // enough from the scheduled time to draw apart.
    const off = opts.jumpEpoch;
    if (off && off >= x0 && off <= x1 && Math.abs(off - (opts.startEpoch || 0)) >= 5) {
      const ox = X(off);
      root2.appendChild(svg("line", { x1: ox, x2: ox, y1: M.t, y2: H - M.b, stroke: color("--text-secondary"), "stroke-width": 1 }));
      const ot = svg("text", { x: ox + 3, y: M.t + 20 });
      ot.textContent = "Off";
      root2.appendChild(ot);
    }

    const ends = [];
    for (const def of active) {
      const vals = values[def.id];
      let d = "";
      let pen = false;
      for (let i = 0; i < xs.length; i++) {
        const v = vals[i];
        if (v == null) {
          pen = false;
          continue;
        }
        // Pinned to the plot edge when off the fitted axis, so an off-scale
        // stretch reads as a line along the top/bottom rather than vanishing.
        const y = Math.min(Math.max(Y(v), M.t), H - M.b);
        d += pen ? `H${X(xs[i])}V${y}` : `M${X(xs[i])},${y}`;
        pen = true;
      }
      if (pen) d += `H${X(full1)}`;
      const path = svg("path", { d, fill: "none", stroke: color(def.color), "stroke-width": 2, "stroke-linejoin": "round" });
      if (def.dash) path.setAttribute("stroke-dasharray", def.dash);
      path.setAttribute("clip-path", "url(#" + clipId + ")");
      root2.appendChild(path);
      // The price held at the right edge (the latest one, unzoomed).
      const lastV = vals.slice(0, iHi + 1).reverse().find((v) => v != null);
      if (lastV != null) {
        // An end label off the fitted axis is pinned to the edge, arrowed.
        const y = Y(lastV);
        const off = y < M.t ? " ↑" : y > H - M.b ? " ↓" : "";
        ends.push({ def, y: Math.min(Math.max(y, M.t), H - M.b), v: lastV, off });
      }
    }
    ends.sort((a, b) => a.y - b.y);
    for (let i = 1; i < ends.length; i++) if (ends[i].y - ends[i - 1].y < 12) ends[i].y = ends[i - 1].y + 12;
    for (const e of ends) {
      const tx = svg("text", { x: W - M.r + 6, y: e.y + 3 });
      tx.textContent = e.v.toFixed(2) + " " + labelOf(e.def) + e.off;
      root2.appendChild(tx);
    }

    const hair = svg("line", { y1: M.t, y2: H - M.b, stroke: color("--text-secondary"), "stroke-width": 1, visibility: "hidden" });
    root2.appendChild(hair);
    const band = svg("rect", { y: M.t, height: H - M.t - M.b, fill: color("--series-1"), "fill-opacity": 0.12, visibility: "hidden" });
    root2.appendChild(band);
    const hit = svg("rect", { x: M.l, y: M.t, width: W - M.l - M.r, height: H - M.t - M.b, fill: "transparent", class: "viz-hit" });
    root2.appendChild(hit);
    root.appendChild(root2);

    // Pointer -> plot x (viewBox units, clamped to the plot) -> epoch seconds.
    const plotX = (ev) => {
      const box = root2.getBoundingClientRect();
      return Math.min(Math.max(((ev.clientX - box.left) / box.width) * W, M.l), W - M.r);
    };
    const timeAt = (px) => x0 + ((px - M.l) / (W - M.l - M.r)) * (x1 - x0);
    let dragFrom = null;
    hit.addEventListener("pointerdown", (ev) => {
      if (ev.button !== 0) return;
      dragFrom = plotX(ev);
      hit.setPointerCapture(ev.pointerId);
      ev.preventDefault();
    });
    hit.addEventListener("pointerup", (ev) => {
      if (dragFrom == null) return;
      const [a, b] = [dragFrom, plotX(ev)].sort((p, q) => p - q);
      dragFrom = null;
      band.setAttribute("visibility", "hidden");
      if (b - a < 6) return; // a click, not a drag
      let [t0, t1] = [timeAt(a), timeAt(b)];
      if (t1 - t0 < ZOOM_MIN) [t0, t1] = [(t0 + t1 - ZOOM_MIN) / 2, (t0 + t1 + ZOOM_MIN) / 2];
      zoomChoice.set(root, [t0, t1]);
      drawPriceChart(root, opts);
    });
    hit.addEventListener("pointercancel", () => {
      dragFrom = null;
      band.setAttribute("visibility", "hidden");
    });
    hit.addEventListener("dblclick", () => zoom && resetZoom());

    let tip = null;
    hit.addEventListener("pointermove", (ev) => {
      if (dragFrom != null) {
        const px = plotX(ev);
        band.setAttribute("x", Math.min(dragFrom, px));
        band.setAttribute("width", Math.abs(px - dragFrom));
        band.setAttribute("visibility", "visible");
      }
      const t = timeAt(plotX(ev));
      // Nearest tick on screen; with none in a zoomed window, the one held through it.
      let idx = -1;
      for (let i = iLo; i <= iHi; i++) {
        if (xs[i] < x0) continue;
        if (idx < 0 || Math.abs(xs[i] - t) < Math.abs(xs[idx] - t)) idx = i;
      }
      if (idx < 0) idx = iLo;
      const hx = Math.max(X(xs[idx]), M.l);
      hair.setAttribute("x1", hx);
      hair.setAttribute("x2", hx);
      hair.setAttribute("visibility", "visible");
      if (!tip) {
        tip = el("div", "viz-tip");
        root.appendChild(tip);
      }
      tip.replaceChildren(el("div", "t", clock(xs[idx], true)));
      for (const def of active) {
        const row = el("div", "row");
        const k = el("i");
        k.style.background = color(def.color);
        const v = values[def.id][idx];
        row.append(k, el("b", null, v == null ? "–" : v.toFixed(2)), document.createTextNode(labelOf(def)));
        tip.appendChild(row);
      }
      const rb = root.getBoundingClientRect();
      tip.style.left = Math.min(ev.clientX - rb.left + 14, rb.width - tip.offsetWidth - 6) + "px";
      tip.style.top = ev.clientY - rb.top + 10 + "px";
    });
    hit.addEventListener("pointerleave", () => {
      hair.setAttribute("visibility", "hidden");
      if (tip) {
        tip.remove();
        tip = null;
      }
    });
  }

  window.drawPriceChart = drawPriceChart;
})();

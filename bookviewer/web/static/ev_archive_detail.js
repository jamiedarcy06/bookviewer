// +EV archive click-through: the dropdown under a clicked bet row, the
// archive's counterpart of the board's ev_detail.js. Built from
// /api/ev/archive/bet (ev_results.bet_detail): the fair the bet was measured
// on and its sources, every book's price on the outcome when it first went
// +EV (EV against that fair, after each book's fee), the depth each book
// reported then (recorded since 2026-11-05; older bets have none), the
// closing prices and CLV, how the opening and closing fairs were calculated
// (every venue's quote, weight and share, the blend, the devig), and for a
// traced bet its ticks to kickoff as a chart.
(function () {
  const LABELS = { fourcodds: "4codds", bestbook: "BestBook", fourcasters: "4casters", polymarket_us: "Poly US",
    predictfun: "predict.fun", tab: "TAB", tabtouch: "TABtouch" };
  const label = (b) => LABELS[b] || (b ? b[0].toUpperCase() + b.slice(1) : "");
  const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const has = (x) => x !== null && x !== undefined;
  const pct = (p, d = 1) => (has(p) ? `${(p * 100).toFixed(d)}%` : "");
  const signed = (x, d = 2) => (has(x) ? `<span class="${x > 0 ? "ev-pos" : "ev-neg"}">${x >= 0 ? "+" : ""}${(x * 100).toFixed(d)}%</span>` : "");
  const num = (x, d = 2) => (has(x) ? Number(x).toFixed(d) : "");
  const money = (x) => (has(x) ? `$${Math.round(x).toLocaleString()}` : "");
  const sydFmt = new Intl.DateTimeFormat("en-AU", { timeZone: "Australia/Sydney", hour: "2-digit", minute: "2-digit", second: "2-digit" });
  const hhmm = (ts) => sydFmt.format(new Date(ts * 1000));
  const cache = new Map(); // spell id -> detail | {pending} | {error}

  function depthCell(d) {
    if (!d) return '<span class="muted">-</span>';
    const parts = [];
    if (d.levels && d.levels.length) parts.push(d.levels.map(([o, st]) => `${money(st)}@${num(o)}`).join(" · "));
    if (has(d.max)) parts.push(`max ${money(d.max)}`);
    return parts.join(" &nbsp;") || '<span class="muted">-</span>';
  }

  function chart(d) {
    const ticks = (d.ticks || []).filter((t) => t.ts);
    if (ticks.length < 2) return "";
    const W = 640, H = 170, L = 40, R = 8, T = 8, B = 18;
    const t0 = ticks[0].ts, t1 = Math.max(d.start_ts || 0, ticks.at(-1).ts);
    const own = [], fair = [], others = {};
    for (const t of ticks) {
      own.push([t.ts, t.price]);
      fair.push([t.ts, t.fair ? 1 / t.fair : null]);
      for (const [b, p] of Object.entries(t.others || {})) (others[b] ||= []).push([t.ts, p]);
    }
    const vals = [...own, ...fair].map((p) => p[1]).filter((v) => v && isFinite(v));
    if (!vals.length) return "";
    let lo = Math.min(...vals), hi = Math.max(...vals);
    const pad = (hi - lo) * 0.15 || 0.05;
    lo -= pad; hi += pad;
    const x = (ts) => L + (W - L - R) * (ts - t0) / Math.max(1, t1 - t0);
    const y = (v) => T + (H - T - B) * (hi - v) / (hi - lo);
    // Each value holds until the next tick (a tick is written only on change).
    const step = (pts) => pts.flatMap((p, i) => [p, [pts[i + 1] ? pts[i + 1][0] : t1, p[1]]]);
    const path = (pts) => {
      let dd = "", up = false;
      for (const [ts, v] of step(pts)) {
        if (!v || v < lo || v > hi) { up = false; continue; }
        dd += `${up ? "L" : "M"}${x(ts).toFixed(1)},${y(v).toFixed(1)}`;
        up = true;
      }
      return dd;
    };
    const grid = [lo + pad, (lo + hi) / 2, hi - pad].map((v) =>
      `<line class="perf-grid" x1="${L}" x2="${W - R}" y1="${y(v)}" y2="${y(v)}"/><text class="perf-axis-label" x="${L - 4}" y="${y(v) + 3}" text-anchor="end">${v.toFixed(2)}</text>`).join("");
    const oth = Object.entries(others).map(([b, pts]) =>
      `<path d="${path(pts)}" fill="none" stroke="#bbb" stroke-width="1"><title>${esc(label(b))}</title></path>`).join("");
    return `<svg width="${W}" height="${H}" style="display:block;margin-top:6px">${grid}${oth}
      <path d="${path(fair)}" fill="none" stroke="#555" stroke-width="1.5" stroke-dasharray="5 4"><title>Fair odds</title></path>
      <path d="${path(own)}" fill="none" stroke="#0969da" stroke-width="2"><title>${esc(label(d.bookie))}</title></path>
      <text class="perf-axis-label" x="${L}" y="${H - 4}">${hhmm(t0)}</text>
      <text class="perf-axis-label" x="${W - R}" y="${H - 4}" text-anchor="end">${d.start_ts && d.start_ts <= t1 ? "kickoff " : ""}${hhmm(t1)}</text>
    </svg><div class="muted" style="font-size:11px"><span style="color:#0969da">&#9473;</span> ${esc(label(d.bookie))} &nbsp;
      <span style="color:#555">&#9549;</span> fair odds &nbsp; <span style="color:#bbb">&#9473;</span> other books (hover for name) &middot; ${ticks.length} ticks, Sydney time</div>`;
  }

  // A probability with its decimal odds: "52.4% (1.91)".
  const pq = (p) => (has(p) && p > 0 ? `${pct(p)} <span class="muted">(${num(1 / p)})</span>` : '<span class="muted">-</span>');

  // How one fair was reached (ev.fair_calc): per venue its quote on both
  // legs, its mid on each (Pinnacle's = its own power devig), its width
  // (margin / spread), its weight and share of each leg's blend; then the two
  // blended legs and their devig. `title` "Opening fair" / "Closing fair".
  function calcHtml(c, title, other) {
    if (!c) return "";
    if (c.none) return `<div class="ev-calc"><b>${title}</b> <span class="muted">-- ${esc(c.none)}.</span></div>`;
    const src = c.src || [];
    const quote = (s, bid, ask) => {
      if (s.k === "devig") return has(ask) ? `${num(1 / ask)} <span class="muted">(${pct(ask)})</span>` : '<span class="muted">-</span>';
      if (!has(ask) && !has(bid)) return '<span class="muted">-</span>';
      return `${has(bid) ? pct(bid) : "-"} / ${has(ask) ? pct(ask) : "-"}`;
    };
    const rows = src.map((s) => `
      <tr class="${s.sh > 0 || s.osh > 0 ? "" : "ev-out"}">
        <td>${esc(label(s.b))} <span class="muted">${s.k === "devig" ? "devig" : "bid/ask"}</span></td>
        <td class="num">${quote(s, s.bid, s.ask)}</td>
        <td class="num">${quote(s, s.obid, s.oask)}</td>
        <td class="num">${has(s.mid) ? pct(s.mid, 2) : ""}</td>
        <td class="num">${has(s.omid) ? pct(s.omid, 2) : ""}</td>
        <td class="num">${has(s.w) ? `${(s.w * 100).toFixed(1)}c` : ""}</td>
        <td class="num">${s.wt > 0 ? num(s.wt, 1) : ""}</td>
        <td class="num">${s.sh > 0 ? pct(s.sh, 0) : ""}</td>
        <td class="num">${s.osh > 0 ? pct(s.osh, 0) : ""}</td>
        <td class="muted">${esc(s.note || "")}</td>
      </tr>`).join("");
    const lines = [];
    if (c.crossed && c.crossed.length) {
      lines.push(`<b style="color:#bc4c00">No fair</b>: ${c.crossed.map(([a, b, x, y]) =>
        `${esc(label(a))} bids ${pct(b)} over ${esc(label(x))}'s ${pct(y)} ask`).join("; ")} (a &ge;5c cross blanks the pair)`);
    } else if (c.raw && c.fair) {
      const sum = c.raw[0] + c.raw[1];
      lines.push(`Blend: this side &Sigma;(weight &times; mid) / &Sigma;weight = <b>${pct(c.raw[0], 2)}</b>, other side ${pct(c.raw[1], 2)}
        (sum ${pct(sum, 2)}) &rarr; ${esc(c.devig)} devig &rarr; <b>${pct(c.fair[0], 2)}</b> (${num(1 / c.fair[0], 3)}) / ${pct(c.fair[1], 2)}`);
    } else {
      lines.push('<span class="muted">No source had a usable quote on both legs.</span>');
    }
    if (c.approx) {
      const rec = has(c.recorded) && c.fair ? ` -- recorded fair ${pct(c.recorded, 2)}${Math.abs(c.recorded - c.fair[0]) >= 0.0005
        ? ` <b style="color:#bc4c00">(rebuilt differs by ${((c.fair[0] - c.recorded) * 100).toFixed(2)}pp)</b>` : " (matches)"}` : "";
      lines.push(`<span class="muted"><b>Approximate</b>: ${esc(c.approx)}${rec}.</span>`);
    }
    return `<div class="ev-calc"><b>${title}</b>
      <table class="ev-drop-table">
        <thead><tr><th>Source</th><th>This side</th><th>${esc(other || "Other side")}</th><th>Mid (this)</th><th>Mid (other)</th>
          <th title="Pinnacle: its margin; a bid/ask book: its spread on this side">Width</th>
          <th title="1 / max(width, venue tick); 0 when it sat out">Weight</th><th>Share (this)</th><th>Share (other)</th><th></th></tr></thead>
        <tbody>${rows}</tbody>
      </table>
      <div class="ev-calc-sum">${lines.join("<br>")}</div></div>`;
  }

  // Where the other-side column came from: recorded with the bet (since
  // 5 Nov 2026) or rebuilt from the complement's own spells (ev_results.rebuild_opp).
  function oppNote(d) {
    const src = d.opp_src;
    if (!d.has_opp || !src) return '<div class="muted" style="font-size:11px">No other-side prices: they are recorded with every bet only since 5 Nov 2026, and before that the other side was never +EV on this game, so nothing of it was kept.</div>';
    if (src.how === "recorded") return "";
    const a = Math.abs(src.age);
    const mins = a < 60 ? `${Math.round(a)}s` : a < 5400 ? `${Math.round(a / 60)} min` : `${(a / 3600).toFixed(1)} h`;
    const when = a < 1 ? "at the same moment" : `${mins} ${src.age >= 0 ? "before" : "after"} this opened`;
    return `<div class="muted" style="font-size:11px">Other side (${esc(src.outcome)}) rebuilt from its own +EV spells, ${src.how === "exact"
      ? `its traced board as of ${when} (exact: every price change on it was ticked)`
      : `<b>approximate</b>: its board when it first went +EV, ${src.stale ? `<b style="color:#bc4c00">${when}</b> -- prices may have moved since` : when}`}.</div>`;
  }

  function html(d) {
    if (!d || d.pending) return '<span class="muted">&hellip;</span>';
    if (d.error || d.gone) return `<span class="muted">${esc(d.error || "Spell not in the history.")}</span>`;
    const head = [
      `Fair at open <b>${pct(d.open_fair)}</b> (${num(1 / d.open_fair)})`,
      `<span class="muted">from ${esc(d.open_sources.map(label).join(", ") || "-")}</span>`,
      `EV at open ${signed(d.open_ev)} &middot; peak ${signed(d.peak_ev)} @ ${num(d.peak_price)}`,
    ];
    if (has(d.close_fair)) {
      head.push(`Closing fair <b>${pct(d.close_fair)}</b> (${num(1 / d.close_fair)}) <span class="muted">from ${esc(d.close_sources.map(label).join(", "))}</span>`);
    }
    if (d.own_depth) head.push(`${esc(label(d.bookie))} depth at open: ${depthCell(d.own_depth)}`);
    const rows = d.books.map((b) => `
      <tr class="${b.own ? "ev-own" : ""} ${b.source ? "ev-out" : ""}" title="${b.source ? "A fair source: its own EV was measured against a fair excluding it" : ""}">
        <td class="ev-book">${esc(label(b.bookie))}${b.source ? ' <span class="muted">(src)</span>' : ""}</td>
        ${d.has_opp ? `<td class="num">${b.opp_price ? `${pct(1 - 1 / b.opp_price)} (${num(b.opp_price)})` : ""}</td>` : ""}
        <td class="num${b.own ? " ev-bet" : ""}">${b.price ? `${pct(1 / b.price)} (${num(b.price)})` : ""}${b.net ? ` <span class="muted">net ${num(b.net)}</span>` : ""}</td>
        <td class="num">${signed(b.ev)}${has(b.arb) ? ` <span class="${b.arb > 0 ? "ev-pos" : "muted"}" title="vs best other side anywhere: ${esc(label(d.best_opp && d.best_opp.bookie))}">(${b.arb >= 0 ? "+" : ""}${(b.arb * 100).toFixed(2)}%)</span>` : ""}</td>
        ${d.has_opp ? `<td class="num">${has(b.hold) ? `${(b.hold * 100).toFixed(1)}%` : ""}</td>` : ""}
        <td>${depthCell(b.depth)}</td>
        <td class="num">${b.close_price ? num(b.close_price) : ""}</td>
        <td class="num">${signed(b.close_ev)}</td>
        <td class="num">${signed(b.clv)}</td>
      </tr>`).join("");
    return `<div class="ev-drop-head">${head.join(" &nbsp;&middot;&nbsp; ")}</div>
      <table class="ev-drop-table">
        <thead><tr><th></th>${d.has_opp ? `<th title="The complementary outcome at open, shown as this side&#39;s bid (1 - its implied); its own odds in brackets">${esc((d.opp_src && d.opp_src.outcome) || "Other side")}</th>` : ""}<th>${esc(d.outcome)} at open</th>
          <th>EV then (arb)</th>${d.has_opp ? "<th>Hold</th>" : ""}<th>Depth then ($ @ odds)</th>
          <th>Close</th><th title="Closing price against the closing fair">EV at close</th><th title="Open price (net) against the closing fair">CLV</th></tr></thead>
        <tbody>${rows}</tbody>
      </table>
      ${oppNote(d)}
      ${calcHtml(d.open_calc, `Opening fair ${pct(d.open_fair, 2)}`, d.opp_src && d.opp_src.outcome)}
      ${calcHtml(d.close_calc, `Closing fair ${has(d.close_fair) ? pct(d.close_fair, 2) : ""}`, d.opp_src && d.opp_src.outcome)}
      ${chart(d)}
      ${d.ticks && d.ticks.length ? "" : '<div class="muted" style="font-size:11px">Not traced (never reached +3%): no ticks, opening snapshot only.</div>'}`;
  }

  // The dropdown <tr> for one bet; fetches on first open and redraws itself.
  function build(bet, colspan) {
    const tr = document.createElement("tr");
    tr.className = "ev-drop";
    tr.dataset.spell = bet.spell_id;
    const td = document.createElement("td");
    td.colSpan = colspan;
    tr.appendChild(td);
    const key = String(bet.spell_id);
    const hit = cache.get(key);
    td.innerHTML = html(hit);
    if (!hit || hit.error) {
      cache.set(key, { pending: true });
      const q = `spell=${encodeURIComponent(bet.spell_id)}${bet.trace_id ? `&trace=${encodeURIComponent(bet.trace_id)}` : ""}`;
      fetch(`/api/ev/archive/bet?${q}`)
        .then((r) => r.json())
        .catch((e) => ({ error: String(e) }))
        .then((d) => {
          cache.set(key, d);
          document.querySelectorAll(`tr.ev-drop[data-spell="${key}"] > td`).forEach((c) => { c.innerHTML = html(d); });
        });
    }
    return tr;
  }

  window.EvArchiveDetail = { build };
})();

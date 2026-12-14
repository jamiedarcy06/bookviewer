// +EV dropdown: the row that opens under a clicked +EV row -- the ev.explain
// dict (bookviewer/ev.py): fair, Kelly on the bankroll, and every book's price,
// hold, EV, depth and Kelly. Shared by the +EV board (ev.js) and the US match
// sheet (detail.js); both rebuild their tables on refresh and call build()
// again, so it holds no DOM state of its own -- only Polymarket's and Poly
// US's live ladders (their boards carry no size), cached per token and fetched
// on demand -- and which "Mock bet" picks were logged (POST /api/ev/mock_bet,
// bookviewer/mock_bets.py), so a redraw keeps showing them.
(function () {
  const LABELS = { fourcodds: "4codds", bestbook: "BestBook",fourcasters: "4casters", polymarket_us: "Poly US", predictfun: "predict.fun", tab: "TAB", tabtouch: "TABtouch" };
  const label = (b) => LABELS[b] || (b ? b[0].toUpperCase() + b.slice(1) : "");
  // An aggregator's quote names the book behind it and its age ("DK, 8h",
  // 4codds). Each side can be a different book: the header names this
  // outcome's then the opposite's, the table puts each beside its own price.
  const viaTag = (v) => (v ? ` <span class="muted">(${esc(v)})</span>` : "");
  const named = (x) => {
    const v = x.via && x.opp_via && x.via !== x.opp_via ? `${x.via} v ${x.opp_via}` : x.via || x.opp_via;
    return `${esc(label(x.bookie))}${viaTag(v)}`;
  };
  const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const has = (x) => x !== null && x !== undefined;
  const pct = (p, d = 1) => (has(p) ? `${(p * 100).toFixed(d)}%` : "");
  const num = (x, d = 2) => (has(x) ? Number(x).toFixed(d) : "");
  const signed = (x, d = 1) => (has(x) ? `${x >= 0 ? "+" : ""}${(x * 100).toFixed(d)}%` : "");
  const money = (x) => (has(x) ? `$${Math.round(x).toLocaleString()}` : "");

  const polyDepth = new Map(); // token -> {at, data | error, pending}
  const live = new Set(); // mounted dropdown cells, redrawn when a ladder lands

  // Mock bets: "{sport}|{key}|{align_key}|{outcome}|{bookie}" -> {id, price} |
  // {pending} | {error}. Seeded from the last 2 days' log on load.
  const mocks = new Map();
  const mockKey = (ctx, outcome, bookie) => [ctx.sport, ctx.key, ctx.align_key, outcome, bookie].join("|");
  const redrawAll = () => {
    for (const td of [...live]) {
      if (!td.isConnected) { live.delete(td); continue; }
      td.innerHTML = html(td._ev.d, td._ev.focus, td._ev.ctx);
    }
  };
  fetch("/api/ev/mock_bets?hours=48")
    .then((r) => (r.ok ? r.json() : null))
    .then((data) => {
      for (const m of (data && data.bets) || []) {
        const k = mockKey({ sport: m.sport, key: m.match_key, align_key: m.align_key }, m.outcome, m.bookie);
        if (!mocks.has(k)) mocks.set(k, { id: m.id, price: m.price });
      }
      redrawAll();
    })
    .catch(() => {});

  function mockCell(ctx, d, b) {
    if (!ctx || !ctx.key || !ctx.align_key || !b.price || !b.bettable) return "<td></td>";
    const k = mockKey(ctx, d.outcome, b.bookie);
    const m = mocks.get(k);
    const attr = `data-mock="${esc(b.bookie)}"`;
    if (m && m.pending) return `<td class="ev-mock muted">…</td>`;
    if (m && m.id) {
      return `<td class="ev-mock"><span class="ev-pos" title="Logged as a mock bet">✓ @${num(m.price)}</span>
        <a href="#" class="muted" ${attr} data-undo="${m.id}">undo</a></td>`;
    }
    const err = m && m.error ? ` <span class="ev-neg" title="${esc(m.error)}">failed</span>` : "";
    return `<td class="ev-mock"><button type="button" class="ev-mock-btn" ${attr}
      title="Log this price as a mock bet (no stake)">Mock bet</button>${err}</td>`;
  }

  async function onMockClick(td, e) {
    const el = e.target.closest("[data-mock]");
    if (!el) return;
    e.preventDefault();
    e.stopPropagation();
    const { d, ctx } = td._ev;
    if (!d || !ctx) return;
    const bookie = el.dataset.mock;
    const k = mockKey(ctx, d.outcome, bookie);
    const prev = mocks.get(k);
    if (prev && prev.pending) return;
    mocks.set(k, { pending: true });
    redrawAll();
    try {
      if (el.dataset.undo) {
        const res = await fetch(`/api/ev/mock_bet/${encodeURIComponent(el.dataset.undo)}`, { method: "DELETE" });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        mocks.delete(k);
      } else {
        const res = await fetch("/api/ev/mock_bet", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ ...ctx, outcome: d.outcome, bookie, detail: d }),
        });
        const out = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(out.error || `HTTP ${res.status}`);
        mocks.set(k, { id: out.id, price: out.price });
      }
    } catch (err) {
      if (el.dataset.undo) mocks.set(k, prev);
      else mocks.set(k, { error: String(err.message || err) });
    }
    redrawAll();
  }

  // Dollars stakeable at the price: the book's own size, or for Polymarket /
  // Poly US the top of its live ladder (fetched on demand).
  function depthOf(direct, token) {
    if (token) {
      const hit = polyDepth.get(token);
      return hit && hit.data ? hit.data.top : null;
    }
    return direct;
  }

  // "30.0% (3.33) ($70)": implied probability of the executable price, the
  // book's decimal odds in brackets, depth after.
  // `flip`: the opposite side as 1 - its implied, i.e. this outcome's bid, so
  // the two columns read straight as a spread; the bracketed odds stay that
  // side's own price on the book.
  function quote(price, direct, token, flip = false) {
    if (!price) return "";
    const dep = depthOf(direct, token);
    return `${pct(flip ? 1 - 1 / price : 1 / price)} (${num(price)})${has(dep) ? ` <span class="muted">(${money(dep)})</span>` : ""}`;
  }

  // A screen that lists every book's price (BestBook): a sub-row under its
  // line with each book on each side, best first -- "DK 52.4% (1.91) 12m",
  // read the same way as quote(): the implied % (the other side's flipped to
  // 1 - implied, as its column above), the book's own odds in brackets.
  const bookCol = (list, flip = false) => (list || []).map(([name, odds, age]) =>
    `${esc(name)} ${odds ? `${pct(flip ? 1 - 1 / odds : 1 / odds)} (${num(odds)})` : ""}${age ? ` <span class="muted">${esc(age)}</span>` : ""}`).join("<br>");
  function bookList(b) {
    if (!(b.via_books && b.via_books.length) && !(b.opp_via_books && b.opp_via_books.length)) return "";
    return `<tr class="ev-books ${b.bettable ? "" : "ev-out"}"><td class="muted">all books</td>
      <td class="num">${bookCol(b.opp_via_books, true)}</td><td class="num">${bookCol(b.via_books)}</td><td colspan="4"></td></tr>`;
  }

  function html(d, focus, ctx) {
    if (!d || d.gone) return `<span class="muted">Gone.</span>`;
    const fb = (d.books || []).find((b) => b.bookie === focus);
    const head = [];
    head.push(d.fair_prob ? `Fair <b>${pct(d.fair_prob)}</b>` : "No fair");
    if (fb && has(fb.kelly_stake)) head.push(`Kelly <b>${money(fb.kelly_stake)}</b>`);
    const srcs = (d.sources || []).filter((s) => s.share > 0)
      .map((s) => `${named(s)} ${pct(s.prob)}`).join(" · ");
    if (srcs) head.push(`<span class="muted">${srcs}</span>`);
    const rows = (d.books || []).filter((b) => b.price).map((b) => `
      <tr class="${b.bookie === focus ? "ev-own" : ""} ${b.bettable ? "" : "ev-out"}">
        <td class="ev-book">${esc(label(b.bookie))}</td>
        <td class="num">${quote(b.opp_price, b.opp_depth, b.opp_poly_token, true)}${b.opp_price ? viaTag(b.opp_via) : ""}</td>
        <td class="num${b.bookie === focus ? " ev-bet" : ""}">${quote(b.price, b.depth, b.poly_token)}${b.price ? viaTag(b.via) : ""}</td>
        <td class="num">${has(b.hold) ? signed(b.hold) : ""}</td>
        <td class="num"><span class="${b.ev > 0 ? "ev-pos" : "ev-neg"}">${signed(b.ev, 2)}</span>${has(b.arb) ? ` <span class="${b.arb > 0 ? "ev-pos" : "muted"}" title="vs best ${esc(d.opposite)}: ${esc(label(b.arb_with))}">(${signed(b.arb, 2)})</span>` : ""}</td>
        <td class="num">${has(b.kelly_stake) ? money(b.kelly_stake) : ""}</td>
        ${mockCell(ctx, d, b)}
      </tr>${bookList(b)}`).join("");
    return `<div class="ev-drop-head">${head.join(" &nbsp;·&nbsp; ")}</div>
      <table class="ev-drop-table">
        <thead><tr><th></th><th>${esc(d.opposite)}</th><th>${esc(d.outcome)}</th><th>Hold</th><th>EV (arb)</th><th>Kelly ${money(d.bankroll || 1000)}</th><th></th></tr></thead>
        <tbody>${rows}</tbody>
      </table>`;
  }

  function loadPolyDepth(d) {
    for (const b of (d && d.books) || []) {
      for (const token of [b.poly_token, b.opp_poly_token]) {
        if (!token) continue;
        const hit = polyDepth.get(token);
        if (hit && (hit.pending || Date.now() - hit.at < 2500)) continue;
        polyDepth.set(token, { ...(hit || {}), pending: true, at: Date.now() });
        fetch(`/api/ev/poly_depth?token=${encodeURIComponent(token)}&venue=${encodeURIComponent(b.poly_venue || "polymarket")}`)
          .then((r) => (r.ok ? r.json() : Promise.reject(r.status)))
          .then((data) => polyDepth.set(token, { at: Date.now(), data }))
          .catch(() => polyDepth.set(token, { at: Date.now(), error: true }))
          .finally(redrawAll);
      }
    }
  }

  // The dropdown <tr> for one outcome: `d` the explain dict (null while
  // loading), `focus` the book whose row to bold, `colspan` the host table's,
  // `ctx` {sport, key, align_key, source} -- the outcome's identity for the
  // "Mock bet" button (no ctx, no button).
  function build(d, focus, colspan, ctx) {
    const tr = document.createElement("tr");
    tr.className = "ev-drop";
    const td = document.createElement("td");
    td.colSpan = colspan;
    td._ev = { d, focus, ctx };
    td.innerHTML = d ? html(d, focus, ctx) : `<span class="muted">…</span>`;
    td.addEventListener("click", (e) => onMockClick(td, e));
    tr.appendChild(td);
    live.add(td);
    if (d) loadPolyDepth(d);
    return tr;
  }

  window.EvDetail = { build };
})();

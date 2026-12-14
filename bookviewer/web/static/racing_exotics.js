// Race sheet Exotics panel: the tote's pools for this race (sizes, open/closed)
// and a matrix of live approximate dividends for each two-runner pool
// (quinella / exacta / duet). Polled on its own, slower cadence than the price
// sheet -- every refresh costs real tote calls (cached server-side per race,
// see RacingStore.exotics_for). Approximates are per $1 from the tote's pool;
// corporate books pay tote dividends on exotics, so this is what they'd pay too.
"use strict";

(function () {
  const POLL_MS = 20000;
  const key = window.RACE_KEY || "";
  const root = document.getElementById("exotics");
  const head = document.getElementById("exotics-head");
  const sourceEl = document.getElementById("exotics-source");
  const body = document.getElementById("exotics-body");
  const pctEl = document.getElementById("as-percentage");
  let last = null;
  let collapsed = false;
  try {
    collapsed = localStorage.getItem("exotics_collapsed") === "1";
  } catch (_) {
    /* storage unavailable -- default open */
  }

  head.addEventListener("click", () => {
    collapsed = !collapsed;
    try {
      localStorage.setItem("exotics_collapsed", collapsed ? "1" : "0");
    } catch (_) {
      /* not persisted -- fine */
    }
    paint();
  });
  if (pctEl) pctEl.addEventListener("change", paint);

  function money(v) {
    if (v == null) return "–";
    return "$" + Math.round(Number(v)).toLocaleString();
  }

  // Same single-representation format as the sheet's Fair column: decimal, or
  // implied % when the sheet's % toggle is on.
  function fmt(v) {
    if (v == null) return "";
    return pctEl && pctEl.checked ? (100 / Number(v)).toFixed(1) + "%" : Number(v).toFixed(1);
  }

  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }

  function poolStrip(pools) {
    const strip = el("div", "pool-strip");
    for (const p of pools) {
      const chip = el("span", "pool-chip" + (p.open ? "" : " closed"));
      chip.appendChild(el("b", null, p.label));
      chip.appendChild(document.createTextNode(" " + money(p.total)));
      if (!p.open) chip.title = "Pool closed";
      strip.appendChild(chip);
    }
    return strip;
  }

  // One pool's approximates as a runner x runner grid. Exacta: row = 1st,
  // column = 2nd (ordered). Quinella/duet: unordered, so only the upper
  // triangle is filled. The 5 shortest combinations are highlighted -- that's
  // where the pool's money is.
  function matrix(market, runners) {
    const price = new Map(market.combos.map((c) => [c.sel.join("-"), c.price]));
    const shortest = new Set(market.combos.slice(0, 5).map((c) => c.sel.join("-")));
    const wrap = el("div", "exotic-market");
    const title = el("div", "exotic-title");
    title.appendChild(el("b", null, market.label));
    title.appendChild(
      document.createTextNode(
        "  pool " + money(market.pool_total) + (market.ordered ? "  ·  row = 1st, column = 2nd" : "  ·  either order")
      )
    );
    wrap.appendChild(title);
    if (!market.combos.length) {
      wrap.appendChild(el("div", "muted", "No approximates yet."));
      return wrap;
    }
    const table = el("table", "exotic-grid");
    const hr = el("tr");
    hr.appendChild(el("th", null, ""));
    for (const r of runners) {
      const th = el("th", "center", String(r.number));
      th.title = r.name;
      hr.appendChild(th);
    }
    table.appendChild(hr);
    runners.forEach((a, i) => {
      const tr = el("tr");
      const th = el("th", "exotic-runner", a.number + " " + a.name);
      tr.appendChild(th);
      runners.forEach((b, j) => {
        let k = null;
        if (a.number !== b.number && (market.ordered || j > i)) {
          k = market.ordered ? a.number + "-" + b.number : Math.min(a.number, b.number) + "-" + Math.max(a.number, b.number);
        }
        const v = k ? price.get(k) : null;
        const cell = el("td", "center" + (k == null ? " exotic-na" : "") + (k && shortest.has(k) ? " best" : ""), fmt(v));
        if (v != null) cell.title = a.number + " " + a.name + (market.ordered ? " then " : " & ") + b.number + " " + b.name + ": $" + v.toFixed(2);
        tr.appendChild(cell);
      });
      table.appendChild(tr);
    });
    const scroll = el("div", "table-wrap exotic-scroll");
    scroll.appendChild(table);
    wrap.appendChild(scroll);
    return wrap;
  }

  function paint() {
    const d = last;
    if (!d || d.missing || (!d.pools.length && !d.markets.length)) {
      root.hidden = true;
      return;
    }
    root.hidden = false;
    head.classList.toggle("open", !collapsed);
    sourceEl.textContent = d.source ? "approximate dividends from " + d.source + "'s pools" : "";
    if (collapsed) {
      body.replaceChildren();
      return;
    }
    const frag = document.createDocumentFragment();
    if (d.pools.length) frag.appendChild(poolStrip(d.pools));
    for (const m of d.markets) frag.appendChild(matrix(m, d.runners));
    const hasMulti = d.pools.some((p) => p.product === "trifecta" || p.product === "first4");
    if (hasMulti) {
      frag.appendChild(
        el(
          "div",
          "muted exotic-note",
          "Trifecta / First Four: pool sizes only -- the tote doesn't publish approximates for them (too many combinations). " +
            "Corporate books pay tote dividends on exotics, so these pools are what they'd pay too."
        )
      );
    }
    body.replaceChildren(frag);
  }

  async function poll() {
    if (document.hidden) return;
    try {
      const resp = await fetch("/api/racing/exotics?key=" + encodeURIComponent(key));
      last = await resp.json();
      paint();
    } catch (_) {
      /* transient -- keep the last panel */
    }
  }

  poll();
  setInterval(poll, POLL_MS);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) poll();
  });
})();

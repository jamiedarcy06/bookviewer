// +EV archive: past matches' +EV bets with closing line value and how they
// settled (bookviewer/ev_results.py), replayed under the page's backtest
// rules.
//
// Only the time window is fetched (the server caches each window); every
// other control -- sport, the backtest rules, books, stake, bankroll --
// re-derives from the loaded data in the browser, so tweaking one is instant.
//
// Each bet carries its `path` (ev_results.bet_path): every reading of its
// price / fair / EV / stakeable depth the history kept, [ts, price, fair, ev,
// liq, kind]. kind -1 = a traced tick, the state from then until the next
// reading (exact); otherwise a point reading true at that instant (0 = exact
// for any threshold; x > 0 = only for thresholds >= x). A bet is placed at the
// FIRST moment inside the bet window that passes every rule (EV range, odds,
// liquidity), after the reaction delay if one is set: the window's opening
// moment counts when the bet was already passing then. Exact for thresholds
// >= the trace threshold (+3%: from there every change is recorded); below it,
// where the history kept only some readings, the entry is marked ≈.
// Stakes: Kelly on a fixed bankroll at that price against the fair then
// (f = shrink x EV / (net odds - 1), as ev.py's Kelly), never compounded.
(function () {
  const $ = (id) => document.getElementById(id);
  const statusEl = $("status");
  const baseStatus = statusEl.textContent;
  const TRACE_EV = (parseFloat($("bt").dataset.traceEv) || 3) / 100;
  const collapsed = new Set(JSON.parse(localStorage.getItem("eva-collapsed") || "[]"));
  let data = null;
  let renderToken = 0;

  // Controls -> [element, storage key, default]. The "-v3" keys are new
  // (2026-11-06, the backtest rules) so an older saved value can't override
  // the new defaults: bet from 4h out to kickoff.
  const DEFAULTS = [
    ["min-peak", "eva-min-v3", String(+(TRACE_EV * 100).toFixed(2))],
    ["max-ev", "eva-maxev-v3", ""],
    ["win-from", "eva-winfrom-v3", "4"],
    ["win-to", "eva-winto-v3", "0"],
    ["odds-min", "eva-oddsmin-v3", ""],
    ["odds-max", "eva-oddsmax-v3", ""],
    ["min-liq", "eva-minliq-v3", ""],
    ["liq-unknown", "eva-liqunk-v3", "1"],
    ["liq-cap", "eva-liqcap-v3", "0"],
    ["delay", "eva-delay-v3", "0"],
    ["kind", "eva-kind", ""],
    ["best-only", "eva-best-v2", "1"],
    ["one-pos", "eva-onepos", "1"],
    ["stake", "eva-stake-v2", "0.5"],
    ["shrink", "eva-shrink-v3", "100"],
    ["bankroll", "eva-bankroll", ""],
    ["sport", "eva-sport", ""],
  ];
  const isBox = (el) => el.type === "checkbox";
  const setVal = (el, v) => { if (isBox(el)) el.checked = v === "1"; else el.value = v; };
  const getVal = (el) => isBox(el) ? (el.checked ? "1" : "0") : el.value;
  for (const [id, k, def] of DEFAULTS) {
    const el = $(id), v = localStorage.getItem(k);
    setVal(el, v !== null ? v : def);
  }
  { const v = localStorage.getItem("eva-days"); if (v !== null) $("days").value = v; }
  // Books left out (so a book that appears later is in by default).
  const offBooks = new Set(JSON.parse(localStorage.getItem("eva-books-off") || "[]"));

  let debounce = null;
  for (const [id, k] of DEFAULTS) {
    const el = $(id);
    const save = () => localStorage.setItem(k, getVal(el));
    el.addEventListener("change", () => { save(); render(); });
    if (el.type === "number") {
      el.addEventListener("input", () => { clearTimeout(debounce); debounce = setTimeout(() => { save(); render(); }, 150); });
    }
  }
  $("days").addEventListener("change", () => { localStorage.setItem("eva-days", $("days").value); load(); });
  $("bt-reset").addEventListener("click", () => {
    for (const [id, k, def] of DEFAULTS) {
      if (id === "bankroll" || id === "sport") continue;
      setVal($(id), def);
      localStorage.removeItem(k);
    }
    offBooks.clear();
    localStorage.removeItem("eva-books-off");
    drawBooks();
    render();
  });

  const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const sydFmt = new Intl.DateTimeFormat("en-AU", { timeZone: "Australia/Sydney", weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
  const syd = (ts) => sydFmt.format(new Date(ts * 1000));
  const cls = (x) => x > 0 ? "ev-pos" : x < 0 ? "ev-neg" : "";
  const NA = '<span class="muted">-</span>';
  const pct = (x, dp = 2) => x == null || !isFinite(x) ? NA : `<span class="${cls(x)}">${x > 0 ? "+" : ""}${(x * 100).toFixed(dp)}%</span>`;
  const money = (x, signed = true) => x == null || !isFinite(x) ? NA
    : `<span class="${signed ? cls(x) : ""}">${signed && x > 0 ? "+" : x < 0 ? "-" : ""}$${Math.abs(x).toFixed(2)}</span>`;
  const odds = (p) => p ? (1 / p).toFixed(2) : "";
  const dur = (s) => s < 60 ? `${Math.round(s)}s` : s < 3600 ? `${Math.round(s / 60)}m` : `${(s / 3600).toFixed(1)}h`;
  const isPlayer = (b) => b.align_key.includes("_player_");
  const num = (id) => { const v = parseFloat($(id).value); return isFinite(v) ? v : null; };

  async function load(refresh = false) {
    statusEl.textContent = "Loading…";
    try {
      const res = await fetch(`/api/ev/archive?days=${encodeURIComponent($("days").value)}`);
      data = await res.json();
    } catch (e) {
      statusEl.textContent = `Load failed: ${e}`;
      return;
    }
    if (!$("bankroll").value) $("bankroll").value = data.kelly_bankroll || 1000;
    drawBooks();
    render(refresh);
    statusEl.textContent = `${baseStatus}${data.error ? ` — ${data.error}` : ""} — built ${new Date(data.now * 1000).toLocaleTimeString()}`;
  }

  function drawBooks() {
    if (!data) return;
    const books = [...new Set(data.matches.flatMap((m) => m.bets.map((b) => b.bookie)))].sort();
    $("books-list").innerHTML =
      `<label><input type="checkbox" data-all> <i>all / none</i></label>` +
      books.map((b) => `<label><input type="checkbox" data-book="${esc(b)}" ${offBooks.has(b) ? "" : "checked"}> ${esc(b)}</label>`).join("");
    const on = books.filter((b) => !offBooks.has(b));
    $("books-sum").textContent = on.length === books.length ? "all" : on.length <= 3 ? on.join(", ") || "none" : `${on.length} of ${books.length}`;
  }
  $("books-list").addEventListener("change", (e) => {
    const box = e.target;
    const all = [...$("books-list").querySelectorAll("input[data-book]")].map((x) => x.dataset.book);
    if (box.hasAttribute("data-all")) {
      if (offBooks.size) offBooks.clear(); else all.forEach((b) => offBooks.add(b));
    } else if (box.checked) offBooks.delete(box.dataset.book); else offBooks.add(box.dataset.book);
    localStorage.setItem("eva-books-off", JSON.stringify([...offBooks]));
    drawBooks();
    render();
  });
  document.addEventListener("click", (e) => { if (!e.target.closest("#books")) $("books").open = false; });

  // The current rules, read once per render.
  function rules() {
    const pctOrNull = (id) => { const v = num(id); return v == null ? null : v / 100; };
    const from = num("win-from");
    return {
      min: (num("min-peak") ?? 0) / 100,
      max: pctOrNull("max-ev"),
      from: from != null && from > 0 ? from * 3600 : null,
      to: Math.max(0, (num("win-to") ?? 0) * 60),
      oddsMin: num("odds-min"), oddsMax: num("odds-max"),
      minLiq: num("min-liq") || 0,
      liqUnknown: $("liq-unknown").checked,
      liqCap: $("liq-cap").checked,
      delay: Math.max(0, num("delay") ?? 0),
    };
  }

  // The bet under the rules: the first moment inside its window that passes
  // every rule, or null. See the header comment for the path format.
  const STATE = -1;
  function entryOf(b, ko, R) {
    const path = b.path || [];
    const w0 = R.from != null ? ko - R.from : -Infinity;
    const w1 = ko - R.to;
    const passes = (r) => r[1] != null && r[3] != null && r[3] >= R.min - 1e-9 && (R.max == null || r[3] <= R.max + 1e-9)
      && (R.oddsMin == null || r[1] >= R.oddsMin - 1e-9) && (R.oddsMax == null || r[1] <= R.oddsMax + 1e-9)
      && (R.minLiq <= 0 || (r[4] == null ? R.liqUnknown : r[4] >= R.minLiq - 1e-9));
    // The reading in force at time t: the last one at or before it if that's
    // a traced (state) reading; a point reading only at its own instant.
    const at = (t) => {
      let lo = 0, hi = path.length; // first index with ts > t
      while (lo < hi) { const mid = (lo + hi) >> 1; if (path[mid][0] <= t) lo = mid + 1; else hi = mid; }
      if (!lo) return null;
      const last = path[lo - 1];
      return last[5] === STATE || last[0] === t ? last : undefined; // undefined = not known
    };
    // An untraced +EV stretch already open when the window opens: what it was
    // then wasn't recorded, so an entry found later is only approximate.
    const blindAtOpen = isFinite(w0) && at(w0) === undefined && (b.iv || []).some(([o, e]) => o < w0 && e > w0);
    const cands = [];
    if (isFinite(w0)) cands.push(w0);
    for (const r of path) if (r[0] >= w0 && r[0] <= w1) cands.push(r[0]);
    for (const c of cands) {
      const r = at(c);
      if (!r || !passes(r)) continue;
      let take = r, t = c, approx = blindAtOpen || (r[5] > 0 && R.min < r[5] - 1e-9);
      if (R.delay > 0) {
        t = c + R.delay;
        if (t > w1) continue;
        const later = at(t);
        if (later === undefined || r[5] !== STATE) approx = true; // can't see the price after the delay
        else if (!later || !passes(later)) continue; // gone, or moved out of the rules, by then
        else take = later;
      }
      const net = (1 + take[3]) / take[2];
      return { ts: t, price: take[1], fair: take[2], ev: take[3], net, liq: take[4], approx };
    }
    return null;
  }

  function stakeFn(R) {
    const mode = $("stake").value;
    const bank = Math.max(0, parseFloat($("bankroll").value) || 0);
    const shrink = Math.max(0, num("shrink") ?? 100) / 100;
    const base = mode === "flat" ? () => 0.01 * bank
      : (e) => e.net > 1 ? parseFloat(mode) * Math.max(0, shrink * e.ev / (e.net - 1)) * bank : 0;
    return (e) => {
      const s = base(e);
      return R.liqCap && e.liq != null ? Math.min(s, e.liq) : s;
    };
  }

  // One position per line: a ladder of rungs on one side (+3.5, +4.5, ...;
  // a player's Over 5.5 / Over 6.5 receptions) is one correlated bet, so
  // only one is taken -- the FIRST one bet (entry time; ties to the higher
  // EV), which is what you'd actually have done live, never the
  // best-in-hindsight rung. The other side may still be taken as a hedge,
  // but only at a different book (it's in the list, so it was +EV too).
  // Applies to the game's moneyline / line / total (one position per
  // market) and every player Over/Under (one per player per stat); other
  // markets keep all their bets.
  const MAIN = (sport) => new Set(["match_winner", `${sport}_line`, `${sport}_total_points`]);
  const PLAYER_OU = /^(.*?)\s*\b(over|under)\s+\d+(?:\.\d+)?\s*$/i;
  function positionOf(b, main) {
    if (main.has(b.align_key)) {
      return [b.align_key, b.outcome.replace(/\s*\(?[-+]?\d+(?:\.\d+)?\)?\s*$/, "").trim().toLowerCase()];
    }
    if (isPlayer(b)) {
      const m = PLAYER_OU.exec(b.outcome);
      if (m) return [`${b.align_key}|${m[1].trim().toLowerCase()}`, m[2].toLowerCase()];
    }
    return null;
  }
  function onePosition(bets, sport) {
    const main = MAIN(sport);
    const taken = new Map(); // position -> Map(side -> bet)
    const keep = new Set();
    const limited = bets.map((b) => [b, positionOf(b, main)]).filter(([, p]) => p)
      .sort(([a], [b]) => a._e.ts - b._e.ts || b._e.ev - a._e.ev);
    for (const [b, [pos, side]] of limited) {
      let sides = taken.get(pos);
      if (!sides) taken.set(pos, sides = new Map());
      if (sides.has(side)) continue;
      if ([...sides.values()].some((o) => o.bookie === b.bookie)) continue; // hedge must be another book
      sides.set(side, b);
      keep.add(b);
    }
    return bets.filter((b) => keep.has(b) || !positionOf(b, main));
  }

  // A market side, its line removed ("Celtics -4.5" / "-5.5" are one side):
  // the unit the sigma treats as perfectly correlated (as ev_backtest did).
  const sideOf = (b) => `${b.align_key}|${b.outcome.replace(/[-+]?\d+(?:\.\d+)?/g, "#").trim()}`;

  // Filtered matches, each bet given its entry/stake/P&L/expected for the current rules.
  function filtered() {
    const sport = $("sport").value, kind = $("kind").value;
    const bestOnly = $("best-only").checked, onePos = $("one-pos").checked;
    const R = rules();
    const stakeOf = stakeFn(R);
    const out = [];
    for (const m of data.matches) {
      if (sport && m.sport !== sport) continue;
      let bets = m.bets.filter((b) => !offBooks.has(b.bookie) && (!kind || (kind === "player") === isPlayer(b))
        && (b._e = entryOf(b, m.start_ts, R)));
      if (bestOnly) {
        const best = new Map();
        for (const b of bets) {
          const k = `${b.align_key}|${b.outcome}`;
          const cur = best.get(k);
          if (!cur || b._e.net > cur._e.net) best.set(k, b);
        }
        bets = [...best.values()];
      }
      if (onePos) bets = onePosition(bets, m.sport);
      for (const b of bets) {
        const e = b._e;
        b._clv = b.close_fair && e.net ? e.net * b.close_fair - 1 : null;
        b._beat = b.close_price ? e.price > b.close_price : null;
        b._stake = stakeOf(e);
        b._exp = b._stake * e.ev;
        b._sd = b._stake * e.net * Math.sqrt(e.fair * (1 - e.fair));
        b._pnl = b.status === "won" ? b._stake * (e.net - 1) : b.status === "lost" ? -b._stake
          : b.status === "push" || b.status === "void" ? 0 : null;
      }
      bets = bets.filter((b) => b._stake > 0);
      if (!bets.length) continue;
      out.push({ ...m, bets });
    }
    return out;
  }

  function stats(bets) {
    const s = { n: bets.length, won: 0, lost: 0, push: 0, pending: 0, staked: 0, pnl: 0, exp: 0,
      clvSum: 0, clvN: 0, beat: 0, beatN: 0, evSum: 0, approx: 0, liqN: 0 };
    for (const b of bets) {
      s.evSum += b._e.ev;
      if (b._e.approx) s.approx++;
      if (b._e.liq != null) s.liqN++;
      if (b._clv != null) { s.clvSum += b._clv; s.clvN++; }
      if (b._beat != null) { s.beatN++; if (b._beat) s.beat++; }
      if (b.status === "won") s.won++;
      else if (b.status === "lost") s.lost++;
      else if (b.status === "push" || b.status === "void") s.push++;
      else s.pending++;
      if (b.status === "won" || b.status === "lost") { s.staked += b._stake; s.pnl += b._pnl; s.exp += b._exp; }
    }
    return s;
  }

  // Across matches: the model's sigma (bets on one market side of a game
  // perfectly correlated, games independent), the ROI's z with games as the
  // independent unit, and the max drawdown in kickoff order.
  function spread(matches) {
    let v = 0, staked = 0, pnl = 0;
    const games = [];
    for (const m of matches) {
      const sides = new Map();
      let gs = 0, gp = 0;
      for (const b of m.bets) {
        if (b.status !== "won" && b.status !== "lost") continue;
        sides.set(sideOf(b), (sides.get(sideOf(b)) || 0) + b._sd);
        gs += b._stake; gp += b._pnl;
      }
      for (const x of sides.values()) v += x * x;
      if (gs > 0) games.push([gs, gp]);
      staked += gs; pnl += gp;
    }
    let z = null;
    if (staked > 0 && games.length >= 3) {
      const roi = pnl / staked, k = games.length;
      const se = Math.sqrt(games.reduce((a, [gs, gp]) => a + (gp - roi * gs) ** 2, 0) * k / (k - 1)) / staked;
      z = se > 0 ? roi / se : null;
    }
    let cum = 0, peak = 0, dd = 0;
    for (const m of matches.slice().sort((a, b) => a.start_ts - b.start_ts)) {
      for (const b of m.bets) if (b._pnl != null) cum += b._pnl;
      peak = Math.max(peak, cum);
      dd = Math.max(dd, peak - cum);
    }
    return { sd: Math.sqrt(v), z, dd };
  }

  function tiles(s, sp) {
    const t = (k, v, title = "") => `<div class="arch-tile" title="${esc(title)}"><div class="k">${k}</div><div class="v">${v}</div></div>`;
    const decided = s.won + s.lost;
    const sig = sp.sd > 0 ? (s.pnl - s.exp) / sp.sd : null;
    return [
      t("Bets", s.approx ? `${s.n} <span class="muted" style="font-size:60%">(${s.approx} ≈)</span>` : s.n,
        s.approx ? `${s.approx} bet(s) whose entry the history can only approximate: below the +${(TRACE_EV * 100).toFixed(1)}% trace`
          + " threshold not every price change was kept, so the real moment (and price) may have been earlier or different (marked ≈ in the tables)" : ""),
      t("Won / Lost", `${s.won} / ${s.lost}`, "Push/void and unsettled excluded"),
      t("Push / void", s.push),
      t("Unsettled", s.pending, "No final yet, or a market/player the archive can't settle"),
      t("Hit rate", decided ? `${(100 * s.won / decided).toFixed(1)}%` : "-"),
      t("Staked", money(s.staked, false), "Over settled (won/lost) bets"),
      t("P/L", money(s.pnl), "At each bet's price at the moment it was bet, net of fees"),
      t("ROI", pct(s.staked ? s.pnl / s.staked : null)),
      t("Expected", money(s.exp), "Stake x EV when bet, over the same settled bets"),
      t("P/L vs model", sig == null ? "-" : `${sig > 0 ? "+" : ""}${sig.toFixed(2)}σ`,
        `(P/L - expected) in the model's own standard deviations (σ = $${sp.sd.toFixed(0)}): bets on one market side of a game counted as one position, games independent`),
      t("z (games)", sp.z == null ? "-" : sp.z.toFixed(2), "ROI over its standard error with games as the independent unit (needs >= 3 games): about 2 = unlikely to be luck"),
      t("Max drawdown", money(-sp.dd), "Largest fall from a running peak, game by game in kickoff order"),
      t("Avg EV when bet", pct(s.n ? s.evSum / s.n : null)),
      t("Avg CLV", pct(s.clvN ? s.clvSum / s.clvN : null), `Price bet at (net) against the closing fair; ${s.clvN} bets have a closing fair (traced bets only)`),
      t("Beat close", s.beatN ? `${(100 * s.beat / s.beatN).toFixed(0)}%` : "-", "Price bet at longer than the book's own last pre-match price"),
      t("With depth", s.n ? `${(100 * s.liqN / s.n).toFixed(0)}%` : "-", "Share of the bets whose book recorded its stakeable depth at that moment"),
    ].join("");
  }

  function breakdown(bets, keyFn, label, order) {
    const groups = new Map();
    for (const b of bets) {
      const k = keyFn(b);
      let g = groups.get(k);
      if (!g) groups.set(k, g = []);
      g.push(b);
    }
    const rows = [...groups].map(([k, bs]) => [k, stats(bs)])
      .sort(order ? (a, b) => order.indexOf(a[0]) - order.indexOf(b[0]) : (a, b) => b[1].n - a[1].n);
    return `<thead><tr><th>${label}</th><th class="num">Bets</th><th class="num">W-L</th><th class="num">P/L</th>
      <th class="num">ROI</th><th class="num">Avg EV</th><th class="num">Avg CLV</th></tr></thead><tbody>` +
      rows.map(([k, s]) => `<tr><td>${esc(k)}</td><td class="num">${s.n}</td><td class="num">${s.won}-${s.lost}</td>
        <td class="num">${money(s.pnl)}</td><td class="num">${pct(s.staked ? s.pnl / s.staked : null, 1)}</td>
        <td class="num">${pct(s.n ? s.evSum / s.n : null, 1)}</td><td class="num">${pct(s.clvN ? s.clvSum / s.clvN : null, 1)}</td></tr>`).join("") +
      "</tbody>";
  }
  const LEADS = [[900, "< 15m"], [3600, "15m-1h"], [7200, "1-2h"], [14400, "2-4h"], [43200, "4-12h"], [Infinity, "12h+"]];
  // Upper bounds inclusive: a bet taken as the window opens (already passing
// then) sits exactly on the bound, and belongs inside the window's bucket.
  const leadOf = (b) => LEADS.find(([s]) => b._lead <= s)[1];
  const EVS = [[0.02, "< 2%"], [0.03, "2-3%"], [0.05, "3-5%"], [0.08, "5-8%"], [0.12, "8-12%"], [Infinity, "12%+"]];
  const evOf = (b) => EVS.find(([x]) => b._e.ev < x)[1];

  function chart(matches) {
    const svg = $("chart");
    const W = svg.clientWidth || 600, H = svg.clientHeight || 220, L = 56, R = 8, T = 8, B = 18;
    const ordered = matches.slice().sort((a, b) => a.start_ts - b.start_ts);
    const st = $("stake");
    const win = num("win-from");
    $("chart-note").textContent = `(${st.options[st.selectedIndex].text} on $${$("bankroll").value}, `
      + `bet the first moment EV reached ${$("min-peak").value || 0}%${win ? ` within ${win}h of kickoff` : ""}, by kickoff)`;
    // Per settled bet: cumulative P/L, expected, and the model's sigma so far
    // (finished games' variance plus the current game's sides so far).
    const pnl = [0], exp = [0], sd = [0];
    let varDone = 0;
    for (const m of ordered) {
      const sides = new Map();
      for (const b of m.bets) {
        if (b.status !== "won" && b.status !== "lost") continue;
        const k = sideOf(b);
        sides.set(k, (sides.get(k) || 0) + b._sd);
        let v = varDone;
        for (const x of sides.values()) v += x * x;
        pnl.push(pnl.at(-1) + b._pnl);
        exp.push(exp.at(-1) + b._exp);
        sd.push(Math.sqrt(v));
      }
      for (const x of sides.values()) varDone += x * x;
    }
    const n = pnl.length - 1;
    if (!n) {
      svg.innerHTML = `<text class="perf-chart-empty-text" x="${W / 2}" y="${H / 2}" text-anchor="middle">No settled bets</text>`;
      return;
    }
    let lo = 0, hi = 0;
    for (let i = 0; i <= n; i++) {
      lo = Math.min(lo, pnl[i], exp[i] - 2 * sd[i]);
      hi = Math.max(hi, pnl[i], exp[i] + 2 * sd[i]);
    }
    // At most ~2 points per pixel: a 10k-bet path is mostly invisible detail.
    const step = Math.max(1, Math.floor(n / ((W - L - R) * 2)));
    const x = (i) => L + (W - L - R) * i / n;
    const y = (v) => T + (H - T - B) * (hi === lo ? 0.5 : (hi - v) / (hi - lo));
    const idx = [];
    for (let i = 0; i <= n; i += step) idx.push(i);
    if (idx.at(-1) !== n) idx.push(n);
    const path = (f) => idx.map((i, j) => `${j ? "L" : "M"}${x(i).toFixed(1)},${y(f(i)).toFixed(1)}`).join("");
    const band = (k) => path((i) => exp[i] + k * sd[i]) + idx.slice().reverse().map((i) => `L${x(i).toFixed(1)},${y(exp[i] - k * sd[i]).toFixed(1)}`).join("") + "Z";
    const ticks = [lo, 0, hi].filter((v, i, a) => a.indexOf(v) === i);
    svg.innerHTML =
      `<path class="perf-band perf-band-2" d="${band(2)}"/><path class="perf-band" d="${band(1)}"/>` +
      ticks.map((v) => `<line class="perf-grid" x1="${L}" x2="${W - R}" y1="${y(v)}" y2="${y(v)}"/>
        <text class="perf-axis-label" x="${L - 4}" y="${y(v) + 3}" text-anchor="end">${v < 0 ? "-" : v > 0 ? "+" : ""}$${Math.abs(v).toFixed(0)}</text>`).join("") +
      `<text class="perf-axis-label" x="${W - R}" y="${H - 4}" text-anchor="end">${n} settled bets</text>` +
      `<path class="perf-line perf-line-ev" d="${path((i) => exp[i])}"/><path class="perf-line perf-line-pnl" d="${path((i) => pnl[i])}"/>`;
  }

  function scoreLine(m) {
    const r = m.result;
    if (!r) return '<span class="muted">awaiting result</span>';
    if (r.status !== "final") return `<span class="muted">${esc(r.status)}</span>`;
    const per = (c) => (r.periods[c] || []).join(" ");
    const ot = (r.periods[r.home] || []).length > (m.sport === "ncaab" ? 2 : 4);
    return `<span class="score"><b>${esc(r.away_name)} ${r.away_score}</b> @ <b>${esc(r.home_name)} ${r.home_score}</b></span>
      <span class="lines">${esc(r.away)} ${per(r.away)} · ${esc(r.home)} ${per(r.home)}${ot ? " (OT)" : ""}</span>`;
  }

  function betRow(b, m) {
    const e = b._e;
    const url = m.urls && m.urls[b.bookie];
    const book = url ? `<a href="${esc(url)}" target="_blank" rel="noopener">${esc(b.bookie)}</a>` : esc(b.bookie);
    const liq = e.liq == null ? NA : `$${e.liq >= 1000 ? `${(e.liq / 1000).toFixed(1)}k` : Math.round(e.liq)}`;
    return `<tr class="${b.spell_id ? "bet-click" : ""}" data-sid="${b.spell_id ?? ""}" data-tid="${b.trace_id ?? ""}">
      <td>${esc(b.market)}</td>
      <td><b>${esc(b.outcome)}</b></td>
      <td>${book}</td>
      <td title="bet ${esc(syd(e.ts))}; first +EV ${esc(syd(b.first_ts))} at ${b.open_price.toFixed(2)} (${(b.open_ev * 100).toFixed(2)}%)">${dur(m.start_ts - e.ts)} before</td>
      <td class="num" title="${b.spells} spell(s)">${dur(b.ev_seconds)}</td>
      <td class="num"${e.approx ? ' title="Approximate: below the trace threshold the history kept only some readings, so the real moment / price may differ"' : ""}>${e.approx ? "≈" : ""}${e.price.toFixed(2)}</td>
      <td class="num">${odds(e.fair)}</td>
      <td class="num">${pct(e.ev)}</td>
      <td class="num" title="Dollars stakeable at that price then (recorded depth / declared limit)">${liq}</td>
      <td class="num">${pct(b.peak_ev)}</td>
      <td class="num">${b.close_price != null ? b.close_price.toFixed(2) : NA}</td>
      <td class="num">${odds(b.close_fair)}</td>
      <td class="num">${pct(b._clv)}</td>
      <td class="num">${money(b._stake, false)}</td>
      <td>${esc(b.actual)}</td>
      <td class="st-${b.status}" title="${esc(b.why)}">${b.status}</td>
      <td class="num">${money(b._pnl)}</td>
    </tr>`;
  }

  const HEAD = `<thead><tr><th>Market</th><th>Bet</th><th>Book</th>
    <th title="When it was bet (the first moment inside the window that passed every rule), relative to kickoff">Bet</th>
    <th class="num" title="Total time it was +EV">+EV for</th>
    <th class="num" title="Book price at the moment it was bet">Price</th>
    <th class="num" title="Fair odds then">Fair</th><th class="num" title="EV at that price">EV</th>
    <th class="num" title="Stakeable depth then">Depth</th><th class="num">Peak EV</th>
    <th class="num" title="Book's last pre-match price (traced bets only)">Close</th>
    <th class="num" title="Last pre-match fair odds">Close fair</th>
    <th class="num" title="Price bet at (net) against the closing fair">CLV</th>
    <th class="num">Stake</th><th>Result</th><th>Settled</th><th class="num">P/L</th></tr></thead>`;
  const COLS = 17;

  const matchKey = (m) => `${m.match_key}|${Math.round(m.start_ts)}`;

  function matchHtml(m) {
    const s = stats(m.bets);
    const id = matchKey(m);
    const shut = collapsed.has(id);
    // A collapsed match's table is only built when it's opened.
    return `<div class="match-block ${shut ? "collapsed" : ""}" data-id="${esc(id)}">
      <div class="match-head">
        <span class="muted">${esc(m.sport.toUpperCase())}</span>
        <span class="title">${esc(m.match)}</span>
        <span class="muted">${esc(syd(m.start_ts))}</span>
        ${scoreLine(m)}
        <span class="spacer"></span>
        <span>${s.n} bets · ${s.won}-${s.lost}${s.push ? `-${s.push}` : ""} · ${money(s.pnl)} · CLV ${pct(s.clvN ? s.clvSum / s.clvN : null, 1)}</span>
      </div>
      ${shut ? "" : `<table>${HEAD}<tbody>${m.bets.map((b) => betRow(b, m)).join("")}</tbody></table>`}
    </div>`;
  }

  let shown = [];
  function render(whole = false) {
    if (!data) return;
    const token = ++renderToken;
    const t0 = performance.now();
    const matches = filtered();
    shown = matches;
    const all = matches.flatMap((m) => m.bets.map((b) => (b._lead = m.start_ts - b._e.ts, b)));
    $("summary").innerHTML = tiles(stats(all), spread(matches));
    $("by-book").innerHTML = breakdown(all, (b) => b.bookie, "Book");
    $("by-market").innerHTML = breakdown(all, (b) => b.market, "Market");
    $("by-lead").innerHTML = breakdown(all, leadOf, "Bet", LEADS.map((l) => l[1]));
    $("by-ev").innerHTML = breakdown(all, evOf, "EV", EVS.map((l) => l[1]));
    chart(matches);
    $("bt-note").textContent = `${all.length} bets from ${data.matches.reduce((a, m) => a + m.bets.length, 0)} recorded `
      + `(${Math.round(performance.now() - t0)}ms)`;
    const box = $("matches");
    if (!matches.length) { box.innerHTML = '<p class="muted">No past matches with bets under these rules.</p>'; return; }
    // First screenful now, the rest in frames (a newer render cancels this one).
    // A background refresh renders in one go so the page never shrinks under the scroll position.
    const first = whole ? matches.length : 6;
    box.innerHTML = `<h3>Matches (${matches.length})</h3>` + matches.slice(0, first).map(matchHtml).join("");
    reopen(box);
    let i = first;
    const more = () => {
      if (token !== renderToken || i >= matches.length) return;
      const end = Math.min(matches.length, i + 6);
      box.insertAdjacentHTML("beforeend", matches.slice(i, end).map(matchHtml).join(""));
      reopen(box);
      i = end;
      requestAnimationFrame(more);
    };
    requestAnimationFrame(more);
  }

  // Clicked bets' dropdowns (ev_archive_detail.js), kept open across re-renders.
  const openBets = new Set(JSON.parse(sessionStorage.getItem("eva-open") || "[]"));
  function reopen(root) {
    for (const tr of root.querySelectorAll("tr.bet-click")) {
      if (!openBets.has(tr.dataset.sid) || (tr.nextElementSibling && tr.nextElementSibling.classList.contains("ev-drop"))) continue;
      tr.after(EvArchiveDetail.build({ spell_id: tr.dataset.sid, trace_id: tr.dataset.tid || null }, COLS));
    }
  }
  $("matches").addEventListener("click", (e) => {
    const betTr = e.target.closest("tr.bet-click");
    if (betTr && !e.target.closest("a")) {
      const sid = betTr.dataset.sid;
      const next = betTr.nextElementSibling;
      if (next && next.classList.contains("ev-drop")) { next.remove(); openBets.delete(sid); }
      else { openBets.add(sid); reopen(betTr.parentElement); }
      sessionStorage.setItem("eva-open", JSON.stringify([...openBets].slice(-50)));
      return;
    }
    const head = e.target.closest(".match-head");
    if (!head || e.target.closest("a")) return;
    const block = head.parentElement;
    const id = block.dataset.id;
    if (collapsed.has(id)) collapsed.delete(id); else collapsed.add(id);
    localStorage.setItem("eva-collapsed", JSON.stringify([...collapsed].slice(-500)));
    const m = shown.find((x) => matchKey(x) === id);
    if (m) block.outerHTML = matchHtml(m);
    reopen($("matches"));
  });
  window.addEventListener("resize", () => data && chart(shown));

  load();
  setInterval(() => { if (!document.hidden) load(true); }, 120000);
})();

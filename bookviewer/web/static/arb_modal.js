// The double-click "arb window": a staking plan for one arbing market,
// shared by overview.js (moneyline Arb cell) and detail.js (any market's Arb
// cell). Fetches /api/arb_plan, shows every leg ordered by edge-vs-fair
// (server-ordered), lets you mark a leg "placed" with the price/stake you
// actually got, and once at least one leg is placed shows the lowest price
// you can still accept on the remaining leg(s) to stay in profit -- pure
// arithmetic (see arb_plan.leg_breakeven_price) run here so it updates live
// on every edit without a round trip.
"use strict";

window.openArbPlan = (function () {
  const LS_STAKE = "arb_total_stake";
  const LS_ROUND5 = "arb_round_to_5";
  const LS_MAX_STAKE = "arb_max_stake";
  const LS_BONUS = "arb_bonus_amount";
  const REFRESH_MS = 5000;

  const TIER_LABEL = {
    green: { text: "GREEN", title: "Realisable on your usable books and still profitable net of Polymarket's fee." },
    yellow: { text: "YELLOW", title: "Realisable on your usable books before fees -- Polymarket's fee erases this edge, or it survives only to a breakeven 0.0%." },
    bonus: { text: "BONUS", title: "Converting an SNR (stake-not-returned) bonus bet to cash: the marked leg is free bonus credit, the other legs are real money sized to lock the same profit whichever way it lands." },
  };

  let backdrop = null;
  let dialog = null;
  let titleTextEl = null;
  let tierBadgeEl = null;
  let statusEl = null;
  let legsBody = null;
  let summaryEl = null;
  let stakeEl = null;
  let round5El = null;
  let maxStakeEl = null;
  let bonusEl = null;

  let current = null; // {sport, key, alignKey, arbMarketId, title, polyEventId}
  // The outcome label of the leg the user has marked SNR (funded by a bonus
  // bet), or null. The server re-plans the market as a bonus conversion (see
  // arb_plan.plan_bonus_conversion) whenever this is set; only one leg at a
  // time can hold the bonus.
  let snrLabel = null;
  // Deduped raw JSON of the last server plan actually rendered -- lets the 5s
  // auto-refresh skip the whole table teardown/rebuild (and the Polymarket
  // order-book refetches it triggers) when prices haven't actually moved.
  let lastPlanJson = null;
  // Cache of /api/book responses keyed by `${eventId}|${conditionId}`, so a
  // render (or a burst of them) doesn't refire the same slow order-book fetch
  // -- {ts, promise}. Cleared when the modal closes/moves match.
  let liquidityCache = {};
  let placed = {}; // row label -> {price, stake} the user says they actually got
  // row label -> stake the user has typed into the (not-yet-"placed") Stake
  // cell, overriding the server's suggested split for that leg only -- a
  // quick "what if I put $X on this one instead" preview, purely client-side
  // (recomputes that leg's payout off leg.price, no round trip). Distinct
  // from `placed`: this is still just a plan, not a record of a real bet.
  // Also set automatically by loadLiquidity (see autoCappedLegs below) when
  // Polymarket's live order book can't actually fill the suggested stake --
  // Betfair's equivalent cap is applied server-side (see leg.liquidity_capped,
  // arb_plan.plan_from_legs' sizes_per_leg) since its size is already known
  // from the same cached price fetch, but Polymarket's only shows up in the
  // live CLOB book this row fetches for display, so there's nothing to cap
  // against until that resolves.
  let stakeOverrides = {};
  // outcome label -> bookie key the user picked by clicking that book's chip
  // in a leg's all-prices strip, to back the leg somewhere other than the
  // server's automatic best-price choice (sent to /api/arb_plan as
  // `book_override`, honoured by arb_plan.plan_from_legs). Cleared when the
  // modal closes or moves match, same as `placed`/`stakeOverrides`.
  let bookOverrides = {};
  // row label -> true once loadLiquidity has auto-capped that leg's stake
  // (see stakeOverrides above) for the plan currently on screen -- stops it
  // re-triggering (and re-rendering) every time the live book is refetched,
  // and never overrides a stake the user has since typed themselves.
  let autoCappedLegs = new Set();
  let lastPlan = null;
  // outcome label -> the last price we rendered for it, so a refresh can flash
  // only the leg(s) whose price actually moved (see flashPrice) rather than
  // re-animating every cell on every 5s tick. Shared by the live plan table and
  // the "moved off" fallback view, and reset whenever the modal opens/closes or
  // moves to another match.
  let lastOddsByLabel = {};
  let refreshTimer = null;
  let fetchInFlight = false; // guards against a slow fetchPlan overlapping the next 5s tick
  let fetchAgainWhenDone = false; // a setting changed (or a manual refresh) while one was already in flight

  function td(text) {
    const el = document.createElement("td");
    el.textContent = text;
    return el;
  }

  function fmtMoney(v) {
    return `$${v.toFixed(2)}`;
  }

  function fmtPct(v) {
    return v === null || v === undefined ? "—" : `${(v * 100).toFixed(1)}%`;
  }

  function fmtSignedMoney(v) {
    return `${v < 0 ? "-" : "+"}$${Math.abs(v).toFixed(2)}`;
  }

  // "$50.00" alone, or "$50.00 ($48.62)" when the exact (unrounded/uncapped)
  // figure differs -- round_to is honoured unconditionally now (it can round
  // a plan into a loss), so every rounded number is shown next to the exact
  // one it was rounded from rather than hiding it.
  function fmtMoneyWithExact(rounded, exact) {
    if (exact === undefined || exact === null || Math.abs(rounded - exact) < 0.005) {
      return fmtMoney(rounded);
    }
    return `${fmtMoney(rounded)} (${fmtMoney(exact)})`;
  }

  // Mirrors arb.devig_probs (Python) -- normalises each price's implied
  // probability so they sum to 1, stripping any vig out rather than trusting
  // the fair prices already sum to 100%.
  function devigProbs(prices) {
    const implied = prices.map((p) => 1 / p);
    const total = implied.reduce((a, b) => a + b, 0);
    return implied.map((p) => p / total);
  }

  // Expected value of actually staking `legs` (using each leg's CURRENT
  // NET effective payout -- placed, overridden, or the plan's own
  // suggestion, always after this leg's own fee/commission; see
  // effectivePayout) against fair, devigged win probabilities. Computed
  // fresh from the legs every render rather than trusting the server's
  // plan.ev, which is only right for the server's own suggested stakes and
  // goes stale the instant a stake override or a placed price/stake changes
  // what a leg would actually pay out. None if any leg has no fair price.
  function computeEv(legs, totalStake) {
    if (legs.some((leg) => !leg.fair_price || leg.fair_price <= 0)) return null;
    const probs = devigProbs(legs.map((leg) => leg.fair_price));
    return legs.reduce((sum, leg, i) => sum + probs[i] * effectivePayout(leg), 0) - totalStake;
  }

  // One leg's own slice of computeEv's total -- fair-probability-weighted
  // payout for just this leg, minus just this leg's own stake. Sums back to
  // computeEv(legs, totalStake) across every leg, but is what actually gets
  // logged against a single placed leg (see logPlacedBet) since a bet-log
  // entry is per-leg, not per-plan. None under the same condition computeEv
  // is None (some leg in the plan has no fair price to judge against).
  function legEv(legs, leg) {
    if (legs.some((l) => !l.fair_price || l.fair_price <= 0)) return null;
    const probs = devigProbs(legs.map((l) => l.fair_price));
    const i = legs.indexOf(leg);
    return probs[i] * effectivePayout(leg) - currentStake(leg);
  }

  // `price` (this leg's RAW decimal odds, whatever is currently in play --
  // planned, or actually placed) reduced to what the book really pays once
  // its fee/commission is taken out. Mirrors arb.after_fee_price exactly --
  // Betfair charges commission on the (price-1) winnings of a win, Polymarket
  // an upfront taker fee on the fill; every other book (fee_kind unset)
  // returns price unchanged. Derived from the RAW price here rather than
  // trusted off the server's static leg.net_price, since a leg marked
  // "placed" can carry a real fill price the server never saw.
  function netPrice(leg, price) {
    if (!leg.fee_kind || !leg.fee_rate || price <= 0) return price;
    const r = leg.fee_rate;
    if (leg.fee_kind === "betfair_commission") {
      return 1 + (price - 1) * (1 - r);
    }
    if (leg.fee_kind === "polymarket_fee") {
      const p = 1 / price;
      return 1 / (p * (1 + r * (1 - p)));
    }
    return price;
  }

  // The RAW decimal odds currently in play for this leg -- what was actually
  // filled if it's been marked placed, else the plan's own suggested price.
  function currentPrice(leg) {
    const p = placed[leg.label];
    return p ? p.price : leg.price;
  }

  // The fee/commission this leg's book charges at its CURRENT price/stake,
  // mirrored from arb.after_fee_price (see netPrice) so the window shows the
  // drag explicitly and compactly. Betfair takes a commission on a winning
  // back's profit (so it only bites `if this leg wins`); Polymarket takes an
  // upfront taker fee on the fill. null for every other book (fee_kind unset).
  function feeInfo(leg, stake) {
    const price = currentPrice(leg);
    if (!leg.fee_kind || !leg.fee_rate || price <= 0) return null;
    const r = leg.fee_rate;
    const net = netPrice(leg, price);
    const pct = `${(r * 100).toFixed(r < 0.1 ? 1 : 0)}%`;
    if (leg.fee_kind === "betfair_commission") {
      const dollar = stake * (price - 1) * r;
      return {
        net,
        dollar,
        note: `−${pct} comm → ${net.toFixed(3)}`,
        title: `Betfair commission: ${pct} of the winnings, so a win pays ${net.toFixed(
          3
        )} net. ≈ ${fmtMoney(dollar)} charged only if this leg is the one that wins.`,
      };
    }
    // Polymarket taker fee: charged upfront on the fill, r*(1-p) of the stake.
    // The nominal rate r (5%) is NOT what you pay -- the fee is r*(1-p) of the
    // stake, so a 5% rate at even money (p=0.5) is really 2.5% of stake, and
    // less the shorter the price. Show that effective-of-stake figure, not the
    // raw 5% (which read as far too high for a Polymarket leg).
    const p = 1 / price;
    const dollar = stake * r * (1 - p);
    const feePct = `${(r * (1 - p) * 100).toFixed(1)}%`;
    return {
      net,
      dollar,
      note: `−${feePct} fee → ${net.toFixed(3)}`,
      title: `Polymarket taker fee: ${(r * 100).toFixed(0)}% of notional = ${feePct} of stake at this price. Net ${net.toFixed(
        3
      )}, ≈ ${fmtMoney(dollar)} charged upfront on the fill.`,
    };
  }

  // The raw decimal odds you need to see quoted on ONE remaining leg to
  // break even overall, given every other leg's stake is fixed at
  // `totalStakeAllLegs` -- mirrors arb_plan.leg_breakeven_price exactly.
  // Without a fee this is just total/stake; a Betfair/Polymarket leg needs
  // MORE raw price than that, since its fee/commission eats into the
  // winnings before they can cover the total -- the naive total/stake figure
  // is only the NET price this leg must clear, not the raw one to type into
  // the bet slip. Polymarket's fee has no closed-form inverse worth deriving
  // for a UI hint, so it's solved by bisection, same as
  // arb.raw_price_for_net_price's Python twin.
  function breakevenPrice(totalStakeAllLegs, legStake, leg) {
    const netNeeded = totalStakeAllLegs / legStake;
    if (!leg.fee_kind || !leg.fee_rate) return netNeeded;
    const r = leg.fee_rate;
    if (leg.fee_kind === "betfair_commission") {
      return 1 + (netNeeded - 1) / (1 - r);
    }
    if (leg.fee_kind === "polymarket_fee") {
      let lo = 1.0000001;
      let hi = Math.max(netNeeded * 1.5, 1000);
      for (let i = 0; i < 100; i++) {
        const mid = (lo + hi) / 2;
        const p = 1 / mid;
        const net = 1 / (p * (1 + r * (1 - p)));
        if (net < netNeeded) lo = mid;
        else hi = mid;
      }
      return hi;
    }
    return netNeeded;
  }

  // Mirrors props.format_price_number's non-Pinnacle branch (decimal, with
  // its implied percentage in brackets) -- for prices read live off the
  // Polymarket order book (a probability, 0-1), which never comes back
  // through the server's own already-formatted `display` strings.
  function fmtOddsFromProb(prob) {
    if (!prob || prob <= 0) return "—";
    return `${(1 / prob).toFixed(2)} (${(prob * 100).toFixed(1)}%)`;
  }

  // Flash a price cell iff this leg's price actually moved since the last
  // render, so a 5s refresh lights up only what changed rather than
  // re-animating the whole table every tick. Records the new price as the
  // baseline for next time. A never-before-seen leg doesn't flash (no
  // baseline), and a client-only re-render (mark placed, stake edit) re-passes
  // the same price so it doesn't either -- only a real server-side move does.
  function flashPrice(cell, label, price) {
    if (price === null || price === undefined) return;
    const prev = lastOddsByLabel[label];
    if (prev !== undefined && Math.abs(prev - price) > 1e-9) {
      cell.classList.add("arb-price-flash");
    }
    lastOddsByLabel[label] = price;
  }

  function ensureModal() {
    if (backdrop) return;
    backdrop = document.createElement("div");
    backdrop.className = "arb-modal-backdrop";
    backdrop.hidden = true;
    backdrop.addEventListener("click", (e) => {
      if (e.target === backdrop) closeArbPlan();
    });

    dialog = document.createElement("div");
    dialog.className = "arb-modal";
    backdrop.appendChild(dialog);

    const head = document.createElement("div");
    head.className = "arb-modal-head";
    titleTextEl = document.createElement("span");
    titleTextEl.className = "arb-modal-title";
    tierBadgeEl = document.createElement("span");
    tierBadgeEl.className = "arb-tier-badge";
    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "arb-modal-close";
    closeBtn.textContent = "×";
    closeBtn.addEventListener("click", closeArbPlan);
    head.appendChild(titleTextEl);
    head.appendChild(tierBadgeEl);
    head.appendChild(closeBtn);
    dialog.appendChild(head);

    const settings = document.createElement("div");
    settings.className = "arb-modal-settings";

    const stakeLabel = document.createElement("label");
    stakeLabel.title = "Total $ to split across every leg of this arb";
    stakeLabel.appendChild(document.createTextNode("Stake $"));
    stakeEl = document.createElement("input");
    stakeEl.type = "number";
    stakeEl.min = "0";
    stakeEl.step = "10";
    stakeLabel.appendChild(stakeEl);

    const maxStakeLabel = document.createElement("label");
    maxStakeLabel.title = "Hard cap per leg -- never dropped, even if it breaks even payout across outcomes";
    maxStakeLabel.appendChild(document.createTextNode("Max $/leg"));
    maxStakeEl = document.createElement("input");
    maxStakeEl.type = "number";
    maxStakeEl.min = "0";
    maxStakeEl.step = "5";
    maxStakeLabel.appendChild(maxStakeEl);

    const round5Label = document.createElement("label");
    round5El = document.createElement("input");
    round5El.type = "checkbox";
    round5Label.appendChild(round5El);
    round5Label.appendChild(document.createTextNode(" Round stakes to $5"));

    const bonusLabel = document.createElement("label");
    bonusLabel.title = "Face value of the SNR bonus bet to convert -- used only once you tick 'SNR' on a leg below";
    bonusLabel.appendChild(document.createTextNode("Bonus $"));
    bonusEl = document.createElement("input");
    bonusEl.type = "number";
    bonusEl.min = "0";
    bonusEl.step = "5";
    bonusLabel.appendChild(bonusEl);

    statusEl = document.createElement("span");
    statusEl.className = "arb-modal-status";

    settings.appendChild(stakeLabel);
    settings.appendChild(maxStakeLabel);
    settings.appendChild(round5Label);
    settings.appendChild(bonusLabel);
    settings.appendChild(statusEl);
    dialog.appendChild(settings);

    const tableWrap = document.createElement("div");
    tableWrap.className = "arb-legs-wrap";
    const table = document.createElement("table");
    table.className = "arb-legs-table";
    const thead = document.createElement("thead");
    const headRow = document.createElement("tr");
    ["Leg", "Price", "Fair", "Edge vs fair", "Stake", "Payout", ""].forEach((h) => {
      const th = document.createElement("th");
      th.textContent = h;
      headRow.appendChild(th);
    });
    thead.appendChild(headRow);
    table.appendChild(thead);
    legsBody = document.createElement("tbody");
    table.appendChild(legsBody);
    tableWrap.appendChild(table);
    dialog.appendChild(tableWrap);

    summaryEl = document.createElement("div");
    summaryEl.className = "arb-modal-summary";
    dialog.appendChild(summaryEl);

    document.body.appendChild(backdrop);

    stakeEl.value = localStorage.getItem(LS_STAKE) || "500";
    maxStakeEl.value = localStorage.getItem(LS_MAX_STAKE) || "50";
    round5El.checked = localStorage.getItem(LS_ROUND5) !== "0";
    bonusEl.value = localStorage.getItem(LS_BONUS) || "50";

    stakeEl.addEventListener("change", () => {
      localStorage.setItem(LS_STAKE, stakeEl.value);
      fetchPlan();
    });
    maxStakeEl.addEventListener("change", () => {
      localStorage.setItem(LS_MAX_STAKE, maxStakeEl.value);
      fetchPlan();
    });
    round5El.addEventListener("change", () => {
      localStorage.setItem(LS_ROUND5, round5El.checked ? "1" : "0");
      fetchPlan();
    });
    bonusEl.addEventListener("change", () => {
      localStorage.setItem(LS_BONUS, bonusEl.value);
      // Only the bonus-conversion plan depends on this; a normal arb plan
      // doesn't, so don't spend a round trip re-fetching one that won't change.
      if (snrLabel) fetchPlan();
    });

    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && backdrop && !backdrop.hidden) closeArbPlan();
    });
  }

  function closeArbPlan() {
    if (!backdrop) return;
    backdrop.hidden = true;
    current = null;
    placed = {};
    stakeOverrides = {};
    bookOverrides = {};
    snrLabel = null;
    lastPlan = null;
    lastPlanJson = null;
    lastOddsByLabel = {};
    liquidityCache = {};
    autoCappedLegs = new Set();
    fetchAgainWhenDone = false;
    if (refreshTimer) {
      clearInterval(refreshTimer);
      refreshTimer = null;
    }
  }

  // True while the user has an in-progress edit inside the legs table (a
  // Stake or placed price/stake input). The 5s auto-refresh skips itself
  // while this is true -- rebuilding the table out from under a focused
  // input mid-keystroke would wipe the edit and yank focus, which is exactly
  // what made the Stake cell feel impossible to type into.
  function isEditingLegInput() {
    const active = document.activeElement;
    return !!(active && legsBody && legsBody.contains(active) && active.tagName === "INPUT");
  }

  function openArbPlan(opts) {
    ensureModal();
    current = { ...opts };
    placed = {};
    stakeOverrides = {};
    bookOverrides = {};
    snrLabel = null;
    lastPlan = null;
    lastPlanJson = null;
    lastOddsByLabel = {};
    liquidityCache = {};
    autoCappedLegs = new Set();
    backdrop.hidden = false;
    titleTextEl.textContent = "Loading arb plan…";
    tierBadgeEl.replaceChildren();
    statusEl.textContent = "";
    legsBody.replaceChildren();
    summaryEl.replaceChildren();
    fetchPlan();
    if (refreshTimer) clearInterval(refreshTimer);
    refreshTimer = setInterval(() => {
      if (isEditingLegInput()) return;
      fetchPlan();
    }, REFRESH_MS);
  }

  async function fetchPlan() {
    if (!current) return;
    if (fetchInFlight) {
      // The previous poll (or a setting change) is still waiting on the
      // network -- piling another fetch on top just makes responses arrive
      // out of order and the browser feel laggy (including the close
      // button, since a burst of queued renders/reflows delays the click
      // handler). Once the in-flight one resolves, run exactly one more.
      fetchAgainWhenDone = true;
      return;
    }
    fetchInFlight = true;
    const params = new URLSearchParams({
      sport: current.sport,
      key: current.key,
      align_key: current.alignKey,
      total_stake: stakeEl.value || "500",
      round_to: round5El.checked ? "5" : "0",
      max_stake: maxStakeEl.value || "0",
    });
    if (current.arbMarketId !== null && current.arbMarketId !== undefined) {
      params.set("arb_market_id", current.arbMarketId);
    }
    if (snrLabel) {
      params.set("snr_label", snrLabel);
      params.set("bonus_amount", bonusEl.value || "0");
    }
    if (Object.keys(bookOverrides).length) {
      params.set("book_override", JSON.stringify(bookOverrides));
    }
    let data;
    try {
      const resp = await fetch(`/api/arb_plan?${params}`);
      data = await resp.json();
    } catch (err) {
      if (current) statusEl.textContent = `failed to load: ${err}`;
      return;
    } finally {
      fetchInFlight = false;
      if (fetchAgainWhenDone) {
        fetchAgainWhenDone = false;
        fetchPlan();
      }
    }
    if (!current) return; // modal closed (or reopened elsewhere) while this was in flight
    if (data.missing) {
      titleTextEl.textContent = "Arb plan";
      tierBadgeEl.replaceChildren();
      statusEl.textContent = "This match is no longer on the board.";
      legsBody.replaceChildren();
      summaryEl.replaceChildren();
      return;
    }
    if (data.error) {
      // "Moved off" isn't a dead end: the market's still on the board, it just
      // stopped arbing since the window opened. Keep showing its live odds (and
      // flash whichever leg moves) so the user can watch for the edge to come
      // back, instead of blanking out to a bare message. Every other error
      // (genuinely gone, no usable book, etc.) still clears to just the message.
      lastPlanJson = null; // never dedupe an error response against a live plan
      if (data.moved_off && data.legs) {
        renderMovedOff(data);
        return;
      }
      lastPlan = null;
      titleTextEl.textContent = "Arb plan";
      tierBadgeEl.replaceChildren();
      statusEl.textContent = data.error;
      legsBody.replaceChildren();
      summaryEl.replaceChildren();
      return;
    }
    current.polyEventId = data.poly_event_id;
    statusEl.textContent = `updated ${new Date().toLocaleTimeString()}`;
    // Skip the full table teardown/rebuild (and the Polymarket order-book
    // refetches buildLegRows kicks off) when the server plan is byte-for-byte
    // what's already on screen -- the common case for the 5s auto-refresh when
    // no price has moved. A client-only edit (stake override, mark placed)
    // still re-renders directly via render(lastPlan), bypassing this.
    const rawJson = JSON.stringify(data);
    if (rawJson === lastPlanJson && legsBody.childElementCount) return;
    lastPlanJson = rawJson;
    render(data);
  }

  function render(plan) {
    lastPlan = plan;
    titleTextEl.textContent = plan.category_label;
    const tierInfo = TIER_LABEL[plan.tier];
    tierBadgeEl.textContent = tierInfo ? tierInfo.text : "";
    tierBadgeEl.title = tierInfo ? tierInfo.title : "";
    tierBadgeEl.className = `arb-tier-badge ${plan.tier || ""}`;
    legsBody.replaceChildren();

    // Real cash outlay -- the sum of every leg's current stake EXCEPT an SNR
    // (bonus) leg, whose stake is free credit, not money at risk. With no SNR
    // leg this is exactly the old "total stake across every leg", i.e.
    // leg_breakeven_price's "total_stake_all_legs"; with one it's the cost
    // basis every payout is measured against.
    const realOutlay = plan.legs.reduce((sum, leg) => sum + (leg.is_snr ? 0 : currentStake(leg)), 0);
    const bonusStake = plan.legs.reduce((sum, leg) => sum + (leg.is_snr ? currentStake(leg) : 0), 0);
    const anyPlaced = plan.legs.some((leg) => placed[leg.label]);

    for (const leg of plan.legs) {
      buildLegRows(leg, realOutlay, anyPlaced).forEach((row) => legsBody.appendChild(row));
    }

    // Stake/outlay + EV, then exactly one line per leg: what you actually walk
    // away with if that leg's outcome hits, red if that's a loss. This
    // subsumes "guaranteed profit" (just the worst/red one of these) and the
    // rounding/capping prose that used to sit here -- capped/rounded is
    // still flagged per-leg in the table (the "capped" tag, the bracketed
    // exact stake) without repeating it here as a paragraph.
    const stakeLine = document.createElement("div");
    if (plan.bonus_mode) {
      stakeLine.textContent = `Real outlay ${fmtMoney(realOutlay)}  ·  bonus ${fmtMoney(bonusStake)} free`;
    } else {
      stakeLine.textContent = `Stake ${fmtMoney(realOutlay)}`;
    }
    const rows = [stakeLine];

    // find_clean_plan (server-side) searches smaller max_stake caps when the
    // requested one doesn't round to a genuine profit -- one short line, not
    // a paragraph, when that actually kicked in.
    const requestedCap = parseFloat(maxStakeEl.value) || 0;
    if (
      plan.max_stake_used !== null &&
      plan.max_stake_used !== undefined &&
      Math.abs(plan.max_stake_used - requestedCap) > 0.01
    ) {
      const capNote = document.createElement("div");
      capNote.textContent = `Capped at ${fmtMoney(plan.max_stake_used)} (not ${fmtMoney(requestedCap)}) for a clean arb`;
      rows.push(capNote);
    }

    // Recomputed here rather than trusting plan.ev/plan.ev_pct straight from
    // the server: those are only right for the server's own suggested
    // stakes, and go stale the instant a stake override or a placed
    // price/stake changes what each leg would actually pay out.
    const ev = computeEv(plan.legs, realOutlay);
    const evLine = document.createElement("div");
    if (ev === null) {
      evLine.className = "arb-modal-status";
      evLine.textContent = "EV —";
      evLine.title = "Not enough of the board prices this market to judge fair value.";
    } else {
      evLine.textContent = `EV ${fmtSignedMoney(ev)} (${fmtPct(realOutlay > 0 ? ev / realOutlay : null)})`;
      evLine.title =
        "Expected value against fair (devigged) prices -- win probabilities included, not just the worst-case result below.";
    }
    rows.push(evLine);

    const results = plan.legs.map((leg) => effectivePayout(leg) - realOutlay);

    // In bonus mode, lead with the headline: how much free bonus credit this
    // plan converts to guaranteed cash (the worst outcome, i.e. the min of the
    // per-leg results below), and what fraction of the bonus's face value that
    // is -- the number that actually decides whether the conversion's worth it.
    if (plan.bonus_mode && bonusStake > 0) {
      const guaranteed = results.length ? Math.min(...results) : 0;
      const conv = document.createElement("div");
      conv.textContent =
        `Locks ${fmtSignedMoney(guaranteed)} (${fmtPct(guaranteed / bonusStake)} of the $${bonusStake.toFixed(0)} bonus) whichever way it lands`;
      conv.classList.add(guaranteed < 0 ? "arb-edge-neg" : "arb-edge-pos");
      rows.push(conv);
    }

    plan.legs.forEach((leg, i) => {
      const row = document.createElement("div");
      row.textContent = `If ${leg.label} wins: ${fmtSignedMoney(results[i])}`;
      row.classList.add(results[i] < 0 ? "arb-edge-neg" : "arb-edge-pos");
      rows.push(row);
    });
    summaryEl.replaceChildren(...rows);
  }

  // The market was an arb when the window opened but has since moved off
  // (still on the board, just not profitable now -- see the moved_off branch
  // in web/app.py::api_arb_plan). Rather than blanking to a bare message, keep
  // the window live: show each leg's current best usable price, flash whichever
  // one moves, and keep polling (the 5s refresh) so the user sees the moment
  // the edge comes back and the real plan re-renders itself.
  function renderMovedOff(data) {
    lastPlan = null;
    titleTextEl.textContent = data.category_label || "Arb plan";
    tierBadgeEl.textContent = "MOVED OFF";
    tierBadgeEl.title =
      "This market arbed when you opened it, but the prices have moved since -- it doesn't arb right now. Still live: it'll rebuild the instant the edge comes back.";
    tierBadgeEl.className = "arb-tier-badge moved-off";
    statusEl.textContent = `no arb right now · checked ${new Date().toLocaleTimeString()}`;

    legsBody.replaceChildren();
    for (const leg of data.legs) {
      const tr = document.createElement("tr");
      tr.className = "arb-moved-row";
      tr.appendChild(td(leg.bookie_name ? `${leg.label} — ${leg.bookie_name}` : leg.label));

      const priceTd = td(leg.price !== null && leg.price !== undefined ? leg.price.toFixed(3) : "—");
      flashPrice(priceTd, leg.label, leg.price);
      tr.appendChild(priceTd);

      tr.appendChild(td(leg.fair_price !== null && leg.fair_price !== undefined ? leg.fair_price.toFixed(3) : "—"));
      // Edge / Stake / Payout have no meaning with no arb to stake -- leave
      // them blank so the row still lines up under the shared table header.
      tr.appendChild(td(""));
      tr.appendChild(td(""));
      tr.appendChild(td(""));
      tr.appendChild(td(""));
      legsBody.appendChild(tr);
      legsBody.appendChild(buildAllPricesRow(leg));
    }

    const note = document.createElement("div");
    note.className = "arb-moved-note";
    note.textContent = data.error;
    summaryEl.replaceChildren(note);
  }

  // The stake actually riding on this leg right now: the placed stake if
  // confirmed, else any manually-typed override, else the plan's suggested
  // (rounded) stake. For an SNR leg that's the bonus's face value.
  function currentStake(leg) {
    const p = placed[leg.label];
    if (p) return p.stake;
    const override = stakeOverrides[leg.label];
    return override !== undefined ? override : leg.stake;
  }

  // What you'd actually collect if this leg's outcome hits, using its current
  // price and stake (placed / overridden / suggested), NET of this leg's own
  // fee/commission (see netPrice) -- a Betfair or Polymarket leg's raw
  // price*stake overstates what actually lands in the account once its cut
  // is taken out, and every EV/"if X wins" figure built on this needs the
  // real number, not the pre-fee one. An SNR bonus leg pays only the
  // winnings, stake * (price - 1), since the stake isn't returned, and never
  // charges a fee (SNR_BONUS_BOOKIES excludes Betfair/Polymarket).
  function effectivePayout(leg) {
    const price = currentPrice(leg);
    const stake = currentStake(leg);
    if (leg.is_snr) return stake * (price - 1);
    return stake * netPrice(leg, price);
  }

  // Fire-and-forget: records this leg in the persistent bet log (see
  // bet_log.py / /logs) the moment it's marked placed, so a real bet never
  // depends on the user remembering to enter it by hand afterwards. Failure
  // here (offline, server hiccup) shouldn't block "Mark placed" itself --
  // it just means this one leg has to be added on /logs manually.
  function logPlacedBet(leg, entry) {
    if (!current || !lastPlan) return;
    // The exact price every OTHER leg of this arb was sitting at right now --
    // a single leg's own price/stake doesn't capture what made it an arb in
    // the first place (the other bookie(s) it was priced against), and the
    // plan can move on before this leg's row is looked at again.
    const otherLegs = lastPlan.legs
      .filter((l) => l !== leg)
      .map((l) => `${l.bookie_name} ${l.price.toFixed(3)}`)
      .join(", ");
    // This leg's own slice of the plan's EV (see legEv), judged against fair
    // devigged prices -- logged now because `placed` (and so currentPrice/
    // currentStake) already reflects the just-entered fill by the time this
    // fires (see the "Mark placed" click handler below).
    const ev = legEv(lastPlan.legs, leg);
    fetch("/api/bet_log/bets", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        bookie: leg.bookie,
        sport: current.sport,
        match: current.title || "",
        market: lastPlan.category_label || "",
        selection: leg.label,
        price: entry.price,
        stake: entry.stake,
        ev,
        source: "arb_leg",
        align_key: current.alignKey,
        // Record a bonus-funded leg as SNR so the ledger's P/L treats a loss
        // as $0 real (forfeited bonus credit), not a lost cash stake -- see
        // bet_log.py's realized-profit accounting.
        snr_bonus: !!leg.is_snr,
        other_legs: otherLegs,
        // The live board's own key for this match (and, for a prop market,
        // which outcome cluster this leg is) -- lets the server look up
        // kickoff time now and re-locate this exact leg later to fetch its
        // closing price (see web/app.py::_closing_line_worker).
        match_key: current.key,
        arb_market_id: current.arbMarketId,
      }),
    }).catch((err) => console.warn("bet log: failed to record placed leg", err));
  }

  function placedInputs(leg) {
    const wrap = document.createElement("div");
    wrap.className = "arb-placed-inputs";
    const priceInput = document.createElement("input");
    priceInput.type = "number";
    priceInput.step = "0.001";
    priceInput.title = "Actual price you got filled at";
    priceInput.value = placed[leg.label].price;
    const stakeInput = document.createElement("input");
    stakeInput.type = "number";
    stakeInput.step = "1";
    stakeInput.title = "Actual stake you placed";
    stakeInput.value = placed[leg.label].stake;
    const update = () => {
      placed[leg.label] = {
        price: parseFloat(priceInput.value) || 0,
        stake: parseFloat(stakeInput.value) || 0,
      };
      render(lastPlan);
    };
    priceInput.addEventListener("change", update);
    stakeInput.addEventListener("change", update);
    wrap.appendChild(priceInput);
    wrap.appendChild(stakeInput);
    return wrap;
  }

  // The editable "how much do you actually want on this leg" box shown
  // under the server-suggested stake for a not-yet-placed leg. Defaults to
  // the suggested (rounded) stake; typing a different number here recomputes
  // this leg's payout and feeds into the other legs' breakeven hint entirely
  // client-side (leg.price is already known) -- no round trip, and it
  // doesn't touch `placed` until "Mark placed" is actually clicked.
  function stakeOverrideInput(leg, override) {
    const input = document.createElement("input");
    input.type = "number";
    input.step = "1";
    input.className = "arb-stake-override";
    input.title = "Stake you actually intend to put on this leg (still just a plan until you Mark placed)";
    input.value = override !== undefined ? override : leg.stake;
    input.addEventListener("change", () => {
      const value = parseFloat(input.value);
      if (Number.isFinite(value)) {
        stakeOverrides[leg.label] = value;
      } else {
        delete stakeOverrides[leg.label];
      }
      render(lastPlan);
    });
    return input;
  }

  function buildAllPricesRow(leg) {
    const tr = document.createElement("tr");
    tr.className = "arb-allprices-row";
    const cell = document.createElement("td");
    cell.colSpan = 7;
    const wrap = document.createElement("div");
    wrap.className = "arb-chips";
    for (const p of leg.all_prices || []) {
      const chip = document.createElement("span");
      chip.className = "chip arb-price-chip";
      if (p.is_backed) chip.classList.add("backed");
      if (!p.usable) chip.classList.add("unusable");
      chip.textContent = `${p.bookie_name} ${p.display}`;
      if (!p.usable) {
        // Can't stake on a non-usable book, so it isn't a pickable leg --
        // shown for market context only.
        chip.title = "Not one of your usable/bettable books -- shown for context only";
      } else {
        // Click a usable book's chip to back THIS leg on it instead of the
        // server's automatic best-price pick -- toggles: clicking the book
        // it's already on clears the override back to auto (see bookOverrides
        // / fetchPlan's book_override, and arb_plan.plan_from_legs).
        chip.classList.add("pickable");
        chip.title = p.is_backed
          ? `Backed here — click to release back to the best-price pick`
          : `Back ${leg.label} on ${p.bookie_name} instead`;
        chip.addEventListener("click", () => {
          if (bookOverrides[leg.label] === p.bookie) delete bookOverrides[leg.label];
          else bookOverrides[leg.label] = p.bookie;
          // The plan changes shape (a different book backs this leg), so force
          // the next response to render rather than being deduped away.
          lastPlanJson = null;
          fetchPlan();
        });
      }
      wrap.appendChild(chip);
    }
    cell.appendChild(wrap);
    tr.appendChild(cell);
    return tr;
  }

  // The per-leg "SNR" tick: fund this outcome with a stake-not-returned bonus
  // bet on a corporate book. Only one leg holds the bonus at a time, so
  // ticking one re-plans the whole market (server-side, as a bonus
  // conversion) with this leg as the anchor; unticking drops back to the
  // normal arb plan. Only offered on legs a corporate book actually prices
  // (leg.snr_eligible) -- a bonus bet can't sit on Betfair or Polymarket.
  function snrToggle(leg) {
    const label = document.createElement("label");
    label.className = "arb-snr-toggle";
    label.title =
      "Fund this leg with an SNR (stake-not-returned) bonus bet on a corporate book, and size the other legs to lock the profit in cash. Set the bonus's face value in 'Bonus $' up top.";
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = !!leg.is_snr;
    cb.addEventListener("change", () => {
      snrLabel = cb.checked ? leg.label : null;
      // The response changes shape (bonus vs arb), so force the next one to
      // render rather than being deduped away.
      lastPlanJson = null;
      fetchPlan();
    });
    label.appendChild(cb);
    label.appendChild(document.createTextNode(" SNR"));
    return label;
  }

  function buildLegRows(leg, realOutlay, anyPlaced) {
    const tr = document.createElement("tr");
    const isPlaced = !!placed[leg.label];
    if (isPlaced) tr.classList.add("arb-leg-placed");
    if (leg.is_snr) tr.classList.add("arb-leg-snr");

    // Flag this leg red when its stake outstrips real cash on hand at that
    // bookie (see bet_log.bookie_cash_available, threaded through as
    // leg.cash_available). Skipped once placed (the money's already gone in
    // -- funds were checked at the time) and for an SNR leg (its "stake" is
    // free bonus credit, never real cash at risk). `cash_available` null
    // means the bookie has no logged deposit/bet history at all -- unknown,
    // not zero, so it's never flagged.
    const insufficientFunds =
      !isPlaced &&
      !leg.is_snr &&
      leg.cash_available !== null &&
      leg.cash_available !== undefined &&
      currentStake(leg) > leg.cash_available + 0.01;
    if (insufficientFunds) tr.classList.add("arb-leg-insufficient-funds");

    const legTd = td(`${leg.label} — ${leg.bookie_name}`);
    if (leg.is_snr) {
      const tag = document.createElement("span");
      tag.className = "arb-snr-tag";
      tag.textContent = "BONUS";
      tag.title = "Funded by an SNR (stake-not-returned) bonus bet";
      legTd.append(" ", tag);
    }
    tr.appendChild(legTd);

    const priceTd = td(leg.price.toFixed(3));
    if (leg.is_snr) {
      priceTd.title = `SNR bonus — a win pays out as ${leg.net_price.toFixed(3)} (stake not returned)`;
      const eff = document.createElement("div");
      eff.className = "arb-breakeven-note";
      eff.textContent = `wins as ${leg.net_price.toFixed(2)}`;
      priceTd.appendChild(eff);
    } else {
      // Compact, explicit fee/commission drag for a Betfair or Polymarket leg:
      // net effective odds and the $ cost at this leg's current stake (see
      // feeInfo). Every other book charges nothing, so no note.
      const fee = feeInfo(leg, currentStake(leg));
      if (fee) {
        priceTd.title = fee.title;
        const note = document.createElement("div");
        note.className = "arb-fee-note";
        note.textContent = `${fee.note}  (${fmtMoney(fee.dollar)})`;
        priceTd.appendChild(note);
      }
    }
    // Flash this leg's price when it moves on a live refresh (see flashPrice) --
    // the same "so I can see it update" cue the moved-off view uses, here on the
    // live plan. A client-only re-render re-passes the same price, so it won't.
    flashPrice(priceTd, leg.label, leg.price);
    tr.appendChild(priceTd);

    tr.appendChild(td(leg.fair_price !== null ? leg.fair_price.toFixed(3) : "—"));

    const edgeTd = td(fmtPct(leg.edge_vs_fair));
    if (leg.edge_vs_fair !== null) {
      edgeTd.classList.add(leg.edge_vs_fair >= 0 ? "arb-edge-pos" : "arb-edge-neg");
    }
    tr.appendChild(edgeTd);

    const override = stakeOverrides[leg.label];
    const effectiveStake = override !== undefined ? override : leg.stake;

    const stakeTd = document.createElement("td");
    if (isPlaced) {
      stakeTd.appendChild(placedInputs(leg));
    } else if (leg.is_snr) {
      // The bonus leg's stake is its fixed face value (edited via 'Bonus $'
      // up top), not something to split or override down here.
      const stakeDiv = document.createElement("div");
      stakeDiv.textContent = fmtMoney(leg.stake);
      stakeTd.appendChild(stakeDiv);
      const note = document.createElement("div");
      note.className = "arb-breakeven-note";
      note.textContent = "bonus (set above)";
      stakeTd.appendChild(note);
    } else {
      const stakeDiv = document.createElement("div");
      stakeDiv.textContent = fmtMoneyWithExact(leg.stake, leg.stake_exact);
      if (leg.capped) stakeDiv.title = "Hit the max $/leg cap";
      if (leg.liquidity_capped) stakeDiv.title = `Only ~$${(leg.available_size || 0).toFixed(0)} available on ${leg.bookie_name} at this price`;
      stakeTd.appendChild(stakeDiv);
      stakeTd.appendChild(stakeOverrideInput(leg, override));
      if (leg.capped) {
        const capNote = document.createElement("div");
        capNote.className = "arb-breakeven-note";
        capNote.textContent = "capped";
        stakeTd.appendChild(capNote);
      }
      if (leg.liquidity_capped) {
        // Server-side cap (see arb_plan.plan_from_legs' sizes_per_leg) --
        // currently only Betfair reports a known top-of-book size cheaply
        // enough to apply on every plan fetch; Polymarket's equivalent (see
        // autoCappedLegs below) shows up as a plain stake override instead,
        // since it needs a live order-book fetch this row already makes for
        // display.
        const liqCapNote = document.createElement("div");
        liqCapNote.className = "arb-breakeven-note";
        liqCapNote.textContent = `liquidity-capped (~$${(leg.available_size || 0).toFixed(0)} available)`;
        stakeTd.appendChild(liqCapNote);
      }
      if (insufficientFunds) {
        const shortNote = document.createElement("div");
        shortNote.className = "arb-breakeven-note";
        shortNote.textContent = `only $${leg.cash_available.toFixed(0)} available on ${leg.bookie_name} -- short $${(currentStake(leg) - leg.cash_available).toFixed(0)}`;
        stakeTd.appendChild(shortNote);
      }
      if (anyPlaced && effectiveStake > 0) {
        const breakeven = breakevenPrice(realOutlay, effectiveStake, leg);
        const note = document.createElement("div");
        note.className = "arb-breakeven-note";
        note.textContent = `take ≥ ${breakeven.toFixed(3)} to stay in profit`;
        stakeTd.appendChild(note);
      }
    }
    tr.appendChild(stakeTd);

    if (isPlaced || override !== undefined) {
      tr.appendChild(td(fmtMoney(effectivePayout(leg))));
    } else {
      tr.appendChild(td(fmtMoneyWithExact(leg.payout, leg.payout_exact)));
    }

    const actionTd = document.createElement("td");
    if (leg.snr_eligible && !isPlaced) actionTd.appendChild(snrToggle(leg));
    const btn = document.createElement("button");
    btn.type = "button";
    btn.textContent = isPlaced ? "Unmark" : "Mark placed";
    btn.addEventListener("click", () => {
      if (isPlaced) {
        delete placed[leg.label];
      } else {
        // Carries over whatever the user already typed into the Stake
        // override field, so ticking "Mark placed" doesn't throw away an
        // edit they just made.
        placed[leg.label] = { price: leg.price, stake: effectiveStake };
        delete stakeOverrides[leg.label];
        logPlacedBet(leg, placed[leg.label]);
      }
      render(lastPlan);
    });
    actionTd.appendChild(btn);
    tr.appendChild(actionTd);

    const rows = [tr, buildAllPricesRow(leg)];
    if (leg.is_polymarket) {
      const liqTr = document.createElement("tr");
      liqTr.className = "arb-liquidity-row";
      const liqTd = document.createElement("td");
      liqTd.colSpan = 7;
      liqTd.textContent = "Checking Polymarket order book…";
      liqTr.appendChild(liqTd);
      rows.push(liqTr);
      loadLiquidity(leg, liqTd);
    }
    return rows;
  }

  // One `/api/book` call per (event, condition) shared across every render
  // for up to BOOK_TTL_MS, so the 5s auto-refresh and any burst of client
  // re-renders don't each refire the same slow Polymarket order-book fetch
  // (the main thing that made this window feel laggy). A rejected fetch is
  // evicted immediately so a transient failure retries on the next render
  // rather than showing a stale error for the whole window.
  const BOOK_TTL_MS = 8000;
  function fetchBook(eventId, conditionId) {
    const cacheKey = `${eventId}|${conditionId || ""}`;
    const hit = liquidityCache[cacheKey];
    if (hit && Date.now() - hit.ts < BOOK_TTL_MS) return hit.promise;
    const params = new URLSearchParams({ event_id: eventId, condition_id: conditionId || "" });
    const promise = fetch(`/api/book?${params}`).then((r) => r.json());
    promise.catch(() => {
      if (liquidityCache[cacheKey] && liquidityCache[cacheKey].promise === promise) {
        delete liquidityCache[cacheKey];
      }
    });
    liquidityCache[cacheKey] = { ts: Date.now(), promise };
    return promise;
  }

  async function loadLiquidity(leg, liqTd) {
    const ctx = current; // freeze -- this can resolve after the modal moved to a different match
    if (!ctx || !ctx.polyEventId) {
      liqTd.textContent = "";
      return;
    }
    if (!leg.token_id) {
      // No hand-verified per-outcome book ref for this leg (true for the
      // moneyline -- see web/app.py::api_arb_plan). Guessing which of
      // Polymarket's two outcome indices is this side risks reporting the
      // WRONG side's book as if it were this one's, so this links to the
      // order book instead of asserting bid/offer/depth numbers.
      liqTd.replaceChildren();
      const link = document.createElement("a");
      link.href = "#";
      link.textContent = "Check Polymarket order book →";
      link.addEventListener("click", (e) => {
        e.preventDefault();
        const params = new URLSearchParams({ event_id: ctx.polyEventId, title: ctx.title || "" });
        window.open(`/book?${params}`, "_blank", "noopener");
      });
      liqTd.appendChild(link);
      return;
    }
    try {
      const data = await fetchBook(ctx.polyEventId, leg.condition_id);
      if (current !== ctx) return; // stale response for a since-closed/reopened modal
      if (data.error) {
        liqTd.textContent = `order book: ${data.error}`;
        return;
      }
      const idx = (data.active.token_ids || []).indexOf(leg.token_id);
      if (idx === -1) {
        liqTd.textContent = "order book: outcome not found";
        return;
      }
      const book = data.books[idx] || {};
      const bids = book.bids || [];
      const asks = book.asks || []; // best-price-first (ascending probability -- see polymarket_orderbook.fetch_book)

      liqTd.replaceChildren();

      const quote = document.createElement("div");
      quote.className = "arb-book-quote";
      quote.textContent = `Bid ${fmtOddsFromProb(bids[0] && bids[0][0])}   ·   Offer ${fmtOddsFromProb(asks[0] && asks[0][0])}`;
      liqTd.appendChild(quote);

      if (asks.length) {
        const depthTable = document.createElement("table");
        depthTable.className = "arb-depth-table";
        let cum = 0;
        for (const [price, size] of asks.slice(0, 5)) {
          const notional = price * size;
          cum += notional;
          const row = document.createElement("tr");
          const priceCell = document.createElement("td");
          priceCell.textContent = fmtOddsFromProb(price);
          const sizeCell = document.createElement("td");
          sizeCell.textContent = `$${notional.toFixed(0)}`;
          const cumCell = document.createElement("td");
          cumCell.textContent = `$${cum.toFixed(0)} cum`;
          row.append(priceCell, sizeCell, cumCell);
          depthTable.appendChild(row);
        }
        liqTd.appendChild(depthTable);
      }

      // Cumulative USDC notional fillable at a probability price no worse
      // than this leg's decimal price implies (1/price) -- how much of the
      // suggested stake can actually be filled without moving past it.
      const targetProb = 1 / leg.price;
      let filled = 0;
      for (const [price, size] of asks) {
        if (price > targetProb + 1e-9) break;
        filled += price * size;
      }

      // The suggested stake assumes this leg's own quoted price is fully
      // takeable -- Polymarket's headline price/spread carries no size, so
      // there's no way to know that until this live book comes back. Betfair's
      // equivalent cap (see leg.liquidity_capped) applies server-side on
      // every plan fetch because its size is already sitting in the same
      // cached price snapshot; Polymarket's isn't, so it's auto-capped here,
      // once per leg per plan (autoCappedLegs), the first time the live book
      // shows it's short -- same "don't suggest more than the market will
      // actually fill" fix, just applied off this row's own fetch instead of
      // a new one on every /api/arb_plan poll. Never overrides a stake the
      // user has already typed themselves.
      if (
        filled + 1e-9 < leg.stake &&
        !autoCappedLegs.has(leg.label) &&
        stakeOverrides[leg.label] === undefined
      ) {
        autoCappedLegs.add(leg.label);
        stakeOverrides[leg.label] = Math.max(0, Math.floor(filled));
        render(lastPlan);
        return;
      }

      const note = document.createElement("div");
      note.className = "arb-liquidity-note";
      if (filled >= leg.stake) {
        note.textContent = `covers the suggested $${leg.stake.toFixed(0)} stake at this price or better`;
      } else if (autoCappedLegs.has(leg.label)) {
        note.textContent =
          `only ~$${filled.toFixed(0)} fillable at this price -- stake auto-capped to ~$${filled.toFixed(0)} ` +
          `(server suggested $${leg.stake.toFixed(0)}); rest it as a limit order, or accept a worse price`;
      } else {
        const short = leg.stake - filled;
        note.textContent =
          `only ~$${filled.toFixed(0)} of the suggested $${leg.stake.toFixed(0)} fillable at this price -- ` +
          `~$${short.toFixed(0)} short (rest it as a limit order, or accept a worse price)`;
      }
      liqTd.appendChild(note);
    } catch (err) {
      liqTd.textContent = `order book check failed: ${err}`;
    }
  }

  return openArbPlan;
})();

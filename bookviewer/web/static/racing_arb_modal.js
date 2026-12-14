// Racing back/lay staking plan: the double-click "arb window" for a race's
// per-runner back-bookie / lay-Betfair arb, the racing twin of arb_modal.js and
// built to give the SAME capabilities the sports window has, adapted to a
// two-leg hedge (back a runner at a corporate book, lay the same runner on the
// Betfair exchange) rather than the N-leg dutch:
//
//   * a normal cash hedge -- pick a back stake B, lay L = B*back/(lay - c) to
//     lock a guaranteed B*edge whichever way the race runs (c = Betfair's
//     per-state commission on the lay's winnings);
//   * an SNR (stake-not-returned) BONUS CONVERSION -- fund the back leg with a
//     bonus bet (only the corporate back leg can hold one; the Betfair lay never
//     can) and lay it off to bank guaranteed cash. With a bonus face value F the
//     lay is L = F*(back-1)/(lay - c) and the conversion is F*(back-1)*(1-c)/
//     (lay - c) whichever way it lands -- the racing analog of the sports
//     window's bonus mode;
//   * the two balance checks -- the back stake vs the cash on that corporate
//     book, and the Betfair LAY LIABILITY (layStake*(lay-1)) vs the Betfair
//     balance, since a lay ties up its liability, not its stake, and that's what
//     the exchange account must cover (a bonus-funded back is free credit, so it
//     is never cash-checked, same rule as the sports window's SNR leg).
//
// Two entry points open it: an Arb cell (cash hedge by default -- the arb is
// the point), and the sheet's BONUS column, which opens it already in SNR mode
// on the book you picked from that menu, with the face value of the bonus that
// book is actually holding prefilled from the bet log. The bonus menu offers
// EVERY runner with a Betfair lay, not just the arbing ones, because a bonus
// converts best on a long-priced runner that rarely arbs -- see
// racing.runner_bonus_options.
//
// All arithmetic, so it recomputes live on every keystroke with no round trip.
"use strict";

window.openRacingArb = (function () {
  const LS_BACK = "racing_back_stake";
  const LS_ROUND = "racing_round_to_5";
  const LS_BONUS = "arb_bonus_amount"; // shared with the sports window

  const TIER_LABEL = {
    green: { text: "GREEN", title: "Back/lay arb that still clears Betfair's commission -- a real edge." },
    yellow: { text: "YELLOW", title: "Positive before commission, but Betfair's cut leaves only a razor-thin/breakeven edge." },
    bonus: { text: "BONUS", title: "Converting an SNR (stake-not-returned) bonus bet to cash: the back leg is free bonus credit, the Betfair lay is real money sized to lock the same profit whichever way it lands." },
  };

  let backdrop = null;
  let dialog = null;
  let titleEl = null;
  let tierBadgeEl = null;
  let statusEl = null;
  let backStakeEl = null;
  let snrEl = null;
  let bonusEl = null;
  let round5El = null;
  let legsBody = null;
  let summaryEl = null;
  let current = null; // the opts of the arb currently shown

  function td(text, cls) {
    const el = document.createElement("td");
    if (text !== undefined && text !== null) el.textContent = text;
    if (cls) el.className = cls;
    return el;
  }

  function fmtMoney(v) {
    return `$${v.toFixed(2)}`;
  }
  function fmtSignedMoney(v) {
    return `${v < 0 ? "-" : "+"}$${Math.abs(v).toFixed(2)}`;
  }
  // Decimal odds with implied percentage in brackets -- mirrors
  // props.format_price_number, the same way every price reads on the sheets.
  function fmtOdds(v) {
    return `${v.toFixed(2)} (${(100 / v).toFixed(1)}%)`;
  }

  function ensureModal() {
    if (backdrop) return;
    backdrop = document.createElement("div");
    backdrop.className = "arb-modal-backdrop";
    backdrop.hidden = true;
    backdrop.addEventListener("click", (e) => {
      if (e.target === backdrop) close();
    });

    dialog = document.createElement("div");
    dialog.className = "arb-modal";
    backdrop.appendChild(dialog);

    const head = document.createElement("div");
    head.className = "arb-modal-head";
    titleEl = document.createElement("span");
    titleEl.className = "arb-modal-title";
    tierBadgeEl = document.createElement("span");
    tierBadgeEl.className = "arb-tier-badge";
    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "arb-modal-close";
    closeBtn.textContent = "×";
    closeBtn.addEventListener("click", close);
    head.appendChild(titleEl);
    head.appendChild(tierBadgeEl);
    head.appendChild(closeBtn);
    dialog.appendChild(head);

    const settings = document.createElement("div");
    settings.className = "arb-modal-settings";

    const backLabel = document.createElement("label");
    backLabel.title = "How much you'll back the runner for at the corporate book (ignored in SNR mode -- the bonus's face value is used instead)";
    backLabel.appendChild(document.createTextNode("Back stake $"));
    backStakeEl = document.createElement("input");
    backStakeEl.type = "number";
    backStakeEl.min = "0";
    backStakeEl.step = "10";
    backLabel.appendChild(backStakeEl);

    const snrLabel = document.createElement("label");
    snrLabel.title = "Fund the BACK leg with an SNR (stake-not-returned) bonus bet on the corporate book, and size the Betfair lay to lock the conversion in cash. The Betfair lay is always real money.";
    snrEl = document.createElement("input");
    snrEl.type = "checkbox";
    snrLabel.appendChild(snrEl);
    snrLabel.appendChild(document.createTextNode(" Back with SNR bonus"));

    const bonusLabel = document.createElement("label");
    bonusLabel.title = "Face value of the SNR bonus bet to convert -- used only when 'Back with SNR bonus' is ticked";
    bonusLabel.appendChild(document.createTextNode("Bonus $"));
    bonusEl = document.createElement("input");
    bonusEl.type = "number";
    bonusEl.min = "0";
    bonusEl.step = "5";
    bonusLabel.appendChild(bonusEl);

    const roundLabel = document.createElement("label");
    round5El = document.createElement("input");
    round5El.type = "checkbox";
    roundLabel.appendChild(round5El);
    roundLabel.appendChild(document.createTextNode(" Round back stake to $5"));

    statusEl = document.createElement("span");
    statusEl.className = "arb-modal-status";

    settings.appendChild(backLabel);
    settings.appendChild(snrLabel);
    settings.appendChild(bonusLabel);
    settings.appendChild(roundLabel);
    settings.appendChild(statusEl);
    dialog.appendChild(settings);

    const wrap = document.createElement("div");
    wrap.className = "arb-legs-wrap";
    const table = document.createElement("table");
    table.className = "arb-legs-table";
    const thead = document.createElement("thead");
    const hr = document.createElement("tr");
    ["Leg", "Price", "Stake", "Returns / liability"].forEach((h) => {
      const th = document.createElement("th");
      th.textContent = h;
      hr.appendChild(th);
    });
    thead.appendChild(hr);
    table.appendChild(thead);
    legsBody = document.createElement("tbody");
    table.appendChild(legsBody);
    wrap.appendChild(table);
    dialog.appendChild(wrap);

    summaryEl = document.createElement("div");
    summaryEl.className = "arb-modal-summary";
    dialog.appendChild(summaryEl);

    document.body.appendChild(backdrop);

    backStakeEl.value = localStorage.getItem(LS_BACK) || "100";
    round5El.checked = localStorage.getItem(LS_ROUND) === "1";
    bonusEl.value = localStorage.getItem(LS_BONUS) || "50";
    backStakeEl.addEventListener("input", () => {
      localStorage.setItem(LS_BACK, backStakeEl.value);
      render();
    });
    bonusEl.addEventListener("input", () => {
      localStorage.setItem(LS_BONUS, bonusEl.value);
      render();
    });
    snrEl.addEventListener("change", render);
    round5El.addEventListener("change", () => {
      localStorage.setItem(LS_ROUND, round5El.checked ? "1" : "0");
      render();
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && backdrop && !backdrop.hidden) close();
    });
  }

  function close() {
    if (backdrop) backdrop.hidden = true;
    current = null;
  }

  function render() {
    if (!current) return;
    const { back, lay, commission, backBookie, runner, market, cashBack, cashLay } = current;
    const c = commission;
    const snr = snrEl.checked;

    // The back leg's face amount: the bonus in SNR mode, else the cash stake.
    let backAmount = snr ? parseFloat(bonusEl.value) || 0 : parseFloat(backStakeEl.value) || 0;
    if (!snr && round5El.checked) backAmount = Math.round(backAmount / 5) * 5;

    // The back leg's "winnings if it lands": a normal back returns stake*odds
    // (profit stake*(odds-1)); an SNR bonus returns only the winnings
    // stake*(odds-1) (stake not returned). The lay is sized to hedge those
    // winnings either way.
    //   normal:  L = B*back/(lay-c)          (hedges the full return B*back)
    //   SNR:     L = F*(back-1)/(lay-c)       (hedges just the winnings F*(back-1))
    const denom = lay - c;
    // Winnings if the back lands (same both ways -- profit over stake). What the
    // lay hedges differs: a cash back needs its full return (B*back) covered, an
    // SNR back only its winnings (F*(back-1)), since the SNR stake isn't returned.
    const backWinnings = backAmount * (back - 1);
    const layTarget = snr ? backWinnings : backAmount * back;
    const layStake = denom > 0 ? Math.round((layTarget / denom) * 100) / 100 : 0;
    const liability = layStake * (lay - 1);
    // Net profit each way. In SNR mode a loss forfeits only free bonus credit
    // (no real cash out on the back), so the "lose" side is just the lay win.
    const profitIfWin = backWinnings - liability;
    const profitIfLose = snr ? layStake * (1 - c) : layStake * (1 - c) - backAmount;
    const guaranteed = Math.min(profitIfWin, profitIfLose);
    // Conversion basis: fraction of the bonus's face value banked as cash.
    const retention = snr && backAmount > 0 ? guaranteed / backAmount : 0;

    // Balance checks. A bonus-funded back is free credit -> never cash-checked
    // (same as the sports window's SNR leg). The lay check is against LIABILITY,
    // the money Betfair ties up, not the lay stake. undefined balance = unknown.
    const backShort = !snr && cashBack !== null && cashBack !== undefined && backAmount > cashBack + 0.01;
    const layShort = cashLay !== null && cashLay !== undefined && liability > cashLay + 0.01;
    // Largest back the Betfair balance supports: liability = backAmt*mult/denom
    // where mult = (snr ? (back-1) : back)*(lay-1); invert for the hint.
    const mult = (snr ? back - 1 : back) * (lay - 1);
    const maxBackByLay = mult > 0 && denom > 0 ? (cashLay * denom) / mult : 0;

    const isPlace = /place/i.test(market || "");
    const hitWord = isPlace ? "places" : "wins";
    const missWord = isPlace ? "doesn't place" : "doesn't win";

    legsBody.replaceChildren();

    // -- back leg row --
    const backRow = document.createElement("tr");
    if (snr) backRow.classList.add("arb-leg-snr");
    if (backShort) backRow.classList.add("arb-leg-insufficient-funds");
    const backLegTd = td(`Back ${runner} — ${backBookie}`);
    if (snr) {
      const tag = document.createElement("span");
      tag.className = "arb-snr-tag";
      tag.textContent = "BONUS";
      tag.title = "Funded by an SNR (stake-not-returned) bonus bet -- free credit, not cash at risk";
      backLegTd.append(" ", tag);
    }
    backRow.appendChild(backLegTd);
    const backPriceTd = td(fmtOdds(back));
    if (snr) {
      const note = document.createElement("div");
      note.className = "arb-breakeven-note";
      note.textContent = `wins as ${(back - 1).toFixed(2)} (stake not returned)`;
      backPriceTd.appendChild(note);
    }
    backRow.appendChild(backPriceTd);
    const backStakeTd = td(fmtMoney(backAmount));
    if (snr) {
      const note = document.createElement("div");
      note.className = "arb-breakeven-note";
      note.textContent = "bonus (free credit)";
      backStakeTd.appendChild(note);
    } else if (backShort) {
      const note = document.createElement("div");
      note.className = "arb-breakeven-note";
      note.textContent = `only ${fmtMoney(cashBack)} on ${backBookie} — short ${fmtMoney(backAmount - cashBack)}`;
      backStakeTd.appendChild(note);
    }
    backRow.appendChild(backStakeTd);
    backRow.appendChild(td(snr ? `wins ${fmtMoney(backWinnings)}` : `returns ${fmtMoney(backAmount * back)}`));
    legsBody.appendChild(backRow);

    // -- lay leg row --
    const layRow = document.createElement("tr");
    if (layShort) layRow.classList.add("arb-leg-insufficient-funds");
    layRow.appendChild(td(`Lay ${runner} — Betfair`));
    const layPriceTd = td(fmtOdds(lay));
    const fee = document.createElement("div");
    fee.className = "arb-fee-note";
    fee.textContent = `−${(c * 100).toFixed(0)}% comm on winnings`;
    layPriceTd.appendChild(fee);
    layRow.appendChild(layPriceTd);
    layRow.appendChild(td(fmtMoney(layStake)));
    const layReturnsTd = td(`liability ${fmtMoney(liability)}`);
    if (layShort) {
      const note = document.createElement("div");
      note.className = "arb-breakeven-note";
      note.textContent =
        `needs ${fmtMoney(liability)} in Betfair — only ${fmtMoney(cashLay)} ` +
        `(covers a back of ~${fmtMoney(Math.max(0, maxBackByLay))})`;
      layReturnsTd.appendChild(note);
    }
    layRow.appendChild(layReturnsTd);
    legsBody.appendChild(layRow);

    // -- summary --
    const rows = [];
    const outlay = document.createElement("div");
    outlay.textContent = snr
      ? `Bonus ${fmtMoney(backAmount)} free · lay ${fmtMoney(layStake)} (liability ${fmtMoney(liability)})`
      : `Back ${fmtMoney(backAmount)} · lay ${fmtMoney(layStake)} (liability ${fmtMoney(liability)})`;
    rows.push(outlay);

    // In SNR mode, lead with the headline conversion figure -- the guaranteed
    // cash and what fraction of the bonus's face value that is (the number that
    // decides whether the conversion's worth it), same as the sports window.
    if (snr && backAmount > 0) {
      const conv = document.createElement("div");
      conv.textContent = `Locks ${fmtSignedMoney(guaranteed)} (${(retention * 100).toFixed(1)}% of the $${backAmount.toFixed(0)} bonus) whichever way it lands`;
      conv.classList.add(guaranteed < 0 ? "arb-edge-neg" : "arb-edge-pos");
      rows.push(conv);
    }

    const win = document.createElement("div");
    win.textContent = `If ${runner} ${hitWord}: ${fmtSignedMoney(profitIfWin)}`;
    win.classList.add(profitIfWin < 0 ? "arb-edge-neg" : "arb-edge-pos");
    rows.push(win);

    const lose = document.createElement("div");
    lose.textContent = `If ${runner} ${missWord}: ${fmtSignedMoney(profitIfLose)}`;
    lose.classList.add(profitIfLose < 0 ? "arb-edge-neg" : "arb-edge-pos");
    rows.push(lose);

    if (!snr) {
      const g = document.createElement("div");
      g.textContent = `Guaranteed ${fmtSignedMoney(guaranteed)} (${backAmount > 0 ? ((guaranteed / backAmount) * 100).toFixed(1) : "0.0"}% of back stake)`;
      g.classList.add(guaranteed < 0 ? "arb-edge-neg" : "arb-edge-pos");
      rows.push(g);
    }

    if (backShort) {
      const w = document.createElement("div");
      w.className = "arb-breakeven-note";
      w.textContent = `⚠ Back stake ${fmtMoney(backAmount)} exceeds your ${backBookie} balance ${fmtMoney(cashBack)}.`;
      rows.push(w);
    }
    if (layShort) {
      const w = document.createElement("div");
      w.className = "arb-breakeven-note";
      w.textContent =
        `⚠ Lay liability ${fmtMoney(liability)} exceeds your Betfair balance ${fmtMoney(cashLay)} — ` +
        `back at most ~${fmtMoney(Math.max(0, maxBackByLay))} to stay within it.`;
      rows.push(w);
    }

    summaryEl.replaceChildren(...rows);

    // Right-aligned status: the live edge, or the bonus retention in SNR mode.
    if (snr) {
      statusEl.textContent = backAmount > 0 ? `converts ${(retention * 100).toFixed(1)}%` : "";
    } else {
      statusEl.textContent = backAmount > 0 ? `edge ${((guaranteed / backAmount) * 100).toFixed(1)}%` : "";
    }

    // Reflect SNR mode in the tier badge (a bonus conversion, not the raw arb).
    if (snr) {
      const info = TIER_LABEL.bonus;
      tierBadgeEl.textContent = info.text;
      tierBadgeEl.title = info.title;
      tierBadgeEl.className = "arb-tier-badge bonus";
    } else {
      const info = TIER_LABEL[current.tier];
      tierBadgeEl.textContent = info ? info.text : "";
      tierBadgeEl.title = info ? info.title : "";
      tierBadgeEl.className = `arb-tier-badge ${current.tier || ""}`;
    }
  }

  function open(opts) {
    ensureModal();
    current = { ...opts };
    // Opened from the Bonus column (opts.snr) -> start in SNR mode with that
    // book's price as the back leg, since converting the bonus IS the reason
    // that entry point exists. Opened from an Arb cell -> respect whatever mode
    // the window was last left in, as before. Unticking still works either way.
    if (opts.snr !== undefined) snrEl.checked = !!opts.snr;
    // The face value of the bonus that book is actually holding (from the bet
    // log), when the caller knows it -- otherwise keep the remembered figure.
    if (opts.bonusAmount != null) {
      bonusEl.value = String(opts.bonusAmount);
      localStorage.setItem(LS_BONUS, bonusEl.value);
    }
    titleEl.textContent = `${opts.market}: ${opts.runner}`;
    backdrop.hidden = false;
    render();
  }

  return open;
})();

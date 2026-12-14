// Small pieces shared by the racing sheets (live race, history race, horse).
"use strict";

(function () {
  // A runner's name as a link to its horse page (form + recorded races +
  // price movement). Built with textContent -- names are feed data.
  window.horseLink = function (raceKey, number, name) {
    const a = document.createElement("a");
    a.className = "horse-link";
    a.href = "/racing/horse?key=" + encodeURIComponent(raceKey) + "&n=" + encodeURIComponent(number);
    a.textContent = name;
    a.title = "Form, past races and price history for " + name;
    return a;
  };

  // Tote columns: one per (book, tote product) on offer -- every tote that
  // exists. `cols` is racing_render's tote_cols [{id, bookie, product}]. The
  // header names the product with the book underneath; display-only (a tote is
  // an approximate dividend, settled at the declared dividend -- never arbed).
  const TOTE_TIP =
    "Tote: the pool's approximate dividend now -- settles at the declared dividend " +
    "after the race, so it can't be locked or arbed. Best tote on the row is bold.";

  window.toteHeads = function (cols) {
    return cols.map((c) => {
      const th = document.createElement("th");
      th.className = "tote-head";
      th.title = c.bookie + " — " + c.product + ". " + TOTE_TIP;
      th.appendChild(document.createTextNode(c.product));
      th.appendChild(document.createElement("br"));
      const small = document.createElement("small");
      small.textContent = c.bookie;
      th.appendChild(small);
      return th;
    });
  };

  // One row's tote cells, in `cols` order. `totes` is {prices: {id: price}, best: [ids]}.
  window.toteCells = function (totes, cols, fmt) {
    const prices = (totes && totes.prices) || {};
    return cols.map((c) => {
      const td = document.createElement("td");
      td.className = "tote-cell";
      const v = prices[c.id];
      if (v != null) {
        td.textContent = fmt(v);
        td.title = c.bookie + " " + c.product + ": " + Number(v).toFixed(2);
        if ((totes.best || []).includes(c.id)) td.classList.add("tote-best");
      }
      return td;
    });
  };
})();

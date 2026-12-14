// Horse page: one runner's identity and form (career splits + past starts from
// the tote's form service), every race of its the history recorded (finish,
// closing prices, arbs), and its price movement in the race it was opened from.
"use strict";

const key = window.RACE_KEY || "";
const number = window.RUNNER_NUMBER;
const titleEl = document.getElementById("horse-title");
const subEl = document.getElementById("horse-sub");
const factsEl = document.getElementById("facts");
const commentEl = document.getElementById("comment");
const chartRoot = document.getElementById("chart-root");
const summaryEl = document.getElementById("summary");
const startsEl = document.getElementById("starts");
const recordedEl = document.getElementById("recorded");
const statusEl = document.getElementById("statusbar");
let data = null;

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}
function price(v) {
  return v == null ? "" : Number(v).toFixed(2);
}
function fill(table, headers, rows) {
  table.replaceChildren();
  const hr = el("tr");
  for (const h of headers) hr.appendChild(el("th", null, h));
  table.appendChild(hr);
  for (const r of rows) table.appendChild(r);
}
function row(cells, cls) {
  const tr = el("tr", cls || null);
  for (const c of cells) {
    if (c instanceof Node) {
      const td = el("td");
      td.appendChild(c);
      tr.appendChild(td);
    } else if (c && typeof c === "object") {
      tr.appendChild(el("td", c.cls || null, c.text == null ? "" : c.text));
    } else {
      tr.appendChild(el("td", null, c == null ? "" : String(c)));
    }
  }
  return tr;
}
function fact(label, value) {
  if (value == null || value === "") return;
  const s = el("span");
  s.appendChild(el("b", null, label + " "));
  s.appendChild(document.createTextNode(String(value)));
  factsEl.appendChild(s);
}

function renderForm(f) {
  factsEl.replaceChildren();
  summaryEl.replaceChildren();
  if (!f) {
    commentEl.textContent = "";
    summaryEl.appendChild(el("div", "muted", "No form available for this runner (TAB serves form only for races it's pricing)."));
    startsEl.replaceChildren();
    return;
  }
  const who = [f.age != null ? f.age + "yo" : null, f.colour, f.sex].filter(Boolean).join(" ");
  fact("", who);
  if (f.sire || f.dam) fact("By", (f.sire || "?") + " out of " + (f.dam || "?"));
  fact("Trainer", f.trainer ? f.trainer + (f.trainer_location ? " (" + f.trainer_location + ")" : "") : null);
  fact("Rider", f.rider);
  fact("Prize money", f.prize_money);
  fact("Days since last run", f.days_since_last_run);
  if (f.last_starts) {
    const s = el("span");
    s.appendChild(el("b", null, "Last starts "));
    s.appendChild(el("span", "form-string", f.last_starts));
    s.title = "Oldest → newest. x = spell, 0 = finished 10th or worse";
    factsEl.appendChild(s);
  }
  commentEl.textContent = f.comment || "";

  if (f.summary.length) {
    const t = el("table", "compact");
    fill(
      t,
      ["", "Starts", "Wins", "Places", "Win %"],
      f.summary.map((x) =>
        row([x.label, x.starts, x.wins, x.places, { text: x.starts ? Math.round((100 * x.wins) / x.starts) + "%" : "", cls: "num" }])
      )
    );
    summaryEl.appendChild(t);
  }

  fill(
    startsEl,
    ["Date", "Track", "Race", "Finish", "Margin", "Dist", "Class", "Track cond.", "SP", "Rider", "Wt", "In run", "Time", "Winner / 2nd", ""],
    f.starts.map((s) => {
      let replay = "";
      if (s.replay_url) {
        replay = el("a", null, "replay");
        replay.href = s.replay_url;
        replay.target = "_blank";
        replay.rel = "noopener";
      }
      const fin = s.finish + (s.starters ? "/" + s.starters : "");
      return row(
        [
          s.date,
          s.venue,
          s.race_number != null ? "R" + s.race_number : "",
          { text: fin, cls: s.finish === "1" ? "best" : null },
          s.margin,
          s.distance != null ? s.distance + "m" : "",
          s.race_class,
          s.track_condition,
          { text: price(s.odds), cls: "num" },
          s.rider,
          s.weight,
          s.position_in_run,
          s.time,
          s.winner_or_second,
          replay,
        ]
      );
    })
  );
  if (!f.starts.length) startsEl.appendChild(row([{ text: "No previous starts listed.", cls: "muted" }]));
}

function renderRecorded(list) {
  fill(
    recordedEl,
    ["Date", "Jump", "Race", "No.", "Finish", "Best fixed", "Best tote (closing)", "Tote paid win", "Tote paid place", "BSP win", "BSP place", "Betfair lay", "Arbs", ""],
    list.map((r) => {
      const link = el("a", "horse-link", r.is_this_race ? "this race" : "open");
      link.href = "/racing/history/race?key=" + encodeURIComponent(r.key);
      const arbs = r.arbs.map((a) => a.market + " " + a.back_book + " " + a.best_edge_text).join(", ");
      let finish = r.scratched ? "SCR" : r.finish ? String(r.finish) : r.result_status ? "unplaced" : "—";
      if (r.result_status === "interim" && r.finish) finish += " (interim)";
      return row(
        [
          r.day,
          r.time,
          r.race,
          r.number,
          { text: finish, cls: r.finish === 1 ? "best" : null },
          { text: price(r.best_fixed), cls: "num" },
          { text: price(r.best_tote), cls: "num" },
          { text: r.tote_paid_win == null ? "" : r.tote_paid_win ? price(r.tote_paid_win) : "–", cls: "num" },
          { text: r.tote_paid_place == null ? "" : r.tote_paid_place ? price(r.tote_paid_place) : "–", cls: "num" },
          { text: price(r.bsp_win), cls: "num" },
          { text: price(r.bsp_place), cls: "num" },
          { text: price(r.betfair_lay), cls: "num" },
          { text: arbs, cls: r.arbs.length ? r.arbs[0].tier : null },
          link,
        ],
        r.is_this_race ? "this-race" : null
      );
    })
  );
  if (!list.length) recordedEl.appendChild(row([{ text: "Nothing recorded yet.", cls: "muted" }]));
}

// The chart opens on this horse; the runner picker swaps in another of the
// race's field, whose ticks come from the race-history payload (fetched once
// per load, so the 30s refresh keeps it current).
let chartNumber = number;
let raceTicks = null;

async function renderChart() {
  let ticks = data.ticks;
  let label = "#" + data.number + " " + data.name;
  if (chartNumber !== data.number) {
    if (!raceTicks) {
      try {
        raceTicks = (await (await fetch("/api/racing/history/race?key=" + encodeURIComponent(key))).json()).ticks || {};
      } catch (_) {
        raceTicks = null;
      }
    }
    const r = (data.runners || []).find((x) => x.number === chartNumber);
    if (raceTicks && r) {
      ticks = {};
      for (const [m, byN] of Object.entries(raceTicks)) ticks[m] = byN[chartNumber] || {};
      label = "#" + r.number + " " + r.name;
    } else {
      chartNumber = data.number;
    }
  }
  window.drawPriceChart(chartRoot, {
    ticks,
    startEpoch: data.race.start_epoch,
    toteProducts: data.tote_products,
    title: label,
    titleSuffix: data.race.venue + " R" + data.race.race_number,
    books: data.books,
    runners: data.runners || [],
    runner: chartNumber,
    onRunner: (n) => {
      chartNumber = n;
      renderChart();
    },
  });
}

async function load() {
  try {
    data = await (await fetch("/api/racing/horse?key=" + encodeURIComponent(key) + "&n=" + encodeURIComponent(number))).json();
    raceTicks = null;
  } catch (_) {
    titleEl.textContent = "Couldn't load this runner";
    return;
  }
  if (data.missing) {
    titleEl.textContent = "Runner not found";
    subEl.textContent = "Its race is no longer on the board or in the history.";
    return;
  }
  titleEl.textContent = "#" + data.number + " " + data.name;
  document.title = "Bookviewer -- " + data.name;
  const r = data.race;
  subEl.textContent =
    r.race_type_label + " · " + r.venue + " R" + r.race_number + (r.country ? " (" + r.country + ")" : "") +
    " · Jump " + r.time + " Sydney, " + r.day;
  renderForm(data.form);
  renderRecorded(data.recorded);
  renderChart();
  statusEl.textContent =
    "Form from TAB · recorded races cover the history window · price movement is this race only";
}

load();
// The race may still be live: keep its price movement fresh.
setInterval(() => {
  if (!document.hidden && data && !data.missing && data.race.start_epoch > Date.now() / 1000 - 600) load();
}, 30000);
window.addEventListener("resize", () => data && !data.missing && renderChart());

"""ev_history: spells, the +3% trace, closing odds, restart recovery."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from bookviewer import ev_history as eh
from bookviewer.ev_history import EvHistory

T0 = 1_800_000_000.0
START = datetime.fromtimestamp(T0 + 7200, tz=timezone.utc).isoformat()


def row(price: float, fair_prob: float, bookie: str = "sportsbet", outcome: str = "Detroit Pistons", **kw) -> dict:
    net = kw.pop("net", price)
    return {
        "sport": "nba", "key": "m1", "match": "Pistons v Knicks", "start": kw.pop("start", START),
        "align_key": "match_winner", "market": "Moneyline", "outcome": outcome, "bookie": bookie,
        "price": price, "net_price": net, "fair_price": 1 / fair_prob, "fair_prob": fair_prob,
        "ev": net * fair_prob - 1.0, "sources": ["pinnacle"], "other_prices": {"pinnacle": 1.9}, "url": None,
    }


@pytest.fixture(autouse=True)
def _write_traces_every_cycle(monkeypatch):
    """These tests read trace writes back right after a cycle; the
    TRACE_FLUSH buffering has its own test."""
    from bookviewer import ev_history
    monkeypatch.setattr(ev_history, "TRACE_FLUSH", 0.0)


@pytest.fixture
def hist(tmp_path):
    h = EvHistory(tmp_path / "ev.sqlite3")
    yield h
    h.close()


def test_non_positive_rows_open_nothing(hist):
    hist.record([row(1.90, 0.5)], T0)  # ev -5%
    assert hist.spells() == []


def test_spell_opens_peaks_and_closes_after_grace(hist):
    hist.record([row(2.04, 0.5)], T0)  # +2%
    hist.record([row(2.05, 0.5)], T0 + 3)  # +2.5% peak
    hist.record([row(2.02, 0.5)], T0 + 6)
    hist.record([row(1.95, 0.5)], T0 + 9)  # not +EV
    hist.record([row(1.95, 0.5)], T0 + 6 + eh.SPELL_GRACE - 1)
    (s,) = hist.spells()
    assert s["closed_ts"] is None
    hist.record([], T0 + 6 + eh.SPELL_GRACE + 1)
    (s,) = hist.spells()
    assert s["closed_ts"] == T0 + 6
    assert s["open_price"] == 2.04 and s["peak_price"] == 2.05
    assert s["peak_ev"] == pytest.approx(0.025)
    assert s["last_price"] == 2.02 and s["obs"] == 3
    assert s["trace_ts"] is None and s["close_fair"] is None  # under +3%: no trace


def test_blip_inside_grace_is_one_spell_and_return_after_is_new(hist):
    hist.record([row(2.04, 0.5)], T0)
    hist.record([], T0 + 5)
    hist.record([row(2.04, 0.5)], T0 + 10)
    assert len(hist.spells()) == 1
    hist.record([], T0 + 30)
    hist.record([row(2.04, 0.5)], T0 + 40)
    assert len(hist.spells()) == 2


def test_trace_ticks_on_change_until_kickoff(hist):
    hist.record([row(2.10, 0.5)], T0)  # +5% -> traced
    hist.record([row(2.10, 0.5)], T0 + 3)  # unchanged: no tick
    hist.record([row(2.00, 0.5)], T0 + 6)  # moved (now 0 EV, still traced)
    hist.record([row(2.00, 0.49, bookie="tab")], T0 + 9)  # sportsbet pulled; fair from tab's row
    hist.record([row(1.95, 0.49)], T0 + 7000)  # hours later, still before the start: ticks
    hist.record([row(1.90, 0.49)], T0 + 7200 + 1)  # after kickoff: no tick
    (s,) = hist.spells()
    ticks = hist.ticks(s["id"])
    assert [t["price"] for t in ticks] == [2.10, 2.00, None, 1.95]
    assert ticks[2]["fair"] == 0.49 and ticks[2]["ev"] is None
    assert s["close_price"] == 1.95 and s["close_fair"] == 0.49
    assert s["clv"] == pytest.approx(2.10 * 0.49 - 1)


def test_trace_ticks_fire_on_own_state_others_ride_along(hist):
    """A tick fires when the traced book's own price / fair / depth moves;
    another book moving doesn't fire one (the tape has it) but is carried on
    the next tick (2026-11-06)."""
    def r(p, others, fair=0.5):
        x = row(p, fair)
        x["other_prices"] = others
        return x

    hist.record([r(2.10, {"pinnacle": 1.9, "tab": 1.95})], T0)
    hist.record([r(2.10, {"pinnacle": 1.9, "tab": 1.95})], T0 + 3)  # nothing moved: no tick
    hist.record([r(2.10, {"pinnacle": 1.85, "tab": 1.95})], T0 + 6)  # only another book moved: no tick
    hist.record([r(2.10, {"pinnacle": 1.85, "tab": 1.95}, fair=0.5005)], T0 + 7)  # fair < TICK_FAIR_EPS: no tick
    hist.record([r(2.05, {"pinnacle": 1.85, "tab": 1.95})], T0 + 9)  # own price moved: tick, carries pinnacle
    hist.record([r(2.05, {"pinnacle": 1.85, "tab": 1.95}, fair=0.502)], T0 + 10)  # fair moved >= eps: tick
    tab = row(1.90, 0.5, bookie="tab")
    tab["other_prices"] = {"pinnacle": 1.85}
    hist.record([tab], T0 + 12)  # sportsbet pulled: tab's own price joins the others
    (s,) = hist.spells()
    ticks = hist.ticks(s["id"])
    assert [(t["ts"] - T0, t["price"]) for t in ticks] == [(0, 2.10), (9, 2.05), (10, 2.05), (12, None)]
    assert [t["others"] for t in ticks] == [
        {"pinnacle": 1.9, "tab": 1.95},
        {"pinnacle": 1.85, "tab": 1.95},
        None,  # unchanged since the previous tick
        {"pinnacle": 1.85, "tab": 1.90},
    ]


def test_closing_freezes_at_start(hist):
    hist.record([row(2.10, 0.5)], T0)
    hist.record([row(2.20, 0.45)], T0 + 7200 + 1)  # after kickoff (a stray row)
    (s,) = hist.spells()
    assert s["close_price"] == 2.10 and s["close_fair"] == 0.5
    assert s["closed_ts"] == T0


def test_pulled_price_keeps_last_close_price(hist):
    hist.record([row(2.10, 0.5)], T0)
    hist.record([row(1.80, 0.52, bookie="tab")], T0 + 3)
    (s,) = hist.spells()
    assert s["close_price"] == 2.10 and s["close_fair"] == 0.52


def test_exchange_rows_never_supply_fallback_fair(hist):
    hist.record([row(2.10, 0.5)], T0)
    hist.record([row(1.60, 0.60, bookie="betfair")], T0 + 3)  # betfair's own fair excludes itself
    (s,) = hist.spells()
    assert s["close_fair"] == 0.5


def test_restart_closes_open_spells_and_resumes_watch(tmp_path):
    path = tmp_path / "ev.sqlite3"
    h = EvHistory(path)
    h.record([row(2.10, 0.5)], T0)
    h.close()
    h2 = EvHistory(path)
    try:
        (s,) = h2.spells()
        assert s["closed_ts"] == T0
        # T0+7200 is after today's wall clock, so the traced spell is watched
        # again and its closing odds keep landing after the restart.
        h2.record([row(2.00, 0.5)], T0 + 60)
        (s,) = h2.spells(min_peak=0.03)
        assert s["close_price"] == 2.00
    finally:
        h2.close()


def test_min_peak_filter(hist):
    hist.record([row(2.02, 0.5), row(2.10, 0.5, outcome="New York Knicks")], T0)
    assert len(hist.spells(min_peak=0.03)) == 1
    assert len(hist.spells(min_peak=0.0)) == 2


# -- the fair's calculation (open_calc / close_calc, since 2026-11-05) --------

def _pair(pin_a: float, pin_b: float):
    from bookviewer import ev

    return ev._source_probs({"pinnacle": (pin_a, None)}, {"pinnacle": (pin_b, None)})


def test_open_and_close_calc_recorded(hist):
    p1, p2 = _pair(1.95, 1.95), _pair(1.80, 2.10)
    hist.record([{**row(2.20, p1.prob_a), "fair_pair": p1}], T0)  # +10%: opens + traced
    sp = hist.spells()[0]
    full = hist.spell(sp["id"])
    calc = full["open_calc"]
    assert calc["fair"][0] == pytest.approx(p1.prob_a, abs=1e-4)
    assert [s["b"] for s in calc["src"]] == ["pinnacle"] and calc["src"][0]["sh"] == 1.0
    hist.record([{**row(2.20, p2.prob_a), "fair_pair": p2}], T0 + 3)
    full = hist.spell(sp["id"])
    assert full["close_calc"]["fair"][0] == pytest.approx(p2.prob_a, abs=1e-4)
    assert full["open_calc"]["fair"][0] == pytest.approx(p1.prob_a, abs=1e-4)  # open stays


def test_reconstructed_calc_matches_live_blend():
    from bookviewer import ev

    qa = {"pinnacle": (1.95, None), "kalshi": (1.0 / 0.50, 1.0 / 0.52)}  # kalshi bid 48 / ask 52
    qb = {"pinnacle": (1.95, None), "kalshi": (1.0 / 0.50, 1.0 / 0.52)}
    live = ev._source_probs(qa, qb)
    rebuilt = ev.reconstruct_fair_calc({"pinnacle": 1.95, "kalshi": 1 / 0.52}, {"pinnacle": 1.95, "kalshi": 1 / 0.52})
    assert rebuilt["fair"][0] == pytest.approx(live.prob_a, abs=1e-4)
    assert "approx" in rebuilt and {s["b"] for s in rebuilt["src"]} == {"pinnacle", "kalshi"}
    # A fair-source book's own fair excludes it.
    own = ev.reconstruct_fair_calc({"pinnacle": 1.95, "kalshi": 1 / 0.52}, {"pinnacle": 1.95, "kalshi": 1 / 0.52}, exclude="kalshi")
    k = next(s for s in own["src"] if s["b"] == "kalshi")
    assert k["sh"] == 0.0 and "excluded" in k["note"]


def test_unchanged_trace_stamps_are_not_rewritten_every_cycle(hist):
    """A traced spell whose closing price/fair didn't move writes no row update
    a cycle (14k traced spells x every cycle grew the write to 800s and the
    WAL to 5GB, 2026-11-06): its "still seen at" stamps go to disk every
    STAMP_EVERY and at kickoff."""
    hist.record([row(2.10, 0.5)], T0)  # +5%: traced at once
    sid = hist.spells()[0]["id"]
    first = hist.spells()[0]["close_price_ts"]
    writes = []
    orig = hist._set
    hist._set = lambda spell_id, **cols: (writes.append((spell_id, cols)), orig(spell_id, **cols))
    hist.record([row(2.10, 0.5)], T0 + 3)  # nothing moved
    assert not any(s == sid and set(c) <= {"close_price_ts", "close_fair_ts"} for s, c in writes)
    assert hist.spells()[0]["close_price_ts"] == first
    hist.record([row(2.10, 0.5)], T0 + 3 + eh.STAMP_EVERY)  # the periodic flush
    assert hist.spells()[0]["close_price_ts"] == T0 + 3 + eh.STAMP_EVERY
    hist.record([row(2.10, 0.5)], T0 + 3 + eh.STAMP_EVERY + 3)
    hist.record([], T0 + 7200 + 1)  # kickoff: the last sighting is stamped
    assert hist.spells()[0]["close_price_ts"] == T0 + 3 + eh.STAMP_EVERY + 3


def test_trace_writes_buffered_until_flush_or_kickoff(tmp_path, monkeypatch):
    """Traced ticks / closing updates go to disk every TRACE_FLUSH (each tick
    keeping its own time), at once when the game kicks off, and on close."""
    monkeypatch.setattr(eh, "TRACE_FLUSH", 300.0)
    h = EvHistory(tmp_path / "b.sqlite3")
    h._tr_flushed = T0
    h.record([row(2.10, 0.5)], T0)  # +5%: traced
    sid = h.spells()[0]["id"]
    h.record([row(2.12, 0.5)], T0 + 3)
    h.record([row(2.14, 0.5)], T0 + 6)
    assert h.ticks(sid) == []  # buffered
    h.record([row(2.16, 0.5)], T0 + 301)  # flush due
    assert [t["ts"] for t in h.ticks(sid)] == [T0, T0 + 3, T0 + 6, T0 + 301]
    assert h.spells()[0]["close_price"] == 2.16
    h.record([row(2.18, 0.5)], T0 + 310)
    h.record([], T0 + 7200 + 1)  # kickoff: flushed at once
    assert [t["ts"] for t in h.ticks(sid)][-1] == T0 + 310
    h.record([row(2.20, 0.5, outcome="Other")], T0 + 7300)
    h.close()  # close flushes too (nothing traced left; must not raise)


def test_restart_does_not_retick_unchanged_traces(tmp_path):
    """Recovery seeds each trace's last tick from its stored closing values,
    so the first cycle after a restart ticks only what really moved (an
    unseeded restart ticked all ~12k traces at once: an 80s flush)."""
    path = tmp_path / "r.sqlite3"
    h = EvHistory(path)
    h.record([row(2.10, 0.5)], T0)  # traced
    h.close()
    h2 = EvHistory(path)
    sid = h2.spells()[0]["id"]
    h2.record([row(2.10, 0.5)], T0 + 60)  # unchanged after restart: no tick
    h2.record([row(2.15, 0.5)], T0 + 120)  # moved: ticks
    h2.close()
    h3 = EvHistory(path)
    assert [t["ts"] - T0 for t in h3.ticks(sid)] == [0, 120]
    h3.close()

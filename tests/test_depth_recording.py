"""Liquidity recording (2026-11-05): each venue's ladder / declared limit is
carried from the client to ev rows and into ev_history (open_depth, ticks)."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from bookviewer import ev, ev_history as eh
from bookviewer.bookies import betfair, fourcasters, pinnacle
from bookviewer.ev_history import EvHistory
from bookviewer.props import OutcomeRow, PropOutcome

T0 = 1_800_000_000.0
START = datetime.fromtimestamp(T0 + 7200, tz=timezone.utc).isoformat()


@pytest.fixture(autouse=True)
def _write_traces_every_cycle(monkeypatch):
    """These tests read trace writes back right after a cycle; the
    TRACE_FLUSH buffering has its own test."""
    from bookviewer import ev_history
    monkeypatch.setattr(ev_history, "TRACE_FLUSH", 0.0)


def test_fourcasters_ladder_groups_by_price_best_first():
    orders = [
        {"odds": 110, "sumUntaken": 50.0},
        {"odds": 110, "sumUntaken": 25.0},
        {"odds": 105, "sumUntaken": 10.0},
        {"odds": -110, "sumUntaken": 300.0},
        {"odds": -120, "sumUntaken": 999.0},
        {"odds": 120, "sumUntaken": 1.0, "mockOrder": True},
        {"odds": 115, "sumUntaken": 0.0},
    ]
    lv = fourcasters.ladder(orders, now=0)
    assert [round(o, 4) for o, _ in lv] == [2.1, 2.05, round(1 + 100 / 110, 4)]
    assert [st for _, st in lv] == [75.0, 10.0, 300.0]
    ask, size = fourcasters.best_quote(orders, now=0)
    assert size == 75.0 and 1 / ask == pytest.approx(2.1)


def test_betfair_back_and_lay_as_under_levels():
    rb = {"ex": {"availableToBack": [{"price": 3.0, "size": 20}, {"price": 2.9, "size": 50}],
                 "availableToLay": [{"price": 3.2, "size": 10}, {"price": 3.5, "size": 4}]}}
    assert betfair._back_levels(rb) == ((3.0, 20), (2.9, 50))
    (o1, s1), (o2, s2) = betfair._lay_as_under_levels(rb)
    assert o1 == pytest.approx(3.2 / 2.2) and s1 == pytest.approx(22.0)
    assert o2 == pytest.approx(3.5 / 2.5) and s2 == pytest.approx(10.0)
    out = betfair._outcome_from_book_runner("X", rb)
    assert out.levels == ((3.0, 20), (2.9, 50))
    assert betfair._back_levels({"ex": {}}) is None


def test_pinnacle_max_stake_from_limits():
    m = {"type": "total", "key": "s;0;ou;220.5", "limits": [{"amount": 1800, "type": "maxRiskStake"}],
         "prices": [{"designation": "over", "points": 220.5, "price": -110},
                    {"designation": "under", "points": 220.5, "price": -110}]}
    line = pinnacle.PinnacleClient._build_line(m, {})
    assert {o.max_stake for o in line.outcomes} == {1800.0}
    assert pinnacle._max_stake({"limits": []}) is None


def _row(**kw):
    base = dict(label="Over 220.5", cells={}, prices={"fourcasters": 2.1, "kalshi": 2.0, "pinnacle": 1.95},
                sizes={"kalshi": 100.0}, book_refs={})
    base.update(kw)
    return OutcomeRow(**base)


def test_row_depth_merges_ladders_top_sizes_and_limits():
    r = _row(depth={"fourcasters": {"l": ((2.1, 75.0), (2.05, 10.0)), "max": None},
                    "pinnacle": {"l": None, "max": 1800.0}})
    d = ev.row_depth(r)
    assert d["fourcasters"]["l"] == [[2.1, 75.0], [2.05, 10.0]]
    assert d["pinnacle"] == {"l": None, "max": 1800.0}
    # Kalshi reports shares at the top only: 100 shares at 1/2.0 = $50.
    assert d["kalshi"] == {"l": [[2.0, 50.0]], "max": None}


def row(price, fair_prob, bookie="unibet", depth=None, **kw):
    return {
        "sport": "nba", "key": "m1", "match": "A v B", "start": START, "align_key": "nba_total_points",
        "market": "Total Points", "outcome": "Over 220.5", "bookie": bookie, "price": price, "net_price": price,
        "fair_price": 1 / fair_prob, "fair_prob": fair_prob, "ev": price * fair_prob - 1.0,
        "sources": ["pinnacle"], "other_prices": {}, "url": None, "depth": depth, **kw,
    }


@pytest.fixture
def hist(tmp_path):
    h = EvHistory(tmp_path / "ev.sqlite3")
    yield h
    h.close()


def test_spell_records_open_depth_and_ticks_depth_changes(hist):
    d1 = {"fourcasters": {"l": [[2.1, 75.0]], "max": None}, "pinnacle": {"l": None, "max": 1800.0}}
    hist.record([row(2.1, 0.5, "fourcasters", d1)], T0)  # +5%: traced
    (s,) = hist.spells()
    assert s["open_depth"] == d1
    hist.record([row(2.1, 0.5, "fourcasters", d1)], T0 + 3)  # nothing moved: no tick
    d2 = {"fourcasters": {"l": [[2.1, 20.0]], "max": None}, "pinnacle": {"l": None, "max": 1800.0}}
    hist.record([row(2.1, 0.5, "fourcasters", d2)], T0 + 6)  # own size moved: ticks
    d3 = {"fourcasters": {"l": [[2.1, 20.04]], "max": None}, "pinnacle": {"l": None, "max": 1800.0}}
    hist.record([row(2.1, 0.5, "fourcasters", d3)], T0 + 9)  # cents: coarsened away
    ticks = hist.ticks(s["id"])
    assert [t["ts"] for t in ticks] == [T0, T0 + 6]
    assert ticks[0]["depth"] == d1 and ticks[1]["depth"] == d2


class _FakeBooks:
    def __init__(self, got):
        self.got, self.asked = got, []

    def levels(self, tokens, now):
        tokens = list(tokens)
        self.asked.append(tokens)
        return {t: self.got[t] for t in tokens if t in self.got}


def test_attach_poly_depth_only_for_positive_or_watched_and_copies():
    pm = row(2.1, 0.5, "polymarket", {"kalshi": {"l": [[2.0, 5.0]], "max": None}}, poly_token="T1")
    soft = row(2.0, 0.5, "unibet", pm["depth"])  # same outcome, same shared depth dict
    neg = {**row(1.8, 0.5, "polymarket", None, poly_token="T2"), "outcome": "Under 220.5"}
    books = _FakeBooks({"T1": [[2.1, 40.0]], "T2": [[1.8, 9.0]]})
    out = eh.attach_poly_depth([pm, soft, neg], books, watched=set(), now=T0)
    assert books.asked == [["T1"]]  # T2 is -EV and not traced
    assert out[0]["depth"]["polymarket"] == {"l": [[2.1, 40.0]], "max": None}
    assert out[1]["depth"]["polymarket"] == {"l": [[2.1, 40.0]], "max": None}
    assert "polymarket" not in pm["depth"]  # the board's cached dict untouched
    assert out[2] is neg
    out = eh.attach_poly_depth([neg], books, watched={("nba", "m1", "nba_total_points", "Under 220.5")}, now=T0)
    assert out[0]["depth"]["polymarket"]["l"] == [[1.8, 9.0]]

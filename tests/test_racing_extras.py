"""Racing extras (tote / Top-N per-runner markets, the tote's exotic pools and
results) and the persistent racing history.

The extras are display-only by design -- the core assertion here is that they
never leak into the arb (a tote estimate can't be locked), alongside the
per-book parsing of each native shape onto the shared vocabulary and the
history store's change-only recording, arb peak tracking and retention.
"""
from __future__ import annotations

from dataclasses import replace as dataclass_replace
from datetime import datetime, timedelta, timezone

import pytest

from bookviewer.bookies.betr import bluebet_extras
from bookviewer.bookies.tab import (
    TabClient,
    _dividends,
    _placings,
    _race_pools,
    _to_approximates,
)
from bookviewer.models import RaceEvent, RacePool, RaceResult, RaceRunner
from bookviewer.racing import extra_price, match_races, race_key
from bookviewer.racing_history import HOT_JUMP, NEAR_JUMP, TICK_FAR_INTERVAL, TICK_MIN_INTERVAL, RacingHistory
from bookviewer.web.racing_render import history_race_payload, race_detail

UTC = timezone.utc
START = datetime(2026, 10, 15, 9, 0, tzinfo=UTC)


def _runner(n, win, *, lay=None, extras=None, scratched=False, totes=None):
    return RaceRunner(number=n, name=f"Horse {n}", win_odds=win, lay_odds=lay, scratched=scratched,
                      extras=extras or {}, totes=totes or {})


def _race(bookie, runners, **kw):
    return RaceEvent(
        bookie=bookie, event_id=f"{bookie}-1", race_type="thoroughbred", venue="Randwick",
        race_number=3, start_time=START, runners=tuple(runners), country="NSW", **kw,
    )


# -- vocabulary ---------------------------------------------------------------


@pytest.mark.parametrize("raw,expected", [(8.4, 8.4), ("8.40", 8.4), (0, None), (1, None), ("-", None), (None, None)])
def test_extra_price_drops_feed_sentinels(raw, expected):
    assert extra_price(raw) == expected


def test_extras_excluded_from_hash_but_kept_in_equality():
    a = _runner(1, 3.0, extras={"tote_win": 3.4})
    b = _runner(1, 3.0, extras={"tote_win": 3.6})
    assert hash(a) == hash(b)
    assert a != b


# -- TAB parsing --------------------------------------------------------------


def _tab_detail():
    return {
        "raceNumber": 3,
        "raceStartTime": "2026-10-15T09:00:00.000Z",
        "runners": [
            {
                "runnerNumber": 1, "runnerName": "ONE", "barrierNumber": 4,
                "fixedOdds": {"returnWin": 3.2, "returnPlace": 1.4, "bettingStatus": "Open"},
                "parimutuel": {"returnWin": 3.5, "returnPlace": 1.5},
            },
            {
                "runnerNumber": 2, "runnerName": "TWO", "barrierNumber": 1,
                "fixedOdds": {"returnWin": 0, "bettingStatus": "LateScratched"},
                "parimutuel": {"returnWin": 0, "returnPlace": 0},
            },
        ],
        "sameRaceMultiMarkets": [
            {"betOption": "Top 1", "propositions": [{"runnerNumber": 1, "returnWin": 3.2}]},
            {"betOption": "Top 2", "propositions": [{"runnerNumber": 1, "returnWin": 1.8},
                                                    {"runnerNumber": 2, "returnWin": 0, "bettingStatus": "LateScratched"}]},
            {"betOption": "Top 4", "propositions": [{"runnerNumber": 1, "returnWin": 1.2}]},
        ],
        "pools": [
            {"wageringProduct": "Win", "legNumber": 1, "poolStatusCode": "Open", "poolTotal": 1000.5},
            {"wageringProduct": "Exacta", "legNumber": 1, "poolStatusCode": "Open", "poolTotal": 300,
             "_links": {"approximates": "https://x/pools/Exacta/approximates?jurisdiction=NSW"}},
            {"wageringProduct": "Quinella", "legNumber": 1, "poolStatusCode": "Closed", "poolTotal": 500,
             "_links": {"approximates": "https://x/pools/Quinella/approximates?jurisdiction=NSW"}},
            {"wageringProduct": "Quaddie", "legNumber": 3, "poolStatusCode": "Open", "poolTotal": 9000},
            {"wageringProduct": "SomethingNew", "legNumber": 1, "poolStatusCode": "Open", "poolTotal": 1},
        ],
    }


def test_tab_race_event_carries_tote_top_n_and_pools():
    ev = TabClient._to_race_event(_tab_detail(), {"meetingName": "RANDWICK", "venueMnemonic": "RAN",
                                                   "raceType": "R", "location": "NSW"}, "thoroughbred")
    one, two = ev.runners
    assert one.extras == {"tote_win": 3.5, "tote_place": 1.5, "top2": 1.8, "top4": 1.2}
    assert two.extras == {}  # scratched: zero tote, scratched Top-N skipped
    assert ev.tote_product == "TAB pool" and ev.top_n_product == "SRM leg"
    # Quaddie leg 3 isn't this race's pool; unknown products aren't guessed at;
    # order follows EXOTIC_PRODUCTS (quinella before exacta).
    assert [p.product for p in ev.pools] == ["win", "quinella", "exacta"]
    assert ev.pools[1].open is False and ev.pools[2].approximates_url.endswith("approximates?jurisdiction=NSW")
    # The fixed price is untouched by the tote.
    assert one.win_odds == 3.2


def test_tab_approximates_order_exacta_but_not_quinella():
    payload = {"approximates": [{"selections": [2, 1], "return": 13.5}, {"selections": [1, 2], "return": 12.0},
                                {"selections": [1, 5], "return": 0}]}
    ex = _to_approximates(payload, RacePool("exacta", "Exacta", 300.0, True, "u"))
    assert ex.combos == {(2, 1): 13.5, (1, 2): 12.0}
    qu = _to_approximates({"approximates": [{"selections": [3, 1], "return": 7.0}]},
                          RacePool("quinella", "Quinella", 500.0, True, "u"))
    assert qu.combos == {(1, 3): 7.0}


def test_tab_results_parsing():
    assert _placings([[9], [6, 4], [], "x"]) == ((9,), (6, 4))
    detail = {"dividends": [
        {"wageringProduct": "Win", "poolDividends": [{"selections": [9], "amount": 4.6}]},
        {"wageringProduct": "Quinella", "poolDividends": [{"selections": [9, 6], "amount": 9}]},
        {"wageringProduct": "Mystery", "poolDividends": [{"selections": [1], "amount": 2}]},
    ]}
    assert _dividends(detail) == (("win", (9,), 4.6), ("quinella", (9, 6), 9.0))


def test_tab_pools_skip_unpriced_totals():
    pools = _race_pools({"pools": [{"wageringProduct": "Place", "poolStatusCode": "Open"}]})
    assert pools[0].total is None and pools[0].open


# -- BlueBet platform (betr / betright) ----------------------------------------


def test_bluebet_extras_pascal_and_camel():
    betr = {
        "ToteWinPrices": {"BlueBoost": {"Price": 10.0}, "B>T": {"Price": 8.0}},
        "TotePlacePrices": {"B>T": {"Price": 0.0}},
        "Top2Price": 3.4, "Top3Price": 2.0, "Top4Price": 1.45,
    }
    extras, product, totes = bluebet_extras(betr, camel=False)
    assert totes == {"Best Tote": (8.0, None)}
    # BlueBoost is a boosted FIXED promo, never read as the tote; a 0 place is no price.
    assert extras == {"tote_win": 8.0, "top2": 3.4, "top3": 2.0, "top4": 1.45}
    assert product == "Best Tote"
    betright = {"toteWinPrices": {"MIDDIV": {"price": 7.4}}, "totePlacePrices": {"MIDDIV": {"price": 13.7}}}
    extras, product, _ = bluebet_extras(betright, camel=True)
    assert extras == {"tote_win": 7.4, "tote_place": 13.7} and product == "Mid Tote"


def test_bluebet_unknown_tote_code_not_carried():
    extras, product, _ = bluebet_extras({"ToteWinPrices": {"ZZZ": {"Price": 5.0}}}, camel=False)
    assert extras == {} and product is None


# -- render: extras are display-only -------------------------------------------


def _group():
    tab = _race("tab", [_runner(1, 3.0, extras={"tote_win": 9.0, "top2": 1.5}, totes={"TAB pool": (9.0, 2.5)}),
                        _runner(2, 2.0)],
                tote_product="TAB pool", top_n_product="SRM leg")
    lad = _race("ladbrokes", [_runner(1, 3.1, extras={"tote_win": 9.5},
                                      totes={"NSW Tote": (9.1, None), "Best Tote": (9.5, None)}),
                              _runner(2, 2.1)], tote_product="Best Tote")
    bf = _race("betfair", [_runner(1, 3.0, lay=3.05), _runner(2, 2.0, lay=2.02)])
    (group,) = match_races({"tab": [tab], "ladbrokes": [lad], "betfair": [bf]})
    return group


def test_race_detail_one_column_per_tote_and_top_n_a_section():
    d = race_detail(_group(), ["betfair", "ladbrokes", "tab"])
    assert [m["key"] for m in d["markets"]] == ["win", "place", "top2"]  # place via its tote alone
    # Every (book, tote) is a column, book order, headline product first.
    assert [(c["bookie_key"], c["product"]) for c in d["tote_cols"]] == [
        ("ladbrokes", "Best Tote"), ("ladbrokes", "NSW Tote"), ("tab", "TAB pool")]
    win = d["markets"][0]["rows"][0]
    assert win["totes"] == {"prices": {"ladbrokes|Best Tote": 9.5, "ladbrokes|NSW Tote": 9.1, "tab|TAB pool": 9.0},
                            "best": ["ladbrokes|Best Tote"]}
    assert d["markets"][1]["rows"][0]["totes"]["prices"] == {"tab|TAB pool": 2.5}
    # A tote of 9.5 vs a Betfair lay of 3.05 would be a huge "arb" if it leaked in.
    assert win["arb"] is None
    assert d["markets"][0]["rows"][1]["totes"] == {"prices": {}, "best": []}
    top2 = d["markets"][2]
    assert top2["products"] == {"tab": "SRM leg"}
    assert top2["rows"][0]["arb"] is None and top2["rows"][0]["bonus"] == [] and top2["rows"][0]["fair"] is None


def test_race_detail_scratched_runner_gets_no_tote():
    tab = _race("tab", [_runner(1, None, scratched=True, totes={"TAB pool": (9.0, None)}), _runner(2, 2.0)],
                tote_product="TAB pool")
    lad = _race("ladbrokes", [_runner(1, None, scratched=True), _runner(2, 2.1)])
    (group,) = match_races({"tab": [tab], "ladbrokes": [lad]})
    d = race_detail(group, ["ladbrokes", "tab"])
    assert d["markets"][0]["rows"][0]["totes"]["prices"] == {} and d["tote_cols"] == []


# -- history -------------------------------------------------------------------


@pytest.fixture
def history(tmp_path):
    h = RacingHistory(tmp_path / "h.sqlite3")
    yield h
    h.close()


def test_history_ticks_sparser_far_from_the_jump(history):
    t0 = START.timestamp() - 3600  # an hour out: TICK_FAR_INTERVAL applies
    for i, price in enumerate((3.0, 3.2, 3.4)):
        history.record_board("tab", [_race("tab", [_runner(1, price)])], now=t0 + i * (TICK_MIN_INTERVAL + 1))
    ticks = [t for t in history.race(race_key(_race("tab", [])))["ticks"] if t["market"] == "win"]
    assert [t["price"] for t in ticks] == [3.0]  # 31s and 62s later: still inside the far window
    assert TICK_FAR_INTERVAL > 2 * (TICK_MIN_INTERVAL + 1)


def test_history_records_changes_only_and_throttles_ticks(history):
    t0 = START.timestamp() - (HOT_JUMP + NEAR_JUMP) / 2  # near the jump, not yet in the hot run-in
    race = _race("tab", [_runner(1, 3.0, extras={"tote_win": 3.4})])
    assert history.record_board("tab", [race], now=t0) == 2  # win + tote_win
    assert history.record_board("tab", [race], now=t0 + 5) == 0  # unchanged -> nothing
    moved = _race("tab", [_runner(1, 3.2, extras={"tote_win": 3.4})])
    assert history.record_board("tab", [moved], now=t0 + 10) == 1
    again = _race("tab", [_runner(1, 3.4, extras={"tote_win": 3.4})])
    history.record_board("tab", [again], now=t0 + TICK_MIN_INTERVAL + 1)
    data = history.race(race_key(race))
    win_ticks = [(t["ts"] - t0, t["price"]) for t in data["ticks"] if t["market"] == "win"]
    # The 3.2 move came inside the throttle window: no tick, but closing kept up.
    assert win_ticks == [(0, 3.0), (TICK_MIN_INTERVAL + 1, 3.4)]
    closing = {(c["market"]): c["price"] for c in data["closing"]}
    assert closing == {"win": 3.4, "tote_win": 3.4}


def test_history_throttled_move_that_holds_still_ticks(history):
    """A move inside the throttle interval that then HOLDS is ticked once the
    interval is up, at the time it changed -- before the trailing edge the
    series showed the old price until the next move. A move that reverts to
    the ticked price inside the interval adds nothing."""
    t0 = START.timestamp() - 3600  # TICK_FAR_INTERVAL applies
    polls = [(0, 4.0), (20, 5.0)] + [(20 + 20 * i, 5.0) for i in range(1, 10)]
    polls += [(160, 6.0), (180, 5.0), (400, 5.0)]  # flushed at 120; 6.0 reverts inside the next interval
    for dt, price in polls:
        history.record_board("tab", [_race("tab", [_runner(1, price)])], now=t0 + dt)
    ticks = [(t["ts"] - int(t0), t["price"]) for t in history.race(race_key(_race("tab", [])))["ticks"]
             if t["market"] == "win"]
    assert ticks == [(0, 4.0), (20, 5.0)]
    assert TICK_FAR_INTERVAL == 120


def test_history_ticks_every_change_in_the_run_in(history):
    """Inside HOT_JUMP of the start every price change ticks (one per second at
    most), and a late race stays hot past its scheduled time until it's off."""
    t0 = START.timestamp() - HOT_JUMP + 10
    for i, price in enumerate((3.0, 3.2, 3.4, 3.3)):
        history.record_board("tab", [_race("tab", [_runner(1, price)])], now=t0 + i * 5)
    late = START.timestamp() + 60
    history.record_board("tab", [_race("tab", [_runner(1, 3.1)])], now=late)
    history.record_board("tab", [_race("tab", [_runner(1, 3.0)])], now=late + 0.4)  # same second
    ticks = [(t["ts"], t["price"]) for t in history.race(race_key(_race("tab", [])))["ticks"] if t["market"] == "win"]
    assert ticks == [(int(t0 + i * 5), p) for i, p in enumerate((3.0, 3.2, 3.4, 3.3))] + [(int(late), 3.1)]


def test_history_ticks_every_market(history):
    """Every market a book quotes gets a time series -- the chart's market picker
    (Win / Place / Top 2-4) and its compare picker (per-product totes) read them."""
    t0 = START.timestamp() - 300

    def runner(scale):
        return RaceRunner(
            number=1, name="Horse 1", win_odds=3.0 * scale, place_odds=1.4 * scale,
            lay_odds=3.1 * scale, place_lay_odds=1.5 * scale,
            extras={"tote_win": 3.2 * scale, "tote_place": 1.3 * scale,
                    "top2": 1.8 * scale, "top3": 1.4 * scale, "top4": 1.2 * scale},
            totes={"NSW Tote": (3.3 * scale, 1.35 * scale)},
        )

    history.record_board("betfair", [_race("betfair", [runner(1.0)])], now=t0)
    history.record_board("betfair", [_race("betfair", [runner(1.5)])], now=t0 + TICK_MIN_INTERVAL + 1)
    data = history.race(race_key(_race("betfair", [])))
    per_market = {}
    for t in data["ticks"]:
        per_market[t["market"]] = per_market.get(t["market"], 0) + 1
    assert per_market == {m: 2 for m in ("win", "place", "lay", "place_lay", "tote_win", "tote_place",
                                         "top2", "top3", "top4",
                                         "tote:NSW Tote:win", "tote:NSW Tote:place")}


def test_history_price_disappearing_keeps_closing_but_breaks_the_line(history):
    t0 = START.timestamp() - 300
    history.record_board("tab", [_race("tab", [_runner(1, 3.0)])], now=t0)
    # Suspended at the off: the closing price is still the last real quote.
    history.record_board("tab", [_race("tab", [_runner(1, None)])], now=t0 + 60)
    data = history.race(race_key(_race("tab", [])))
    (row,) = [c for c in data["closing"] if c["market"] == "win"]
    assert (row["price"], row["ts"], row["scratched"]) == (3.0, int(t0), 0)
    assert [t["price"] for t in data["ticks"] if t["market"] == "win"] == [3.0, None]
    # A later scratching is still flagged.
    history.record_board("tab", [_race("tab", [_runner(1, None, scratched=True)])], now=t0 + 120)
    (row,) = [c for c in history.race(race_key(_race("tab", [])))["closing"] if c["market"] == "win"]
    assert row["scratched"] == 1 and row["price"] == 3.0


def test_history_arbs_track_peak_edge(history):
    corp = lambda p: _race("ladbrokes", [_runner(1, p), _runner(2, 1.5)])
    bf = _race("betfair", [_runner(1, 3.0, lay=3.0), _runner(2, 1.5, lay=1.52)])
    history.record_groups(match_races({"ladbrokes": [corp(3.6)], "betfair": [bf]}), now=1000)
    history.record_groups(match_races({"ladbrokes": [corp(4.0)], "betfair": [bf]}), now=1010)
    history.record_groups(match_races({"ladbrokes": [corp(3.5)], "betfair": [bf]}), now=1020)
    (arb,) = history.race(race_key(bf))["arbs"]
    assert (arb["first_ts"], arb["last_ts"], arb["best_back"]) == (1000, 1020, 4.0)
    assert arb["best_edge"] > arb["last_edge"] > 0


def test_history_arb_keeps_back_book_age_at_its_peak(history):
    corp = lambda p: _race("ladbrokes", [_runner(1, p), _runner(2, 1.5)])
    bf = _race("betfair", [_runner(1, 3.0, lay=3.0), _runner(2, 1.5, lay=1.52)])
    history.record_groups(match_races({"ladbrokes": [corp(3.6)], "betfair": [bf]}), now=1000, book_ages={"ladbrokes": 5})
    history.record_groups(match_races({"ladbrokes": [corp(4.0)], "betfair": [bf]}), now=1010, book_ages={"ladbrokes": 240})
    history.record_groups(match_races({"ladbrokes": [corp(3.5)], "betfair": [bf]}), now=1020, book_ages={"ladbrokes": 3})
    data = history.race(race_key(bf))
    assert data["arbs"][0]["back_age"] == 240
    (arb,) = history_race_payload(data, ["betfair", "ladbrokes"])["arbs"]
    assert arb["stale"] is True


def test_history_adds_back_age_to_an_older_file(tmp_path):
    import sqlite3

    path = tmp_path / "old.sqlite3"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE arbs (race TEXT NOT NULL, number INTEGER NOT NULL, market TEXT NOT NULL, "
        "back_book TEXT NOT NULL, runner TEXT, first_ts INTEGER NOT NULL, last_ts INTEGER NOT NULL, "
        "best_edge REAL NOT NULL, best_back REAL, best_lay REAL, last_edge REAL, "
        "PRIMARY KEY (race, number, market, back_book)) WITHOUT ROWID"
    )
    conn.commit()
    conn.close()
    h = RacingHistory(path)
    cols = {r["name"] for r in h._conn.execute("PRAGMA table_info(arbs)")}
    h.close()
    assert "back_age" in cols


def test_history_results_and_payload(history):
    race = _race("tab", [_runner(1, 3.0, lay=None), _runner(2, 2.0)])
    history.record_board("tab", [race], now=START.timestamp() - 60)
    history.record_groups(match_races({"tab": [race]}), now=START.timestamp() - 60)
    result = RaceResult("thoroughbred", "RANDWICK", 3, START, "final", ((2,), (1,)), (("win", (2,), 2.1),))
    assert history.record_results([result]) == 1
    # An interim never overwrites a final.
    assert history.record_results([RaceResult("thoroughbred", "Randwick", 3, START, "interim", ((1,),))]) == 0
    rows = history.list_races(0, 2**31)
    assert rows[0]["placings"] == [[2], [1]] and rows[0]["winner_prices"] == {"win": 2.0}
    payload = history_race_payload(history.race(rows[0]["key"]), ["tab"])
    assert payload["placings"][0][0] == {"number": 2, "name": "Horse 2"}
    assert [r["finish"] for r in payload["markets"][0]["rows"]] == [2, 1]
    assert payload["dividends"] == [{"product": "win", "label": "Win", "selections": [2], "amount": 2.1}]
    assert history.races_awaiting_result(now=START.timestamp() + 600) == set()


def test_history_awaiting_result_window(history):
    race = _race("tab", [_runner(1, 3.0)])
    history.record_board("tab", [race], now=START.timestamp() - 60)
    assert history.races_awaiting_result(now=START.timestamp() + 30) == set()  # just jumped
    assert history.races_awaiting_result(now=START.timestamp() + 600) == {race_key(race)}
    assert history.races_awaiting_result(now=START.timestamp() + 13 * 3600) == set()  # gave up


def test_history_prunes_after_retention(history, monkeypatch):
    import bookviewer.racing_history as rh

    assert rh.RETENTION_DAYS is None and history.prune(now=START.timestamp() + 999 * 86400) == 0  # forever by default
    monkeypatch.setattr(rh, "RETENTION_DAYS", 3)
    old = _race("tab", [_runner(1, 3.0)])
    history.record_board("tab", [old], now=START.timestamp())
    assert history.prune(now=START.timestamp() + 2 * 86400) == 0
    assert history.prune(now=START.timestamp() + 4 * 86400) == 1
    assert history.race(race_key(old)) is None
    assert history.list_races(0, 2**31) == []


def test_history_survives_reopen(tmp_path):
    path = tmp_path / "h.sqlite3"
    h = RacingHistory(path)
    race = _race("tab", [_runner(1, 3.0)])
    h.record_board("tab", [race], now=START.timestamp())
    h.close()
    h2 = RacingHistory(path)
    assert h2.race(race_key(race))["closing"][0]["price"] == 3.0
    h2.close()



def test_history_bsp_window_record_and_payload(history):
    race = _race("tab", [_runner(1, 3.0), _runner(2, 2.0)])
    history.record_board("tab", [race], now=START.timestamp() - 60)
    history.record_groups(match_races({"tab": [race]}), now=START.timestamp() - 60)
    key = race_key(race)
    assert history.races_awaiting_bsp(now=START.timestamp() + 10) == set()  # not off yet
    assert history.races_awaiting_bsp(now=START.timestamp() + 120) == {key}
    assert history.races_awaiting_bsp(now=START.timestamp() + 7 * 3600) == set()  # gave up
    assert history.record_bsp({key: {"win": {1: 3.35, 2: 1.9}, "place": {1: 1.4}}}) == 1
    # Reconciled BSP is final: a later write for the race is ignored.
    assert history.record_bsp({key: {"win": {1: 9.9}, "place": {}}}) == 0
    assert history.races_awaiting_bsp(now=START.timestamp() + 120) == set()
    data = history.race(key)
    assert data["bsp"] == {"win": {1: 3.35, 2: 1.9}, "place": {1: 1.4}}
    history.record_results([RaceResult("thoroughbred", "Randwick", 3, START, "final", ((2,), (1,)))])
    (row,) = history.list_races(0, 2**31)
    from bookviewer.web.racing_render import history_list_rows

    assert history_list_rows([row])[0]["winner_bsp"] == 1.9
    win, *_ = history_race_payload(history.race(key), ["tab"])["markets"]
    assert [(r["number"], r["bsp"]) for r in win["rows"]] == [(1, 3.35), (2, 1.9)]


def test_history_bsp_win_only_race_is_not_recorded_without_win(history):
    race = _race("tab", [_runner(1, 3.0)])
    history.record_board("tab", [race], now=START.timestamp() - 60)
    assert history.record_bsp({race_key(race): {"win": {}, "place": {1: 1.2}}}) == 0
    assert history.race(race_key(race))["bsp"] is None


def test_history_adds_bsp_to_an_older_file(tmp_path):
    import sqlite3

    path = tmp_path / "old.sqlite3"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE races (key TEXT PRIMARY KEY, race_type TEXT NOT NULL, venue TEXT NOT NULL, "
        "race_number INTEGER NOT NULL, country TEXT, start_ts INTEGER NOT NULL, first_seen INTEGER NOT NULL, "
        "last_seen INTEGER NOT NULL, books TEXT NOT NULL DEFAULT '[]', runners TEXT NOT NULL DEFAULT '[]', "
        "products TEXT NOT NULL DEFAULT '{}', pools TEXT NOT NULL DEFAULT '[]', result_status TEXT, "
        "placings TEXT, dividends TEXT, result_ts INTEGER)"
    )
    conn.commit()
    conn.close()
    h = RacingHistory(path)
    cols = {r["name"] for r in h._conn.execute("PRAGMA table_info(races)")}
    h.close()
    assert "bsp" in cols

# -- horse page ------------------------------------------------------------------


def test_tab_form_parsing_all_codes():
    from bookviewer.bookies.tab import _to_runner_form

    payload = {
        "runnerName": "CRYPTONIC", "age": 6, "sex": "Gelding", "colour": "BR", "sire": "ENCRYPTION",
        "dam": "LAUSSEL", "trainerName": "JASON ATTARD", "riderOrDriver": "Rory Hutchings",
        "last20Starts": "x42429", "daysSinceLastRun": 22, "formComment": "Gets a soft lead.",
        "runnerStarts": {
            "startSummaries": {"overall": {"numberOfStarts": 22, "numberOfWins": 4, "numberOfPlacings": 5}},
            "previousStarts": [
                {"startDate": "2026-09-23", "venueAbbreviation": "WFRM", "raceNumber": 5, "finishingPosition": "9",
                 "numberOfStarters": 10, "margin": "4.5", "distance": 1600, "class": "BM72", "trackCondition": "Soft",
                 "odds": "41.00", "rider": "Rachel King", "handicap": "59.0", "positionInRun": "7-6-5-7",
                 "time": "1:36.88", "winnerOrSecond": "BOTANICAL BOY", "skyRacing": {"video": "https://v/x.mp4"}},
                # a harness start: no handicap, a mile rate instead of a time
                {"startDate": "2026-09-01", "venueAbbreviation": "BALT", "finishingPosition": "1",
                 "handicapMetres": "FT", "mileRate": "1:59.00", "odds": "0"},
            ],
        },
    }
    f = _to_runner_form(payload, "thoroughbred")
    assert (f.name, f.age, f.trainer, f.summary["overall"]) == ("CRYPTONIC", 6, "JASON ATTARD", (22, 4, 5))
    first, second = f.starts
    assert (first.finish, first.odds, first.weight, first.replay_url) == ("9", 41.0, "59.0", "https://v/x.mp4")
    assert (second.weight, second.time, second.odds, second.race_number) == ("FT", "1:59.00", None, None)


def test_history_horse_races_matches_by_normalised_name_and_code(history):
    later = START + timedelta(days=1)
    r1 = _race("tab", [RaceRunner(3, "She's A Con", 4.0, extras={"tote_win": 4.4}), _runner(1, 2.0)])
    r2 = RaceEvent(bookie="tab", event_id="x", race_type="thoroughbred", venue="Rosehill", race_number=2,
                   start_time=later, runners=(RaceRunner(5, "SHES A CON (NZ)", 3.5),), country="NSW")
    dog = RaceEvent(bookie="tab", event_id="y", race_type="greyhound", venue="Wentworth Park", race_number=1,
                    start_time=later, runners=(RaceRunner(2, "She's A Con", 3.0),), country="NSW")
    for r in (r1, r2, dog):
        history.record_board("tab", [r], now=START.timestamp() - 600)
        history.record_groups(match_races({"tab": [r]}), now=START.timestamp() - 600)
    history.record_results([RaceResult("thoroughbred", "Randwick", 3, START, "final", ((3,), (1,)))])
    got = history.horse_races("She's A Con", "thoroughbred")
    assert [(g["venue"], g["number"], g["finish"]) for g in got] == [("Rosehill", 5, None), ("Randwick", 3, 1)]
    assert (got[1]["best_fixed"], got[1]["best_tote"]) == (4.0, 4.4)


def test_horse_payload_shapes_form_recorded_and_ticks(history):
    from bookviewer.models import FormStart, RunnerForm
    from bookviewer.web.racing_render import horse_payload

    race = _race("tab", [_runner(1, 3.0, extras={"tote_win": 3.3}), _runner(2, 2.0)], tote_product="TAB pool")
    history.record_board("tab", [race], now=START.timestamp() - 300)
    history.record_groups(match_races({"tab": [race]}), now=START.timestamp() - 300)
    key = race_key(race)
    form = RunnerForm(
        name="Horse 1", race_type="thoroughbred", age=4, sex="Mare", colour="B", sire="S", dam="D",
        trainer="T", trainer_location=None, rider="R", prize_money="$1", last_starts="123",
        comment="c", days_since_last_run=14, summary={"overall": (3, 1, 2), "heavy": (0, 0, 0)},
        starts=(FormStart("2026-10-01", "RAND", 4, "1", 9, "0.5", 1200, "BM70", "Good", 3.2, "R", "58",
                          None, "1:10.1", "OTHER"),),
    )
    d = horse_payload(key, 1, "Horse 1", {"venue": "Randwick", "race_number": 3, "race_type": "thoroughbred",
                                          "country": "NSW", "start_ts": int(START.timestamp())},
                      form, history.horse_races("Horse 1", "thoroughbred"), history.race(key), ["tab"])
    assert d["form"]["summary"] == [{"label": "Career", "starts": 3, "wins": 1, "places": 2}]  # unrun splits dropped
    assert d["recorded"][0]["is_this_race"] and d["recorded"][0]["best_tote"] == 3.3
    assert d["ticks"]["win"]["tab"][0][1] == 3.0 and d["tote_products"] == {"tab": "TAB pool"}


def test_history_sheet_tote_columns_and_tote_paid(history):
    race = _race("tab", [_runner(1, 3.0, extras={"tote_win": 3.3, "tote_place": 1.4}, totes={"TAB pool": (3.3, 1.4)}),
                         _runner(2, 2.0, totes={"TAB pool": (2.2, 1.2)})],
                 tote_product="TAB pool")
    history.record_board("tab", [race], now=START.timestamp() - 300)
    history.record_groups(match_races({"tab": [race]}), now=START.timestamp() - 300)
    key = race_key(race)
    payload = history_race_payload(history.race(key), ["tab"])
    assert payload["tote_cols"] == [{"id": "tab|TAB pool", "bookie_key": "tab", "bookie": "Tab", "product": "TAB pool"}]
    assert payload["markets"][0]["rows"][0]["totes"]["prices"] == {"tab|TAB pool": 3.3}
    assert payload["markets"][1]["rows"][1]["totes"]["prices"] == {"tab|TAB pool": 1.2}
    assert payload["markets"][0]["rows"][0]["tote_paid"] is None  # no result yet
    history.record_results([RaceResult("thoroughbred", "Randwick", 3, START, "final", ((2,), (1,)),
                                       (("win", (2,), 2.4), ("place", (2,), 1.3), ("place", (1,), 1.5)))])
    payload = history_race_payload(history.race(key), ["tab"])
    win, place = payload["markets"]
    assert [r["tote_paid"] for r in win["rows"]] == [0.0, 2.4]
    assert [r["tote_paid"] for r in place["rows"]] == [1.5, 1.3]




# -- long-run robustness ---------------------------------------------------------


def test_suspect_splits_flags_a_venue_name_split_but_not_different_races():
    from bookviewer.racing import suspect_splits

    field = [RaceRunner(i, f"Dog {i}", 3.0 + i) for i in range(1, 7)]
    pk = RaceEvent(bookie="picklebet", event_id="p", race_type="greyhound", venue="Sandowne", race_number=8,
                   start_time=START, runners=tuple(field), country="AU")
    a = RaceEvent(bookie="tab", event_id="t", race_type="greyhound", venue="Sandown Park", race_number=8,
                  start_time=START, runners=tuple(field), country="VIC")
    b = RaceEvent(bookie="ladbrokes", event_id="l", race_type="greyhound", venue="Sandown Park", race_number=8,
                  start_time=START, runners=tuple(field), country="AUS")
    other_field = [RaceRunner(i, f"Other {i}", 3.0) for i in range(1, 7)]
    c = RaceEvent(bookie="tab", event_id="x", race_type="greyhound", venue="Richmond", race_number=8,
                  start_time=START, runners=tuple(other_field), country="NSW")
    d = RaceEvent(bookie="ladbrokes", event_id="y", race_type="greyhound", venue="Richmond", race_number=8,
                  start_time=START, runners=tuple(other_field), country="AUS")
    groups = match_races({"picklebet": [pk], "tab": [a, c], "ladbrokes": [b, d]})
    found = [(s.representative().venue, o.representative().venue) for s, o in suspect_splits(groups)]
    assert found == [("Sandowne", "Sandown Park")]  # Richmond has a different field: not flagged


class _FlakyClient:
    """A racing client whose first fetch raises something odd, then works."""

    name = "tab"

    def __init__(self):
        self.calls = 0

    def fetch_racing_board(self):
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("boom")
        return [_race("tab", [_runner(1, 3.0)])]


def test_racing_store_drops_jumped_races_and_survives_errors(monkeypatch):
    import threading
    import time as _time

    import bookviewer.web.racing_store as rs

    monkeypatch.setattr(rs, "supports_racing", lambda c: True)
    monkeypatch.setattr(rs, "_poll_interval", lambda *a, **kw: 0.01)
    client = _FlakyClient()
    store = rs.RacingStore(clients=[client])
    t = threading.Thread(target=store._poll_loop, args=(client,), daemon=True)
    t.start()
    deadline = _time.time() + 5
    while client.calls < 3 and _time.time() < deadline:
        _time.sleep(0.02)
    store.stop()
    t.join(2)
    assert client.calls >= 3 and store.statuses()["tab"].ok  # recovered after the failure
    # START is in the past relative to "now", so the race is long jumped: gone.
    assert store.raw_snapshot() == {"tab": []}


def _playup_index(*races):
    """A /v1/races index page: (id, start, status id) per race."""
    return {"data": [
        {"id": rid, "attributes": {"start_time": start.isoformat(), "race_type": {"id": 1},
                                   "status": {"id": status}, "meeting": {"country": {"code": "AU"}}}}
        for rid, start, status in races
    ], "meta": {"pagination": {"total_pages": 1}}}


def _fake_playup(monkeypatch, index_ref, calls, bulk_leaves_out=(), bulk_fails=False):
    """A PlayupClient whose _get serves the index, the bulk-priced index
    (filter[id]) and the per-race detail; `calls` records each as
    "index" / "bulk:<ids>" / "/races/<id>"."""
    import bookviewer.bookies.playup as pu

    def fake_get(self, path, params):
        if path == "/races" and "filter[id]" in params:
            ids = params["filter[id]"].split(",")
            calls.append("bulk:" + ",".join(ids))
            if bulk_fails:
                raise RuntimeError("429")
            return {"data": [{"id": rid, "relationships": {"selections": {"data": []}}}
                             for rid in ids if rid not in bulk_leaves_out]}
        if path == "/races":
            calls.append("index")
            return index_ref[0]
        calls.append(path)
        return {"data": {"id": path.rsplit("/", 1)[-1]}}

    monkeypatch.setattr(pu.PlayupClient, "_get", fake_get)
    monkeypatch.setattr(pu, "_to_race_event",
                        lambda detail, race_type: dataclass_replace(_race("playup", []), event_id=str(detail["data"]["id"])))
    return pu.PlayupClient()


def test_playup_reuses_far_out_race_details(monkeypatch):
    now = datetime.now(timezone.utc)
    soon, later = now + timedelta(minutes=5), now + timedelta(hours=3)
    index, calls = [_playup_index((1, soon, 1), (2, later, 1))], []
    client = _fake_playup(monkeypatch, index, calls)
    assert [e.event_id for e in client.fetch_racing_board()] == ["1", "2"]
    assert calls == ["index", "bulk:1,2"]  # one bulk call prices both -- no per-race detail
    calls.clear()
    board = client.fetch_racing_board()
    assert [e.event_id for e in board] == ["1", "2"]  # both still on the board, soonest first
    assert calls == ["index", "bulk:1"]  # only the near-jump race was re-priced
    assert {(e.book_open, e.book_status) for e in board} == {(True, "Open")}


def test_playup_bulk_prices_in_batches_and_falls_back_per_race(monkeypatch):
    """Due races are priced _RACING_BULK_BATCH at a time on the index route; a
    race a reply leaves out gets its own detail call, but a FAILED bulk call
    (a 429) is never turned into a burst of per-race calls."""
    import bookviewer.bookies.playup as pu

    monkeypatch.setattr(pu, "_RACING_BULK_BATCH", 2)
    now = datetime.now(timezone.utc)
    index, calls = [_playup_index(*((i, now + timedelta(minutes=i), 1) for i in (1, 2, 3)))], []
    client = _fake_playup(monkeypatch, index, calls, bulk_leaves_out={"2"})
    assert [e.event_id for e in client.fetch_racing_board()] == ["1", "2", "3"]
    assert calls == ["index", "bulk:1,2", "bulk:3", "/races/2"]

    calls = []
    client = _fake_playup(monkeypatch, index, calls, bulk_fails=True)
    with pytest.raises(RuntimeError):  # every price fetch failed: the board goes red, not empty
        client.fetch_racing_board()
    assert calls == ["index", "bulk:1,2", "bulk:3"]


def test_playup_bulk_reply_splits_into_detail_shaped_races():
    """A bulk reply splits into one /v1/races/{id}-shaped payload per race, and a
    race whose selections or prices don't all resolve is left out rather than
    priced from a partial field."""
    from bookviewer.bookies.playup import _bulk_race_details, _to_race_event

    def sel(sid, number, win):
        return {"type": "selections", "id": sid,
                "attributes": {"name": f"R{number}", "number": number, "barrier": number, "status": {"id": 1}},
                "relationships": {"prices": {"data": [{"type": "prices", "id": f"p{sid}"}]}}}

    def price(sid, win):
        return {"type": "prices", "id": f"p{sid}",
                "attributes": {"d_price": win, "product": {"name": "Fixed Price"}, "bet_type": {"name": "Win"}}}

    def race(rid, sids):
        return {"type": "races", "id": rid,
                "attributes": {"race_number": int(rid), "start_time": "2026-10-17T05:00:00+00:00",
                               "meeting": {"name": "Ascot", "country": {"code": "AU"}}},
                "relationships": {"selections": {"data": [{"type": "selections", "id": s} for s in sids]}}}

    payload = {
        "data": [race("1", ["a", "b"]), race("2", ["c"])],
        "included": [sel("a", 1, 3.0), price("a", 3.0), sel("b", 2, 5.5), price("b", 5.5), sel("c", 1, 2.0)],
    }  # race 2's selection c has no price object -> incomplete
    split = _bulk_race_details(payload)
    assert list(split) == ["1"]
    event = _to_race_event(split["1"], "thoroughbred")
    assert [(r.number, r.win_odds) for r in event.runners] == [(1, 3.0), (2, 5.5)]
    assert (event.venue, event.race_number, event.country) == ("Ascot", 1, "AU")


def test_playup_keeps_a_closed_race_marked_shut_without_a_detail_call(monkeypatch):
    """PlayUp flips a race's status to Closed (2) at the jump: it stays on the
    board from its last open detail, marked closed, at no extra request. A race
    never seen open, or one past Closed (interim/paid), isn't shown."""
    now = datetime.now(timezone.utc)
    start = now - timedelta(minutes=1)
    index, calls = [_playup_index((1, start, 1))], []
    client = _fake_playup(monkeypatch, index, calls)
    assert [e.book_open for e in client.fetch_racing_board()] == [True]
    index[0] = _playup_index((1, start, 2), (2, start, 2), (3, start, 5))
    calls.clear()
    board = client.fetch_racing_board()
    assert [(e.event_id, e.book_open, e.book_status) for e in board] == [("1", False, "Closed")]
    assert calls == ["index"]


def test_history_records_the_real_jump_window(history):
    """The actual off comes from Betfair's market state (RaceEvent.off), not
    the scheduled start_time (races often go late). It's kept as the window
    between the last open poll and the first off one; a book that doesn't
    report it (off=None) never sets or moves it."""
    t = START.timestamp()
    history.record_board("tab", [_race("tab", [_runner(1, 3.0)])], now=t + 60)  # off=None
    history.record_board("betfair", [_race("betfair", [_runner(1, 3.0, lay=3.1)], off=False)], now=t + 75)
    history.record_board("betfair", [_race("betfair", [_runner(1, None)], off=True)], now=t + 80)
    history.record_board("betfair", [_race("betfair", [_runner(1, None)], off=True)], now=t + 85)
    history.record_board("tab", [_race("tab", [_runner(1, 3.0)])], now=t + 90)
    row = history.race(race_key(_race("tab", [])))
    assert (row["jump_after"], row["jump_ts"]) == (int(t + 75), int(t + 80))


def test_history_jump_superseded_when_a_suspension_reopens(history):
    """A pre-race suspension (late scratching) reads as off; when the market
    reopens, the later real off replaces it."""
    t = START.timestamp()
    for dt, off in ((-60, False), (-55, True), (-50, False), (20, False), (25, True)):
        history.record_board("betfair", [_race("betfair", [_runner(1, None)], off=off)], now=t + dt)
    row = history.race(race_key(_race("tab", [])))
    assert (row["jump_after"], row["jump_ts"]) == (int(t + 20), int(t + 25))


def test_history_jump_first_seen_off_keeps_an_earlier_window(history, tmp_path):
    """After a restart the first poll may already see the race off with no open
    sighting this run -- it must not overwrite the window recorded before."""
    t = START.timestamp()
    history.record_board("betfair", [_race("betfair", [_runner(1, 3.0)], off=False)], now=t + 10)
    history.record_board("betfair", [_race("betfair", [_runner(1, None)], off=True)], now=t + 15)
    history.close()
    again = RacingHistory(history.path)
    again.record_board("betfair", [_race("betfair", [_runner(1, None)], off=True)], now=t + 60)
    row = again.race(race_key(_race("tab", [])))
    again.close()
    assert (row["jump_after"], row["jump_ts"]) == (int(t + 10), int(t + 15))


def test_history_jump_without_an_open_sighting(history):
    t = START.timestamp()
    history.record_board("betfair", [_race("betfair", [_runner(1, None)], off=True)], now=t + 30)
    row = history.race(race_key(_race("tab", [])))
    assert (row["jump_after"], row["jump_ts"]) == (None, int(t + 30))


@pytest.mark.parametrize("first_seen,at_off", [(-60, False), (-16, False), (-8, True)])
def test_history_flags_an_arb_that_appeared_at_the_off(history, first_seen, at_off):
    """Betfair can suspend a second or two after the race has started, trading
    in running while still OPEN/pre-play; an arb born in the last seconds
    before the recorded off is flagged, not trusted (racing_render.AT_OFF_SECONDS)."""
    off = int(START.timestamp())
    corp = _race("ladbrokes", [_runner(1, 10.0), _runner(2, 1.5)])
    bf = lambda o: _race("betfair", [_runner(1, 4.9, lay=6.8), _runner(2, 1.5, lay=1.52)], off=o)
    history.record_board("betfair", [bf(False)], now=off - 70)
    history.record_groups(match_races({"ladbrokes": [corp], "betfair": [bf(False)]}), now=off + first_seen)
    history.record_board("betfair", [bf(True)], now=off)
    (arb,) = history_race_payload(history.race(race_key(corp)), ["betfair", "ladbrokes"])["arbs"]
    assert arb["at_off"] is at_off


# -- the board past the jump -------------------------------------------------


def _at(minutes, **kw):
    return dataclass_replace(_race("tab", [_runner(1, 3.0)], **kw), start_time=datetime.now(UTC) + timedelta(minutes=minutes))


def test_store_keeps_a_late_race_until_it_actually_goes(monkeypatch):
    """Races go late (Gatton R3, 2026-10-16: 285s): a race past its scheduled
    time that Betfair hasn't reported off stays on the board and keeps the fast
    cadence; once off it stays RACING_POST_OFF_KEEP, then goes."""
    import bookviewer.web.racing_store as rs
    from bookviewer.racing import RACING_POST_OFF_KEEP, race_key as rk

    now = datetime.now(UTC)
    late = _at(-5)
    assert rs._on_board(late, {}, now)  # 5 min late, not off: still up
    assert rs._poll_interval([late], {}, now) == rs.POLL_FAST_SECONDS
    assert rs._poll_interval([late], {}, now, fast=1.5) == 1.5
    went = {rk(late): now - timedelta(minutes=1)}
    assert rs._on_board(late, went, now)  # just off: kept, still polled hard
    assert rs._poll_interval([late], went, now) == rs.POLL_FAST_SECONDS
    gone = {rk(late): now - RACING_POST_OFF_KEEP - timedelta(seconds=1)}
    assert not rs._on_board(late, gone, now)
    assert rs._poll_interval([late], gone, now) == rs.POLL_SLOW_SECONDS  # nothing left to watch
    assert not rs._on_board(_at(-16), {}, now)  # the outer bound when nobody reports the off


def test_history_freezes_closing_at_the_off_and_ticks_on(history):
    """Once Betfair reports the race off, a corporate still quoting can't move
    its closing price; its changes keep ticking (every TICK_POST_OFF_INTERVAL)
    for the after-the-off record, as do Betfair's in-running ip_back/ip_lay."""
    from bookviewer.racing_history import TICK_POST_OFF_INTERVAL

    t = START.timestamp()
    history.record_board("tab", [_race("tab", [_runner(1, 3.0)])], now=t - 20)
    history.record_board("betfair", [_race("betfair", [_runner(1, 3.1, lay=3.2)], off=False)], now=t - 10)
    ip = dataclass_replace(_runner(1, None), ip_back=2.0, ip_lay=2.1)
    history.record_board("betfair", [_race("betfair", [ip], off=True)], now=t)
    history.record_board("tab", [_race("tab", [_runner(1, 3.4)])], now=t + 3)
    history.record_board("tab", [_race("tab", [_runner(1, 3.6)])], now=t + 3 + TICK_POST_OFF_INTERVAL)
    data = history.race(race_key(_race("tab", [])))
    closing = {(c["book"], c["market"]): c["price"] for c in data["closing"]}
    assert closing[("tab", "win")] == 3.0  # frozen at the off
    assert closing[("betfair", "lay")] == 3.2 and ("betfair", "ip_lay") not in closing
    tab_ticks = [x["price"] for x in data["ticks"] if x["book"] == "tab" and x["market"] == "win"]
    assert tab_ticks == [3.0, 3.4, 3.6]
    assert [x["price"] for x in data["ticks"] if x["market"] == "ip_lay"] == [2.1]


def test_history_logs_post_off_edges_apart_from_arbs(history):
    """A corporate still showing a price above Betfair's in-running lay is logged
    as "win_post_off" -- shown in its own panel, never counted as an arb."""
    corp = _race("ladbrokes", [_runner(1, 10.0), _runner(2, 1.5)])
    bf = _race("betfair", [dataclass_replace(_runner(1, None), ip_back=4.9, ip_lay=6.8),
                           dataclass_replace(_runner(2, None), ip_back=1.5, ip_lay=1.6)], off=True)
    history.record_board("betfair", [_race("betfair", [_runner(1, 9.0, lay=9.4)], off=False)], now=START.timestamp() - 5)
    history.record_board("betfair", [bf], now=START.timestamp())
    history.record_groups(match_races({"ladbrokes": [corp], "betfair": [bf]}), now=START.timestamp() + 2)
    (arb,) = history.race(race_key(corp))["arbs"]
    assert arb["market"] == "win_post_off" and (arb["best_back"], arb["best_lay"]) == (10.0, 6.8)
    payload = history_race_payload(history.race(race_key(corp)), ["betfair", "ladbrokes"])
    assert payload["arbs"] == [] and payload["post_off"][0]["after_off"] == 2
    (row,) = history.list_races(0, 2**31)
    assert row["arb_count"] == 0


def test_store_unreported_race_keeps_the_short_grace():
    """A race no book reports the off of (Betfair doesn't list it, or it closed
    and left Betfair's listing before the store saw it go) can't be told late
    from gone -- it goes RACING_UNREPORTED_GRACE past its time, as before."""
    import bookviewer.web.racing_store as rs
    from bookviewer.racing import race_key as rk

    now = datetime.now(UTC)
    late = _at(-5)
    assert not rs._on_board(late, {}, now, reported=set())
    assert rs._on_board(late, {}, now, reported={rk(late)})  # Betfair still shows it: late, stays
    assert rs._on_board(_at(-2), {}, now, reported=set())


def test_history_keeps_closing_frozen_across_a_restart(tmp_path):
    """A race already recorded off stays off after a restart, before Betfair's
    first poll of the new run lands."""
    now = datetime.now(UTC).timestamp()
    race = lambda **kw: dataclass_replace(_race("tab", [_runner(1, 3.0)], **kw), start_time=datetime.now(UTC))
    h = RacingHistory(tmp_path / "h.sqlite3")
    h.record_board("tab", [race()], now=now - 20)
    h.record_board("betfair", [dataclass_replace(race(off=False), bookie="betfair")], now=now - 10)
    h.record_board("betfair", [dataclass_replace(race(off=True), bookie="betfair")], now=now - 5)
    h.close()
    again = RacingHistory(tmp_path / "h.sqlite3")
    moved = dataclass_replace(race(), runners=(_runner(1, 4.0),))
    again.record_board("tab", [moved], now=now)
    (row,) = [c for c in again.race(race_key(race()))["closing"] if c["book"] == "tab" and c["market"] == "win"]
    again.close()
    assert row["price"] == 3.0


def test_history_book_close_brackets_each_books_close_against_the_off(history):
    """Each book's own open flag (RaceEvent.book_open): the last poll it said
    open and the first after that it said closed, so the close-lag report can
    put it against Betfair's off. A book with no flag records nothing."""
    t = START.timestamp()
    history.record_board("betfair", [_race("betfair", [_runner(1, 3.0, lay=3.1)], off=False)], now=t + 5)
    history.record_board("tab", [_race("tab", [_runner(1, 3.0)], book_open=True, book_status="Open")], now=t + 6)
    history.record_board("betfair", [_race("betfair", [_runner(1, None)], off=True)], now=t + 10)
    history.record_board("tab", [_race("tab", [_runner(1, 3.0)], book_open=True, book_status="Open")], now=t + 22)
    history.record_board("tab", [_race("tab", [_runner(1, 3.0)], book_open=False, book_status="Closed")], now=t + 27)
    history.record_board("tab", [_race("tab", [_runner(1, 3.0)], book_open=False, book_status="Paying")], now=t + 90)
    history.record_board("sportsbet", [_race("sportsbet", [_runner(1, 3.0)])], now=t + 30)  # no flag
    rows = history.close_lag(int(t) - 3600, int(t) + 3600)
    assert [(r["book"], r["last_open_ts"] - r["jump_ts"], r["closed_ts"] - r["jump_ts"], r["closed_status"]) for r in rows] == [
        ("tab", 12, 17, "Closed")  # first closed sighting kept, not the later "Paying"
    ]
    payload = history_race_payload(history.race(race_key(_race("tab", []))), ["tab", "betfair"])
    assert [(b["book"], b["open_after"], b["closed_by"]) for b in payload["book_close"]] == [("Tab", 12, 17)]


def test_history_book_close_reopen_supersedes_an_early_suspension(history):
    """A pre-race suspension that reopens (late scratching) is superseded: the
    record is the LAST open sighting and the close after it."""
    t = START.timestamp()
    for dt, is_open in ((-90, True), (-60, False), (-30, True), (8, True), (14, False)):
        history.record_board("tab", [_race("tab", [_runner(1, 3.0)], book_open=is_open)], now=t + dt)
    row = history.race(race_key(_race("tab", [])))["book_close"][0]
    assert (row["last_open_ts"], row["closed_ts"]) == (int(t + 8), int(t + 14))


def test_history_book_close_only_refreshes_open_near_the_off(history):
    """Far from the jump only open/closed changes are written (the open time is
    rewritten every poll only within BOOK_CLOSE_WATCH of the start or once off)."""
    from bookviewer.racing_history import BOOK_CLOSE_WATCH

    t = START.timestamp()
    far = t - BOOK_CLOSE_WATCH - 600
    history.record_board("tab", [_race("tab", [_runner(1, 3.0)], book_open=True)], now=far)
    history.record_board("tab", [_race("tab", [_runner(1, 3.0)], book_open=True)], now=far + 60)
    row = history.race(race_key(_race("tab", [])))["book_close"][0]
    assert row["last_open_ts"] == int(far)
    history.record_board("tab", [_race("tab", [_runner(1, 3.0)], book_open=True)], now=t - 30)
    row = history.race(race_key(_race("tab", [])))["book_close"][0]
    assert row["last_open_ts"] == int(t - 30)


def test_history_book_close_uses_when_the_status_was_read(history):
    """A status read from a listing at the start of a long poll is stamped with
    its own time (book_status_at), not when the board finished recording."""
    t = START.timestamp()
    history.record_board("tab", [_race("tab", [_runner(1, 3.0)], book_open=True, book_status_at=t + 1.4)], now=t + 9)
    history.record_board("tab", [_race("tab", [_runner(1, 3.0)], book_open=False, book_status_at=t + 6.2)], now=t + 14)
    row = history.race(race_key(_race("tab", [])))["book_close"][0]
    assert (row["last_open_ts"], row["closed_ts"]) == (int(t + 1), int(t + 6))


def test_record_groups_returns_live_arbs_and_alerts_skip_stale(history):
    from bookviewer.web.racing_render import arb_alerts

    corp = _race("ladbrokes", [_runner(1, 4.0), _runner(2, 1.5)])
    bf = _race("betfair", [_runner(1, 3.0, lay=3.0), _runner(2, 1.5, lay=1.52)])
    groups = match_races({"ladbrokes": [corp], "betfair": [bf]})
    live = history.record_groups(groups, now=1000, book_ages={"ladbrokes": 5})
    (a,) = [x for x in live if x["market"] == "win"]
    assert (a["number"], a["back_book"], a["back"], a["lay"]) == (1, "ladbrokes", 4.0, 3.0)
    (alert,) = [x for x in arb_alerts(live) if x.key[3] == "win"]
    assert alert.path.startswith("/racing/race?key=") and alert.headline == "WIN #1 @ 4.00"
    # The same arb against a back book that's stopped refreshing doesn't alert.
    stale = history.record_groups(groups, now=1010, book_ages={"ladbrokes": 240})
    assert stale and arb_alerts(stale) == []


def test_arb_close_change_says_what_moved():
    from bookviewer.web.racing_render import arb_close_change

    def board(back, lay, **corp_kw):
        corp = _race("ladbrokes", [_runner(1, back)], **corp_kw)
        bf = _race("betfair", [_runner(1, 3.0, lay=lay)])
        return {g.key: g for g in match_races({"ladbrokes": [corp], "betfair": [bf]})}

    groups = board(4.0, 3.0)
    key = ("racing", next(iter(groups)), 1, "win")
    shown = ("ladbrokes", 4.0, 3.0)
    assert arb_close_change(key, shown, board(3.5, 3.0), {}) == "Ladbrokes 4.00 → 3.50"
    assert arb_close_change(key, shown, board(3.5, 3.6), {}) == "Ladbrokes 4.00 → 3.50 · lay 3.00 → 3.60"
    assert arb_close_change(key, shown, board(4.0, 3.0, book_open=False), {}) == "Ladbrokes closed betting"
    assert arb_close_change(key, shown, groups, {"ladbrokes": 200}) == "Ladbrokes price stale (200s old)"
    assert arb_close_change(key, shown, {}, {}) == "race left the board"


def test_alert_follows_the_arb_when_the_best_back_book_changes():
    """Caught live 2026-10-17: Sportsbet 4.00 came in to 3.80, level with Betr,
    against a 3.40 lay -- still an arb, but the best back book changed hands,
    so the Sportsbet card greyed and a 'new' Betr card fired. The alert is the
    arb (race/runner/market); the back book is one of its refreshed details,
    and on a tie it stays with the book it was already shown against."""
    from bookviewer.racing_history import live_arbs
    from bookviewer.web.racing_render import arb_alerts

    def board(sportsbet, betr):
        races = {  # Betr first: with no preference a tie goes to it
            "betr": [_race("betr", [_runner(1, betr)])],
            "sportsbet": [_race("sportsbet", [_runner(1, sportsbet)])],
            "betfair": [_race("betfair", [_runner(1, 3.3, lay=3.4)])],
        }
        return match_races(races)

    (first,) = arb_alerts([a for a in live_arbs(board(4.0, 3.8)) if a["market"] == "win"])
    assert first.detail == ("sportsbet", 4.0, 3.4)
    prefer = {(first.key[1], 1, "win"): "sportsbet"}
    # Sportsbet comes in level with Betr: same arb, still Sportsbet.
    assert [a["back_book"] for a in live_arbs(board(3.8, 3.8)) if a["market"] == "win"] == ["betr"]
    (tied,) = arb_alerts([a for a in live_arbs(board(3.8, 3.8), prefer=prefer) if a["market"] == "win"])
    assert tied.key == first.key and tied.detail == ("sportsbet", 3.8, 3.4)
    # Betr is strictly better: the same arb, now backed at Betr.
    (moved,) = arb_alerts([a for a in live_arbs(board(3.7, 3.8), prefer=prefer) if a["market"] == "win"])
    assert moved.key == first.key and moved.detail == ("betr", 3.8, 3.4)


def test_race_arbs_feeds_the_live_sheet_past_arbs(history):
    from bookviewer.web.racing_render import history_arb_rows

    corp = lambda p: _race("ladbrokes", [_runner(1, p), _runner(2, 1.5)])
    bf = _race("betfair", [_runner(1, 3.0, lay=3.0), _runner(2, 1.5, lay=1.52)])
    history.record_groups(match_races({"ladbrokes": [corp(4.0)], "betfair": [bf]}), now=1000)
    # Gone off the board since -- still listed.
    history.record_groups(match_races({"ladbrokes": [corp(2.5)], "betfair": [bf]}), now=1010)
    data = history.race_arbs(race_key(bf))
    names = {x["number"]: x["name"] for x in data["runners"]}
    rows = history_arb_rows(data, names)
    assert [(r["number"], r["market"], r["back_book_key"], r["best_back"]) for r in rows] == [
        (1, "win", "ladbrokes", 4.0)
    ]
    assert rows == history_race_payload(history.race(race_key(bf)), ["betfair", "ladbrokes"])["arbs"]
    assert history.race_arbs("nope") is None


def test_a_poll_wakes_the_alert_check_only_when_the_board_changes(monkeypatch):
    import bookviewer.web.racing_store as rs

    monkeypatch.setattr(rs, "supports_racing", lambda c: True)
    monkeypatch.setattr(rs, "_poll_interval", lambda *a, **kw: 0)

    class _Client:
        name = "tab"
        price = 3.0

        def fetch_racing_board(self):
            return [_race("tab", [_runner(1, self.price)])]

    client = _Client()
    store = rs.RacingStore(clients=[client])
    store._poll_once(client, 0.0)
    assert store._board_changed.is_set()  # first board: changed
    store._board_changed.clear()
    store._poll_once(client, 0.0)
    assert not store._board_changed.is_set()  # same prices: no check
    client.price = 3.2
    store._poll_once(client, 0.0)
    assert store._board_changed.is_set()

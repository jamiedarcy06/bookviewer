"""4casters exchange client (bookies/fourcasters.py): book semantics pinned
from the live NBA board on 2026-11-04 (see the module docstring)."""
import threading
import time
from datetime import datetime, timezone

from bookviewer.arb import after_fee_price
from bookviewer.bookies.fourcasters import _Feed, best_quote, build_board

NOW = datetime(2026, 11, 4, 12, 0, tzinfo=timezone.utc)
HOME, AWAY = "61a31290d819546d4cdea5ec", "61a4e41ba0453ec3ab800e94"


def _order(kind, odds, untaken, **kw):
    return {"type": kind, "odds": odds, "sumUntaken": untaken, "bet": 1.0, **kw}


def _game(**arrays):
    return {
        "id": "g1", "league": "NBA", "sport": "basketball", "start": "2026-11-05T03:40:00.000Z",
        "live": False, "ended": False, "isMarketOpen": True, "parentGameID": None,
        "participants": [
            {"id": AWAY, "longName": "Miami Heat", "homeAway": "away"},
            {"id": HOME, "longName": "Los Angeles Clippers", "homeAway": "home"},
        ],
        **arrays,
    }


def _prop(gid, name, over, under):
    return {"id": gid, "league": "NBA-PROPS", "parentGameID": "g1", "eventName": name,
            "start": "2026-11-05T03:40:00.000Z", "live": False, "ended": False, "participants": [],
            "over": over, "under": under}


def _feed(*snapshots):
    f = _Feed.__new__(_Feed)
    f._lock, f.games, f.slices, f.version, f._league_of = threading.Lock(), {}, {}, {}, {}
    f.game_version = {}
    for league, games, sent in snapshots:
        f.apply_snapshot(league, games, sent)
    return f


def test_best_quote_sums_size_at_the_best_price_only():
    orders = [_order("moneyline", -185, 154.16), _order("moneyline", -185, 31.93), _order("moneyline", -188, 1880)]
    ask, size = best_quote(orders)
    assert abs(ask - 185 / 285) < 1e-9 and size == 186.09
    expired = [{**orders[0], "expiry": "2000-01-01T00:00:00.000Z"}]
    assert best_quote(expired) == (None, None)


def test_board_moneyline_spread_total_and_props():
    g = _game(
        awayMoneylines=[_order("moneyline", -185, 154.16, participantID=AWAY)],
        homeMoneylines=[_order("moneyline", 180, 982.83, participantID=HOME)],
        homeSpreads=[_order("spread", 103, 728.49, participantID=HOME, spread=4.5)],
        awaySpreads=[_order("spread", -114, 430.78, participantID=AWAY, spread=-4.5)],
        over=[_order("total", -145, 459.67, OU="over", total=230.5)],
        under=[_order("total", 131, 325.97, OU="under", total=230.5)],
    )
    p = _prop("p1", "PELLE LARSSON (POINTS)", [_order("total", 102, 609.64, OU="over", total=11.5)],
              [_order("total", -115, 180.95, OU="under", total=11.5)])
    t = _prop("p2", "MIAMI HEAT (TEAM TOTAL POINTS)", [_order("total", 103, 50.0, OU="over", total=119.5)], [])
    f = _feed(("NBA", [g], 0.0), ("NBA-PROPS", [p, t], 0.0))
    _stamp, games, slices = f.read(("NBA", "NBA-PROPS"))
    events, props = build_board("nba", games, slices, now=NOW)
    assert len(events) == 1 and events[0].side_a == "Los Angeles Clippers"
    cats = {c.align_key: c for c in props["g1"]}
    ml = {o.label: o for o in cats["match_winner"].lines[0].outcomes}
    heat = ml["Miami Heat"]
    assert abs(heat.executable_price - (1 + 100 / 185)) < 1e-9 and heat.available_size == 154.16
    # ask 64.9% (its own -185), bid 1 - the Clippers' +180 ask = 64.3%.
    assert heat.display_percent.endswith("(64.3%@64.9%)")
    sp = {o.label: o.available_size for o in cats["nba_line"].lines[0].outcomes}
    assert sp == {"Los Angeles Clippers +4.5": 728.49, "Miami Heat -4.5": 430.78}
    assert [o.label for o in cats["nba_total_points"].lines[0].outcomes] == ["Over 230.5", "Under 230.5"]
    assert [o.label for o in cats["nba_player_points"].lines[0].outcomes] == ["Pelle Larsson Over 11.5", "Pelle Larsson Under 11.5"]
    assert [o.label for o in cats["nba_team_total_points"].lines[0].outcomes] == ["Miami Heat Over 119.5"]


def test_stream_replaces_a_slice_and_snapshot_never_rolls_it_back():
    g = _game(over=[_order("total", -145, 459.67, OU="over", total=230.5)])
    f = _feed(("NBA", [g], 0.0))
    # The stream says that line's only order went (0 orders = cancelled).
    f.apply_update({"gameID": "g1", "type": "total", "OU": "over", "total": 230.5, "sideOrders": []})
    assert f.slices[("g1", "total", "over", 230.5)][0] == []
    # A snapshot requested before that update must not resurrect the order.
    f.apply_snapshot("NBA", [g], time.time() - 60)
    assert f.slices[("g1", "total", "over", 230.5)][0] == []
    # A newer snapshot is authoritative.
    f.apply_snapshot("NBA", [g], time.time() + 1)
    assert len(f.slices[("g1", "total", "over", 230.5)][0]) == 1


def test_one_percent_commission_on_winnings():
    assert abs(after_fee_price("fourcasters", 2.0) - 1.99) < 1e-12


def test_client_builds_per_game_and_rebuilds_only_what_moved(monkeypatch):
    """FourcastersClient's per-game build (2026-11-06: the league-wide cache
    rebuilt every game on every order update) equals the whole-league
    build_board, reuses an unmoved game's objects, and rebuilds a game when
    one of its child prop games' books moves."""
    from bookviewer.bookies import fourcasters as fc

    def board_feed():
        g = _game(awayMoneylines=[_order("moneyline", -185, 154.16, participantID=AWAY)],
                  homeMoneylines=[_order("moneyline", 180, 982.83, participantID=HOME)])
        g2 = {**_game(awayMoneylines=[_order("moneyline", -120, 50.0, participantID=AWAY)],
                      homeMoneylines=[_order("moneyline", 105, 60.0, participantID=HOME)]), "id": "g2"}
        p = _prop("p1", "PELLE LARSSON (POINTS)", [_order("total", 102, 609.64, OU="over", total=11.5)],
                  [_order("total", -115, 180.95, OU="under", total=11.5)])
        f = _feed(("NBA", [g, g2], 0.0), ("NBA-PROPS", [p], 0.0))
        f.ready = threading.Event()
        f.ready.set()
        return f

    f = board_feed()
    monkeypatch.setattr(fc, "_shared_feed", lambda: f)
    monkeypatch.setattr(fc, "datetime", type("D", (), {"now": staticmethod(lambda tz=None: NOW),
                                                        "fromisoformat": staticmethod(datetime.fromisoformat)}))
    client = fc.FourcastersClient()
    events, props = client.fetch_nba_board()
    _s, games, slices = f.read(("NBA", "NBA-PROPS"))
    full_events, full_props = build_board("nba", games, slices, now=NOW)
    assert sorted(e.event_id for e in events) == sorted(e.event_id for e in full_events)
    assert props == full_props
    assert client.fetch_nba_board()[1]["g1"] is props["g1"]  # nothing moved: same objects
    f.apply_update({"gameID": "p1", "type": "total", "OU": "over", "total": 11.5,
                    "sideOrders": [_order("total", 110, 99.0, OU="over", total=11.5)]})
    _e, props2 = client.fetch_nba_board()
    assert props2["g2"] is props["g2"]  # untouched game reused
    assert props2["g1"] is not props["g1"]  # its child prop moved: rebuilt
    over = next(o for c in props2["g1"] if c.align_key == "nba_player_points" for o in c.lines[0].outcomes
                if "Over" in o.label)
    assert over.available_size == 99.0

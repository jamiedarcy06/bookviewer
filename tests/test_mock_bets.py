import pytest

from bookviewer.mock_bets import MockBets


def _detail():
    return {
        "outcome": "Lakers", "opposite": "Celtics", "market": "Moneyline", "fair_prob": 0.5,
        "books": [
            {"bookie": "sportsbet", "price": 2.1, "net_price": None, "fair_prob": 0.5, "ev": 0.05,
             "kelly_stake": 45.45, "depth": None, "bettable": True},
            {"bookie": "pinnacle", "price": 1.95, "bettable": False},
        ],
    }


def test_add_list_delete(tmp_path):
    db = MockBets(tmp_path / "m.sqlite3")
    saved = db.add(sport="nba", match_key="k1", align_key="match_winner", outcome="Lakers",
                   bookie="sportsbet", detail=_detail(), match="Lakers v Celtics",
                   start="2026-11-07T00:00:00+00:00", detail_live=True)
    assert saved["price"] == 2.1 and saved["ev"] == 0.05
    rows = db.recent(with_detail=True)
    assert len(rows) == 1
    r = rows[0]
    assert r["bookie"] == "sportsbet" and r["market"] == "Moneyline" and r["opposite"] == "Celtics"
    assert r["start_ts"] == pytest.approx(1794009600.0)
    assert r["detail"]["books"][1]["bookie"] == "pinnacle"
    assert "detail" not in db.recent()[0]
    assert db.delete(saved["id"]) and db.recent() == []


def test_book_without_price_rejected(tmp_path):
    db = MockBets(tmp_path / "m.sqlite3")
    with pytest.raises(ValueError):
        db.add(sport="nba", match_key="k1", align_key="match_winner", outcome="Lakers",
               bookie="tab", detail=_detail())

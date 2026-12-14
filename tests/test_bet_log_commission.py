"""A won Betfair bet's logged P/L should be net of Betfair's per-sport
commission, since that's what actually lands in the wallet -- see
bet_log.py::_bet_profit. Every other bookie keeps its bet at face value."""
from bookviewer.bet_log import BetEntry, _bet_payout, _bet_profit, _bookie_balances, _summary


def _bet(**kwargs) -> BetEntry:
    defaults = dict(
        id=1,
        created_at="2026-01-01T00:00:00+00:00",
        bookie="betfair",
        sport="tennis",
        match="A v B",
        market="match_winner",
        selection="A",
        price=2.0,
        stake=100.0,
        status="won",
    )
    defaults.update(kwargs)
    return BetEntry(**defaults)


def test_won_betfair_bet_nets_out_commission():
    b = _bet(bookie="betfair", sport="tennis", price=2.0, stake=100.0)
    # gross profit 100, tennis commission 6% -> net 94
    assert _bet_profit(b) == 94.0


def test_won_betfair_nrl_uses_higher_commission():
    b = _bet(bookie="betfair", sport="nrl", price=2.0, stake=100.0)
    assert _bet_profit(b) == 90.0


def test_won_betfair_unknown_sport_stays_gross():
    b = _bet(bookie="betfair", sport="unknown_sport", price=2.0, stake=100.0)
    assert _bet_profit(b) == 100.0


def test_won_non_betfair_bet_stays_gross():
    b = _bet(bookie="sportsbet", sport="tennis", price=2.0, stake=100.0)
    assert _bet_profit(b) == 100.0


def test_lost_bet_costs_full_stake():
    b = _bet(bookie="betfair", status="lost", stake=50.0)
    assert _bet_profit(b) == -50.0


def test_lost_snr_bonus_bet_costs_nothing():
    b = _bet(bookie="betfair", status="lost", stake=50.0, snr_bonus=True)
    assert _bet_profit(b) == 0.0


def test_betfair_payout_is_net_of_commission_regardless_of_status():
    # The /logs Payout column shows this for every bet, open or resolved --
    # a Betfair leg's payout must already be net of commission so it doesn't
    # change the moment the bet resolves to "won".
    won = _bet(bookie="betfair", sport="tennis", price=2.0, stake=100.0, status="won")
    open_ = _bet(bookie="betfair", sport="tennis", price=2.0, stake=100.0, status="open")
    # stake back (100) + net profit (94) = 194.
    assert _bet_payout(won) == 194.0
    assert _bet_payout(open_) == 194.0


def test_non_betfair_payout_stays_gross():
    b = _bet(bookie="sportsbet", sport="tennis", price=2.0, stake=100.0, status="open")
    assert _bet_payout(b) == 200.0


def test_summary_and_bookie_balances_apply_commission():
    bets = [_bet(id=1, bookie="betfair", sport="tennis", price=2.0, stake=100.0, status="won")]
    summary = _summary(bets, [], [])
    assert summary["realized_profit"] == 94.0

    balances = _bookie_balances(bets, [])
    assert len(balances) == 1
    assert balances[0]["bookie"] == "betfair"
    assert balances[0]["realized_profit"] == 94.0
    assert balances[0]["cash_available"] == 94.0

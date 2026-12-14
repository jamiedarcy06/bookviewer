import pandas as pd
import numpy as np

# Load feather files
df_s1 = pd.read_feather('scripts/backtest_s1.feather')
df_s2 = pd.read_feather('scripts/backtest_s2.feather')
df_s3 = pd.read_feather('scripts/backtest_s3.feather')

def evaluate_strategy(df, name):
    print("="*75)
    print(f"STRATEGY: {name.upper()}")
    print("="*75)
    if len(df) == 0:
        print("No trades recorded.")
        return

    n_trades = len(df)
    wins = df['is_winner'].sum()
    win_rate = wins / n_trades

    # Unhedged metrics
    unhedged_pnl = df['unhedged_pnl'].sum()
    unhedged_roi = unhedged_pnl / n_trades

    # Hedged at BSP metrics (net of Betfair commission!)
    # hedge_return is the return per $1 staked
    hedged_pnl = df['hedge_return'].sum()
    hedged_roi = hedged_pnl / n_trades
    hedged_win_trades = (df['hedge_return'] > 0).sum()
    hedged_breakeven_trades = ((df['hedge_return'] >= -0.01) & (df['hedge_return'] <= 0.01)).sum()
    hedged_loss_trades = (df['hedge_return'] < -0.01).sum()

    avg_entry_price = df['entry_price'].mean()
    avg_bsp = df['bsp'].mean()
    avg_clv = df['clv'].mean()

    print(f"Total Trades:           {n_trades}")
    print(f"Backed Runner Wins:     {wins} ({win_rate*100:.1f}%)")
    print(f"Avg Entry Price:        ${avg_entry_price:.2f}")
    print(f"Avg BSP:                ${avg_bsp:.2f}")
    print(f"Avg CLV vs BSP:         {avg_clv*100:+.2f}%")
    print("-" * 50)
    print("HEDGED AT BSP (Net of Commission):")
    print(f"  Total Hedged Return:  {hedged_pnl:+.2f} units (on {n_trades} units staked)")
    print(f"  Hedged ROI per Trade: {hedged_roi*100:+.2f}%")
    print(f"  Profitable Hedges:    {hedged_win_trades} ({hedged_win_trades/n_trades*100:.1f}%)")
    print(f"  Unprofitable Hedges:  {hedged_loss_trades} ({hedged_loss_trades/n_trades*100:.1f}%)")
    print("-" * 50)
    print("UNHEDGED (Outright Backing):")
    print(f"  Total Unhedged PnL:   {unhedged_pnl:+.2f} units")
    print(f"  Unhedged ROI:         {unhedged_roi*100:+.2f}%")

    # Bookmaker breakdown
    book_col = 'book' if 'book' in df.columns else 'laggard'
    print("\nBreakdown by Back Bookmaker:")
    g_book = df.groupby(book_col).agg(
        trades=('is_winner', 'count'),
        wins=('is_winner', 'sum'),
        hedged_roi=('hedge_return', 'mean'),
        unhedged_roi=('unhedged_pnl', 'mean'),
        avg_entry=('entry_price', 'mean'),
        avg_bsp=('bsp', 'mean')
    ).sort_values('trades', ascending=False)
    print(g_book.to_string())

evaluate_strategy(df_s1, "Strategy 1: Cross-Book Contender Steam & Lagging Book Arb")
evaluate_strategy(df_s2, "Strategy 2: Fast Leader (Sportsbet/Lads/TAB) -> Slow Laggard Exploitation")
evaluate_strategy(df_s3, "Strategy 3: Multi-Book Outlier Stale Line at T-2m")

# Combined Portfolio Strategy:
print("\n" + "="*75)
print("COMBINED STRATEGY PORTFOLIO (De-duplicated unique trades)")
print("="*75)
# Merge s1, s2, s3
df_comb = pd.concat([df_s1, df_s2, df_s3]).drop_duplicates(subset=['race', 'number'])
evaluate_strategy(df_comb, "Combined Master Strategy")

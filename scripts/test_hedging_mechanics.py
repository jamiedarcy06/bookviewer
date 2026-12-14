import pandas as pd
import numpy as np

df_s1 = pd.read_feather('scripts/backtest_s1.feather')
df_s2 = pd.read_feather('scripts/backtest_s2.feather')
df_s3 = pd.read_feather('scripts/backtest_s3.feather')
df_comb = pd.concat([df_s1, df_s2, df_s3]).drop_duplicates(subset=['race', 'number'])

print("="*75)
print("HEDGING AT BSP: MATHEMATICAL & EMPIRICAL DECOMPOSITION")
print("="*75)

# Breakdown of trades by CLV vs BSP
df_comb['clv_bin'] = pd.cut(df_comb['clv'],
                            bins=[-np.inf, -0.20, -0.10, 0.0, 0.10, np.inf],
                            labels=['BSP much higher (CLV <-20%)', 'BSP higher (CLV -20% to -10%)',
                                    'BSP slightly higher (-10% to 0%)', 'Beat BSP (CLV 0% to 10%)',
                                    'Beat BSP strongly (CLV > 10%)'])

g_clv = df_comb.groupby('clv_bin', observed=False).agg(
    trades=('is_winner', 'count'),
    wins=('is_winner', 'sum'),
    win_rate=('is_winner', 'mean'),
    hedged_roi=('hedge_return', 'mean'),
    unhedged_roi=('unhedged_pnl', 'mean'),
    avg_entry=('entry_price', 'mean'),
    avg_bsp=('bsp', 'mean')
)
print(g_clv.to_string())

# When we strictly beat BSP (entry_price > bsp):
print("\n" + "="*75)
print("SUBSET: TRADES WHERE CORPORATE PRICE EXCEEDED BSP (CLV > 0)")
print("="*75)
df_beat_bsp = df_comb[df_comb['entry_price'] > df_comb['bsp']]
print(f"Trades beating BSP: {len(df_beat_bsp)} out of {len(df_comb)} ({len(df_beat_bsp)/len(df_comb)*100:.1f}%)")
if len(df_beat_bsp) > 0:
    n = len(df_beat_bsp)
    w = df_beat_bsp['is_winner'].sum()
    h_pnl = df_beat_bsp['hedge_return'].sum()
    u_pnl = df_beat_bsp['unhedged_pnl'].sum()
    print(f"Wins: {w} ({w/n*100:.1f}%)")
    print(f"Avg Entry Price: ${df_beat_bsp['entry_price'].mean():.2f}, Avg BSP: ${df_beat_bsp['bsp'].mean():.2f}")
    print(f"Hedged Return: {h_pnl:+.2f} units | Hedged ROI: {h_pnl/n*100:+.2f}%")
    print(f"Unhedged PnL:  {u_pnl:+.2f} units | Unhedged ROI: {u_pnl/n*100:+.2f}%")

# What signals PREDICT beating BSP?
print("\n" + "="*75)
print("CAN WE PREDICT WHICH TRADES BEAT BSP?")
print("="*75)
# Check Strategy 3 (Outliers) with higher threshold (e.g. p_max / p_med >= 1.20)
df_s3_strong = df_s3[df_s3['entry_price'] >= 1.20 * df_s3['p_med']]
print(f"Strategy 3 with p_max / p_med >= 1.20: {len(df_s3_strong)} trades")
if len(df_s3_strong) > 0:
    n = len(df_s3_strong)
    w = df_s3_strong['is_winner'].sum()
    h_pnl = df_s3_strong['hedge_return'].sum()
    u_pnl = df_s3_strong['unhedged_pnl'].sum()
    print(f"Wins: {w} ({w/n*100:.1f}%)")
    print(f"Avg Entry: ${df_s3_strong['entry_price'].mean():.2f}, Avg BSP: ${df_s3_strong['bsp'].mean():.2f}")
    print(f"Hedged Return: {h_pnl:+.2f} units | Hedged ROI: {h_pnl/n*100:+.2f}%")
    print(f"Unhedged PnL:  {u_pnl:+.2f} units | Unhedged ROI: {u_pnl/n*100:+.2f}%")

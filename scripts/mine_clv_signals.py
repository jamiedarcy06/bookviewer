import pandas as pd
import numpy as np

df = pd.read_feather('scripts/clv_features.feather')
print(f"Loaded {len(df)} runner observations at T-60s.")

# Baseline across all runners
base_clv = df['clv'].mean()
base_beat = (df['clv'] > 0).mean()
print(f"Baseline: Avg CLV = {base_clv*100:+.2f}%, Beat BSP rate = {base_beat*100:.1f}%")

print("\n" + "="*75)
print("1. CLV VS BSP BY ODDS RANGE (Contenders vs Midfield vs Longshots)")
print("="*75)
df['price_bin'] = pd.cut(df['p_max'], bins=[1.0, 2.5, 4.0, 6.0, 10.0, 20.0, np.inf],
                         labels=['Heavy Fav (<=2.5)', 'Fav (2.5-4.0)', 'Contender (4.0-6.0)', 'Midfield (6.0-10.0)', 'Longshot (10.0-20.0)', 'Extreme Longshot (>20)'])
g_price = df.groupby('price_bin', observed=False).agg(
    runners=('clv', 'count'),
    wins=('is_winner', 'sum'),
    win_rate=('is_winner', 'mean'),
    avg_entry=('p_max', 'mean'),
    avg_bsp=('bsp', 'mean'),
    avg_clv=('clv', 'mean'),
    pct_beat_bsp=('clv', lambda x: (x > 0).mean()),
    unhedged_roi=('unhedged_pnl', 'mean')
)
print(g_price.to_string())

print("\n" + "="*75)
print("2. STEAM: HOW MANY BOOKS STEAMED BY >= 15% (While Best Book Lagged <= 2%)")
print("="*75)
df_lag = df[df['best_book_drop'] <= 0.02]
g_steam15 = df_lag[df_lag['p_max'] <= 6.0].groupby('books_steamed_15', observed=False).agg(
    runners=('clv', 'count'),
    wins=('is_winner', 'sum'),
    win_rate=('is_winner', 'mean'),
    avg_entry=('p_max', 'mean'),
    avg_bsp=('bsp', 'mean'),
    avg_clv=('clv', 'mean'),
    pct_beat_bsp=('clv', lambda x: (x > 0).mean()),
    unhedged_roi=('unhedged_pnl', 'mean')
)
print("Contenders (p_max <= 6.0):")
print(g_steam15.to_string())

print("\n" + "="*75)
print("3. SEVERE STEAM: HOW MANY BOOKS STEAMED BY >= 20% (While Best Book Lagged <= 2%)")
print("="*75)
g_steam20 = df_lag[df_lag['p_max'] <= 6.0].groupby('books_steamed_20', observed=False).agg(
    runners=('clv', 'count'),
    wins=('is_winner', 'sum'),
    win_rate=('is_winner', 'mean'),
    avg_entry=('p_max', 'mean'),
    avg_bsp=('bsp', 'mean'),
    avg_clv=('clv', 'mean'),
    pct_beat_bsp=('clv', lambda x: (x > 0).mean()),
    unhedged_roi=('unhedged_pnl', 'mean')
)
print("Contenders (p_max <= 6.0):")
print(g_steam20.to_string())

print("\n" + "="*75)
print("4. CROSS-BOOK SPREAD RATIOS (p_max / p_min on Contenders)")
print("="*75)
# When p_max / p_min is very high, it means some book has cut aggressively while best book has not
df_cont = df[df['p_max'] <= 6.0].copy()
df_cont['ratio_min_bin'] = pd.cut(df_cont['ratio_min'],
                                   bins=[1.0, 1.10, 1.20, 1.30, 1.45, np.inf],
                                   labels=['Tight (1.0-1.10)', 'Moderate (1.10-1.20)', 'Wide (1.20-1.30)', 'Very Wide (1.30-1.45)', 'Extreme (>1.45)'])
g_rmin = df_cont.groupby('ratio_min_bin', observed=False).agg(
    runners=('clv', 'count'),
    wins=('is_winner', 'sum'),
    win_rate=('is_winner', 'mean'),
    avg_entry=('p_max', 'mean'),
    avg_bsp=('bsp', 'mean'),
    avg_clv=('clv', 'mean'),
    pct_beat_bsp=('clv', lambda x: (x > 0).mean()),
    unhedged_roi=('unhedged_pnl', 'mean')
)
print(g_rmin.to_string())

print("\n" + "="*75)
print("5. COMBINED HIGH-CONVICTION SIGNALS (Testing for Positive CLV)")
print("="*75)

# Signal Set A: Heavy Steam (>= 2 books steamed by >= 15% AND p_max <= 5.0 AND best book dropped <= 0.02)
sig_A = df_lag[(df_lag['p_max'] <= 5.0) & (df_lag['books_steamed_15'] >= 2)]
print(f"Signal A (Contender <= 5.0, >= 2 books steamed >= 15%): {len(sig_A)} trades")
if len(sig_A) > 0:
    print(f"  Avg Entry: ${sig_A['p_max'].mean():.2f} | Avg BSP: ${sig_A['bsp'].mean():.2f}")
    print(f"  Avg CLV vs BSP: {sig_A['clv'].mean()*100:+.2f}%")
    print(f"  Beat BSP rate:  {(sig_A['clv'] > 0).mean()*100:.1f}%")
    print(f"  Win Rate:       {sig_A['is_winner'].mean()*100:.1f}%")
    print(f"  Unhedged ROI:   {sig_A['unhedged_pnl'].mean()*100:+.2f}%")
    print(f"  Hedge 0-Comm ROI: {sig_A['hedge_0comm_pnl'].mean()*100:+.2f}%")

# Signal Set B: Wide Corporate Dispersion on Favorites (p_max <= 4.0, ratio_min >= 1.25)
sig_B = df[(df['p_max'] <= 4.0) & (df['ratio_min'] >= 1.25)]
print(f"\nSignal B (Favorite <= 4.0, p_max / p_min >= 1.25): {len(sig_B)} trades")
if len(sig_B) > 0:
    print(f"  Avg Entry: ${sig_B['p_max'].mean():.2f} | Avg BSP: ${sig_B['bsp'].mean():.2f}")
    print(f"  Avg CLV vs BSP: {sig_B['clv'].mean()*100:+.2f}%")
    print(f"  Beat BSP rate:  {(sig_B['clv'] > 0).mean()*100:.1f}%")
    print(f"  Win Rate:       {sig_B['is_winner'].mean()*100:.1f}%")
    print(f"  Unhedged ROI:   {sig_B['unhedged_pnl'].mean()*100:+.2f}%")
    print(f"  Hedge 0-Comm ROI: {sig_B['hedge_0comm_pnl'].mean()*100:+.2f}%")

# Signal Set C: Severe Multi-Book Steam on Contenders (>= 3 books steamed by >= 15%, p_max <= 6.0)
sig_C = df_lag[(df_lag['p_max'] <= 6.0) & (df_lag['books_steamed_15'] >= 3)]
print(f"\nSignal C (Contender <= 6.0, >= 3 books steamed >= 15%): {len(sig_C)} trades")
if len(sig_C) > 0:
    print(f"  Avg Entry: ${sig_C['p_max'].mean():.2f} | Avg BSP: ${sig_C['bsp'].mean():.2f}")
    print(f"  Avg CLV vs BSP: {sig_C['clv'].mean()*100:+.2f}%")
    print(f"  Beat BSP rate:  {(sig_C['clv'] > 0).mean()*100:.1f}%")
    print(f"  Win Rate:       {sig_C['is_winner'].mean()*100:.1f}%")
    print(f"  Unhedged ROI:   {sig_C['unhedged_pnl'].mean()*100:+.2f}%")
    print(f"  Hedge 0-Comm ROI: {sig_C['hedge_0comm_pnl'].mean()*100:+.2f}%")

# Signal Set D: Best book outlier where p_max / p_med >= 1.20 and p_max <= 4.5
sig_D = df[(df['p_max'] <= 4.5) & (df['ratio_med'] >= 1.20)]
print(f"\nSignal D (Contender <= 4.5, p_max / p_med >= 1.20): {len(sig_D)} trades")
if len(sig_D) > 0:
    print(f"  Avg Entry: ${sig_D['p_max'].mean():.2f} | Avg BSP: ${sig_D['bsp'].mean():.2f}")
    print(f"  Avg CLV vs BSP: {sig_D['clv'].mean()*100:+.2f}%")
    print(f"  Beat BSP rate:  {(sig_D['clv'] > 0).mean()*100:.1f}%")
    print(f"  Win Rate:       {sig_D['is_winner'].mean()*100:.1f}%")
    print(f"  Unhedged ROI:   {sig_D['unhedged_pnl'].mean()*100:+.2f}%")
    print(f"  Hedge 0-Comm ROI: {sig_D['hedge_0comm_pnl'].mean()*100:+.2f}%")

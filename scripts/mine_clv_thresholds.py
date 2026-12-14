import pandas as pd
import numpy as np

df = pd.read_feather('scripts/clv_features.feather')

print("="*75)
print("MINING THRESHOLDS FOR POSITIVE CLV (O_back > BSP)")
print("="*75)

# Let's inspect the distribution of CLV across various combinations of:
# 1. p_max threshold (2.0 to 6.0)
# 2. ratio_med threshold (1.05 to 1.30)
# 3. steam threshold (mean_other_drop >= 0.05 to 0.25)
# 4. number of steamed books

results = []
for max_price in [3.0, 4.0, 5.0, 6.0, 8.0]:
    for min_ratio_med in [1.08, 1.12, 1.15, 1.18, 1.22]:
        sub = df[(df['p_max'] <= max_price) & (df['ratio_med'] >= min_ratio_med)]
        if len(sub) >= 5:
            results.append({
                'max_price': max_price,
                'min_ratio_med': min_ratio_med,
                'trades': len(sub),
                'avg_entry': sub['p_max'].mean(),
                'avg_bsp': sub['bsp'].mean(),
                'avg_clv': sub['clv'].mean(),
                'pct_beat_bsp': (sub['clv'] > 0).mean(),
                'win_rate': sub['is_winner'].mean(),
                'unhedged_roi': sub['unhedged_pnl'].mean()
            })

df_res = pd.DataFrame(results)
print("Top 15 Parameter Sets Ranked by Avg CLV vs BSP:")
print(df_res.sort_values('avg_clv', ascending=False).head(15).to_string(index=False))

print("\n" + "="*75)
print("CROSS-BOOK STEAM: Mean Other Books Drop vs CLV")
print("="*75)
# How much did the other corporate books drop on average between T-10m and T-1m?
df_cont = df[(df['p_max'] <= 6.0) & (df['best_book_drop'] <= 0.03)].copy()
df_cont['mean_drop_bin'] = pd.cut(df_cont['mean_other_drop'],
                                  bins=[-np.inf, 0.0, 0.05, 0.10, 0.15, 0.20, np.inf],
                                  labels=['Drift (<=0%)', '0-5%', '5-10%', '10-15%', '15-20%', '>20%'])
g_drop = df_cont.groupby('mean_drop_bin', observed=False).agg(
    trades=('clv', 'count'),
    wins=('is_winner', 'sum'),
    win_rate=('is_winner', 'mean'),
    avg_entry=('p_max', 'mean'),
    avg_bsp=('bsp', 'mean'),
    avg_clv=('clv', 'mean'),
    pct_beat_bsp=('clv', lambda x: (x > 0).mean()),
    unhedged_roi=('unhedged_pnl', 'mean')
)
print(g_drop.to_string())

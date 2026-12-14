import pandas as pd
import numpy as np

# Load extracted datasets
df_bf = pd.read_feather('scripts/bf_steam.feather')
df_cb = pd.read_feather('scripts/cb_steam.feather')
df_lead = pd.read_feather('scripts/lead_follow.feather')

print("="*75)
print("1. BETFAIR STEAM SIGNAL: DOES BETFAIR PRICE DROP PREDICT CORPORATE VALUE?")
print("="*75)

# Steam pct = (p_early - p_late) / p_early on Betfair
# If steam_pct > 0, Betfair shortened (steamed)
# If steam_pct < 0, Betfair drifted

df_bf['steam_bin'] = pd.cut(df_bf['steam_pct'], 
                            bins=[-np.inf, -0.20, -0.10, 0.0, 0.10, 0.20, 0.35, np.inf],
                            labels=['Heavy Drift (<-20%)', 'Drift (-20% to -10%)', 'Slight Drift (-10% to 0%)',
                                    'Slight Steam (0% to 10%)', 'Moderate Steam (10% to 20%)', 'Heavy Steam (20% to 35%)', 'Massive Steam (>35%)'])

# Deduplicate to unique (race, number) for horse-level stats
bf_runner_stats = df_bf.drop_duplicates(subset=['race', 'number'])
g_bf_runner = bf_runner_stats.groupby('steam_bin', observed=False).agg(
    runners=('pnl', 'count'),
    wins=('is_winner', 'sum'),
    win_rate=('is_winner', 'mean'),
    avg_bsp=('bsp', 'mean')
)
print("Runner Outcome by Betfair Price Movement:")
print(g_bf_runner.to_string())

print("\nPerformance of Corporate Bets by Betfair Steam (Corporate Price > Betfair Late Price):")
# Filter: corporate price > p_late (i.e. corporate is lagging behind the steam!)
df_bf_lag = df_bf[df_bf['corp_price'] > df_bf['p_late']]
g_bf_lag = df_bf_lag.groupby('steam_bin', observed=False).agg(
    bets=('pnl', 'count'),
    wins=('is_winner', 'sum'),
    roi=('pnl', lambda x: x.sum() / len(x) if len(x)>0 else 0),
    avg_clv=('clv', 'mean'),
    avg_corp_price=('corp_price', 'mean'),
    avg_bf_late=('p_late', 'mean')
)
print(g_bf_lag.to_string())

print("\n" + "="*75)
print("2. CROSS-BOOK STEAM: CONSENSUS CORPORATE STEAM (NO BETFAIR NEEDED!)")
print("="*75)

print("Performance of betting the lagging corporate book as a function of how many other books steamed:")
df_cb['steamed_books_bin'] = pd.cut(df_cb['num_steamed_books'],
                                    bins=[-1, 0, 1, 2, 4, np.inf],
                                    labels=['0 books steamed', '1 book steamed', '2 books steamed', '3-4 books steamed', '>=5 books steamed'])

g_cb = df_cb.groupby('steamed_books_bin', observed=False).agg(
    bets=('pnl', 'count'),
    wins=('is_winner', 'sum'),
    win_rate=('is_winner', 'mean'),
    roi=('pnl', lambda x: x.sum() / len(x) if len(x)>0 else 0),
    avg_clv=('clv', 'mean'),
    avg_price=('lagging_price', 'mean')
)
print(g_cb.to_string())

# Filter for reasonable odds (p <= 20.0) to avoid extreme longshot noise
print("\nFiltered for lagging_price <= 20.0 (excluding extreme longshots):")
df_cb_sub20 = df_cb[df_cb['lagging_price'] <= 20.0]
g_cb_sub20 = df_cb_sub20.groupby('steamed_books_bin', observed=False).agg(
    bets=('pnl', 'count'),
    wins=('is_winner', 'sum'),
    win_rate=('is_winner', 'mean'),
    roi=('pnl', lambda x: x.sum() / len(x) if len(x)>0 else 0),
    avg_clv=('clv', 'mean'),
    avg_price=('lagging_price', 'mean')
)
print(g_cb_sub20.to_string())

# Performance by lagging book (Who are the most profitable laggards?)
print("\nWhich books are the most profitable LAGGARDS (when >= 2 corporate books steamed & price <= 20)?")
df_cb_active = df_cb[(df_cb['num_steamed_books'] >= 2) & (df_cb['lagging_price'] <= 20.0)]
g_laggards = df_cb_active.groupby('lagging_book', observed=False).agg(
    bets=('pnl', 'count'),
    wins=('is_winner', 'sum'),
    win_rate=('is_winner', 'mean'),
    roi=('pnl', lambda x: x.sum() / len(x) if len(x)>0 else 0),
    avg_clv=('clv', 'mean'),
    avg_price=('lagging_price', 'mean')
).sort_values('bets', ascending=False)
print(g_laggards.to_string())

print("\n" + "="*75)
print("3. LEADER VS LAGGARD DYNAMICS: WHO MOVES THE MARKET?")
print("="*75)

print("Performance by Market Leader (when leader dropped >= 12% and follower hasn't moved, price <= 20):")
g_lead = df_lead[df_lead['follower_price'] <= 20.0].groupby('leader', observed=False).agg(
    bets=('pnl', 'count'),
    wins=('is_winner', 'sum'),
    win_rate=('is_winner', 'mean'),
    roi=('pnl', lambda x: x.sum() / len(x) if len(x)>0 else 0),
    avg_clv=('clv', 'mean'),
    avg_price=('follower_price', 'mean')
)
print(g_lead.to_string())

print("\nBreakdown of Leader -> Follower pairs (top 20 by bet volume, price <= 20):")
g_pairs = df_lead[df_lead['follower_price'] <= 20.0].groupby(['leader', 'follower'], observed=False).agg(
    bets=('pnl', 'count'),
    wins=('is_winner', 'sum'),
    roi=('pnl', lambda x: x.sum() / len(x) if len(x)>0 else 0),
    avg_clv=('clv', 'mean')
).sort_values('bets', ascending=False).head(20)
print(g_pairs.to_string())

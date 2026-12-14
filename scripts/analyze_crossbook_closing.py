import sqlite3
import json
import os
import pandas as pd
import numpy as np
from pathlib import Path
from collections import defaultdict

base = os.environ.get('LOCALAPPDATA')
db_path = Path(base) / 'bookviewer' / 'racing_history.sqlite3'

conn = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)
conn.row_factory = sqlite3.Row
c = conn.cursor()

# Load all races with results & BSP
print("Step 1: Loading resulted races...")
races_query = """
SELECT key, race_type, venue, race_number, start_ts, jump_ts, placings, bsp
FROM races
WHERE placings IS NOT NULL AND placings != '[]' AND bsp IS NOT NULL
"""
races = c.execute(races_query).fetchall()
race_info = {}
for r in races:
    try:
        placings = json.loads(r['placings'])
        winners = set(placings[0]) if placings and len(placings) > 0 else set()
        bsp_dict = json.loads(r['bsp'])
        win_bsp = {int(k): float(v) for k, v in bsp_dict.get('win', {}).items()}
        race_info[r['key']] = {
            'race_type': r['race_type'],
            'start_ts': r['start_ts'],
            'jump_ts': r['jump_ts'] or r['start_ts'],
            'winners': winners,
            'bsp': win_bsp
        }
    except Exception:
        continue

race_keys = list(race_info.keys())
print(f"Loaded {len(race_info)} races.")

# ==============================================================================
# ANALYSIS 1: CROSS-BOOK OUTLIER & DISPERSION SIGNAL AT CLOSING
# (P_max vs P_median vs P_2nd among corporate books)
# ==============================================================================
print("\n" + "="*70)
print("ANALYSIS 1: CROSS-BOOK OUTLIER & DISPERSION SIGNALS (CLOSING)")
print("="*70)

# Load closing prices for corporate books (market='win', scratched=0, book!='betfair')
closing_rows = c.execute("""
SELECT race, book, number, price
FROM closing
WHERE market = 'win' AND scratched = 0 AND book != 'betfair' AND price > 1.0
""").fetchall()

# Organize by (race, number)
runner_closing = defaultdict(dict)
for r in closing_rows:
    if r['race'] in race_info:
        runner_closing[(r['race'], r['number'])][r['book']] = r['price']

outlier_records = []
for (race_key, number), book_prices in runner_closing.items():
    if len(book_prices) < 4:  # require at least 4 corporate books for meaningful consensus
        continue
    r_info = race_info[race_key]
    bsp = r_info['bsp'].get(number)
    if not bsp or bsp <= 1.0:
        continue
    is_winner = 1 if number in r_info['winners'] else 0

    prices = sorted(book_prices.values(), reverse=True)
    p_max = prices[0]
    p_2nd = prices[1]
    p_median = float(np.median(prices))
    p_min = prices[-1]
    
    # Identify which book had p_max
    best_books = [b for b, p in book_prices.items() if p == p_max]
    best_book = best_books[0]

    ratio_med = p_max / p_median
    ratio_2nd = p_max / p_2nd
    spread = (p_max - p_min) / p_median

    clv_bsp = (p_max / bsp) - 1.0
    pnl = (p_max - 1.0) if is_winner else -1.0

    outlier_records.append({
        'race': race_key,
        'race_type': r_info['race_type'],
        'number': number,
        'book': best_book,
        'p_max': p_max,
        'p_2nd': p_2nd,
        'p_median': p_median,
        'ratio_med': ratio_med,
        'ratio_2nd': ratio_2nd,
        'spread': spread,
        'bsp': bsp,
        'is_winner': is_winner,
        'pnl': pnl,
        'clv_bsp': clv_bsp
    })

df_outlier = pd.DataFrame(outlier_records)
print(f"Total corporate runner observations (>=4 books): {len(df_outlier)}")

# Baseline: Flat bet on best corporate price for EVERY runner
base_roi = df_outlier['pnl'].sum() / len(df_outlier)
base_clv = df_outlier['clv_bsp'].mean()
print(f"Baseline (Bet all best corporate prices): ROI = {base_roi*100:+.2f}%, Avg CLV vs BSP = {base_clv*100:+.2f}%")

print("\n--- By Ratio to Median (p_max / p_median) ---")
df_outlier['med_bin'] = pd.cut(df_outlier['ratio_med'], 
                               bins=[1.0, 1.05, 1.10, 1.15, 1.25, 1.50, np.inf],
                               labels=['1.00-1.05', '1.05-1.10', '1.10-1.15', '1.15-1.25', '1.25-1.50', '>1.50'])
g_med = df_outlier.groupby('med_bin', observed=False).agg(
    runners=('pnl', 'count'),
    wins=('is_winner', 'sum'),
    win_rate=('is_winner', 'mean'),
    roi=('pnl', lambda x: x.sum() / len(x) if len(x)>0 else 0),
    avg_clv=('clv_bsp', 'mean'),
    avg_price=('p_max', 'mean'),
    avg_bsp=('bsp', 'mean')
)
print(g_med.to_string())

print("\n--- By Ratio to 2nd Best (p_max / p_2nd) ---")
df_outlier['ratio2_bin'] = pd.cut(df_outlier['ratio_2nd'],
                                  bins=[1.0, 1.03, 1.08, 1.15, 1.30, np.inf],
                                  labels=['1.00-1.03', '1.03-1.08', '1.08-1.15', '1.15-1.30', '>1.30'])
g_r2 = df_outlier.groupby('ratio2_bin', observed=False).agg(
    runners=('pnl', 'count'),
    wins=('is_winner', 'sum'),
    win_rate=('is_winner', 'mean'),
    roi=('pnl', lambda x: x.sum() / len(x) if len(x)>0 else 0),
    avg_clv=('clv_bsp', 'mean'),
    avg_price=('p_max', 'mean')
)
print(g_r2.to_string())

# Combined Filter: High ratio to median AND reasonable odds range (e.g. odds < 20)
print("\n--- Filtered: p_max < 20.0 (Eliminating extreme longshot lottery tickets) ---")
df_sub20 = df_outlier[df_outlier['p_max'] <= 20.0]
g_sub20 = df_sub20.groupby('med_bin', observed=False).agg(
    runners=('pnl', 'count'),
    wins=('is_winner', 'sum'),
    roi=('pnl', lambda x: x.sum() / len(x) if len(x)>0 else 0),
    avg_clv=('clv_bsp', 'mean'),
    avg_price=('p_max', 'mean')
)
print(g_sub20.to_string())

# ==============================================================================
# ANALYSIS 2: MULTI-BOOK DEVIGGED CONSENSUS (NO BETFAIR)
# ==============================================================================
print("\n" + "="*70)
print("ANALYSIS 2: CORPORATE CONSENSUS DEVIGGED FAIR PROBABILITY")
print("="*70)

# For each race, compute devigged probability per bookmaker, then consensus
# Devig method: Proportional overround removal
# P_norm = (1/odds) / sum(1/odds for race)
race_runners_prices = defaultdict(lambda: defaultdict(dict))
for r in closing_rows:
    if r['race'] in race_info:
        race_runners_prices[r['race']][r['book']][r['number']] = r['price']

consensus_records = []
for race_key, books_dict in race_runners_prices.items():
    r_info = race_info[race_key]
    
    # Filter books that priced at least 5 runners
    valid_books = {}
    for book, p_map in books_dict.items():
        if len(p_map) >= 5:
            # Overround
            inv_sum = sum(1.0 / p for p in p_map.values())
            if 1.05 <= inv_sum <= 1.45:  # sane corporate book overround
                valid_books[book] = {n: (1.0 / p) / inv_sum for n, p in p_map.items()}
    
    if len(valid_books) < 3:
        continue

    # All runners
    all_numbers = set()
    for b, p_probs in valid_books.items():
        all_numbers.update(p_probs.keys())

    for n in all_numbers:
        bsp = r_info['bsp'].get(n)
        if not bsp or bsp <= 1.0:
            continue
        is_winner = 1 if n in r_info['winners'] else 0

        # For each book offering a price on runner n, calculate leave-one-out consensus prob
        for target_book in valid_books:
            if n not in books_dict[target_book]:
                continue
            offered_price = books_dict[target_book][n]
            
            # Consensus prob from other books
            other_probs = [valid_books[b][n] for b in valid_books if b != target_book and n in valid_books[b]]
            if len(other_probs) < 2:
                continue
            p_fair_consensus = float(np.mean(other_probs))
            
            # Theoretical edge: p_fair * offered_price - 1
            theo_edge = p_fair_consensus * offered_price - 1.0
            pnl = (offered_price - 1.0) if is_winner else -1.0
            clv = (offered_price / bsp) - 1.0

            consensus_records.append({
                'race': race_key,
                'book': target_book,
                'number': n,
                'offered_price': offered_price,
                'p_fair': p_fair_consensus,
                'theo_edge': theo_edge,
                'is_winner': is_winner,
                'pnl': pnl,
                'clv': clv
            })

df_cons = pd.DataFrame(consensus_records)
print(f"Total leave-one-out devigged bets evaluated: {len(df_cons)}")

df_cons['edge_bin'] = pd.cut(df_cons['theo_edge'],
                             bins=[-np.inf, -0.05, 0.0, 0.05, 0.10, 0.15, 0.25, np.inf],
                             labels=['<-5%', '-5% to 0%', '0% to 5%', '5% to 10%', '10% to 15%', '15% to 25%', '>25%'])

g_cons = df_cons.groupby('edge_bin', observed=False).agg(
    bets=('pnl', 'count'),
    wins=('is_winner', 'sum'),
    roi=('pnl', lambda x: x.sum() / len(x) if len(x)>0 else 0),
    avg_clv=('clv', 'mean'),
    avg_price=('offered_price', 'mean')
)
print(g_cons.to_string())

# Only taking the BEST price when theo_edge > threshold
best_cons_records = df_cons.loc[df_cons.groupby(['race', 'number'])['theo_edge'].idxmax()]
print(f"\n--- Best Bookie Only per Runner (Unique Bets) ---")
best_cons_records['edge_bin'] = pd.cut(best_cons_records['theo_edge'],
                                       bins=[-np.inf, 0.0, 0.05, 0.10, 0.15, 0.25, np.inf],
                                       labels=['<=0%', '0-5%', '5-10%', '10-15%', '15-25%', '>25%'])
g_best_cons = best_cons_records.groupby('edge_bin', observed=False).agg(
    bets=('pnl', 'count'),
    wins=('is_winner', 'sum'),
    roi=('pnl', lambda x: x.sum() / len(x) if len(x)>0 else 0),
    avg_clv=('clv', 'mean'),
    avg_price=('offered_price', 'mean')
)
print(g_best_cons.to_string())

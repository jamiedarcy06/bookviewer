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

# Load resulted races with BSP
races = c.execute("""
SELECT key, race_type, venue, race_number, start_ts, jump_ts, placings, bsp, dividends
FROM races
WHERE placings IS NOT NULL AND placings != '[]' AND bsp IS NOT NULL
""").fetchall()

race_info = {}
for r in races:
    try:
        placings = json.loads(r['placings'])
        winners = set(placings[0]) if placings and len(placings) > 0 else set()
        bsp_dict = json.loads(r['bsp'])
        win_bsp = {int(k): float(v) for k, v in bsp_dict.get('win', {}).items()}
        divs = json.loads(r['dividends'] or '[]')
        tote_win_div = {}
        for prod, sel, amt in divs:
            if prod == 'win' and len(sel) == 1:
                tote_win_div[sel[0]] = amt

        race_info[r['key']] = {
            'race_type': r['race_type'],
            'start_ts': r['start_ts'],
            'jump_ts': r['jump_ts'] or r['start_ts'],
            'winners': winners,
            'bsp': win_bsp,
            'tote_win_div': tote_win_div
        }
    except Exception:
        continue

print(f"Loaded {len(race_info)} races.")

# ==============================================================================
# TEST 1: Cross-Corporate Dutching / Multi-Book Arbs
# ==============================================================================
print("\n" + "="*75)
print("TEST 1: CROSS-CORPORATE ARBS (Can we arb using ONLY corporate books?)")
print("="*75)

# For each race, find the best corporate fixed win price for every runner at closing
closing_rows = c.execute("""
SELECT race, book, number, price
FROM closing
WHERE market = 'win' AND scratched = 0 AND book != 'betfair' AND price > 1.0
""").fetchall()

race_best_corp = defaultdict(dict)
for r in closing_rows:
    if r['race'] in race_info:
        cur = race_best_corp[r['race']].get(r['number'], 0.0)
        if r['price'] > cur:
            race_best_corp[r['race']][r['number']] = r['price']

corp_arb_races = []
for race_key, best_prices in race_best_corp.items():
    if len(best_prices) < 4:
        continue
    # Dutch overround: sum(1/p)
    overround = sum(1.0 / p for p in best_prices.values())
    corp_arb_races.append({
        'race': race_key,
        'runners': len(best_prices),
        'best_overround': overround
    })

df_overrounds = pd.DataFrame(corp_arb_races)
print(f"Total races evaluated: {len(df_overrounds)}")
print(f"Min cross-corporate overround: {df_overrounds['best_overround'].min():.4f}")
print(f"Mean cross-corporate overround: {df_overrounds['best_overround'].mean():.4f}")
print(f"Median cross-corporate overround: {df_overrounds['best_overround'].median():.4f}")
arbs_count = (df_overrounds['best_overround'] < 1.0).sum()
print(f"Pure Cross-Corporate Arbs (<1.0 overround): {arbs_count}")
near_arbs = (df_overrounds['best_overround'] < 1.05).sum()
print(f"Near-Arbs (<1.05 overround): {near_arbs}")

# ==============================================================================
# TEST 2: Corporate Steam on Favorites & Contenders (Price <= 6.0)
# ==============================================================================
print("\n" + "="*75)
print("TEST 2: STEAM ON FAVORITES / CONTENDERS (Price <= 6.0)")
print("="*75)
df_cb = pd.read_feather('scripts/cb_steam.feather')

# Filter for contenders where lagging price <= 6.0
df_fav_steam = df_cb[df_cb['lagging_price'] <= 6.0]
print(f"Contender steam events (price <= 6.0): {len(df_fav_steam)}")

g_fav = df_fav_steam.groupby('num_steamed_books', observed=False).agg(
    bets=('pnl', 'count'),
    wins=('is_winner', 'sum'),
    win_rate=('is_winner', 'mean'),
    roi=('pnl', lambda x: x.sum() / len(x) if len(x)>0 else 0),
    avg_clv=('clv', 'mean'),
    avg_price=('lagging_price', 'mean'),
    avg_corp_change=('avg_corp_change', 'mean')
)
print(g_fav.to_string())

# ==============================================================================
# TEST 3: Outlier Corporate Prices on Contenders (Closing)
# ==============================================================================
print("\n" + "="*75)
print("TEST 3: OUTLIER CORPORATE PRICES ON CONTENDERS (Price <= 6.0)")
print("="*75)
runner_closing = defaultdict(dict)
for r in closing_rows:
    if r['race'] in race_info:
        runner_closing[(r['race'], r['number'])][r['book']] = r['price']

fav_outliers = []
for (race_key, number), book_prices in runner_closing.items():
    if len(book_prices) < 4:
        continue
    prices = sorted(book_prices.values(), reverse=True)
    p_max = prices[0]
    p_2nd = prices[1]
    p_med = float(np.median(prices))

    if p_max > 6.0:  # only contenders
        continue

    r_info = race_info[race_key]
    bsp = r_info['bsp'].get(number)
    if not bsp or bsp <= 1.0:
        continue
    is_winner = 1 if number in r_info['winners'] else 0

    best_book = [b for b, p in book_prices.items() if p == p_max][0]
    ratio_med = p_max / p_med
    ratio_2nd = p_max / p_2nd
    clv = (p_max / bsp) - 1.0
    pnl = (p_max - 1.0) if is_winner else -1.0

    fav_outliers.append({
        'race': race_key,
        'number': number,
        'book': best_book,
        'p_max': p_max,
        'p_2nd': p_2nd,
        'p_med': p_med,
        'ratio_med': ratio_med,
        'ratio_2nd': ratio_2nd,
        'bsp': bsp,
        'is_winner': is_winner,
        'pnl': pnl,
        'clv': clv
    })

df_fav_out = pd.DataFrame(fav_outliers)
print(f"Total contender outlier observations: {len(df_fav_out)}")
df_fav_out['ratio_med_bin'] = pd.cut(df_fav_out['ratio_med'],
                                     bins=[1.0, 1.04, 1.08, 1.12, 1.20, np.inf],
                                     labels=['1.00-1.04', '1.04-1.08', '1.08-1.12', '1.12-1.20', '>1.20'])

g_fav_out = df_fav_out.groupby('ratio_med_bin', observed=False).agg(
    runners=('pnl', 'count'),
    wins=('is_winner', 'sum'),
    win_rate=('is_winner', 'mean'),
    roi=('pnl', lambda x: x.sum() / len(x) if len(x)>0 else 0),
    avg_clv=('clv', 'mean'),
    avg_price=('p_max', 'mean'),
    avg_bsp=('bsp', 'mean')
)
print(g_fav_out.to_string())

# ==============================================================================
# TEST 4: TAB Tote vs Fixed Odds Divergence
# ==============================================================================
print("\n" + "="*75)
print("TEST 4: TAB TOTE VS FIXED ODDS (Pari-mutuel money flow)")
print("="*75)

# Compare closing TAB tote_win with closing corporate fixed win
tote_closing_rows = c.execute("""
SELECT race, number, price as tote_price
FROM closing
WHERE market = 'tote_win' AND scratched = 0 AND price > 1.0
""").fetchall()

tote_map = {(r['race'], r['number']): r['tote_price'] for r in tote_closing_rows}

tote_signals = []
for (race_key, number), book_prices in runner_closing.items():
    tote_p = tote_map.get((race_key, number))
    if not tote_p:
        continue
    best_fixed = max(book_prices.values())
    median_fixed = float(np.median(list(book_prices.values())))
    r_info = race_info.get(race_key)
    if not r_info:
        continue
    bsp = r_info['bsp'].get(number)
    if not bsp or bsp <= 1.0:
        continue
    is_winner = 1 if number in r_info['winners'] else 0

    # Divergence ratio: Tote Price / Median Fixed Price
    # If Tote < Fixed (ratio < 1.0), tote money is steaming / backing this horse heavily
    # If Tote > Fixed (ratio > 1.0), tote money is ignoring this horse
    tote_ratio = tote_p / median_fixed

    tote_signals.append({
        'race': race_key,
        'number': number,
        'tote_p': tote_p,
        'fixed_p': best_fixed,
        'med_fixed': median_fixed,
        'tote_ratio': tote_ratio,
        'bsp': bsp,
        'is_winner': is_winner,
        'pnl_fixed': (best_fixed - 1.0) if is_winner else -1.0,
        'clv_fixed': (best_fixed / bsp) - 1.0
    })

df_tote = pd.DataFrame(tote_signals)
print(f"Total runners with both Tote & Fixed quotes: {len(df_tote)}")

df_tote['tote_ratio_bin'] = pd.cut(df_tote['tote_ratio'],
                                   bins=[-np.inf, 0.70, 0.85, 0.95, 1.05, 1.20, 1.40, np.inf],
                                   labels=['Heavy Tote Steam (<0.70)', 'Moderate Tote Steam (0.70-0.85)', 'Slight Tote Steam (0.85-0.95)',
                                           'In Line (0.95-1.05)', 'Slight Tote Drift (1.05-1.20)', 'Moderate Tote Drift (1.20-1.40)', 'Heavy Tote Drift (>1.40)'])

g_tote = df_tote.groupby('tote_ratio_bin', observed=False).agg(
    runners=('pnl_fixed', 'count'),
    wins=('is_winner', 'sum'),
    win_rate=('is_winner', 'mean'),
    roi_fixed=('pnl_fixed', lambda x: x.sum() / len(x) if len(x)>0 else 0),
    avg_clv_fixed=('clv_fixed', 'mean'),
    avg_tote=('tote_p', 'mean'),
    avg_fixed=('fixed_p', 'mean')
)
print(g_tote.to_string())

# Contenders on Tote Steam:
print("\nContenders only (Fixed Price <= 8.0) by Tote Divergence:")
g_tote_fav = df_tote[df_tote['fixed_p'] <= 8.0].groupby('tote_ratio_bin', observed=False).agg(
    runners=('pnl_fixed', 'count'),
    wins=('is_winner', 'sum'),
    win_rate=('is_winner', 'mean'),
    roi_fixed=('pnl_fixed', lambda x: x.sum() / len(x) if len(x)>0 else 0),
    avg_clv_fixed=('clv_fixed', 'mean'),
    avg_fixed=('fixed_p', 'mean')
)
print(g_tote_fav.to_string())

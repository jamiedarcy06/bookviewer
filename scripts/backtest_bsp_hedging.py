import sqlite3
import json
import os
import pandas as pd
import numpy as np
from pathlib import Path
from collections import defaultdict
import datetime

base = os.environ.get('LOCALAPPDATA')
db_path = Path(base) / 'bookviewer' / 'racing_history.sqlite3'

conn = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)
conn.row_factory = sqlite3.Row
c = conn.cursor()

print("Step 1: Loading resulted races with BSP...")
races_query = """
SELECT key, race_type, venue, race_number, country, start_ts, jump_ts, placings, bsp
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
        
        country_code = (r['country'] or '').strip().upper()
        if r['race_type'] == 'thoroughbred' and country_code in ('NSW', 'ACT'):
            comm = 0.10
        elif r['race_type'] == 'thoroughbred':
            comm = 0.08
        else:
            comm = 0.08

        race_info[r['key']] = {
            'race_type': r['race_type'],
            'venue': r['venue'],
            'start_ts': r['start_ts'],
            'jump_ts': r['jump_ts'] or r['start_ts'],
            'winners': winners,
            'bsp': win_bsp,
            'commission': comm
        }
    except Exception:
        continue

print(f"Loaded {len(race_info)} races.")

def calc_hedge_return(back_price: float, bsp: float, comm: float) -> float:
    denom = bsp - comm
    if denom <= 0 or back_price <= 1.0 or bsp <= 1.0:
        return -1.0
    return (back_price * (1.0 - comm)) / denom - 1.0

print("Step 2: Simulating Strategy Execution on Ticks...")

trades_strategy_1 = [] # Multi-Book Contender Steam
trades_strategy_2 = [] # Leader -> Laggard Trigger
trades_strategy_3 = [] # Outlier Line Mispricing (T-3m to T-1m)

race_keys = list(race_info.keys())

for count, r_key in enumerate(race_keys):
    r_info = race_info[r_key]
    jump_ts = r_info['jump_ts']
    bsp_map = r_info['bsp']
    winners = r_info['winners']
    comm = r_info['commission']

    ticks = c.execute("""
        SELECT book, number, ts, price
        FROM ticks
        WHERE race = ? AND market = 'win' AND price > 1.0
        ORDER BY ts ASC
    """, (r_key,)).fetchall()

    if not ticks:
        continue

    ticks_by_runner = defaultdict(lambda: defaultdict(list))
    for t in ticks:
        ticks_by_runner[t['number']][t['book']].append((t['ts'], t['price']))

    for number, book_ticks in ticks_by_runner.items():
        bsp = bsp_map.get(number)
        if not bsp or bsp <= 1.0:
            continue
        is_winner = 1 if number in winners else 0

        corp_books = {b: series for b, series in book_ticks.items() if b != 'betfair'}
        if len(corp_books) < 4:
            continue

        # Extract prices at T-10m and T-1m
        early_prices = {}
        late_prices = {}
        for b, series in corp_books.items():
            e_vals = [p for ts, p in series if jump_ts - 720 <= ts <= jump_ts - 300]
            l_vals = [p for ts, p in series if jump_ts - 180 <= ts <= jump_ts - 45]
            if e_vals and l_vals:
                early_prices[b] = e_vals[0]
                late_prices[b] = l_vals[-1]

        common_books = set(early_prices.keys()) & set(late_prices.keys())
        if len(common_books) >= 4:
            drops = {b: (early_prices[b] - late_prices[b]) / early_prices[b] for b in common_books}
            e_median = float(np.median([early_prices[b] for b in common_books]))

            # ------------------------------------------------------------------
            # Strategy 1: Multi-Book Contender Steam
            # ------------------------------------------------------------------
            if e_median <= 7.0:
                steamed = [b for b, d in drops.items() if d >= 0.08]
                unsteamed = [b for b, d in drops.items() if d <= 0.02]

                if len(steamed) >= 2 and len(unsteamed) >= 1:
                    steamed_median_late = float(np.median([late_prices[b] for b in steamed]))
                    best_lag_book = max(unsteamed, key=lambda b: late_prices[b])
                    lag_price = late_prices[best_lag_book]

                    if lag_price >= 1.06 * steamed_median_late:
                        hedge_ret = calc_hedge_return(lag_price, bsp, comm)
                        unhedged_pnl = (lag_price - 1.0) if is_winner else -1.0

                        trades_strategy_1.append({
                            'race': r_key,
                            'number': number,
                            'book': best_lag_book,
                            'entry_price': lag_price,
                            'bsp': bsp,
                            'comm': comm,
                            'is_winner': is_winner,
                            'steamed_books_count': len(steamed),
                            'unhedged_pnl': unhedged_pnl,
                            'hedge_return': hedge_ret,
                            'clv': (lag_price / bsp) - 1.0
                        })

            # ------------------------------------------------------------------
            # Strategy 2: Fast Leader (Sportsbet / Ladbrokes / TAB) -> Slow Laggard
            # ------------------------------------------------------------------
            for leader in ['sportsbet', 'ladbrokes', 'tab']:
                if leader in common_books and drops.get(leader, 0.0) >= 0.10 and early_prices[leader] <= 7.0:
                    leader_new = late_prices[leader]
                    for laggard in ['picklebet', 'betright', 'unibet', 'playup', 'tradiebet', 'pointsbet']:
                        if laggard in common_books and drops.get(laggard, 0.0) <= 0.02:
                            laggard_p = late_prices[laggard]
                            if laggard_p >= 1.08 * leader_new:
                                hedge_ret = calc_hedge_return(laggard_p, bsp, comm)
                                unhedged_pnl = (laggard_p - 1.0) if is_winner else -1.0
                                trades_strategy_2.append({
                                    'race': r_key,
                                    'number': number,
                                    'leader': leader,
                                    'laggard': laggard,
                                    'entry_price': laggard_p,
                                    'leader_price': leader_new,
                                    'bsp': bsp,
                                    'comm': comm,
                                    'is_winner': is_winner,
                                    'unhedged_pnl': unhedged_pnl,
                                    'hedge_return': hedge_ret,
                                    'clv': (laggard_p / bsp) - 1.0
                                })

        # ----------------------------------------------------------------------
        # Strategy 3: Multi-Book Outlier Stale Line at T-2m
        # ----------------------------------------------------------------------
        snap_prices = {}
        for b, series in corp_books.items():
            valid = [p for ts, p in series if ts <= jump_ts - 90]
            if valid:
                snap_prices[b] = valid[-1]

        if len(snap_prices) >= 5:
            p_vals = sorted(snap_prices.values(), reverse=True)
            p_max = p_vals[0]
            p_med = float(np.median(p_vals))
            p_2nd = p_vals[1]

            if p_med <= 6.0 and p_max >= 1.12 * p_med and p_max >= 1.07 * p_2nd:
                best_book = [b for b, p in snap_prices.items() if p == p_max][0]
                hedge_ret = calc_hedge_return(p_max, bsp, comm)
                unhedged_pnl = (p_max - 1.0) if is_winner else -1.0

                trades_strategy_3.append({
                    'race': r_key,
                    'number': number,
                    'book': best_book,
                    'entry_price': p_max,
                    'p_med': p_med,
                    'p_2nd': p_2nd,
                    'bsp': bsp,
                    'comm': comm,
                    'is_winner': is_winner,
                    'unhedged_pnl': unhedged_pnl,
                    'hedge_return': hedge_ret,
                    'clv': (p_max / bsp) - 1.0
                })

df_s1 = pd.DataFrame(trades_strategy_1).drop_duplicates(subset=['race', 'number'])
df_s2 = pd.DataFrame(trades_strategy_2).drop_duplicates(subset=['race', 'number'])
df_s3 = pd.DataFrame(trades_strategy_3).drop_duplicates(subset=['race', 'number'])

print(f"\nResults Collected:")
print(f"Strategy 1 (Contender Steam & Lag): {len(df_s1)} trades")
print(f"Strategy 2 (Leader -> Laggard): {len(df_s2)} trades")
print(f"Strategy 3 (Outlier Stale Line): {len(df_s3)} trades")

df_s1.to_feather('scripts/backtest_s1.feather')
df_s2.to_feather('scripts/backtest_s2.feather')
df_s3.to_feather('scripts/backtest_s3.feather')
print("Saved feather files successfully.")

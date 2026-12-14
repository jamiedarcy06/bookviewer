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

# Load all races with valid results and BSP
races = c.execute("""
SELECT key, race_type, venue, race_number, country, start_ts, jump_ts, placings, bsp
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
        race_info[r['key']] = {
            'race_type': r['race_type'],
            'venue': r['venue'],
            'start_ts': r['start_ts'],
            'jump_ts': r['jump_ts'] or r['start_ts'],
            'winners': winners,
            'bsp': win_bsp
        }
    except Exception:
        continue

print(f"Loaded {len(race_info)} races.")

# We want to extract rich features for each runner from ticks to identify what cross-book features predict CLV > 0
# Let's inspect ticks for all races and extract:
# - Corporate prices at T-10m, T-5m, T-2m, T-1m, T-30s
# - Changes across books
# - Price outliers relative to corporate distribution
# - Number of books steaming by 10%, 15%, 20%
# - Lead-lag delays

print("Extracting runner tick snapshots and features...")
records = []

for r_key, r_info in race_info.items():
    jump_ts = r_info['jump_ts']
    bsp_map = r_info['bsp']
    winners = r_info['winners']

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

        # Get price of each book at several time horizons before jump:
        # T-600s, T-300s, T-120s, T-60s, T-15s
        def price_at(series, max_ts):
            valid = [p for ts, p in series if ts <= max_ts]
            return valid[-1] if valid else None

        p_600 = {b: price_at(s, jump_ts - 600) for b, s in corp_books.items()}
        p_300 = {b: price_at(s, jump_ts - 300) for b, s in corp_books.items()}
        p_120 = {b: price_at(s, jump_ts - 120) for b, s in corp_books.items()}
        p_60  = {b: price_at(s, jump_ts - 60) for b, s in corp_books.items()}
        p_15  = {b: price_at(s, jump_ts - 15) for b, s in corp_books.items()}

        # Filter out None
        p_600 = {b: v for b, v in p_600.items() if v is not None}
        p_300 = {b: v for b, v in p_300.items() if v is not None}
        p_120 = {b: v for b, v in p_120.items() if v is not None}
        p_60  = {b: v for b, v in p_60.items() if v is not None}
        p_15  = {b: v for b, v in p_15.items() if v is not None}

        # Analyze at T-60s (1 min before jump)
        if len(p_60) >= 4 and len(p_600) >= 4:
            common_books = set(p_60.keys()) & set(p_600.keys())
            if len(common_books) >= 4:
                # Steam drops from 600s to 60s
                drops = {b: (p_600[b] - p_60[b]) / p_600[b] for b in common_books}
                
                # Prices at 60s
                prices_60 = sorted([p_60[b] for b in common_books], reverse=True)
                p_max = prices_60[0]
                p_2nd = prices_60[1]
                p_med = float(np.median(prices_60))
                p_min = prices_60[-1]
                
                best_book = [b for b in common_books if p_60[b] == p_max][0]
                best_book_drop = drops[best_book]

                other_drops = [d for b, d in drops.items() if b != best_book]
                max_other_drop = max(other_drops) if other_drops else 0.0
                mean_other_drop = float(np.mean(other_drops)) if other_drops else 0.0
                books_steamed_10 = sum(1 for d in other_drops if d >= 0.10)
                books_steamed_15 = sum(1 for d in other_drops if d >= 0.15)
                books_steamed_20 = sum(1 for d in other_drops if d >= 0.20)

                # What about late drops: T-120s to T-15s?
                late_common = set(p_120.keys()) & set(p_15.keys())
                late_drops = {b: (p_120[b] - p_15[b]) / p_120[b] for b in late_common} if len(late_common) >= 4 else {}

                clv = (p_max / bsp) - 1.0

                records.append({
                    'race': r_key,
                    'race_type': r_info['race_type'],
                    'number': number,
                    'best_book': best_book,
                    'p_max': p_max,
                    'p_2nd': p_2nd,
                    'p_med': p_med,
                    'p_min': p_min,
                    'ratio_med': p_max / p_med,
                    'ratio_2nd': p_max / p_2nd,
                    'ratio_min': p_max / p_min,
                    'best_book_drop': best_book_drop,
                    'max_other_drop': max_other_drop,
                    'mean_other_drop': mean_other_drop,
                    'books_steamed_10': books_steamed_10,
                    'books_steamed_15': books_steamed_15,
                    'books_steamed_20': books_steamed_20,
                    'bsp': bsp,
                    'clv': clv,
                    'is_winner': is_winner,
                    'unhedged_pnl': (p_max - 1.0) if is_winner else -1.0,
                    'hedge_0comm_pnl': (p_max / bsp) - 1.0  # Zero commission hedge return
                })

df = pd.DataFrame(records)
print(f"Total runner observations at T-60s: {len(df)}")
df.to_feather('scripts/clv_features.feather')
print("Saved clv_features.feather")

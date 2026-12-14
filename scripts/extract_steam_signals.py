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

print("Step 1: Loading races with results & BSP...")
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

print(f"Loaded {len(race_info)} valid races.")

# We want to analyze steam on races.
# To make processing fast, let's process races one by one or in batches.
# For each race, fetch all win ticks:
# SELECT book, number, ts, price FROM ticks WHERE race = ? AND market = 'win' ORDER BY ts ASC

print("Step 2: Processing ticks for steam signals...")

betfair_steam_events = []
crossbook_steam_events = []
book_lead_events = []

sample_race_keys = list(race_info.keys())
print(f"Scanning all {len(sample_race_keys)} races...")

for count, r_key in enumerate(sample_race_keys):
    r_info = race_info[r_key]
    jump_ts = r_info['jump_ts']
    bsp_map = r_info['bsp']
    winners = r_info['winners']

    # Get ticks for this race (indexed by race, market!)
    ticks = c.execute("""
        SELECT book, number, ts, price
        FROM ticks
        WHERE race = ? AND market = 'win' AND price > 1.0
        ORDER BY ts ASC
    """, (r_key,)).fetchall()

    if not ticks:
        continue

    # Build runner-by-book price timelines
    # ticks_by_runner[number][book] = [(ts, price), ...]
    ticks_by_runner = defaultdict(lambda: defaultdict(list))
    for t in ticks:
        ticks_by_runner[t['number']][t['book']].append((t['ts'], t['price']))

    # Analyze each runner
    for number, book_ticks in ticks_by_runner.items():
        bsp = bsp_map.get(number)
        if not bsp or bsp <= 1.0:
            continue
        is_winner = 1 if number in winners else 0

        # -------------------------------------------------------------
        # Part A: Betfair Steam Analysis
        # -------------------------------------------------------------
        # Check Betfair price movement between (jump_ts - 600s) and (jump_ts - 60s)
        bf_series = book_ticks.get('betfair')
        if bf_series and len(bf_series) >= 2:
            # Price at T-10m to T-5m vs Price at T-1m
            early_prices = [p for ts, p in bf_series if jump_ts - 900 <= ts <= jump_ts - 300]
            late_prices = [p for ts, p in bf_series if jump_ts - 120 <= ts <= jump_ts]

            if early_prices and late_prices:
                p_early = early_prices[0]
                p_late = late_prices[-1]
                # Price ratio: p_late / p_early (steam = ratio < 1.0)
                bf_ratio = p_late / p_early
                steam_pct = (p_early - p_late) / p_early

                # Check if any corporate book had a stale price near T-1m higher than p_late
                for book, b_ticks in book_ticks.items():
                    if book == 'betfair':
                        continue
                    # Find book's price near T-1m (last price before jump_ts - 60)
                    valid_b = [p for ts, p in b_ticks if ts <= jump_ts - 60]
                    if valid_b:
                        curr_b_price = valid_b[-1]
                        clv = (curr_b_price / bsp) - 1.0
                        pnl = (curr_b_price - 1.0) if is_winner else -1.0
                        betfair_steam_events.append({
                            'race': r_key,
                            'number': number,
                            'book': book,
                            'p_early': p_early,
                            'p_late': p_late,
                            'steam_pct': steam_pct,
                            'corp_price': curr_b_price,
                            'bsp': bsp,
                            'is_winner': is_winner,
                            'pnl': pnl,
                            'clv': clv
                        })

        # -------------------------------------------------------------
        # Part B: Cross-Book Corporate Steam (Consensus Corporate Move)
        # -------------------------------------------------------------
        # Check corporate price changes from T-10m to T-1m
        corp_moves = {}
        for book, b_ticks in book_ticks.items():
            if book == 'betfair':
                continue
            early_b = [p for ts, p in b_ticks if jump_ts - 900 <= ts <= jump_ts - 300]
            late_b = [p for ts, p in b_ticks if jump_ts - 180 <= ts <= jump_ts - 30]
            if early_b and late_b:
                corp_moves[book] = {
                    'p_early': early_b[0],
                    'p_late': late_b[-1],
                    'change': (early_b[0] - late_b[-1]) / early_b[0]
                }

        if len(corp_moves) >= 4:
            # Count how many corporate books steamed by >= 10%
            steamed_books = [b for b, d in corp_moves.items() if d['change'] >= 0.10]
            unsteamed_books = [b for b, d in corp_moves.items() if d['change'] <= 0.02]

            avg_change = np.mean([d['change'] for d in corp_moves.values()])
            num_steamed = len(steamed_books)

            # If at least 2 books steamed, check performance of betting the unsteamed (lagging) books!
            for b in unsteamed_books:
                lagging_price = corp_moves[b]['p_late']
                clv = (lagging_price / bsp) - 1.0
                pnl = (lagging_price - 1.0) if is_winner else -1.0
                crossbook_steam_events.append({
                    'race': r_key,
                    'number': number,
                    'lagging_book': b,
                    'num_steamed_books': num_steamed,
                    'total_corp_books': len(corp_moves),
                    'avg_corp_change': avg_change,
                    'lagging_price': lagging_price,
                    'bsp': bsp,
                    'is_winner': is_winner,
                    'pnl': pnl,
                    'clv': clv
                })

        # -------------------------------------------------------------
        # Part C: Leader vs Laggard Dynamics
        # -------------------------------------------------------------
        # Test if Sportsbet / TAB / Ladbrokes moves predict laggards
        for leader in ['sportsbet', 'tab', 'ladbrokes']:
            if leader in corp_moves and corp_moves[leader]['change'] >= 0.12:
                # Leader steamed by >= 12%
                leader_early = corp_moves[leader]['p_early']
                leader_late = corp_moves[leader]['p_late']
                
                # Check other books that did NOT drop (change <= 0.03)
                for follower, f_data in corp_moves.items():
                    if follower != leader and f_data['change'] <= 0.03:
                        follower_price = f_data['p_late']
                        book_lead_events.append({
                            'leader': leader,
                            'follower': follower,
                            'leader_drop': corp_moves[leader]['change'],
                            'follower_price': follower_price,
                            'bsp': bsp,
                            'is_winner': is_winner,
                            'pnl': (follower_price - 1.0) if is_winner else -1.0,
                            'clv': (follower_price / bsp) - 1.0
                        })

print(f"Collected {len(betfair_steam_events)} Betfair steam events.")
print(f"Collected {len(crossbook_steam_events)} Cross-book corporate steam events.")
print(f"Collected {len(book_lead_events)} Leader-follower events.")

# Save results for deep analysis
pd.DataFrame(betfair_steam_events).to_feather('scripts/bf_steam.feather')
pd.DataFrame(crossbook_steam_events).to_feather('scripts/cb_steam.feather')
pd.DataFrame(book_lead_events).to_feather('scripts/lead_follow.feather')
print("Saved dataframes to feather files successfully.")

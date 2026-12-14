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

# 1. Load races with results and BSP
print("Loading races...")
races_query = """
SELECT key, race_type, venue, race_number, start_ts, jump_ts, placings, bsp
FROM races
WHERE placings IS NOT NULL AND placings != '[]' AND bsp IS NOT NULL
"""
races = c.execute(races_query).fetchall()
print(f"Loaded {len(races)} races with results & BSP.")

race_data = {}
for r in races:
    try:
        placings = json.loads(r['placings'])
        winners = placings[0] if placings and len(placings) > 0 else []
        bsp_dict = json.loads(r['bsp'])
        win_bsp = {int(k): float(v) for k, v in bsp_dict.get('win', {}).items()}
        race_data[r['key']] = {
            'race_type': r['race_type'],
            'start_ts': r['start_ts'],
            'jump_ts': r['jump_ts'] or r['start_ts'],
            'winners': set(winners),
            'bsp': win_bsp
        }
    except Exception as e:
        continue

print(f"Valid parsed races: {len(race_data)}")

# 2. Explore arb_spells table (Historical Betfair Arbs)
print("\n--- Analysing arb_spells (Betfair Back/Lay signals) ---")
spells = c.execute("""
SELECT race, number, market, back_book, open_ts, close_ts, open_edge, peak_edge,
       back, lay, max_back_age, back_moved_age, lay_moved_age, lay_size,
       bf_matched_60s, close_moved
FROM arb_spells
WHERE market = 'win'
""").fetchall()

print(f"Total win arb spells: {len(spells)}")

spell_records = []
for s in spells:
    r_info = race_data.get(s['race'])
    if not r_info:
        continue
    n = s['number']
    bsp = r_info['bsp'].get(n)
    if not bsp or bsp <= 1.0:
        continue
    is_winner = 1 if n in r_info['winners'] else 0
    back_price = s['back']
    lay_price = s['lay']
    if not back_price or not lay_price or back_price <= 1.0:
        continue

    # Time to jump
    ttj = r_info['jump_ts'] - s['open_ts']
    
    # CLV vs BSP: back_price / bsp - 1
    clv = (back_price / bsp) - 1.0
    
    # Profit if $1 flat bet placed on back price
    pnl = (back_price - 1.0) if is_winner else -1.0

    spell_records.append({
        'race': s['race'],
        'race_type': r_info['race_type'],
        'number': n,
        'book': s['back_book'],
        'open_edge': s['open_edge'],
        'peak_edge': s['peak_edge'],
        'back': back_price,
        'lay': lay_price,
        'bsp': bsp,
        'ttj': ttj,
        'clv': clv,
        'is_winner': is_winner,
        'pnl': pnl,
        'close_moved': s['close_moved'],
        'lay_moved_age': s['lay_moved_age'],
        'back_moved_age': s['back_moved_age']
    })

df_spells = pd.DataFrame(spell_records)
print(f"Matched arb spells with resulted races: {len(df_spells)}")

if len(df_spells) > 0:
    print("\nOverall Arb Spells Performance (Flat $1 bet on the back book):")
    total_bets = len(df_spells)
    wins = df_spells['is_winner'].sum()
    win_rate = wins / total_bets
    tot_pnl = df_spells['pnl'].sum()
    roi = tot_pnl / total_bets
    avg_clv = df_spells['clv'].mean()
    print(f"Bets: {total_bets}, Wins: {wins} ({win_rate*100:.1f}%), Total PnL: {tot_pnl:.2f}, ROI: {roi*100:+.2f}%, Avg CLV vs BSP: {avg_clv*100:+.2f}%")

    print("\nPerformance by Time to Jump (ttj):")
    df_spells['ttj_bucket'] = pd.cut(df_spells['ttj'], bins=[-np.inf, 0, 120, 300, 600, 1800, np.inf],
                                     labels=['Post-jump (<0s)', '0-2 min', '2-5 min', '5-10 min', '10-30 min', '>30 min'])
    grouped = df_spells.groupby('ttj_bucket', observed=False).agg(
        bets=('pnl', 'count'),
        wins=('is_winner', 'sum'),
        roi=('pnl', lambda x: x.sum() / len(x) if len(x)>0 else 0),
        avg_clv=('clv', 'mean'),
        avg_edge=('open_edge', 'mean')
    )
    print(grouped.to_string())

    print("\nPerformance by close_moved (Which side moved to close arb?):")
    grouped_close = df_spells.groupby('close_moved').agg(
        bets=('pnl', 'count'),
        wins=('is_winner', 'sum'),
        roi=('pnl', lambda x: x.sum() / len(x) if len(x)>0 else 0),
        avg_clv=('clv', 'mean')
    )
    print(grouped_close.to_string())

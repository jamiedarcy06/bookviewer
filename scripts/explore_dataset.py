import sqlite3
import json
import os
from pathlib import Path

base = os.environ.get('LOCALAPPDATA')
db_path = Path(base) / 'bookviewer' / 'racing_history.sqlite3'

conn = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)
conn.row_factory = sqlite3.Row
c = conn.cursor()

# Check race stats
total_races = c.execute("SELECT count(*) FROM races").fetchone()[0]
races_with_placings = c.execute("SELECT count(*) FROM races WHERE placings IS NOT NULL AND placings != '[]'").fetchone()[0]
races_with_bsp = c.execute("SELECT count(*) FROM races WHERE bsp IS NOT NULL").fetchone()[0]
races_with_both = c.execute("SELECT count(*) FROM races WHERE placings IS NOT NULL AND placings != '[]' AND bsp IS NOT NULL").fetchone()[0]

print(f"Total races: {total_races}")
print(f"Races with placings (results): {races_with_placings}")
print(f"Races with BSP: {races_with_bsp}")
print(f"Races with both results and BSP: {races_with_both}")

# Check books in closing and ticks
books_closing = [r[0] for r in c.execute("SELECT DISTINCT book FROM closing").fetchall()]
print(f"Books in closing: {books_closing}")

# Check race types
race_types = c.execute("SELECT race_type, count(*) FROM races GROUP BY race_type").fetchall()
print("Race types:", [(r[0], r[1]) for r in race_types])

# Sample race row
sample = c.execute("SELECT key, race_type, venue, race_number, start_ts, jump_ts, placings, bsp FROM races WHERE placings IS NOT NULL AND bsp IS NOT NULL LIMIT 1").fetchone()
print("\nSample race:")
print("Key:", sample['key'])
print("Placings:", sample['placings'])
print("BSP:", sample['bsp'][:200] if sample['bsp'] else None)

# Check timestamp range of races
ts_range = c.execute("SELECT min(start_ts), max(start_ts) FROM races").fetchone()
import datetime
min_dt = datetime.datetime.fromtimestamp(ts_range[0], datetime.timezone.utc)
max_dt = datetime.datetime.fromtimestamp(ts_range[1], datetime.timezone.utc)
print(f"Date range: {min_dt} to {max_dt}")

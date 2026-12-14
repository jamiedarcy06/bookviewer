import sqlite3
import os
from pathlib import Path

base = os.environ.get('LOCALAPPDATA')
db_path = Path(base) / 'bookviewer' / 'racing_history.sqlite3'
conn = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)
c = conn.cursor()

print("Ticks columns:")
for col in c.execute("PRAGMA table_info(ticks)").fetchall():
    print(" ", col)

print("\nClosing columns:")
for col in c.execute("PRAGMA table_info(closing)").fetchall():
    print(" ", col)

print("\nArb_spells columns:")
for col in c.execute("PRAGMA table_info(arb_spells)").fetchall():
    print(" ", col)

print("\nSample ticks for one runner:")
sample_ticks = c.execute("SELECT * FROM ticks WHERE race = 'thoroughbred|taree|2|2026-10-16' AND number = 5 LIMIT 10").fetchall()
for t in sample_ticks:
    print(" ", t)

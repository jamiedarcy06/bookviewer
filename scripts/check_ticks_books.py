import sqlite3
import os
from pathlib import Path
import pandas as pd

base = os.environ.get('LOCALAPPDATA')
db_path = Path(base) / 'bookviewer' / 'racing_history.sqlite3'

conn = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)
c = conn.cursor()

print("Tick counts by book (win market):")
query = """
SELECT book, count(*) as cnt, min(ts) as min_ts, max(ts) as max_ts
FROM ticks
WHERE market = 'win'
GROUP BY book
ORDER BY cnt DESC
"""
rows = c.execute(query).fetchall()
for r in rows:
    print(f"  {r[0]:12s}: {r[1]:,d} ticks")

print("\nClosing count by book (win market):")
query_closing = """
SELECT book, count(*) as cnt
FROM closing
WHERE market = 'win'
GROUP BY book
ORDER BY cnt DESC
"""
for r in c.execute(query_closing).fetchall():
    print(f"  {r[0]:12s}: {r[1]:,d} closing rows")

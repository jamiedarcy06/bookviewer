import sqlite3
import os
from pathlib import Path

base = os.environ.get('LOCALAPPDATA')
db_path = Path(base) / 'bookviewer' / 'racing_history.sqlite3'
conn = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)
c = conn.cursor()

rows = c.execute('''
    SELECT b.book, count(*) as races,
           avg(b.last_open_ts - r.jump_ts) as avg_lag,
           max(b.last_open_ts - r.jump_ts) as max_lag,
           sum(case when b.last_open_ts > r.jump_ts then 1 else 0 end) as post_jump_open
    FROM book_close b
    JOIN races r ON r.key = b.race
    WHERE r.jump_ts IS NOT NULL AND b.last_open_ts IS NOT NULL
    GROUP BY b.book
''').fetchall()

print(f"{'Book':12s} {'Races':6s} {'Avg Lag (s)':12s} {'Max Lag (s)':12s} {'Open Post-Jump':14s}")
for r in rows:
    print(f"{r[0]:12s} {r[1]:<6d} {r[2]:<12.1f} {r[3]:<12.1f} {r[4]:<14d}")

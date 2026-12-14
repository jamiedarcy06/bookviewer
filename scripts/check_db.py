import sqlite3
import os
from pathlib import Path

base = os.environ.get('LOCALAPPDATA')
db_path = Path(base) / 'bookviewer' / 'racing_history.sqlite3'
print('DB path:', db_path, 'exists:', db_path.exists())
if db_path.exists():
    print('Size (MB):', round(db_path.stat().st_size / (1024*1024), 2))
    conn = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)
    c = conn.cursor()
    tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
    print('Tables:', tables)
    for t in tables:
        cnt = c.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
        print(f"  {t}: {cnt:,} rows")

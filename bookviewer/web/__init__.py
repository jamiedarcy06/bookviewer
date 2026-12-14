"""Flask web front-end: the Overview grid and per-match detail sheets, reusing
every core module (bookies, matching, props, arb, arb_scan) as-is and adding
only a browser UI plus plain `threading` background workers (web/datastore.py).

The Flask process only gathers data and serves cached JSON snapshots; all
painting/scrolling happens in the browser, a separate process, so the heavy
matching/counting can never hitch the UI.
"""

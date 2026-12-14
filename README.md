# bookviewer

Live odds aggregation across Australian bookmakers, US sportsbooks and exchanges
(Pinnacle, Betfair, Kalshi, Polymarket, Novig, 4casters, ...), with fixture
matching across books, a no-vig fair-price model, and +EV / arbitrage detection.

- `backend/` — the current Go backend (feeds, matching engine, fair model,
  journal/archive, web UI). See `backend/README.md`.
- `bookviewer/`, `web.py` — the original Python/Flask app.
- `docs/` — per-book notes on each API's response shape and market mappings.

## Running

```bash
# Go backend
cd backend && go build ./cmd/bookviewer && ./bookviewer -h

# Python app (http://127.0.0.1:4000)
pip install -r requirements.txt
python web.py
```

Credentials (Betfair, Kalshi, 4casters, ...) are read from a `.env` file at the
repo root, which is not committed.

## Tests

```bash
python -m pytest -q tests      # Python, pure logic, no network
cd backend && go test ./...    # Go
node --test backend/tests/     # UI model tests
```

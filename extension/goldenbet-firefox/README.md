# Bookviewer GoldenBet bridge (Firefox)

GoldenBet888's API (`api.goldenbet888.com.au`) is fronted by Cloudflare Bot
Management that rejects *any* automated HTTP client — even a real, fully
clearanced headless browser making the calls itself returns 406 (see
`docs/goldenbet.txt`). The only thing that reliably gets through is an actual
person browsing the site.

So instead of fetching GoldenBet's odds, Bookviewer **reads them out of your own
browser session**. This extension watches the board/prop JSON that the
GoldenBet page fetches while you use it normally, and relays a copy to the local
Bookviewer app. Nothing is spoofed, no token is forged, and no extra requests
are made to GoldenBet — the page decides what to fetch; the extension just
forwards what comes back (the response still reaches the page untouched).

This is a **Firefox** extension on purpose: it relies on
`webRequest.filterResponseData`, Firefox's API for reading a response body from
an extension. Chrome has no equivalent (only the intrusive `chrome.debugger`
API), which is why the passive approach is Firefox-only.

## Install (temporary, for development)

1. Start Bookviewer: `python web.py` (it listens on `http://127.0.0.1:4000`).
2. In Firefox go to `about:debugging#/runtime/this-firefox`.
3. Click **Load Temporary Add-on…** and pick `manifest.json` in this folder.
4. Open <https://goldenbet888.com.au> and browse to the **tennis** board.
   - The moneyline overview fills as soon as the tennis board loads (one fetch).
   - A match's extra markets (handicaps, totals, …) arrive when you **open that
     match** — passive capture only sees what you actually browse.

The GoldenBet column in Bookviewer should populate within a tick or two. If you
close the GoldenBet tab, its data ages out after ~90s and the column empties
(see `FRESH_SECONDS` in `bookviewer/bookies/goldenbet.py`) — that's intended, so
stale prices never masquerade as live.

A temporary add-on is unloaded when Firefox restarts; reload it via
`about:debugging` each session (or package/sign it for a permanent install).

## How the pieces fit

```
Firefox page  ──fetch──►  api.goldenbet888.com.au   (real session, past Cloudflare)
     │                          │
     │  ◄── response ───────────┘
     ▼  (filterResponseData tap; page still gets the bytes)
background.js  ──POST {url, body}──►  http://127.0.0.1:4000/ingest/goldenbet
                                             │
                                             ▼
                              GoldenBetInbox  (bookviewer/bookies/goldenbet.py)
                                             │  parsed each tick by GoldenBetClient
                                             ▼
                                   Bookviewer Overview + detail sheets
```

## Status / limits

- **Parsing is HAR-derived, not live-verified.** The market shapes were mapped
  from a captured session, never confirmed against a live feed (that was
  impossible until this transport existed). Sanity-check the odds against the
  GoldenBet site before trusting any arb flagged on them.
- **Coverage = what you browse.** The board is one fetch; props need each match
  opened. A future phase-2 could add an active in-page sweep (from a main-world
  content script calling the page's own token-minting path) to cover the whole
  board without clicking — deliberately not built yet.

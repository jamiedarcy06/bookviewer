# Bookviewer bet365 bridge (Firefox)

bet365's odds endpoints (`www.bet365.com.au/contentdata/*`) require a
per-request token minted client-side by an obfuscated bundle (see
`docs/bet365.txt` section 2). A whole day was spent driving a real,
stealth-patched automated Chromium browser to mint that token by simulating
clicks through the site (`docs/bet365.txt` sections 11-13) — it worked, but
turned out to be unreliable under sustained real use for reasons never
fully pinned down.

So instead, same as the GoldenBet bridge: Bookviewer **reads the odds out of
your own browser session**. This extension watches the board JSON that the
bet365 page fetches while you browse it normally, and relays a copy to the
local Bookviewer app. Nothing is spoofed, no token is forged, and no extra
requests are made to bet365 — the page decides what to fetch; the extension
just forwards what comes back (the response still reaches the page
untouched).

This is a **Firefox** extension on purpose: it relies on
`webRequest.filterResponseData`, Firefox's API for reading a response body
from an extension. Chrome has no equivalent (only the intrusive
`chrome.debugger` API), which is why the passive approach is Firefox-only.

## Install (temporary, for development)

1. Start Bookviewer: `python web.py` (it listens on `http://127.0.0.1:4000`).
2. In Firefox go to `about:debugging#/runtime/this-firefox`.
3. Click **Load Temporary Add-on…** and pick `manifest.json` in this folder.
4. Open <https://www.bet365.com.au> and browse to **Tennis** (via "Upcoming
   Tennis" in the left nav, or All Sports → Tennis), then click a tour card
   (ATP Tour / WTA Tour / Challenger Tour).
   - Landing on a tour's default **"To Win Match"** tab fills that tour's
     moneyline (the Overview grid column).
   - Bookviewer maps 6 more markets per tour (Set Betting, 1st Set Winner,
     1st Set Total Games, Total Sets, Handicap - Games Won, Total Games —
     see `PROP_MARKET_TABS` in `bookviewer/bookies/bet365.py`). Click
     through those tabs too (the row of tabs above the match list) to fill
     a match's detail sheet beyond just its moneyline.
   - This is a **tour-wide** capture, not per-match: clicking "Set Betting"
     once captures that market for *every* match in that tour, not just one
     you click into. You do not need to open individual matches.

The Bet365 column in Bookviewer should populate within a tick or two of
clicking a tour's "To Win Match" tab. If you stop browsing bet365, each
market/tour combination ages out after ~120s and its data stops being shown
(see `FRESH_SECONDS` in `bookviewer/bookies/bet365.py`) — that's intended,
so stale prices never masquerade as live.

A temporary add-on is unloaded when Firefox restarts; reload it via
`about:debugging` each session (or package/sign it for a permanent install).

## How the pieces fit

```
Firefox page  ──fetch──►  www.bet365.com.au/contentdata/...   (your real session)
     │                          │
     │  ◄── response ───────────┘
     ▼  (filterResponseData tap; page still gets the bytes)
background.js  ──POST {url, body}──►  http://127.0.0.1:4000/ingest/bet365
                                             │
                                             ▼
                              Bet365Inbox  (bookviewer/bookies/bet365.py)
                                             │  parsed each tick by Bet365Client
                                             ▼
                                   Bookviewer Overview + detail sheets
```

## Status / limits

- **Coverage = what you browse, one tour+market tab at a time.** Unlike a
  single-call board (e.g. GoldenBet's), bet365's moneyline and each of the 6
  extra markets are 21 separate (market, tour) combinations
  (`PROP_MARKET_TABS` × `TOURS` in `bookviewer/bookies/bet365.py`), each only
  as fresh as the last time you had that specific tab open. The per-match
  "coupon" page (opening one match individually) is not parsed yet — a
  documented, deliberate phase-2, same as GoldenBet's own per-match props.
- Response parsing (the flat pipe/semicolon text format, three market
  shapes) **is live-verified** against real captured bet365 responses —
  unlike GoldenBet's HAR-derived mapping, this was built and tested against
  the live site over an extended investigation (`docs/bet365.txt` sections
  4-13). Still sanity-check prices against the bet365 site before trusting
  an arb, as with any bookie here.

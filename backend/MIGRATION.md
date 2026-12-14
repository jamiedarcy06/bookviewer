# Replacement status â€” 2026-11-07

Target: Go owns the live backend; Python owns independent research/settlement/
backtesting. NBA, NFL, NCAAB and NCAAF only. Fresh history, no old DB migration.
This is not yet a complete replacement of the Python application's coverage.

## Implemented in this continuation

- Native 4casters collector: 4casters shared authenticated websocket + REST healing,
  verified side/line replacement, three-level dollar liquidity, canonical game
  matching and player/team-total mapping from the Python reference tables.
  Per-game caches include child props and actual order expiry. One two-second
  memory poll per sport; at most seven REST snapshots per two minutes normally.
- Durable research archive publisher and independently managed Python worker.
  ESPN and pure legacy settlement rules; missing results remain pending and
  unsupported markets remain unsettled. Cancelled/postponed fixtures void.
- Go cached/gzipped/conditional archive API, with no research execution on the
  live request path. Research failures retain the published snapshot.
- Archive replay UI: configurable entry/sizing/liquidity/book/market rules,
  actual recorded intervals and contemporaneous kickoff, outcome deduplication,
  CSV export, statistics and historical interval inspection. Frontend review is
  left to the user; correctness checks are automated.
- A read-only Go matching audit that compares canonical identities to the
  verified Python tables and optionally compares two running Go processes.

## Added: odds screens

- Native 4codds anonymous game and player/team-prop boards for all four
  supported leagues where offered. Per-side source book/timestamp and delayed
  status are retained; directly streamed venues are excluded. Opposite prices
  on different rungs never pair. Cached props retain their original fetch time.
- Native BestBook cookie/SSE slate and compact/full game messages, seven shared
  game streams plus the short slate read (eight connections maximum). Soonest
  NBA/NFL games are pinned; other games rotate, expire after 180 seconds without
  a loaded message, and reconnects publish a new board atomically. Source feed
  health filters prices; every eligible book price is kept for inspection.
- Both screens remain fair sources only and cannot produce executable bets.
  Native parser/transport tests and bounded live probes cover these paths.

## Added: requested Australian sources

- Betfair, Ladbrokes, TAB and BetR now have native Go collectors. Sportsbet and
  TABtouch were already native; all six are in both default launch lists.
- Betfair uses the existing account credentials for read-only catalogue RPCs
  and its authenticated AUD price feed. Delayed data is rejected; back ladders,
  spread orientation and anytime-TD lay-as-Under liability are preserved. No
  unsupported Betfair college path is added.
- TAB uses native Firefox-compatible TLS/HTTP with a persistent cookie jar,
  bounded 403-handshake retries and a shared two-minute cooldown after repeated
  access failures. This requires Go 1.27 and pinned tls-client/fhttp dependencies.
- The three new sportsbook collectors bound card sweeps (four nearest starts
  pinned, eight rotating); BetR refreshes three tabs per card per visit. Cached
  observations retain their source times and expire after five minutes. Large
  slates may exceed fresh coverage capacity. Failed details surface in health.
- Captured live TAB/BetR NBA and Ladbrokes NCAAB parser cases and fixed Betfair
  exchange cases test identities, signs, rung splitting, player subjects,
  suspension/delay guards and depth. The isolated six-source matching audit
  reported zero wrong/split fixtures in its available snapshot.
- Live availability caveats: TAB passed a full NBA card read but also returned
  intermittent 403s during multi-league acquisition; these remain visible.
  Ladbrokes' NBA listing was empty in both native and legacy clients, while its
  NCAAB card was verified. Broader native sources retain their existing coverage.

## Remaining sources (6)

BetRight, CrownBet, PalmerBet, PlayUp, PointsBet and TradieBet.

Pascal and predict.fun are excluded from the migration at the user's request
(2026-11-07).

Further bookmaker ports are deferred at the user's request (2026-11-07).
The screens must retain per-side book provenance and deduplication, never become bettable,
and BestBook must retain the eight-stream IP cap. Credentials/configuration,
native availability and verified market coverage determine the remaining order.
Keep bet365, GoldenBet and Picklebet disabled; no session relays or App Check
workarounds. Do not add unsupported college coverage or tied-period moneylines.

## Added: scalable research storage and historical replay

- Independent SSD research index (`research/storage.py`): checksummed journal
  ingestion resumes at durable byte offsets; raw observations and their time/
  identity indexes commit with cursors in batches of at most 200 frames. Native
  working-set checkpoints commit with derived intervals every 100 frames. A
  failed pass resumes after the last transaction, without duplicating intervals.
- Recorded and native replay profiles are separate. Native profiles fingerprint
  the helper binary/settings, replay **all eligible raw quotes**, including
  negative EV, and use the production Go engine/fair code. Recorded run settings
  apply unless explicitly overridden. Cutoffs, source-weight multipliers,
  freshness and bettable sets are configurable; the 300 golden cases stay pinned.
- Native point-in-time inspection uses indexed observations available then:
  both sides of every book, provenance, source weights, limits and matching-price
  depth. Native backtest JSON includes entry/closing inspections and CLV. Entries
  never inspect future results or closing values. Restarts/outages break delay
  continuity; full Kelly and optional fixed-dollar stakes support research.
- Closing fair continues after the bet book pulls. Its last valid pre-start
  fair and the book's last price are stored independently with separate stamps;
  upcoming closes are provisional. Archive details display closing fair/CLV.
- Settlement results live per fixture in the research index, fetched in bounded
  batches. Old results JSON is an optional one-time/changed-file import, not an
  ever-growing worker output. Settled-day cache validation reads result hashes,
  without loading old box scores or intervals.
- Publication streams positions into immutable ~8 MiB chunks by first-known
  kickoff day and fixture, gzip-compressed on disk, then atomically publishes a version-2 manifest. Unchanged days
  reuse their chunks. Go serves bounded cached chunks without research execution;
  the browser loads selected day windows (64 MiB maximum), merging split paths
  before entry selection. Superseded generated chunks have a one-hour reader
  grace from retirement and cleanup checked on publication. Catch-up publishes
  at most once per five minutes. Raw journal/index history is never removed by this.
- `backend/research.ps1 start` builds the offline native helper and selects raw
  replay automatically. The first index/replay is linear in history once per
  new profile; later passes ingest/replay only new frames. A persistent helper prices
  changed markets and expiry boundaries, ignoring timestamp-only closing changes. Source/weight/depth
  inspection at arbitrary historical entries is available through the research
  CLI/JSON export; the browser click-through shows intervals and closing values.

## Added: unattended operations

- `backend/operations.ps1 start|stop|restart|status` manages a hidden independent
  supervisor, the Go backend and Python research worker. Process exits restart
  with bounded backoff. A backend stalled for 15 minutes gets a drained restart;
  graceful shutdown has six minutes before forced termination is logged.
- OS locks reject duplicate supervisors, recording writers and research workers.
  Existing unmanaged processes must be stopped before handing ownership over.
  Windows stays awake while the supervisor runs. This is process supervision,
  not a registered Windows service or boot/logon task.
- Independent minute checks monitor durable commit/pricing progress, expected
  venue/league sweeps, stream coverage, research publication and crash loops.
  Disk alerts fire below 20 GiB or 5% free. Existing `.env` ntfy settings apply;
  alerts have startup grace, persistence, hourly repeats and recovery messages.
  Local status/logging works without ntfy; status states whether it is enabled.
- Independent lossless sealed-segment compaction: continuous 30-second batches,
  ten-second retries, for segments older than five minutes, never the newest. No eight-file ceiling. Gzip is fsynced and verified byte-for-byte before
  atomic publication/raw removal. All observations remain available in place;
  no time-based deletion or lossy aggregation. Go validation/replay and Python
  research support mixed raw/compressed history and stable logical byte cursors.
  A separate compactor lock permits concurrent research; readers handle atomic
  raw-to-gzip transitions with stable logical byte cursors.
- Automated checks cover compression/rebuild/cursor continuity, partial
  publication recovery, disk/write failures, alert debounce/recovery, process
  restart backoff, graceful stop and compressed Go validation/restart recovery.

## Research/backend work still required

Coverage/latency checks implemented on 2026-11-07:

- Eight-card sweeps (two nearest pinned, six rotating), with 30 seconds for
  detail work after listing, across Sportsbet/Kambi/Ladbrokes/TAB/BetR. Deadline
  interruptions advance past attempted cards only; unvisited cards remain next.
  Sportsbet rotates its extra groups rather than starving later groups.
- Shared Novig event catalogue and no market sweeps for empty leagues; larger
  Polymarket pages retain actual page-level observations. Fixed 4codds batch
  delivery timestamps and removed network IO from its shared props lock.
- Betfair catalogue limit aligned to the verified 1,000-market hard cap;
  the prior 100-market ceiling rejected valid basketball listings.
- Sportsbet bare/parenthesized/numbered totals and handicap selection shapes;
  Kambi complementary-rung validation. Pure regressions cover all four sports.
- `scripts/verify_go_coverage.py` audits the live backend's identities, pairing,
  freshness, executable-depth structure and venue/league coverage. Health exposes
  in-flight progress, quote stamps/stale counts and unread hot/closing depth.
- Isolated live audit: 7 NBA / 48–49 NCAAB / 111 NCAAF fixtures, zero invariant
  errors. NFL had no eligible fixture inside 24h, so live NFL validation remains
  limited to its empty acquisition path (semantics covered by parser tests).

Operational limits remain visible: Sportsbet/BetR can exhaust detail budgets
and provide partial slate/market coverage; TAB intermittently returns 403 and
cools down; Poly US depth is constrained to 12 books/minute and cannot cover
thousands of outcomes promptly. Complete fresh coverage is not claimed.

## Acceptance for a complete replacement

Every remaining enabled venue needs native acquisition, captured parser tests,
the live identity/semantics audit, transport pacing and honest freshness/depth.
Research needs restart-safe exact entries, all required settlement markets and
bounded incremental history. Operations need supervised restart/drain plus disk
and feed/recording alerts. Keep the 300 fixed fair parity cases pinned; model
or identity changes must never regenerate their own expected answers.

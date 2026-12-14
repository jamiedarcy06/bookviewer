# Bookviewer Go backend

Native live collection, matching, pricing, recording and HTTP serving for **NBA,
NFL, EPL, UEFA Champions League, La Liga, NCAAB (D1 men's basketball), and NCAAF (FBS + FCS)**. Python is for research
and settlement/backtesting, not a subprocess in the live pipeline.

The Python application is archived in commit `1a2c9e8`. Its SQLite files are not
opened or migrated. Existing Python source remains available as reference.

## Run

Go 1.27+ is required. A checksum-verified workspace toolchain is available in
`../.tools/go` on the development machine. External modules include
`golang.org/x/text` for Unicode normalization, `github.com/coder/websocket`, and the native
`tls-client`/`fhttp` transport used by TAB (plus their transitive dependencies).

From the repository root on Windows:

```powershell
# Offline, explicitly labelled demo. No bookmaker requests.
.\backend\run.ps1 -Data "$PWD\backend\data\demo"

# Actual public market data; fresh history, no order placement.
.\backend\run.ps1 -Live -Data "$PWD\backend\data\recordings"

# Request a graceful stop; accepted recordings drain before exit.
.\backend\bin\bookviewer.exe stop -data "$PWD\backend\data\recordings"
```

Open <http://127.0.0.1:4100>. The default bind is loopback only. `-addr` can
change the port, but public/network binds are deliberately rejected. No API in
this service places bets or sends notifications.

On other platforms, from `backend/`:

```sh
go build -trimpath -o bin/bookviewer ./cmd/bookviewer
./bin/bookviewer -live -data /path/on/ssd/bookviewer-go
```

Without `-data`, `BOOKVIEWER_GO_DATA` is used, then `%LOCALAPPDATA%/bookviewer-go/recordings`
on Windows, otherwise `data/recordings`. On this machine `.env` sets
`BOOKVIEWER_GO_DATA=G:/bookviewer-go/recordings` (the 2TB HDD; since 2026-11-11):
the journal is append-only, so the HDD takes it fine. Never leave it on a
default that resolves inside an app sandbox (Codex redirects `%LOCALAPPDATA%` into
its package cache, which an app reset deletes); `.env` keeps every launcher on the
same directory. The research index takes scattered writes and stays on the SSD
(`BOOKVIEWER_RESEARCH_DB`, see below). Kalshi's signing key lives at
`G:/bookviewer-go/kalshi` (`KALSHI_PRIVATE_KEY_PATH`).
Credentials are read from environment or the repository `.env`; the existing
public Pinnacle guest-app key can be overridden with `PINNACLE_API_KEY`.

Kalshi authentication requires **both** `KALSHI_API_KEY_ID` and
`KALSHI_PRIVATE_KEY_PATH` (absolute PEM path). A key ID alone cannot authenticate
even read-only requests. Native Ed25519 and RSA-PSS signing is done immediately
before dispatch, after pacing/cooldown waits. The signer rejects non-GET requests.
To create a new pair outside version control:

```powershell
backend/bin/bookviewer.exe kalshi-keygen -dir "$env:LOCALAPPDATA/bookviewer-go/kalshi"
```

Register the generated `public.pem` on Kalshi's API-key page with read-only
permissions. Use the **new** ID Kalshi returns with `private.pem`; a generated key
cannot sign for a different existing key ID. The private key is never logged,
recorded or sent to Kalshi. Without both settings, requests remain anonymous.

Useful flags: `-venues pinnacle,polymarket_us,sportsbet`, `-sports nba,ncaaf`,
`-poll 30s`, `-addr 127.0.0.1:4100`. The pause is after a completed fetch, so a
slow API never creates overlapping sweeps of the same venue/sport.

## Active sports configuration

Collection defaults to **NBA, NFL, NCAAB, NCAAF, EPL, UEFA Champions League and La Liga**. Set `BOOKVIEWER_SPORTS=nba,nfl,ncaab,ncaaf,epl,ucl,laliga`
in the repository `.env` (or process environment) to choose the active leagues.
NCAAF uses the existing Division I FBS/FCS identities and the collection horizon.
Supported modules: `nba`, `nfl`, `epl`, `ucl`, `laliga`, `ncaab`, `ncaaf`. This controls polling and shared stream subscriptions
across all enabled venues. Existing recordings remain available.
Explicit `-sports` overrides the environment; both Windows launch scripts expose
it as `-Sports 'nba,nfl'`. Changes take effect on the next server start.
For an already managed run, stop and start the supervisor with the desired
sports, data, venue and address settings: `operations.ps1 restart` keeps the
supervisor's original arguments and reuses its binaries.

Every sport uses one collection horizon, `domain.Horizon`: 12 hours since
2026-12-02 (was 24; `BOOKVIEWER_HORIZON=24h` widens it for a run). Soccer
results have three independent outcomes, jointly devigged and recorded.
See [EPL implementation notes](../docs/epl.txt) and [Champions League notes](../docs/ucl.txt) and [La Liga notes](../docs/laliga.txt).

## UI design and performance

The Go UI uses the Python UI's compact table workflow, with an odds-screen layout
inspired by Unabated: full-width comparisons, sticky match labels and headers,
tabular prices, and restrained green highlights. Keep performance, density and
usability ahead of decorative panels or animation. +EV is after fees; the odds
screen compares quoted odds before fees, including reference-only sources marked
with an asterisk. A best quote does not imply an executable bet or positive EV.

The UI has no framework, external fonts or runtime dependencies. Search, league,
market, book and kickoff filters run on the loaded snapshot. Render at most 100
opportunities or 100 two-sided markets per page, preserve unchanged rows and the
scroll container, and fetch only the active view. Poll after completion every
five seconds (health every fifteen), with no overlapping requests. Abort obsolete
requests on navigation or hiding the tab; pause also freezes network updates.
Archive/backtest remains independent and keeps its own snapshot refresh policy.
Maintain these constraints as the feed and market counts grow. Times on the live
board are explicitly Sydney time; theme and workspace selection persist locally.

## Current feed coverage

Fifteen native collectors are implemented: Pinnacle, Kalshi, Poly US, Polymarket,
Novig, Betfair, Ladbrokes, Sportsbet, TAB, TABtouch, BetR, Unibet, 4casters,
4codds, and BestBook. All four leagues are supported where the
venue offers them. An empty current NFL slate is normal when all fixtures are
outside the collection horizon. Health distinguishes a successful empty fetch from
a failed fetch. The remaining legacy bookmakers are **not yet
ported**; source and market breadth is narrower than the old application.

Betfair, Ladbrokes, Sportsbet, TAB, TABtouch and BetR are enabled in the default
live venue list. Betfair uses the existing `BETFAIR_APP_KEY`, `BETFAIR_USERNAME`
and `BETFAIR_PASSWORD`; catalogue RPCs are read-only and the authenticated AUD
price feed rejects delayed data. Native three-level back depth and lay-as-Under
TD liability are retained. Betfair AU has no verified college offering.

Ladbrokes, TAB, BetR, Sportsbet and Kambi fetch at most eight eligible cards
per sport per sweep: the first two starts stay pinned and six others rotate.
Detail work has a 30-second budget after the listing; only attempted rotating
cards advance the cursor, so a timeout does not skip the unvisited tail. BetR uses this card budget,
refreshing its base bundle plus at most three rotating tabs per card. Cached
quotes retain their original read times and cards expire at five minutes;
rotation is a request budget, not a guarantee of complete fresh coverage on a
large slate. Successful full cards withdraw missing markets; failed reads leave
previous observations to age and appear in feed health. TAB uses a native Firefox
148 transport profile and a persistent cookie jar, with up to two retries for
the documented initial 403 handshake. Repeated 403s park all TAB requests for two
minutes. Live checks observed intermittent access failures even with successful
single-card reads; the health page exposes these rather than claiming coverage.
Ladbrokes currently returns no NBA fixtures in both native and reference clients;
its college EventCard path has been checked live.

4codds and BestBook are odds screens, used only for fair-value references;
neither is bettable. 4codds reads anonymous delayed boards, excludes directly
streamed source books, and retains each side's exact book and source timestamp
separately from its fetch time. Player/team props are cached for 60 seconds;
failed refreshes preserve the original observation time and expire at five
minutes. Mismatched spread/total rungs never pair.

BestBook supports NBA/NFL/NCAAB, with no NCAAF feed. One shared cookie and seven
game workers plus a brief slate stream stay within eight streams per IP; no
additional sessions/proxies are used. The soonest two NBA and two NFL games are
pinned; other in-window games rotate through remaining workers. Data expires
180 seconds after the last fully loaded message. Reconnect snapshots and their
initial changes are staged before atomic publication, so missing props are
removed and partial reloads never freshen an old board. Down sportsbook feeds,
exchanges, Pinnacle and DFS pick'em quotes are excluded. Each side carries the
best book plus every eligible sportsbook's odds/source timestamp; the live
market detail displays this provenance. `bestbook_stream` in health reports
connections, freshness and shared cooldowns. BestBook is disabled by default
(2026-11-09: its new Turnstile gate rejects the native session). Health has an
Enable/Disable button; the choice is saved in `DATA/bestbook.json` and survives
restarts. Disabling drains its streams and stops all upstream requests. 4codds
remains enabled by default.
Pascal and predict.fun are excluded from the migration by request.

4casters uses `FOURCASTERS_API_KEY` from the existing local configuration (bare
Authorization header). One shared websocket subscribes to the requested sports;
REST snapshots every 120 seconds seed/heal the board and reconnects force a fresh
snapshot. A side/line update replaces its entire slice, including an empty
cancellation; a snapshot cannot overwrite a newer stream delta, including during
startup. Game builds are cached individually, including their child prop games,
and re-read every two seconds without requests. Expiry invalidates a cached build
at its actual expiry time. Taker prices, each team's own handicap, three-level
`sumUntaken` dollar depth, and 1% commission on winnings retain the verified
Python semantics. Health exposes stream connection/messages and per-league
snapshot times. Missing credentials fail this feed explicitly without affecting
other collectors.

The collectors carry verified moneylines, main/alternate spread and total pairs,
plus explicitly mapped periods/team totals and player props. Unsupported market
names are omitted rather than guessed. Many-way scorer lists and mismatched
half-moneyline settlement contracts are not paired. Whole-number lines may be
displayed and recorded, but are excluded from EV because of pushes.

Player names go through three steps, none of them fuzzy. `identity.Player` /
`EPLPlayer` normalise punctuation, Unicode (incl. ss for the sharp s, dotless i,
o-slash) and listed aliases. `feeds.Spellings` (called by the service before
`Engine.Apply`, so the journal records its result) folds one book's own variants
on a game (a name and the same name plus a suffix; on screen feeds an initial and
its unique full name), and, for EPL, a name only one venue uses onto the single
name two or more other venues use that it contracts or expands to (Novig's legal
names, TAB/PointsBet short forms). `engine.reconcilePlayers` then folds initials,
short first names and one-sided suffixes per game, only when exactly one name
fits. The `/mappings` page lists the orphans left. NBA/NFL team aliases and college lookup,
collision, school/mascot and ambiguity rules come from the archived verified
tables embedded in `internal/identity/teams.json`.

## Coverage and latency checks

Run `python scripts/verify_go_coverage.py --url http://127.0.0.1:4100
--output coverage.json` (on one line). This reads only the running backend's
health and market endpoints, without extra bookmaker calls or database scans.
It reports every enabled venue/league, market counts, quote/source/depth age
percentiles, missing depth, reference coverage, delayed screen quotes, sweep
durations and partial/error states. It checks canonical fixtures, pairing
identity, the collection horizon, freshness, player subjects, half-line EV eligibility
and matching executable dollar depth. An empty slate remains distinct from an
unloaded/failed source. Zero errors validates these invariants; it cannot prove
that an upstream source offers no omitted markets or that an empty NFL slate
has been tested live. Parser regression tests cover all four league families.

Sportsbet has at most two extra grouping reads per selected card; group cursors
advance on failures and old groups retain their original receipt times. Bare
Over/Under selections use the supplied handicap; parenthesized and numbered
alternate ladders retain each rung. Its grouping rotation shares one pacer
across sports, so each group has a cadence (near games' props 1 min, quarters
2 min; games more than 6h out 4 min) and the rotation reads the most overdue
against its cadence first; a near game's unread groups lead a cold start
(2026-11-29: far games' quarter groups had starved tipping games' player
props past the 5-min expiry, then strict near-first starved far games). The
game picked in the +EV page's game filter (`/api/ev?focus_game=`,
`focus.Game`, 30s TTL) is refreshed first on every rotating venue.
Kambi rejects non-complementary line pairs.
Novig shares its one-minute event catalogue across leagues and skips market
requests for empty in-window leagues. Polymarket uses 20-event pages; each
page's quotes retain that page's receipt time, as do Novig market pages.
4codds batch delivery time includes subsequent props reads without freshening
its board or cached quotes. Its per-sport cache lock no longer covers network IO.
Health shows in-flight elapsed time, oldest/newest returned quote stamps and
quotes already stale at completion. REST depth also counts hot/closing
instruments that have never been read; a low age among read books alone does
not imply coverage.

The 2026-11-07 isolated live audit saw seven NBA, 48–49 NCAAB and 111 NCAAF
fixtures and no in-window NFL fixture. Identity/pairing/freshness/depth-structure
checks reported zero errors. Warm snapshots reduced Polymarket college sweeps
from roughly 59–70 seconds to 23–24 seconds and Novig NCAAF from roughly 59 to
24 seconds; these are observations, not latency guarantees. Sportsbet and BetR
still hit their detail budgets with partial coverage, especially on college
slates. TAB's intermittent 403s still cause shared cooldowns. Poly US depth
remains limited to 12 books/minute, with most hot instruments initially unread;
Kalshi hot coverage and Polymarket subscription coverage are reported separately.
Betfair now uses the verified 1,000-market catalogue cap (rather than 100),
retaining explicit rejection at the cap so truncation cannot masquerade as an
empty NBA board. No quota increase, proxy or fabricated freshness hides limits.

## Architecture and failure behavior

- `internal/feeds`: native HTTP parsers. Only pre-match fixtures within the horizon (12h)
  are priced. Cached quotes retain their actual fetch timestamps.
- `internal/transport`: one dispatch worker per venue, shared by all sports and
  depth requests. Context cancellation and server Retry-After govern dispatch.
  Older queued work ages into priority. Poly US book-route cooldowns are isolated
  from its board, while still sharing parent pacing. This coordinates this
  process only; another application on the same IP still consumes API capacity.
- `internal/engine`: canonical fixtures and independent complementary market
  pairs, not whole-player-category recomputes. An unsuccessful enqueue does not
  advance the observed state. Live startup always requires fresh observations;
  recordings are never passed off as fresh live data.
- `internal/fair`: pure power-devig, inverse-spread blending, self-exclusion,
  reference confidence/cross guards, fees, EV and Kelly. 300 fixed Python golden
  cases verify fair-probability agreement. Model settings are recorded per run.
- `internal/depth`: demand-driven, instrument-deduplicated Kalshi batches (up to
  100 per 30 seconds anonymously, or per 5 seconds with authentication) and Poly
  US books (up to one per 5 seconds). Authenticated Kalshi parent pacing remains
  a conservative one request per second across all four boards and depth. Hot/closing
  work has priority; one dispatch in five reserves lower-tier coverage. These
  are capacity bounds, **not promises of complete coverage**. Health exposes
  candidates, never-read counts and achieved hot-book ages. Fresh matching-price
  ladders enrich quotes; unknown depth remains unknown.
- Polymarket depth uses native WebSocket shards (up to 1,000 tokens each), with
  a 20,000-token ceiling and explicit uncovered count. Hot/closing tokens win
  capacity. Top-three levels are sampled on change at two-second intervals;
  intermediate changes inside that interval are not retained. No collector
  writes to a database or waits for a checkpoint.
- `internal/journal`: one writer, bounded 128-batch admission queue, retry of
  failed writes, explicit commit acknowledgement after `Sync`, automatic OS lock
  release after crashes, checksums and incomplete-tail recovery. Disk failures
  surface in health and eventually cause explicit acquisition backpressure.
  Accepted queued data is volatile until acknowledged; a hard kill can lose
  outstanding batches. Graceful stop drains the queue. No silent drop policy.
- `internal/service` / `internal/httpapi`: cached +EV board, full native market
  detail with source weights and book prices, recent session openings, research
  archive/backtest and health. Session history is explicitly session-only. The
  archive is a durable independently published research snapshot, not a request-
  time journal scan or Python subprocess.

Append-only recording removes SQLite WAL/checkpoint contention. It does not
make arbitrary disk failure harmless or remove the need for storage capacity
monitoring. Completed segments can be moved/compacted for research while the
active partition remains on SSD. Lossless sealed-segment compaction and independent ntfy monitoring are
available through `operations.ps1` (below).

## Recording format and Python research

Files are UTC day partitions containing 32 MB JSONL segments. Each complete line
is one versioned, checksummed transaction with a monotonically increasing
sequence, commit-attempt timestamp and records. Only the final incomplete line
is recoverable; checksum failures in complete frames fail validation.

Record kinds include `run`, `fixture`, `quote`, `seen`, `withdraw`, `depth`,
`cycle`, `opportunity`, `opportunity_end`, `run_stop`. A quote record stores one
venue's complementary pair, not every other venue's unchanged quote. Fixture
labels are separate from quote updates. Depth references retain probability and
share units; displayed stake sizes are converted to dollars.

```powershell
python research/bookviewer_go.py inspect --data backend/data/recordings
python research/bookviewer_go.py export --data backend/data/recordings --kind quote --out backend/data/quotes.jsonl
python research/bookviewer_go.py fetch-results --data backend/data/recordings --out backend/data/results.json
python research/bookviewer_go.py backtest --data backend/data/recordings --results backend/data/results.json --min-ev .03 --hours 4 --kelly .5 --out backend/data/backtest.json
```

Only explicitly enabled result fetching makes network calls. It queries ESPN and reuses the archived
pure result parsing/settlement rules, without opening the old databases. Missing
or unsupported results remain pending/unsettled. Backtesting uses observed +EV
intervals, a fixed reference bankroll, explicit reaction delay, optional known
minimum liquidity, and depth-capped stakes. Entries never inspect results or CLV.
Restarts and recording gaps over 30 seconds terminate intervals conservatively.
It does not yet reproduce every old archive filter or correlation statistic.

### Live market inspector: departed books

A book that leaves a market never just vanishes from the live inspector
(user, 2026-11-25). `GET /api/market/{id}` (`Engine.Inspect`) returns
`departed`: every book that quoted the market and doesn't now, with its last
quote (`quote.observed` = the last fetch that still carried it) and `how`
(`withdrawn`: a fetch came back without it, `gone_at` = that fetch; `stale`:
its feed stopped refreshing it, `gone_at` = when it aged past `MaxAge`). The
engine keeps withdrawn quotes per market (`Engine.gone`) until the book quotes
it again or the fixture starts, so a market every book has withdrawn still
inspects. The order book (`OrderBook.withDeparted`) shows each departed book's
last price greyed with "last fetch HH:MM:SS - Xm ago - pulled HH:MM:SS"; it is
never a best price, cross, fair input or EV, and can't be logged as a bet. A
book still quoted through a screen keeps its live row.

### Archive & backtest

Manual review preloads the next three entry inspectors sequentially with a bounded browser cache.
Results automatically show the full closing market inspector, including after a Pass.
Closing endpoints require a saved decision for that position; preloads expose entry snapshots only.

The **Manual backtest** tab offers qualifying historical entries one at a time,
with the full recorded market at entry. Closing values and settlement are hidden
until an immutable **Trade** or **Pass** decision is saved. Decisions support
notes; CLV and results are revealed immediately afterward. Passed trades show a
hypothetical result and never enter the portfolio. Accepted trades contribute
to realised P/L, ROI, stake-weighted CLV and return on the starting portfolio.
Stakes are flat (optionally capped at liquidity), without compounding. Exposure
is controlled by the human; each position is offered once at its first qualifying
time, in chronological order. Reveals can inform later decisions on the same game.

Sessions resume after refresh/restart and export a decision CSV. Rules, entries,
results and closing lines are frozen at session creation; pending settlements
remain pending in that session. `/api/backtest/manual` creates/lists sessions;
`/{id}`, `/{id}/market`, `/{id}/decision` and `/{id}/finish` resume, inspect,
record and finish one. Files live in `manual-backtests/` beside the archive:
an immutable `.queue` and atomically replaced `.json` decision log. The API
releases only allowlisted entry fields before a decision, never future results.

The Go UI's **Archive & backtest** tab consumes `/api/archive`. Python grades
recorded positions with the archived pure ESPN/settlement rules (including
injury-report/DNP voids and postponed/cancelled games); entries are selected in
the browser from natively replayed quote intervals (including negative EV).
Changing an entry/sizing rule within the loaded window is local:
EV minimum/cap, odds bounds, hours/minutes before kickoff, reaction delay,
known/unknown liquidity policy, depth-capped stakes, books/markets, league/search,
Kelly fraction, EV shrink and reference bankroll. Optional one-book/one-position
rules choose the earliest eligible entry, highest EV on simultaneous entries.
Results are reporting-only and never entry rules. Sorting, pagination, CSV export
and a historical-interval inspector are included. Summary statistics show P/L,
ROI, expected P/L, correlated model sigma, game-clustered z and entry-order
drawdown; the interface states their assumptions.

```powershell
# Build the independent offline native replay helper (from backend/).
go build -trimpath -o bin/research.exe ./cmd/research

# From the repository root: incremental offline publication. Missing indexed
# settlements stay pending. --results optionally imports an existing results JSON.
python research/bookviewer_go.py archive --data PATH --out PATH/research/archive.json

# Independent read-only ESPN settlement/materialization worker, every 5 minutes.
# It does not run Flask or participate in the live collection/pricing pipeline.
.\backend\research.ps1 start
.\backend\research.ps1 status
.\backend\research.ps1 stop
```

`research.ps1 -Data PATH` selects a different Go recording directory. The worker
holds an OS output lock to reject duplicates and publishes by atomic rename;
failed rebuilds leave the last good snapshot intact. Its stdout/error logs live
in `DATA/research/`. Go defaults to `DATA/research/archive.json`; `-archive PATH`
overrides it. Go caches/compresses the published file with ETags; no journal or
SQLite work happens in an archive request. Publication errors/missing files return
503, and the UI explicitly marks previously loaded data stale on refresh failure.
Both snapshot generation time and recording cutoff remain visible.

**The archive page (since 2026-11-11) is built without any index:** the supervisor's research
child runs `bookviewer_go.py archive --cache --floor 0`, i.e. `research/cache.py`, which runs
the Go builder (`research build`, `internal/archive`) below normal CPU priority. The builder
replays the journal in order from its checkpoint and keeps only price stretches at or above
the EV floor (0%), each with the bet book's 5-level ladder (after-fee price per level, the
book's limit) and the fair value's quality (weighted sources, Pinnacle's limit, widest source
spread, largest disagreement). Finished games are written to
`DATA/research/cache/<profile>/days/<day>/<game>.<frame>.json.zst` (the HDD), open games to
`open.json.zst`; the publisher settles them from `DATA/research/results.json` and writes the
page's manifest/parts, rewriting only days whose files or results changed. The profile hashes
the model source (archive, research, fair, engine, domain, journal) and the floor, so a model
change rebuilds from the journal and superseded profiles are deleted -- but only when asked
for (see below). Verified identical to
the index pipeline on 2,153 real frames (9,052 positions; 336 at the floor). The page refuses
EV rules below the floor; liquidity rules read the ladder (dollars at levels still meeting
the EV, stakes filled down it), with optional (EV, liquidity) tiers and fair-confidence rules.

**Pricing settings and the pinned archive (since 2026-11-22):** pricing choices live in the
repo-root `pricing.json` (`internal/pricing`, outside the model sources): a JSON patch onto
`fair.Default()` (`source_weights`, cutoffs, `bettable`; `_`-prefixed keys are comments, any
other unknown key is an error). Edit it and restart the backend. Every run record carries the
config the engine priced with and the archive replay applies it from that run on, so a settings
change needs no rebuild. `source_weights` scales a source's vote: 0 = read and shown, never votes
(Sportradar since 2026-11-22, the user's call); a scaled source keeps its pre-settings weight as
`domain.Source.Base`. The archive's model is pinned: `DATA/research/model.json` names its
profile and a frozen copy of the builder that builds it (`DATA/research/builders/<profile>.exe`),
so editing or redeploying model code no longer restarts the replay (`build_status.json`
`model_behind` says when the code has moved on). To rebuild under the current code, run `python
scripts/go_operations.py rebuild-archive`: it builds the research binary, writes
`research/rebuild.request` and restarts only the research child, which stages the new profile as
before. `python research/cache.py status` shows the pin. Since archive v3 every stretch also keeps
its fair's **source votes** (`archive.Vote`: each source's mid, bid/ask, pre-settings weight and the
settings multiplier then). The backtest re-prices the fair from them under `source_weights` rules
(`internal/backtest/reweight.go`, the archive page's "Fair sources (re-weighting)") with Blend's own
last step (`fair.Combine`). Exact for every stretch the archive kept: all 34,115 stretches of a
real-journal slice re-priced to their recorded fair bit for bit. A stretch the recorded model
priced below 0% isn't kept, so a change can't find those. Archives built before v3 refuse the
rule.

**Sharded rebuilds (since 2026-11-21, `internal/archive/shard.go`):** a new cache is built by 12
partitions of canonical fixtures, each a complete builder (replay View + Pricer + archive Builder) fed
its own games' records of every frame; a router sends fixture and run records to all, a book (depth)
record only to partitions whose markets quote it (replaying its latest record when a market first
does), and merges the open games into one `open.json`. The single builder ran ~60 frames/s on ~3
cores: each frame changes too few markets to spread, so half its CPU was serial. Byte-identical to
the single builder (`shard_test.go`, plus the live journal: frames 0-120,000, 54 MB open.json, 582
bets), 2.15x faster side by side on a busy machine; with ~10 open games each partition holds about
one, so the busiest game's per-frame work sets the pace. A cache keeps the layout it started with
(`state.json.zst` = one builder, `shards.json.zst` + `shards/<seq>/part-NN.json.zst` = sharded;
`research build -shards 0` forces one builder for a new cache). The supervisor runs it with
`GODEBUG=asyncpreemptoff=1` (Windows GC thread suspension was ~12% of the CPU).

**Fair-model experiments without the rebuild (since 2026-11-18):** the replay tape
(`internal/tape`, `cmd/tape`, `docs/replay_tape.txt`) records the model-independent half of the
replay -- each frame's `research.View` -- once (`DATA/research/tape`); `research/experiment.py run
NAME --patch '{...}'` prices it under a patched fair config (or edited `internal/fair` code) through the
same Pricer and archive builder, publishes and settles it under `DATA/research/experiments/NAME/`, and
prints the archive page's backtest next to the `baseline` experiment. With the recorded configs a
tape run writes the archive's files byte for byte; it never touches the live archive.

The SQLite index below remains for the CLI (`detail`, `backtest --native`) only.

Research maintains an index (`BOOKVIEWER_RESEARCH_DB`, else `DATA/research/index.sqlite3`;
keep it on an SSD) independently of the live server. Since 2026-11-11 (index v2) it
holds **no copy of the journal's records**: per frame only its sequence, time and
location (logical segment path + byte offset), each market's fixture, and the run
boundaries. Replay and point-in-time inspection read the frames back from the
journal itself, checksummed. v1 copied every record into an `observations`
table and reached 149GB (8x the compressed journal) in four days; a v1 file is
refused -- delete it and the journal rebuilds a v2 index. The index is derived and
disposable; fetched settlement results are also kept in `DATA/research/results.json`,
so a rebuild re-imports them instead of re-fetching. Journal byte cursors and
frame locations commit together (at most 200 frames); replay intervals and native working-set checkpoints commit
together (at most 1,000 frames or the watch-stage budget). The first import is linear in history; subsequent passes
process only new frames. A persistent native helper recomputes changed markets
and quote/depth/kickoff expiry boundaries using the production fair engine and
recorded run settings. Explicit model overrides create independent fingerprinted
profiles. `--recorded` opts into the older positive-EV-only interval view.

Archive publication uses a small version-2 manifest plus content-addressed
`archive.parts/*.json.gz` chunks (up to ~8 MiB before compression), grouped by **first-known UTC kickoff day**,
with stable boundaries between fixtures. Catch-up publishes at most once per watch interval.
Only changed days are rebuilt, streaming one position at a time; settled-day
validation reads lightweight result hashes. The browser defaults to seven days,
supports custom dates and refuses windows over 64 MiB. It rejoins split paths
before selecting entries. Go caches at most four chunks; old version-1 archives
remain readable, including raw chunks. Superseded generated chunks are checked each publication
(at most once per minute) after a one-hour grace from retirement; authoritative raw/index history is retained. Readers
holding a very old manifest should reload it. One writer at a time owns the
index; the OS releases its advisory lock after a crash.

Results are indexed per fixture, with bounded ESPN refresh batches; `--results`
is an optional changed-file import. Missing/unsupported settlements remain
pending. Closing fair and the executable book's closing price are independent
last-valid pre-start observations with separate timestamps. Fair continues after
the bet book pulls. CLV is entry net odds times closing fair minus one, available
only once the close is no longer provisional.

Intervals retain the kickoff known then. Restarts/outages break delay continuity.
Recording availability is still the journal commit-attempt timestamp, rather
than measured disk-Sync completion; resolution is recorded frames, not every
intracycle exchange update. Storage-capacity alerts and lossless raw-segment compaction run under
`operations.ps1`; see [MIGRATION.md](MIGRATION.md).

### Alternate models and historical inspection

The helper is offline: no bookmaker calls, Flask or live-process dependency.
For example, save model overrides as JSON:

```json
{"max_spread":0.08,"cross":0.05,"max_disagreement":0.12,"max_age_ns":300000000000,"source_weights":{"pinnacle":1,"bestbook":0.5}}
```

Omitted fields use model defaults for an explicit override; source weights are
multipliers (unspecified = 1, zero disables). `bettable` can override the venue
map. Without `--config`, each recorded run's own settings apply.

```powershell
# Separate, incrementally maintained model archive. Live settings are untouched.
python research/bookviewer_go.py replay --data PATH --config model.json --out PATH/research/alternate.json

# All eligible books' two sides, source weights/provenance, limits and depth
# available at an exact historical time. MARKET_ID is the recorded/raw market ID.
python research/bookviewer_go.py detail --data PATH --market MARKET_ID --at 2026-11-07T00:00:15Z --out inspection.json

# Native entry replay, with entry/closing source inspections attached to JSON.
# Negative-EV entries require fixed stakes; Kelly otherwise assigns them zero.
python research/bookviewer_go.py backtest --data PATH --native backend/bin/research.exe --config model.json --min-ev -0.05 --flat-stake 10 --from-day 2026-11-01 --until-day 2026-11-07 --out backtest.json
```

Native CLI backtests default to the latest seven kickoff days. `--profile NAME`
pins a named profile and rejects mixing different binary/settings fingerprints;
choose a new name to compare models. `--database PATH` places the independent
index on a different SSD. Inspections scan the journal from the process boundary
(two forward passes shared by every inspection in a backtest), so a `detail` deep
into a long-running process takes a while. Native backtest export includes exact point-in-time
entry book/complement quotes, weights and recorded depth, plus closing inspection
and CLV. These reporting fields are attached **after** entry selection. The
browser click-through currently shows quote intervals and closing values; use
the CLI/JSON for arbitrary entry source breakdowns.

Research deduplicates cross-run fixture IDs by verified canonical team pair and
the same 3h/30h sport tolerances, refusing ambiguous repeated-fixture merges.
Positions use that economic identity rather than a process's initial fixture
hour. A restart still breaks reaction-delay continuity even when the new
observation arrives at the exact closing timestamp of the previous interval.

The Python `market_state(directory, epoch_seconds)` helper reconstructs only
frames available by the requested time. Raw source observations may predate
their availability. Use availability times for research entry rules.

To rerun the native fair model directly from raw recorded inputs:

```powershell
backend/bin/bookviewer.exe validate -data backend/data/recordings
backend/bin/bookviewer.exe replay -data backend/data/recordings -min-ev 0
```

## Verification

From `backend/`: `go test ./...`, `go vet ./...`, and
`go test ./internal/fair -bench . -benchmem`. Tests cover parser identities,
complement signs, milestones, model parity/guards/fees, concurrent rate limits,
backpressure, integrity/recovery, UI APIs and all four sports in offline demo.

`BOOKVIEWER_LIVE_TEST=1 go test ./internal/feeds -run TestLiveReadOnlyProbes -v`
explicitly opts into a bounded public-network audit. Normal tests never hit
bookmaker APIs. From the root, `python -m pytest tests/test_go_research.py -q`
checks Python integrity, availability-time and backtesting rules.

`python -m pytest tests/test_go_research.py tests/test_go_research_storage.py -q`
also verifies incremental/atomic recovery, chunk reuse, native negative-EV replay,
alternate profiles and historical price/depth availability. Build the helper
first to enable native integration tests.

`node --test backend/tests/archive-model.test.cjs` verifies browser replay entry,
fee/Kelly/liquidity, delay, no-lookahead and correlation rules offline. After a US
collector change, `python scripts/verify_go_matching.py` audits the running Go
state against the verified Python identities without extra bookmaker requests;
`--url http://127.0.0.1:4102 --compare-url http://127.0.0.1:4100` can compare a
collector-only audit process to the live backend.

`python scripts/export_go_reference.py --check` verifies the embedded identity
and stat mappings still match their hand-verified Python source. Run without
`--check` to regenerate after a deliberate mapping update. Golden fair cases
remain pinned test inputs, so changing the implementation cannot silently
regenerate its expected answers.

`BOOKVIEWER_LIVE_TEST=1 go test ./internal/feeds -run TestLiveScreens -v` runs
a bounded, read-only 4codds/BestBook audit (including SSE warm-up).

`BOOKVIEWER_LIVE_TEST=1 go test ./internal/feeds -run TestLiveAustralian -v`
performs bounded read-only checks of the four new ports. Normal tests use
captured TAB/BetR NBA and Ladbrokes NCAAB cards, plus explicit Betfair ladder,
status/delay and lay-liability cases. `BOOKVIEWER_LIVE_SPORT=ncaab` selects a
college probe. Captures are replaced only with `BOOKVIEWER_CAPTURE_AU=1`;
expected assertions remain hand-written.


## Unattended operations

```powershell
.\backend\operations.ps1 start       # build managed binaries, launch hidden supervisor
.\backend\operations.ps1 status      # ownership, heartbeat, child PIDs, failures
.\backend\operations.ps1 restart     # drained restart of managed processes
.\backend\operations.ps1 stop        # drain backend, stop research and supervisor
```

Use `-Data PATH`, `-Venues LIST`, and `-Address 127.0.0.1:4100` to select the
recordings and sources. `BOOKVIEWER_GO_DATA` and the existing `.env` ntfy settings
are respected. An unmanaged backend/research worker must first be stopped;
the supervisor refuses to take over an unrelated listener or locked directory.
The supervisor owns both processes; do not also run `research.ps1 start`.
`restart` uses the existing managed binaries; stop, wait for exit, then start to
build new code. Repeated start is idempotent. This does not install a Windows
service or run after a machine reboot/logon.

Backend and research exits restart with 5–120 second backoff. A backend whose
API/pricing/durable commits stall for 15 minutes is asked to drain and restart.
Shutdown allows six minutes before a forced kill, logged explicitly. Research
termination relies on its transactional index and atomic published snapshots.
Windows sleep is inhibited during supervision. `DATA/operations/status.json`
contains the latest monitor status; logs live in `DATA/operations/`.

Every minute the independent monitor checks recording commits/errors, pricing
progress, expected feed sweeps, stream connections/coverage, repeated restarts,
research publication and recording/research disk space. Feed successes older
than 15 minutes and research publication older than 30 minutes are unhealthy.
Capacity alerts fire below 20 GiB **or** 5% free. Startup grace is ten minutes,
incident persistence five minutes, repeats hourly, with one recovery message.
`NTFY_TOPIC` and optional `NTFY_SERVER` enable pushes; delivery failures retry.
No API keys/topics are written into status. An empty current slate is valid.
Depth freshness/market-completeness acceptance remains separate migration work.

The watched research worker budgets ingestion and replay to 30 seconds each
between complete frames, checkpoints and publishes partial progress, then
continues after one second while catching up. This prevents a growing live
journal from indefinitely starving archive publication. Stage progress is
logged separately from the CLI JSON result. One-shot offline commands still
process the full history. Check recorded_through and sequence as well as
the publication timestamp to distinguish catch-up progress from live coverage.
Closing-market dirty-day updates explicitly use the market index: allowing
SQLite to choose the day index caused a full JSON position scan per market.
College settlement scoreboards request ESPN groups 80 and 81 separately;
the comma-separated group form returns HTTP 400.

The compactor (`research/segments.py`, a supervisor child) losslessly compresses
every sealed segment older than five minutes in place, as zstd level 19 with a
64 MiB window (`.jsonl.zst`): on live segments 22.7x vs raw, 2.7x smaller than the
previous gzip-6 and ~2x faster to decompress (benchmark 2026-11-11: gzip-6 8.3x,
zstd-15 17.7x, xz-6 18.5x at 0.25 GB/s decode). Level 19 runs at ~1.3 MB/s, about 6x
the journal's rate; a backlog of more than six raw segments is cleared at level 15
first. The newest segment stays raw. zstd is fsynced and byte-for-byte verified
before atomic publication and raw removal; no quotes or history are discarded.
Both research and Go validation/replay read `.jsonl`, `.jsonl.zst` and legacy
`.jsonl.gz` with existing sequence/checksum checks.

The supervisor also enforces the storage budget (`docs/recording_storage_plan.txt`):
an ntfy incident when the journal records more than `--max-gb-per-day` (4 GiB,
`BOOKVIEWER_MAX_GB_PER_DAY`) in 24 hours, the research index passes `--max-index-gb`
(5 GiB, `BOOKVIEWER_MAX_INDEX_GB`), or more than 20 sealed segments wait
uncompressed. `status.json` carries the measured `storage` figures. Logical cursor identities and decompressed byte offsets are unchanged.
The first read of previously indexed compressed files can require decompression;
normal unchanged passes skip them. A failed compression retains the raw source.
This is storage compression, not a second backup or off-disk disaster recovery.

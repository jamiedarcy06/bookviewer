"""Shared data types every bookie client and the matcher/UI speak in common."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True)
class NormalizedEvent:
    """One event (match), already translated into a bookie-agnostic shape.

    Odds are always decimal (e.g. 1.44), regardless of the source bookie's
    native format -- conversion happens in the bookie client, once, at fetch
    time, so nothing downstream needs to know odds formats exist.
    """

    bookie: str  # e.g. "pinnacle", "betr" -- matches BookieClient.name
    event_id: str  # bookie-native id, stringified
    sport: str  # e.g. "tennis"
    competition: str  # league/tournament display name
    start_time: datetime
    side_a: str  # display name, e.g. "Andrey Rublev" or "A / B" for doubles
    side_b: str
    odds_a: float | None  # decimal odds, None if suspended/unavailable
    odds_b: float | None
    is_live: bool = False
    region: str | None = None  # country/region grouping, e.g. "Croatia" -- some bookies' match_url() needs it
    volume: float | None = None  # total traded volume in USD -- Polymarket-specific, None elsewhere
    # The price actually tradeable right now for backing that side, i.e. the
    # price you'd get by *buying* it this instant. Only differs from
    # odds_a/odds_b for Polymarket, where those are a bid/ask midpoint you
    # can't transact at -- see bookies/polymarket.py. None (the default)
    # means odds_a/odds_b are themselves executable, true for every other
    # bookie. Used by arb.py -- see PropOutcome.executable_price for the
    # equivalent in the per-match market sheet.
    executable_odds_a: float | None = None
    executable_odds_b: float | None = None
    # Size (in the bookie's stake currency) available to back that side at
    # executable_odds_a/b right now -- i.e. the top-of-book depth behind the
    # price, not a blended/deeper-book figure. Only populated for an
    # order-book exchange that reports one (currently Betfair -- see
    # bookies/betfair.py); None everywhere else means "no known liquidity
    # ceiling," not "zero available." Read by arb_plan.py to stop a stake
    # plan proposing more than the quoted price can actually fill.
    available_size_a: float | None = None
    available_size_b: float | None = None
    # Polymarket CLOB outcome token ids for backing each side (the order-book
    # key -- see polymarket_orderbook), aligned to side_a/side_b. Only
    # populated by the Polymarket client; None elsewhere. Unlike Betfair,
    # Polymarket's board feed carries no depth, so an arb plan uses these to
    # pull each side's live top-of-book size on demand and cap a Polymarket leg
    # the same way available_size does for Betfair.
    book_token_id_a: str | None = None
    book_token_id_b: str | None = None
    # Each side's order-book ref, (market id, side) -- what
    # PropOutcome.book_condition_id/book_token_id carry for a prop -- so the
    # moneyline PropCategory synthesized from this event
    # (props.moneyline_category_from_event, the one the +EV model prices)
    # keeps them: Polymarket (conditionId, token), Kalshi (ticker, "yes"),
    # Poly US (slug, "long"/"short"). Without them a moneyline had no
    # recorded depth at all (caught 2026-11-06: Polymarket's ML rows carried
    # no token, so ev_tape/ev_history never fetched their books).
    book_ref_a: tuple[str, str] | None = None
    book_ref_b: tuple[str, str] | None = None
    # PropOutcome.levels / max_stake for each side, for the same reason: the
    # +EV moneyline is rebuilt from this event, and without these a
    # moneyline recorded at most one depth level (4casters, Betfair) and no
    # Pinnacle limit at all (2026-11-06).
    levels_a: tuple[tuple[float, float], ...] | None = None
    levels_b: tuple[tuple[float, float], ...] | None = None
    max_stake_a: float | None = None
    max_stake_b: float | None = None


# -- Horse racing -----------------------------------------------------------
#
# Racing is an N-runner field, not a two-sided proposition, so it deliberately
# does NOT reuse NormalizedEvent (side_a/side_b/odds_a/odds_b) -- see
# racing.py's module docstring for why a parallel model rather than
# generalising the verified two-sided moneyline path. A race's win market is
# just an N-outcome market (one outcome per runner), which the existing N-way
# prop/arb machinery (props.build_outcome_rows, arb.arb_edge) already handles;
# these two types carry the race identity and field that racing.match_races /
# align_runners reason over.


@dataclass(frozen=True)
class RaceRunner:
    """One horse in a race's field, already in decimal odds.

    `number` is the saddlecloth (tab) number -- assigned by the racing
    authority and identical across every bookie for a given horse, so it is
    the strong cross-bookie key for aligning runners (racing.align_runners),
    with `name` as corroboration. `win_odds`/`place_odds` are decimal, None
    when the bookie doesn't price that (a scratched runner, or a book that
    offers win-only). `scratched` is the bookie's own scratched/late-scratched
    flag for this horse -- a scratched runner can't be backed on that book, so
    it's excluded from that book's contribution to the dutch (see racing.py).
    """

    number: int  # saddlecloth number -- the cross-bookie alignment key
    name: str  # horse name, may carry a country suffix like "(NZ)" on some books
    win_odds: float | None  # decimal odds to BACK this runner to win
    place_odds: float | None = None
    scratched: bool = False
    barrier: int | None = None  # barrier draw, display-only (not an identity key)
    # The decimal odds to LAY this runner (bet against it) on an exchange --
    # only Betfair quotes a lay side, so this is None for every corporate book
    # (which offer no lay). It's what the racing arb is built on: back a runner
    # at a bookie's win_odds and lay it on Betfair at lay_odds (see
    # racing.back_lay_arb). For Betfair, win_odds is its best back price and
    # lay_odds its best lay price, so a Betfair cell can show "lay@back".
    lay_odds: float | None = None
    # The decimal odds to LAY this runner TO PLACE on Betfair's separate PLACE
    # ("to be placed", top-N finish) market -- the place-market twin of
    # lay_odds, again None for every corporate book. This is the RAW best lay
    # (shown as "lay@back" whenever it's a real two-sided price); the place
    # back/lay arb (racing.place_back_lay_arb) additionally requires the place
    # market to be TIGHT and DEEP -- lay within PLACE_LAY_MAX_RATIO of the back
    # and place_lay_size >= PLACE_LAY_MIN_SIZE -- because away from the jump these
    # markets are back-only (a max-odds placeholder lay), and it's only run once
    # the number of places both sides pay is confirmed to match (see
    # RaceEvent.place_positions / racing.confirmed_place_positions).
    place_lay_odds: float | None = None
    # Stake available to match at place_lay_odds right now (top-of-book size) --
    # the depth gate for the place arb (a tight spread over a phantom $2 order
    # isn't a lay you could actually place). None for every corporate book and
    # when Betfair quotes no place lay.
    place_lay_size: float | None = None
    # This book's prices for the runner's OTHER per-runner markets, keyed by
    # the canonical racing.EXTRA_MARKETS vocabulary ("tote_win", "tote_place",
    # "top2", "top3", "top4") -- decimal, absent when the book doesn't offer or
    # hasn't priced that market. Display-only: none of these feed an arb (a tote
    # price is a moving pool estimate that can't be locked, and the Top-N fixed
    # markets aren't hedgeable against anything the app lays). Excluded from the
    # hash (a dict isn't hashable) but kept in equality.
    extras: dict[str, float] = field(default_factory=dict, hash=False)
    # EVERY tote product this book sells on the runner, keyed by the product's
    # name as the book labels it ("TAB pool", "Best Tote", "NSW Tote", ...) ->
    # (win, place), either None when not offered. The sheet gives each
    # (book, product) its own Tote column. extras["tote_win"/"tote_place"]
    # stays the book's HEADLINE tote (what history charts and compares).
    totes: dict[str, tuple[float | None, float | None]] = field(default_factory=dict, hash=False)
    # Betfair's IN-RUNNING best back / lay, set only once its market has gone
    # in play (win_odds/lay_odds are blanked then -- see BetfairClient.
    # _to_race_event). Kept apart so nothing that reads pre-off prices (the
    # sheet's best price, the arb, history's closing) can pick them up; read
    # only by the after-the-off comparison (racing.runner_post_off_back_lay)
    # and recorded as their own history markets.
    ip_back: float | None = None
    ip_lay: float | None = None
    # Stake (AUD) available at lay_odds -- Betfair's win-market twin of
    # place_lay_size. Not an arb gate: recorded with each arb spell as part of
    # the stale-quote evidence (racing_history.RacingHistory._spell_evidence).
    lay_size: float | None = None


@dataclass(frozen=True)
class RaceEvent:
    """One race at one bookie -- the racing twin of NormalizedEvent.

    Identity for cross-bookie matching is (race_type, venue, race_number)
    corroborated by start_time (see racing.match_races); `venue` is the track
    display name (bookies spell it differently -- racing.normalize_venue
    canonicalises for comparison) and `country` its jurisdiction when the book
    reports one (guards the same-name-different-country track collision, e.g.
    Ascot WA vs Ascot GB). `race_type` is the racing code -- only "thoroughbred"
    (galloping) is carried for now; harness/greyhound codes never match across
    it. Runners are the full field this bookie lists for the race.
    """

    bookie: str  # matches BookieClient.name
    event_id: str  # bookie-native id, stringified
    race_type: str  # "thoroughbred" (harness/greyhound later; never cross-match)
    venue: str  # track display name, e.g. "Randwick"
    race_number: int
    start_time: datetime  # scheduled jump time (UTC-aware)
    runners: tuple[RaceRunner, ...]
    country: str | None = None  # jurisdiction/country when the book reports one
    meeting_name: str | None = None  # book's meeting label, display-only
    # How many places this book's PLACE ("top N finish") market pays -- only
    # Betfair reports it (from the place market's numberOfWinners), so it's None
    # for every corporate book (they carry place_odds per runner but not the
    # count). It's the authoritative places-paid figure the place back/lay arb is
    # gated on: a place arb is only trusted when this matches the standard AU
    # place count for the field size, so a top-3 is never arbed against a top-2
    # (see racing.confirmed_place_positions).
    place_positions: int | None = None
    sport: str = "racing"
    # Which tote product this book's "tote_win"/"tote_place" extras are, as the
    # book itself names it ("Best Tote", "Mid Tote", "TAB pool", ...). Books sell
    # different tote products, so the sheet shows each column's product beside
    # its tote prices rather than implying they're one comparable market. None
    # when the book carries no tote extras.
    tote_product: str | None = None
    # How this book sells its Top 2/3/4 prices: "Fixed" (a backable single) or
    # "SRM leg" (only offered as a same-race-multi leg -- a real fixed price for
    # the proposition, but not placeable on its own). None when it has none.
    top_n_product: str | None = None
    # The race's parimutuel pools as this book reports them (only TAB does) --
    # sizes for the Exotics panel, plus where to fetch each exotic pool's
    # approximate dividends on demand (racing_store.exotics_for).
    pools: tuple["RacePool", ...] = ()
    # The book's own URL for this race's detail, when the book also serves each
    # runner's form beneath it (only TAB: .../races/{n}/form/{runnerNumber}) --
    # the handle the horse page fetches form through (racing_store.form_for).
    detail_url: str | None = None
    # Whether the race has actually gone off, for a book that reports it: only
    # Betfair does (off = its win market is no longer OPEN-and-pre-play --
    # thoroughbreds/harness flip to in-play, AU greyhounds just suspend). The
    # real off is often well after the scheduled start_time (Gatton R3,
    # 2026-10-16: 285s late). None = the book doesn't say -- never read that as
    # "not off". History records the jump from it (racing_history.record_board).
    off: bool | None = None
    # Whether THIS book's own API says it is still taking bets on the race --
    # its race / win-market status flag, independent of whether prices are
    # still showing (a closed book often keeps serving its last prices). True
    # open, False closed/suspended/resulted, None = the book carries no such
    # flag. History logs it against Betfair's off to measure how long each book
    # stays open after the jump (racing_history `book_close`). Never gates a
    # price or an arb. `book_status` is the raw value behind it, as the book
    # names it ("Open", "CLOSED", "IsOpenForBetting=False", ...), for auditing
    # the per-book mapping.
    book_open: bool | None = None
    book_status: str | None = None
    # When (epoch seconds) the book's API returned that status -- a poll can
    # take several seconds (one listing, then a detail call per race), so the
    # history stamps the open/closed sighting with this rather than with when
    # the whole board finished. None -> the recording time.
    book_status_at: float | None = None
    # This race's page on the book's own website, for a book whose URL needs
    # ids the RaceEvent doesn't otherwise carry (CrownBet's slugs, Picklebet's
    # meeting id) -- set at fetch time. Read it through the client's
    # race_url(), never directly: most books build their URL from event_id.
    page_url: str | None = None


@dataclass(frozen=True)
class FormStart:
    """One past start from a runner's form, as the tote's form service lists it.
    Strings are kept as served (finish "9", margin "4.5", time "1:36.88") since
    they carry non-numeric values too ("F" fell, "x" scratched)."""

    date: str
    venue: str
    race_number: int | None
    finish: str
    starters: int | None
    margin: str | None
    distance: int | None
    race_class: str | None
    track_condition: str | None
    odds: float | None
    rider: str | None
    weight: str | None
    position_in_run: str | None
    time: str | None
    winner_or_second: str | None
    replay_url: str | None = None


@dataclass(frozen=True)
class RunnerForm:
    """A runner's form (its racing history before today), from a tote (TAB).
    `summary` maps a split ("overall", "track", "distance", "good", "firstUp",
    ...) to (starts, wins, placings); `starts` is newest first."""

    name: str
    race_type: str
    age: int | None
    sex: str | None
    colour: str | None
    sire: str | None
    dam: str | None
    trainer: str | None
    trainer_location: str | None
    rider: str | None
    prize_money: str | None
    last_starts: str | None
    comment: str | None
    days_since_last_run: int | None
    summary: dict[str, tuple[int, int, int]] = field(default_factory=dict, hash=False)
    starts: tuple[FormStart, ...] = ()


@dataclass(frozen=True)
class RacePool:
    """One parimutuel pool on a race (Win, Place, Quinella, Exacta, Trifecta,
    First Four, Duet, ...), as a tote reports it. `product` is the canonical
    lowercase key (racing.EXOTIC_PRODUCTS), `label` the display name. `total` is
    the pool size in dollars (None when unreported); `open` whether it still
    takes bets. `approximates_url` is where the tote serves this pool's live
    approximate dividends -- only the two-runner pools (quinella/exacta/duet)
    have one; trifecta/first-four combinations are too many to publish."""

    product: str
    label: str
    total: float | None
    open: bool
    approximates_url: str | None = None


@dataclass(frozen=True)
class ExoticApproximates:
    """A two-runner exotic pool's live approximate dividends (per $1), one
    entry per runner combination: `combos` maps the selections tuple -- ordered
    for an exacta (1st, 2nd), sorted for a quinella/duet -- to its approximate
    return. A 0 return (a scratched runner's combination) is dropped."""

    product: str
    label: str
    pool_total: float | None
    combos: dict[tuple[int, ...], float] = field(default_factory=dict, hash=False)


@dataclass(frozen=True)
class RaceResult:
    """An official race result from a tote (TAB): the finishing order by
    saddlecloth number (`placings[0]` is every number placed 1st -- more than one
    on a dead heat), its status ("final"/"interim"/"abandoned"), and the declared
    dividends as (product, selections, amount-per-$1). Identity fields mirror
    RaceEvent so racing.race_key can attach it to the right history race."""

    race_type: str
    venue: str
    race_number: int
    start_time: datetime
    status: str
    placings: tuple[tuple[int, ...], ...]
    dividends: tuple[tuple[str, tuple[int, ...], float], ...] = ()

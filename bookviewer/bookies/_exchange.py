"""Shared plumbing for the order-book exchanges added from the predictfun app
(Novig, Pascal, predict.fun, 4casters' 4codds board).

Every one of them quotes a binary outcome as a probability bid/ask. They are
translated here into the app's vocabulary exactly the way Polymarket/Kalshi
already are (see bookies/kalshi.py::_price_and_display):

  * `price` (the displayed headline) is the bid/ask MIDPOINT as decimal odds
    -- a reference number, not something you can transact at;
  * `executable_price` is 1/ask -- what backing the outcome costs right now.
    Every best-price and arb/EV computation reads this one;
  * a side with an ask but no bid shows the ask alone (price == executable);
    a side with no ask cannot be backed at all and is dropped.

US-league sides are labelled with the canonical team name (us_teams) so the
row clustering never depends on an exchange's own short form.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta

from .. import us_teams
from ..models import NormalizedEvent
from ..props import PropCategory, PropLine, PropOutcome, label_for

SPREAD_THRESHOLD = 0.04  # same 4c "narrow book" display cut as Kalshi/Polymarket

# How far ahead each US league is priced at all -- the "high priority only"
# window, THE one setting: every client prices to it and the stores drop
# anything past it at the door (web/datastore.py::EVENT_HORIZON_BY_SPORT reads
# it). 24h for every league by default (user's call, 2026-11-06: nothing a day
# or more away matters for betting, and the far slates -- a week of NFL/NCAAF
# props, three nights of NBA -- were most of the fetch, EV compute and
# recording load). BOOKVIEWER_EVENT_HORIZON_HOURS widens it (e.g. 168 to see
# the NFL week again); it was 72h NBA / 7d NFL / 48h NCAAB / 7d NCAAF.
DEFAULT_HORIZON_HOURS = 24.0


def _horizon_hours() -> float:
    raw = os.environ.get("BOOKVIEWER_EVENT_HORIZON_HOURS", "").strip()
    try:
        v = float(raw) if raw else DEFAULT_HORIZON_HOURS
    except ValueError:
        v = DEFAULT_HORIZON_HOURS
    return v if v > 0 else DEFAULT_HORIZON_HOURS


HORIZON_HOURS = _horizon_hours()
HORIZON_BY_SPORT = {s: timedelta(hours=HORIZON_HOURS) for s in ("nba", "nfl", "ncaab", "ncaaf")}


def horizon(sport: str) -> timedelta:
    return HORIZON_BY_SPORT.get(sport, timedelta(hours=HORIZON_HOURS))


def _valid(p: float | None) -> bool:
    return p is not None and 0.0 < p < 1.0


def outcome(label: str, bid: float | None, ask: float | None, size: float | None = None,
            levels: tuple[tuple[float, float], ...] | None = None) -> PropOutcome | None:
    """One backable outcome from a probability bid/ask (bid may be None).
    `levels` = PropOutcome.levels, the ask ladder ((decimal odds, $), best
    first) where the feed carries one."""
    if not _valid(ask):
        return None
    executable = 1.0 / ask
    if _valid(bid) and bid <= ask:
        mid = (bid + ask) / 2.0
        price = 1.0 / mid
        if ask - bid < SPREAD_THRESHOLD:
            display = f"{price:.2f} ({1.0 / bid:.2f}@{executable:.2f})"
        else:
            display = f"{1.0 / bid:.2f}@{executable:.2f}"
        display_pct = f"{mid * 100:.1f}% ({bid * 100:.1f}%@{ask * 100:.1f}%)"
    else:
        price = executable
        display = f"-@{executable:.2f}"
        display_pct = f"-@{ask * 100:.1f}%"
    return PropOutcome(
        label=label,
        price=price,
        display=display,
        executable_price=executable,
        display_percent=display_pct,
        available_size=size,
        levels=levels or None,
    )


def two_way_line(
    label_a: str, bid_a: float | None, ask_a: float | None,
    label_b: str, bid_b: float | None, ask_b: float | None,
    size_a: float | None = None, size_b: float | None = None,
    levels_a: tuple[tuple[float, float], ...] | None = None,
    levels_b: tuple[tuple[float, float], ...] | None = None,
) -> PropLine | None:
    outs = [o for o in (outcome(label_a, bid_a, ask_a, size_a, levels_a),
                        outcome(label_b, bid_b, ask_b, size_b, levels_b)) if o]
    return PropLine(outcomes=outs) if outs else None


def binary_line(
    label_yes: str, label_no: str, bid_yes: float | None, ask_yes: float | None,
    size_bid: float | None = None, size_ask: float | None = None,
) -> PropLine | None:
    """A single Yes/No binary (one book): No's bid/ask are Yes's complement."""
    bid_no = 1.0 - ask_yes if _valid(ask_yes) else None
    ask_no = 1.0 - bid_yes if _valid(bid_yes) else None
    return two_way_line(label_yes, bid_yes, ask_yes, label_no, bid_no, ask_no, size_ask, size_bid)


def team_label(sport: str, name: str | None) -> str | None:
    """Canonical full team name, or the raw name when it doesn't resolve (the
    matcher then simply leaves the fixture unpaired)."""
    if not name:
        return None
    code = us_teams.resolve(sport, name)
    return us_teams.full_name(sport, code) if code else name


def spread_labels(team_a: str, team_b: str, line_a: float) -> tuple[str, str]:
    """`line_a` is team_a's own signed handicap."""
    return f"{team_a} {line_a:+.1f}", f"{team_b} {-line_a:+.1f}"


def total_labels(line: float) -> tuple[str, str]:
    return f"Over {line:.1f}", f"Under {line:.1f}"


def category(align_key: str, lines: list[PropLine], fallback: str) -> PropCategory | None:
    lines = [ln for ln in lines if ln and ln.outcomes]
    if not lines:
        return None
    return PropCategory(align_key=align_key, label=label_for(align_key, fallback=fallback), lines=lines)


def event_from_moneyline(
    bookie: str, event_id: str, sport: str, competition: str, start: datetime,
    side_a: str, side_b: str, line: PropLine | None, is_live: bool = False,
    volume: float | None = None,
) -> NormalizedEvent:
    """The overview row, priced off the moneyline PropLine's two outcomes
    (matched to side_a/side_b by label)."""
    by_label = {o.label: o for o in (line.outcomes if line else [])}
    a, b = by_label.get(side_a), by_label.get(side_b)
    return NormalizedEvent(
        bookie=bookie,
        event_id=event_id,
        sport=sport,
        competition=competition,
        start_time=start,
        side_a=side_a,
        side_b=side_b,
        odds_a=a.price if a else None,
        odds_b=b.price if b else None,
        is_live=is_live,
        volume=volume,
        executable_odds_a=a.executable_price if a else None,
        executable_odds_b=b.executable_price if b else None,
        available_size_a=a.available_size if a else None,
        available_size_b=b.available_size if b else None,
        # The outcomes' order-book refs (Poly US: slug + long/short), so the
        # +EV moneyline built back from this event keeps them.
        book_ref_a=(a.book_condition_id, a.book_token_id) if a and a.book_condition_id and a.book_token_id else None,
        book_ref_b=(b.book_condition_id, b.book_token_id) if b and b.book_condition_id and b.book_token_id else None,
        levels_a=a.levels if a else None,
        levels_b=b.levels if b else None,
        max_stake_a=a.max_stake if a else None,
        max_stake_b=b.max_stake if b else None,
    )


def is_half_line(x: float) -> bool:
    """A .5 line can't push, so its two sides are exhaustive."""
    return abs((abs(x) % 1.0) - 0.5) < 1e-9

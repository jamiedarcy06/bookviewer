"""Copied verbatim from the predictfun app (app/devig.py) -- bookviewer's +EV
fair (ev.py) is that app's fair.blend_fair, so it devigs the same way.

Removing the margin from a mutually-exclusive, exhaustive set of prices.

A bookmaker's 1X2 prices imply probabilities that sum to more than 1; the excess
is the margin (the "vig"). Recovering the bookmaker's actual belief means
deciding *where* that excess sits, and the methods below disagree about exactly
that:

* ``multiplicative`` - the excess is proportional to each price. Simple and by
  far the most common, but it is the one that most overstates longshots: a 5%
  margin is charged as 5% of a 0.05 leg and 5% of a 0.90 leg alike.
* ``additive`` - the excess is split evenly across the legs, which pushes the
  other way and understates longshots. Falls back to multiplicative when it
  would drive a short leg to zero or below.
* ``power`` - each implied probability is raised to a common exponent. Sits
  between the two above and needs no extra parameter.
* ``shin`` - models the margin as protection against informed money, so the
  excess falls hardest on the longshots the insider would be backing. The
  standard choice for a sharp book.

They agree closely near even money and diverge at the extremes, which is exactly
where a soccer 1X2 lives, so the method is a request parameter rather than a
hardcoded choice. Every method here returns probabilities summing to 1.
"""

from __future__ import annotations

import math

METHODS = ("multiplicative", "additive", "power", "shin")
# Power is the default: it needs no extra parameter and it lands between the
# two crude methods on the longshot leg (predictfun's default too).
DEFAULT_METHOD = "power"

_TOL = 1e-9
_MAX_ITER = 200


def overround(probs: list[float]) -> float:
    """Sum of the raw implied probabilities. 1.03 is a 3% margin."""
    return sum(probs)


def _multiplicative(probs: list[float], total: float) -> list[float]:
    return [p / total for p in probs]


def _additive(probs: list[float], total: float) -> list[float]:
    excess = (total - 1.0) / len(probs)
    out = [p - excess for p in probs]
    # A big margin spread evenly can swallow a short leg whole (0.03 excess on a
    # 0.02 longshot). A negative probability is worse than a cruder method, so
    # this case defers rather than clamping to something it cannot justify.
    if min(out) <= 0.0:
        return _multiplicative(probs, total)
    return out


def _power(probs: list[float], total: float) -> list[float]:
    """Solve sum(p_i ** k) == 1 for k.

    Every p_i is in (0, 1), so p_i ** k falls as k rises and the sum is strictly
    decreasing - a plain bisection is enough, and it cannot get stuck the way a
    Newton step can on a near-flat tail.
    """
    lo, hi = 1e-3, 1.0
    while sum(p ** hi for p in probs) > 1.0 and hi < 1e3:
        lo, hi = hi, hi * 2.0
    for _ in range(_MAX_ITER):
        k = (lo + hi) / 2.0
        s = sum(p ** k for p in probs)
        if abs(s - 1.0) < _TOL:
            break
        if s > 1.0:
            lo = k
        else:
            hi = k
    out = [p ** k for p in probs]
    return _multiplicative(out, sum(out))


def _shin(probs: list[float], total: float) -> list[float]:
    """Shin (1993): back out the implied proportion of insider money, z.

        p_i = [sqrt(z^2 + 4(1-z) * q_i^2 / sum(q)) - z] / (2(1-z))

    At z = 0 this reduces to a square-root normalization whose sum still exceeds
    1, and the sum falls as z rises, so z is found by bisection on [0, 1).
    """
    def prices_for(z: float) -> list[float]:
        if z <= 0.0:
            return [p / math.sqrt(total) for p in probs]
        return [(math.sqrt(z * z + 4.0 * (1.0 - z) * p * p / total) - z) / (2.0 * (1.0 - z))
                for p in probs]

    lo, hi = 0.0, 0.99
    for _ in range(_MAX_ITER):
        z = (lo + hi) / 2.0
        s = sum(prices_for(z))
        if abs(s - 1.0) < _TOL:
            break
        if s > 1.0:
            lo = z
        else:
            hi = z
    out = prices_for(z)
    return _multiplicative(out, sum(out))


_IMPL = {
    "multiplicative": _multiplicative,
    "additive": _additive,
    "power": _power,
    "shin": _shin,
}


def devig(probs: list[float], method: str = DEFAULT_METHOD) -> list[float]:
    """Normalize raw implied probabilities to sum to 1, by the named method.

    Returns ``[]`` for empty input and leaves a single leg alone - a one-legged
    "market" has no complement to redistribute the margin against.
    """
    if not probs:
        return []
    if any(p is None or p <= 0.0 for p in probs):
        raise ValueError("devig needs strictly positive implied probabilities")
    total = sum(probs)
    if total <= 0.0:
        return list(probs)
    if len(probs) == 1:
        return list(probs)
    # Under 1 there is no margin to remove - the prices are already generous
    # (a crossed or stale book, or a blend of mids rather than a real quote).
    # Every method degenerates towards the same proportional scaling there, so
    # take the cheap one rather than solving for an exponent below 1.
    if total <= 1.0:
        return _multiplicative(probs, total)
    # An unrecognised name resolves to the default rather than to a hardcoded
    # method, so this cannot drift from `normalize_method`.
    return _IMPL.get(method, _IMPL[DEFAULT_METHOD])(probs, total)


def normalize_method(raw: str | None) -> str:
    m = (raw or "").strip().lower()
    return m if m in METHODS else DEFAULT_METHOD

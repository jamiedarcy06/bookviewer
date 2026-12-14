"""Odds format conversion.

All comparison/UI code works in decimal odds; American odds only ever
exist at the edge, inside a bookie client, for the one bookie that quotes
that way.
"""
from __future__ import annotations


def american_to_decimal(american: float) -> float:
    if american > 0:
        return 1.0 + american / 100.0
    return 1.0 + 100.0 / abs(american)


def implied_probability(decimal_odds: float) -> float:
    return 1.0 / decimal_odds

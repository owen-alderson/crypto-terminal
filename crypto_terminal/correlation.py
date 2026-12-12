"""How the watchlist pairs move together: correlation and beta of candle returns against one pair."""

import math
import statistics
from typing import NamedTuple

from .history import Candle

MIN_RETURNS = 20  # with fewer overlapping returns than this, a correlation says very little


class Comovement(NamedTuple):
    symbol: str
    corr: float  # -1 to 1: how closely the returns line up
    beta: float  # the pair's % move for each 1% move in the base pair
    n: int  # returns the numbers are based on


def aligned_returns(base: list[Candle], other: list[Candle]) -> tuple[list[float], list[float]]:
    """Log returns of both pairs' closes, using only the candle times both have.

    Coinbase leaves out candles with no trades, so the two lists can have different times. Taking
    returns between shared times keeps every pair of returns over the same stretch of time.
    """
    other_close = {c.t: c.c for c in other if c.c > 0}
    shared = [(c.c, other_close[c.t]) for c in base if c.c > 0 and c.t in other_close]
    base_returns = [math.log(b1 / b0) for (b0, _), (b1, _) in zip(shared, shared[1:])]
    other_returns = [math.log(o1 / o0) for (_, o0), (_, o1) in zip(shared, shared[1:])]
    return base_returns, other_returns


def comovement(symbol: str, base: list[Candle], other: list[Candle]) -> Comovement | None:
    """Correlation and beta of `other` against `base`, or None with too little overlapping history."""
    base_returns, other_returns = aligned_returns(base, other)
    if len(base_returns) < MIN_RETURNS:
        return None
    base_var = statistics.variance(base_returns)
    if base_var == 0 or statistics.variance(other_returns) == 0:
        return None  # a flat price has no correlation with anything
    covariance = statistics.covariance(base_returns, other_returns)
    corr = statistics.correlation(base_returns, other_returns)
    return Comovement(symbol, corr, covariance / base_var, len(base_returns))

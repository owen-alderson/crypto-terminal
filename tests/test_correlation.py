import math
import random

import pytest

from crypto_terminal.correlation import MIN_RETURNS, aligned_returns, comovement
from crypto_terminal.history import Candle


def candles(closes, start=0.0, step=60.0, skip=()):
    """Candles with the given closes, one every `step` seconds, leaving out the indexes in `skip`."""
    return [Candle(start + i * step, c, c, c, c, 1.0) for i, c in enumerate(closes) if i not in skip]


def random_walk(n, seed):
    rng = random.Random(seed)
    price, out = 100.0, []
    for _ in range(n):
        price *= math.exp(rng.gauss(0, 0.01))
        out.append(price)
    return out


def test_aligned_returns_use_only_shared_candle_times():
    base = candles([100, 110, 121, 133.1])
    other = candles([50, 55, 60.5, 66.55], skip={1})  # no candle at t=60
    base_r, other_r = aligned_returns(base, other)
    # shared times 0, 120, 180: returns 0->120 and 120->180 for both
    assert base_r == pytest.approx([math.log(1.21), math.log(1.1)])
    assert other_r == pytest.approx([math.log(1.21), math.log(1.1)])


def test_a_pair_moving_twice_as_much_has_correlation_one_and_beta_two():
    base = random_walk(100, seed=1)
    levered = [100 * (p / 100) ** 2 for p in base]  # every log return doubled
    result = comovement("LEV-USD", candles(base), candles(levered))
    assert result.corr == pytest.approx(1.0)
    assert result.beta == pytest.approx(2.0)
    assert result.n == 99


def test_a_mirror_image_has_correlation_minus_one():
    base = random_walk(100, seed=2)
    mirror = [100 * 100 / p for p in base]
    result = comovement("INV-USD", candles(base), candles(mirror))
    assert result.corr == pytest.approx(-1.0)
    assert result.beta == pytest.approx(-1.0)


def test_independent_pairs_have_low_correlation():
    result = comovement("IND-USD", candles(random_walk(300, seed=3)), candles(random_walk(300, seed=4)))
    assert abs(result.corr) < 0.15


def test_too_little_overlap_or_a_flat_price_gives_nothing():
    base = random_walk(100, seed=5)
    assert comovement("A", candles(base), candles(base, start=60 * 80)) is None  # 20 shared candles: 19 returns
    assert comovement("A", candles(base[: MIN_RETURNS + 1]), candles(base)) is not None
    assert comovement("FLAT", candles(base), candles([1.0] * 100)) is None

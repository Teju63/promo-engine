"""Exact-sum spread: worked examples plus a property test over 20,000 random inputs."""
import random

import pytest

from promo.money import percent_of, spread


def test_worked_example_1000_over_three_lines():
    assert spread(1000, [1000, 1000, 1000]) == [333, 333, 334]


def test_partial_return_refund_from_worked_example():
    discounts = spread(1000, [1000, 1000, 1000])
    assert 1000 - discounts[2] == 666            # line carrying 334 is returned -> refund 666


def test_zero_weight_line_gets_nothing():
    assert spread(10, [0, 5, 5]) == [0, 5, 5]


def test_zero_total():
    assert spread(0, [0, 0]) == [0, 0]


def test_rejects_impossible_inputs():
    with pytest.raises(ValueError):
        spread(5, [0, 0])
    with pytest.raises(ValueError):
        spread(-1, [1])


def test_percent_rounds_down():
    assert percent_of(999, 3333) == 332          # 332.97 -> 332
    assert percent_of(2000, 4000) == 800


@pytest.mark.parametrize("seed", range(4))
def test_spread_properties(seed):
    rng = random.Random(seed)
    for _ in range(5_000):
        weights = [rng.choice([0, 1, 7, 99, 1000, rng.randint(0, 10**7)]) for _ in range(rng.randint(1, 30))]
        if sum(weights) == 0:
            continue
        total = rng.randint(0, sum(weights))      # a discount never exceeds what it is spread over
        parts = spread(total, weights)
        assert sum(parts) == total                                  # never lose or invent a cent
        assert all(0 <= p <= w for p, w in zip(parts, weights))     # a line never goes negative
        w_sum = sum(weights)
        for p, w in zip(parts, weights):                            # each part within 1 of its exact share
            assert abs(p * w_sum - total * w) < w_sum
        assert spread(total, weights) == parts                      # deterministic

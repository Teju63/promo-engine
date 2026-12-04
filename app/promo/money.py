"""Integer money helpers. All amounts are minor units (cents/paise). No floats anywhere."""

BP_DENOMINATOR = 10_000  # 1 basis point = 0.01 %


def percent_of(amount: int, percent_bp: int) -> int:
    """Discount for `percent_bp` basis points of `amount`, rounded down (merchant-favourable, < 1 unit)."""
    return amount * percent_bp // BP_DENOMINATOR


def spread(total: int, weights: list[int]) -> list[int]:
    """Split `total` across `weights` so the parts sum to exactly `total`.

    Largest-remainder method on exact integer arithmetic. Ties on the remainder go to the
    *later* index ("ties to the last line"), so 1000 over three equal lines is 333/333/334.
    If total <= sum(weights) every part is <= its weight, so a line never gets more
    discount than it is worth.
    """
    if total < 0 or any(w < 0 for w in weights):
        raise ValueError("spread needs non-negative total and weights")
    if total == 0:
        return [0] * len(weights)
    weight_sum = sum(weights)
    if weight_sum == 0:
        raise ValueError("cannot spread a non-zero amount over zero weight")
    parts = [total * w // weight_sum for w in weights]
    remainders = [total * w % weight_sum for w in weights]
    leftover = total - sum(parts)
    order = sorted(range(len(weights)), key=lambda i: (-remainders[i], -i))
    for i in order[:leftover]:
        parts[i] += 1
    return parts

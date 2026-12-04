"""Engine vs brute-force oracle on thousands of random small carts (no server needed).

    python harness/offline_oracle_check.py [cases] [seed]
"""
import os
import random
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
from promo.engine import Context, Line, price  # noqa: E402
from promo.rules import compile_ruleset  # noqa: E402

import datagen  # noqa: E402
import oracle  # noqa: E402


def main(cases=3000, seed=7):
    rng = random.Random(seed)
    bad, greedy_wrong = 0, 0
    for i in range(cases):
        rules, cart = datagen.small_case(rng)
        got = price(compile_ruleset(1, rules), [Line(**ln) for ln in cart], Context())
        want = oracle.best_total(rules, cart)
        if oracle.greedy_total(rules, cart) > want:
            greedy_wrong += 1
        if got["total"] != want or not got["trace"]["search"]["complete"]:
            bad += 1
            if bad <= 5:
                print(f"MISMATCH case {i}: engine={got['total']} oracle={want}\n rules={rules}\n cart={cart}")
    print(f"oracle check: {cases} carts, mismatches={bad}, carts where greedy is wrong={greedy_wrong}")
    return bad == 0


if __name__ == "__main__":
    args = [int(a) for a in sys.argv[1:]]
    sys.exit(0 if main(*args) else 1)

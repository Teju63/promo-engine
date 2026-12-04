"""The same cart priced 1,000 times (alternating replicas) gives the same total and the same trace."""
import json
import random

import datagen
from common import call, publish_rules, replica

RUNS = 1000


def main():
    rng = random.Random(11)
    publish_rules(datagen.load_rules(rng), "determinism")
    cart = datagen.load_cart(rng)
    seen = set()
    for i in range(RUNS):
        st, q, _ = call("POST", replica(i), "/quotes", {"customer_id": "det-1", "lines": cart})
        assert st == 201, q
        q.pop("quote_id")
        seen.add(json.dumps(q, sort_keys=True))
    ok = len(seen) == 1
    print(f"determinism: {RUNS} quotes of one 30-line cart on 2 replicas -> {len(seen)} distinct result(s) "
          f"{'PASS' if ok else 'FAIL'}")
    return ok


if __name__ == "__main__":
    raise SystemExit(0 if main() else 1)

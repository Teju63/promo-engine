"""Publish a new rule-set version in the middle of load.

* Version A rules are named "A-...", version B rules "B-...". A quote that mentions a rule from
  the other version (applied or rejected) would be a mixed quote.
* Every quote that *starts* after the publish call has returned must be priced on B (the switch
  is one row update, so there is no window where a replica keeps serving A).
* Afterwards 200 random old quotes are replayed and must match byte-for-byte (same hash).
"""
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import datagen
from common import call, money_problems, publish_rules, replica

DURATION_S = 8
WORKERS = 16


def main():
    rng = random.Random(5)
    va = publish_rules(datagen.load_rules(rng, prefix="A-"), "midload A")
    st, b, _ = call("POST", replica(0), "/rulesets", {"rules": datagen.load_rules(rng, prefix="B-"), "note": "midload B"})
    vb = b["version"]
    carts = [datagen.load_cart(rng) for _ in range(50)]
    published_at = [None]
    stop = time.monotonic() + DURATION_S
    results, lock = [], threading.Lock()

    def worker(w):
        i = w
        while time.monotonic() < stop:
            started = time.monotonic()
            st, q, _ = call("POST", replica(i), "/quotes", {"customer_id": f"m{i % 7}", "lines": carts[i % len(carts)]})
            with lock:
                results.append((started, st, q))
            i += WORKERS

    def publisher():
        time.sleep(DURATION_S / 2)
        st, _, _ = call("POST", replica(1), f"/rulesets/{vb}/publish")
        assert st == 200
        published_at[0] = time.monotonic()

    with ThreadPoolExecutor(WORKERS + 1) as ex:
        ex.submit(publisher)
        list(ex.map(worker, range(WORKERS)))

    mixed, late_a, errors, bad_money = 0, 0, 0, 0
    prefix = {va: "A-", vb: "B-"}
    for started, st, q in results:
        if st != 201:
            errors += 1
            continue
        names = [a["rule"] for a in q["trace"]["applied"]] + [r["rule"] for r in q["trace"]["rejected"]]
        if any(not n.startswith(prefix[q["version"]]) for n in names):
            mixed += 1
        if started > published_at[0] and q["version"] != vb:
            late_a += 1
        bad_money += bool(money_problems(q))
    by_version = {v: sum(1 for _, st, q in results if st == 201 and q["version"] == v) for v in (va, vb)}

    sample = random.Random(1).sample([q for _, st, q in results if st == 201], min(200, len(results)))
    mismatches = 0
    for i, q in enumerate(sample):
        st, r, _ = call("GET", replica(i), f"/quotes/{q['quote_id']}/replay")
        mismatches += not (st == 200 and r["match"] and r["replay_total"] == q["total"])
    ok = not (mixed or late_a or errors or bad_money or mismatches) and all(by_version.values())
    print(f"publish mid-load: {len(results)} quotes (v{va}: {by_version[va]}, v{vb}: {by_version[vb]}), "
          f"mixed-version quotes {mixed}, A-priced after publish {late_a}, errors {errors}, money errors {bad_money}; "
          f"replayed {len(sample)} old quotes, mismatches {mismatches} {'PASS' if ok else 'FAIL'}")
    return ok


if __name__ == "__main__":
    raise SystemExit(0 if main() else 1)

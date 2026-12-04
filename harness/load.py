"""Latency under load: 30-line carts, 500 active rules, 200 requests/second, both replicas.

Open loop: request k is due at t0 + k/rate whatever happened before, and latency is measured
from the due time, so a slow server cannot hide its queueing ("coordinated omission").

    RATE=200 DURATION=30 python harness/load.py
    TIMELINE=/tmp/tl.json ...   also writes (due, latency) per request, to see queue build-up
"""
import itertools
import json
import os
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import datagen
from common import call, money_problems, pct, publish_rules, replica

RATE = float(os.environ.get("RATE", "200"))
DURATION = float(os.environ.get("DURATION", "30"))
TARGET_P95_MS = 50


def main():
    rng = random.Random(42)
    publish_rules(datagen.load_rules(rng, n_rules=500), "load 500 rules")
    carts = [datagen.load_cart(rng, n_lines=30) for _ in range(200)]
    for i in range(20):                                     # warm caches / connections
        call("POST", replica(i), "/quotes", {"lines": carts[i]})
    total = int(RATE * DURATION)
    counter = itertools.count()
    lock = threading.Lock()
    lat, service, bodies, timeline = [], [], [], []
    t0 = time.monotonic() + 0.5

    def worker(_):
        while True:
            k = next(counter)
            if k >= total:
                return
            due = t0 + k / RATE
            delay = due - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            sent = time.monotonic()
            st, body, _ = call("POST", replica(k), "/quotes",
                               {"customer_id": f"load{k % 97}", "lines": carts[k % len(carts)]}, raw=True)
            done = time.monotonic()
            with lock:
                lat.append((done - due) * 1000)
                timeline.append((due - t0, (done - due) * 1000, (done - sent) * 1000))
                service.append((done - sent) * 1000)
                bodies.append((st, body))

    with ThreadPoolExecutor(96) as ex:
        list(ex.map(worker, range(96)))
    elapsed = time.monotonic() - t0
    if os.environ.get("TIMELINE"):
        with open(os.environ["TIMELINE"], "w") as f:
            json.dump(sorted(timeline), f)
    # decode and check invariants after the timed window, so the generator steals less CPU
    errors = sum(st != 201 for st, _ in bodies)
    quotes = [json.loads(b) for st, b in bodies if st == 201]
    nodes = [q["trace"]["search"]["nodes"] for q in quotes]
    incomplete = sum(not q["trace"]["search"]["complete"] for q in quotes)
    money = sum(bool(money_problems(q)) for q in quotes)
    p95 = pct(lat, 0.95)
    ok = p95 < TARGET_P95_MS and errors == 0 and money == 0
    print(f"load: {len(lat)} quotes in {elapsed:.1f}s ({len(lat) / elapsed:.0f} req/s target {RATE:.0f}), 30 lines, 500 rules")
    print(f"  latency from due time ms: p50 {pct(lat, .5):.1f}  p95 {p95:.1f}  p99 {pct(lat, .99):.1f}  max {max(lat):.1f}")
    print(f"  latency from send ms:     p50 {pct(service, .5):.1f}  p95 {pct(service, .95):.1f}  p99 {pct(service, .99):.1f}")
    print(f"  search nodes p50 {pct(nodes, .5)} p95 {pct(nodes, .95)} max {max(nodes) if nodes else 0}; "
          f"budget-capped searches {incomplete}; errors {errors}; money errors {money}")
    print(f"  p95 < {TARGET_P95_MS} ms: {'PASS' if ok else 'FAIL'}")
    return ok


if __name__ == "__main__":
    raise SystemExit(0 if main() else 1)

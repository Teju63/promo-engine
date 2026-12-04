"""Runs every harness check against the running replicas and prints one summary.

    python harness/run_all.py            # replicas from $REPLICAS (default localhost:8001,8002)
"""
import sys
import time

import chaos
import check_golden
import determinism
import load
import publish_midload
import race
import scenarios

CHECKS = [
    ("golden pack (40 carts)", check_golden.main),
    ("worked-example scenarios", scenarios.main),
    ("determinism x1000", determinism.main),
    ("once-per-30-days race x200", race.main),
    ("publish mid-load + replay x200", publish_midload.main),
    ("chaos: kill a replica", chaos.main),
    ("load: p95 < 50 ms @ 200 rps", load.main),
]


def main():
    try:   # needs the app package and pydantic; inside the compose harness container both exist
        import offline_oracle_check
        CHECKS.insert(0, ("engine vs brute-force oracle", lambda: offline_oracle_check.main(3000, 7)))
    except ImportError as e:
        print(f"(skipping offline oracle check: {e})")
    results = []
    for name, fn in CHECKS:
        t = time.monotonic()
        try:
            ok = bool(fn())
        except Exception as e:      # a crashed check is a failed check
            print(f"  {name} crashed: {e!r}")
            ok = False
        results.append((name, ok, time.monotonic() - t))
        print()
    print("=" * 60)
    for name, ok, secs in results:
        print(f"{'PASS' if ok else 'FAIL'}  {name:<36} {secs:6.1f}s")
    return all(ok for _, ok, _ in results)


if __name__ == "__main__":
    sys.exit(0 if main() else 1)

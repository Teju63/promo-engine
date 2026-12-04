"""Live check: every golden cart, priced by the running service, gives the expected total.

Each case is loaded as its own draft rule-set version and priced with a preview quote
(ruleset_version=...), so the check does not disturb the active version. Replicas alternate.
"""
import json
import os

from common import call, money_problems, replica


def main():
    with open(os.path.join(os.path.dirname(__file__), "golden", "golden_carts.json")) as f:
        cases = json.load(f)
    failures, greedy_cases, greedy_ok = [], 0, 0
    for i, c in enumerate(cases):
        st, rs, _ = call("POST", replica(i), "/rulesets", {"rules": c["rules"], "note": f"golden {c['name']}"})
        assert st == 201, rs
        st, q, _ = call("POST", replica(i + 1), "/quotes", {"ruleset_version": rs["version"], "lines": c["cart"]})
        assert st == 201, q
        ok = q["total"] == c["expected_total"] and not money_problems(q)
        if c["greedy_wrong"]:
            greedy_cases += 1
            greedy_ok += ok
        if not ok:
            failures.append(f"{c['name']}: expected {c['expected_total']} got {q['total']} {money_problems(q)}")
    for f in failures:
        print("  FAIL", f)
    print(f"golden: {len(cases) - len(failures)}/{len(cases)} correct; "
          f"greedy-wrong carts correct: {greedy_ok}/{greedy_cases}")
    return not failures


if __name__ == "__main__":
    raise SystemExit(0 if main() else 1)

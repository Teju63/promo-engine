"""Engine tests aimed at the risky parts: optimality where greedy fails, tie-breaks,
determinism, exact money, thresholds, conditions and limits, and the search budget."""
import json
import os
import random
import subprocess
import sys

import pytest

from promo.engine import Context, Line, price
from promo.rules import compile_ruleset

SHIRTS_AND_CAP = [Line("shirt", "shirt", "tops", 2000, 2), Line("cap", "cap", "acc", 1000, 1)]


def run(rules, lines, ctx=None, version=1, **kw):
    return price(compile_ruleset(version, rules), lines, ctx or Context(), **kw)


def pct(rid, percent, skus=None, cats=None, **extra):
    target = {"skus": skus} if skus else {"categories": cats}
    return {"id": rid, "type": "percent_off", "target": target, "percent": percent, **extra}


def check_money(res):
    """Every amount adds up exactly: units -> lines -> totals, nothing negative."""
    for ln in res["lines"]:
        assert sum(u["discount"] for u in ln["units"]) == ln["discount"]
        assert all(0 <= u["discount"] <= ln["unit_price"] for u in ln["units"])
        assert ln["net"] == ln["gross"] - ln["discount"]
    assert sum(ln["discount"] for ln in res["lines"]) == res["total_discount"]
    assert res["total_discount"] == res["item_discount"] + res["order_discount"]
    assert res["total"] == res["subtotal"] - res["total_discount"] >= 0
    applied = sum(a["saving"] for a in res["trace"]["applied"])
    assert applied == res["total_discount"]


# ---------------------------------------------------------------- worked examples from the brief


def test_greedy_is_wrong_example():
    rules = [{"id": "X", "type": "buy_x_get_y", "buy": {"target": {"skus": ["shirt"]}, "qty": 2},
              "get": {"target": {"skus": ["cap"]}, "qty": 1}},
             pct("Y", 40, skus=["shirt"])]
    res = run(rules, SHIRTS_AND_CAP, version=12)
    assert res["total"] == 3400
    assert res["trace"]["applied"] == [{"rule": "Y", "units": ["shirt#1", "shirt#2"], "saving": 1600, "applications": 2}]
    assert res["trace"]["rejected"] == [{"rule": "X", "reason": "worse_total"}]
    assert res["trace"]["version"] == 12
    check_money(res)


def test_exclusivity_group_keeps_better_rule():
    rules = [pct("P", 10, cats=["c"], group="g"), pct("Q", 15, cats=["c"], group="g")]
    res = run(rules, [Line("a", "a", "c", 1000, 2)])
    assert [a["rule"] for a in res["trace"]["applied"]] == ["Q"]
    assert res["trace"]["rejected"] == [{"rule": "P", "reason": "exclusive_with:Q"}]


def test_tie_break_prefers_higher_priority_then_lower_id():
    lines = [Line("a", "a", "c", 1000, 2)]
    res = run([pct("B", 10, skus=["a"], priority=1), pct("A", 10, skus=["a"], priority=5)], lines)
    assert [a["rule"] for a in res["trace"]["applied"]] == ["A"]
    res = run([pct("B", 10, skus=["a"]), pct("A", 10, skus=["a"])], lines)
    assert [a["rule"] for a in res["trace"]["applied"]] == ["A"]


def test_tie_between_combinations_is_stable_over_1000_runs():
    rules = [{"id": "BND", "type": "bundle_price", "bundle_price": 2000,
              "components": [{"target": {"skus": ["a"]}, "qty": 1}, {"target": {"skus": ["b"]}, "qty": 1}]},
             pct("PA", 50, skus=["a"]), pct("PB", 50, skus=["b"])]      # both choices cost 2000
    lines = [Line("a", "a", "c", 2000, 1), Line("b", "b", "c", 2000, 1)]
    rs = compile_ruleset(1, rules)
    first = json.dumps(price(rs, lines, Context()), sort_keys=True)
    assert all(json.dumps(price(rs, lines, Context()), sort_keys=True) == first for _ in range(1000))


def test_order_discount_spread_and_partial_return():
    rules = [{"id": "T", "type": "order_threshold", "min_subtotal": 3000, "amount": 1000}]
    lines = [Line(x, x, "c", 1000, 1) for x in ("a", "b", "c")]
    res = run(rules, lines)
    assert [ln["discount"] for ln in res["lines"]] == [333, 333, 334]
    assert res["lines"][2]["gross"] - res["lines"][2]["discount"] == 666
    check_money(res)


# ---------------------------------------------------------------- adversarial cases


def test_item_discount_that_breaks_a_threshold_is_skipped():
    """10% item discount drops the cart below a $30-off threshold; the threshold wins."""
    rules = [pct("I10", 10, skus=["a"]),
             {"id": "T30", "type": "order_threshold", "min_subtotal": 10000, "amount": 3000}]
    res = run(rules, [Line("a", "a", "c", 5000, 2)])
    assert res["total"] == 7000
    assert [a["rule"] for a in res["trace"]["applied"]] == ["T30"]
    check_money(res)


def test_threshold_partially_kept():
    """Apply the item discount to only one unit so the cart stays above the threshold."""
    rules = [pct("I10", 10, skus=["a"]),
             {"id": "T", "type": "order_threshold", "min_subtotal": 9500, "amount": 3000}]
    res = run(rules, [Line("a", "a", "c", 5000, 2)])
    assert res["total"] == 10000 - 500 - 3000
    check_money(res)


def test_buy_two_get_cheapest_free_within_category():
    rules = [{"id": "B2G1", "type": "buy_x_get_y", "buy": {"target": {"categories": ["t"]}, "qty": 2},
              "get": {"target": {"categories": ["t"]}, "qty": 1}}]
    lines = [Line("x", "x", "t", 3000, 1), Line("y", "y", "t", 2000, 1), Line("z", "z", "t", 1000, 1)]
    res = run(rules, lines)
    assert res["total"] == 5000                     # cheapest (1000) free
    assert res["lines"][2]["discount"] == 1000


def test_max_applications_respected():
    rules = [{"id": "B", "type": "buy_x_get_y", "max_applications": 1,
              "buy": {"target": {"skus": ["a"]}, "qty": 1}, "get": {"target": {"skus": ["a"]}, "qty": 1}}]
    res = run(rules, [Line("a", "a", "c", 1000, 6)])
    assert res["total"] == 5000


def test_bundle_saving_spread_over_component_units():
    rules = [{"id": "MEAL", "type": "bundle_price", "bundle_price": 1000,
              "components": [{"target": {"skus": ["burger"]}, "qty": 1}, {"target": {"skus": ["fries"]}, "qty": 1}]}]
    res = run(rules, [Line("burger", "burger", "f", 900, 1), Line("fries", "fries", "f", 300, 1)])
    assert res["total"] == 1000
    assert [ln["discount"] for ln in res["lines"]] == [150, 50]   # 200 split by price 900:300
    check_money(res)


# ---------------------------------------------------------------- conditions and limits


def test_nth_visit_condition():
    rules = [pct("V5", 20, skus=["a"], conditions={"nth_visit_in_month": 5})]
    lines = [Line("a", "a", "c", 1000, 1)]
    assert run(rules, lines, Context("c1", 5))["total"] == 800
    res = run(rules, lines, Context("c1", 4))
    assert res["total"] == 1000
    assert res["trace"]["rejected"][0]["reason"].startswith("condition_not_met:nth_visit_in_month=5")
    assert run(rules, lines)["trace"]["rejected"][0]["reason"] == "requires_customer"


def test_limited_offer_unavailable_is_explained():
    rules = [pct("ONCE", 50, skus=["a"], limit={"once_per_customer_days": 30}), pct("ALWAYS", 10, skus=["a"])]
    lines = [Line("a", "a", "c", 1000, 1)]
    assert run(rules, lines, Context("c1", 1))["total"] == 500
    res = run(rules, lines, Context("c1", 1, {"ONCE": "customer_limit:once_per_30_days:redeemed_by:O-1"}))
    assert res["total"] == 900
    assert {"rule": "ONCE", "reason": "customer_limit:once_per_30_days:redeemed_by:O-1"} in res["trace"]["rejected"]


# ---------------------------------------------------------------- determinism and bounds


DETERMINISM_SCRIPT = r"""
import hashlib, json, random, sys
sys.path.insert(0, sys.argv[1])
from promo.engine import Context, Line, price
from promo.rules import compile_ruleset
rng = random.Random(3)
skus = [f"s{i}" for i in range(40)]
rules = []
for k in range(120):
    t = {"skus": rng.sample(skus, 2)} if rng.random() < .6 else {"categories": [f"c{rng.randint(0, 5)}"]}
    r = {"id": f"r{k}", "type": "percent_off", "target": t, "percent": rng.choice([5, 10, 15]), "priority": rng.randint(0, 2)}
    if rng.random() < .5: r["group"] = f"g{rng.randint(0, 6)}"
    rules.append(r)
rs = compile_ruleset(1, rules)
h = hashlib.sha256()
for _ in range(30):
    lines = [Line(f"l{i}", s, f"c{i % 6}", rng.randint(1, 50) * 100, rng.randint(1, 3)) for i, s in enumerate(rng.sample(skus, 12))]
    h.update(json.dumps(price(rs, lines, Context()), sort_keys=True).encode())
print(h.hexdigest())
"""


def test_same_answer_across_processes_and_hash_seeds():
    """Replicas are separate processes with different string-hash seeds; output must not depend on them."""
    app_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    outs = set()
    for seed in ("0", "1", "12345", "random"):
        env = {**os.environ, "PYTHONHASHSEED": seed}
        outs.add(subprocess.run([sys.executable, "-c", DETERMINISM_SCRIPT, app_dir], env=env,
                                capture_output=True, text=True, check=True).stdout.strip())
    assert len(outs) == 1


def test_budget_exhaustion_is_deterministic_flagged_and_still_exact_money():
    rng = random.Random(1)
    skus = [f"s{i}" for i in range(30)]
    rules = [{"id": f"b{k}", "type": "bundle_price", "bundle_price": 500, "max_applications": 3,
              "components": [{"target": {"skus": rng.sample(skus, 3)}, "qty": 1} for _ in range(3)]}
             for k in range(25)]
    rules += [pct(f"p{k}", rng.choice([5, 10, 20]), skus=rng.sample(skus, 4), group=f"g{k % 5}") for k in range(40)]
    lines = [Line(s, s, "c", rng.randint(5, 40) * 100, rng.randint(1, 3)) for s in skus]
    small = run(rules, lines, node_budget=300)
    assert small["trace"]["search"]["complete"] is False
    assert small == run(rules, lines, node_budget=300)
    check_money(small)
    full = run(rules, lines, node_budget=10**6)
    assert full["total"] <= small["total"]
    check_money(full)


@pytest.mark.parametrize("seed", range(3))
def test_money_invariants_on_large_random_carts(seed):
    rng = random.Random(seed)
    skus = [f"s{i}" for i in range(60)]
    rules = []
    for k in range(150):
        t = {"skus": rng.sample(skus, 2)} if rng.random() < .7 else {"categories": [f"c{rng.randint(0, 9)}"]}
        kind = rng.random()
        if kind < .6:
            r = {"id": f"r{k}", "type": "percent_off", "target": t, "percent": rng.choice([5, 12.5, 33.33])}
        elif kind < .8:
            r = {"id": f"r{k}", "type": "buy_x_get_y", "buy": {"target": t, "qty": 2}, "get": {"target": t, "qty": 1},
                 "max_applications": 2}
        elif kind < .95:
            r = {"id": f"r{k}", "type": "fixed_off", "target": t, "amount": rng.choice([99, 250])}
        else:
            r = {"id": f"r{k}", "type": "order_threshold", "min_subtotal": 20000, "percent": 7.5}
        if rng.random() < .3:
            r["group"] = f"g{rng.randint(0, 5)}"
        rules.append(r)
    rs = compile_ruleset(1, rules)
    for _ in range(20):
        lines = [Line(f"l{i}", s, f"c{i % 10}", rng.randint(1, 99) * 101, rng.randint(1, 4))
                 for i, s in enumerate(rng.sample(skus, 30))]
        check_money(price(rs, lines, Context()))

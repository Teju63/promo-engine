"""Builds golden/golden_carts.json: 40 carts with expected totals.

* 13 hand-written cases (expected totals worked out by hand, then cross-checked with the oracle)
* 27 seeded random cases whose expected totals come from the brute-force oracle
At least 8 cases are ones where the greedy baseline gives a worse price.

    python harness/build_golden.py
"""
import json
import os
import random

import datagen
import oracle


def L(sku, price, qty=1, cat="c"):
    return {"line_id": sku, "sku": sku, "category": cat, "unit_price": price, "qty": qty}


def pct(rid, percent, skus=None, cats=None, **extra):
    return {"id": rid, "type": "percent_off", "target": {"skus": skus} if skus else {"categories": cats},
            "percent": percent, **extra}


HAND = [
    ("brief_greedy_is_wrong", 3400,
     [{"id": "X", "type": "buy_x_get_y", "buy": {"target": {"skus": ["shirt"]}, "qty": 2},
       "get": {"target": {"skus": ["cap"]}, "qty": 1}}, pct("Y", 40, skus=["shirt"])],
     [L("shirt", 2000, 2, "tops"), L("cap", 1000, 1, "acc")]),
    ("brief_exclusivity_group", 1700,
     [pct("P", 10, cats=["c"], group="g"), pct("Q", 15, cats=["c"], group="g")], [L("a", 1000, 2)]),
    ("tie_break_equal_rules", 1800, [pct("B", 10, skus=["a"]), pct("A", 10, skus=["a"])], [L("a", 1000, 2)]),
    ("brief_exact_spread", 2000, [{"id": "T", "type": "order_threshold", "min_subtotal": 3000, "amount": 1000}],
     [L("a", 1000), L("b", 1000), L("c", 1000)]),
    ("buy2_get_cheapest_free", 5000,
     [{"id": "B2G1", "type": "buy_x_get_y", "buy": {"target": {"categories": ["t"]}, "qty": 2},
       "get": {"target": {"categories": ["t"]}, "qty": 1}}],
     [L("x", 3000, 1, "t"), L("y", 2000, 1, "t"), L("z", 1000, 1, "t")]),
    ("bundle_meal", 1000,
     [{"id": "MEAL", "type": "bundle_price", "bundle_price": 1000,
       "components": [{"target": {"skus": ["burger"]}, "qty": 1}, {"target": {"skus": ["fries"]}, "qty": 1}]}],
     [L("burger", 900), L("fries", 300)]),
    ("item_discount_breaks_threshold", 7000,
     [pct("I10", 10, skus=["a"]), {"id": "T30", "type": "order_threshold", "min_subtotal": 10000, "amount": 3000}],
     [L("a", 5000, 2)]),
    ("threshold_keeps_one_item_discount", 6500,
     [pct("I10", 10, skus=["a"]), {"id": "T", "type": "order_threshold", "min_subtotal": 9500, "amount": 3000}],
     [L("a", 5000, 2)]),
    ("fixed_off_capped_at_price", 500, [{"id": "F", "type": "fixed_off", "target": {"skus": ["a"]}, "amount": 1200}],
     [L("a", 1000), L("b", 500)]),
    ("max_applications_once", 5000,
     [{"id": "B1G1", "type": "buy_x_get_y", "max_applications": 1, "buy": {"target": {"skus": ["a"]}, "qty": 1},
       "get": {"target": {"skus": ["a"]}, "qty": 1}}], [L("a", 1000, 6)]),
    ("percent_rounds_down", 2001, [pct("Third", 33.33, skus=["a"])], [L("a", 999, 3)]),
    ("two_percents_beat_bundle", 2100,
     [{"id": "BND", "type": "bundle_price", "bundle_price": 2500,
       "components": [{"target": {"skus": ["a"]}, "qty": 1}, {"target": {"skus": ["b"]}, "qty": 1}]},
      pct("PA", 40, skus=["a"]), pct("PB", 40, skus=["b"])], [L("a", 2000), L("b", 1500)]),
    ("group_wide_rule_beats_big_single", 22500,
     [pct("G1", 30, skus=["a"], group="g"), pct("G2", 25, cats=["k"], group="g")],
     [L("a", 10000, 1, "k"), L("b", 10000, 1, "k"), L("c", 10000, 1, "k")]),
]


def main():
    cases = []
    for name, expected, rules, cart in HAND:
        got = oracle.best_total(rules, cart)
        assert got == expected, f"{name}: hand={expected} oracle={got}"
        g = oracle.greedy_total(rules, cart)
        cases.append({"name": name, "source": "hand", "rules": rules, "cart": cart,
                      "expected_total": expected, "greedy_total": g, "greedy_wrong": g > expected})
    rng = random.Random(2026)
    want_wrong, want_other = 10, 17
    while want_wrong or want_other:
        rules, cart = datagen.small_case(rng)
        exp, g = oracle.best_total(rules, cart), oracle.greedy_total(rules, cart)
        if not any(r["type"] != "order_threshold" for r in rules) or exp == sum(l["unit_price"] * l["qty"] for l in cart):
            continue                                   # skip carts where nothing applies
        wrong = g > exp
        if (wrong and want_wrong) or (not wrong and want_other):
            if wrong:
                want_wrong -= 1
            else:
                want_other -= 1
            cases.append({"name": f"generated_{len(cases):02d}", "source": "oracle", "rules": rules, "cart": cart,
                          "expected_total": exp, "greedy_total": g, "greedy_wrong": wrong})
    out = os.path.join(os.path.dirname(__file__), "golden", "golden_carts.json")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w") as f:
        json.dump(cases, f, indent=1)
    print(f"wrote {len(cases)} cases, greedy wrong in {sum(c['greedy_wrong'] for c in cases)} -> {out}")


if __name__ == "__main__":
    main()

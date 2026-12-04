"""Seeded data generators: small adversarial cases (for the oracle) and load-sized rule sets/carts."""

CATS = [f"cat{i:02d}" for i in range(60)]


def _target(rng, skus, cats, p_category=0.5):
    if rng.random() >= p_category:
        return {"skus": rng.sample(skus, rng.randint(1, min(2, len(skus))))}
    return {"categories": [rng.choice(cats)]}


def small_case(rng):
    """2-4 lines, at most 7 units, 2-6 overlapping rules. Small enough for brute force."""
    skus = ["s1", "s2", "s3", "s4"]
    cats = ["c1", "c2"]
    n_lines = rng.randint(2, 4)
    cart, units = [], 0
    for i in range(n_lines):
        qty = rng.randint(1, max(1, min(3, 7 - units - (n_lines - i - 1))))
        units += qty
        cart.append({"line_id": f"L{i}", "sku": skus[i], "category": rng.choice(cats),
                     "unit_price": rng.choice([500, 999, 1000, 1500, 2000, 2500, 3333]), "qty": qty})
    rules = []
    for k in range(rng.randint(2, 6)):
        kind = rng.choice(["percent_off", "percent_off", "fixed_off", "buy_x_get_y", "bundle_price", "order_threshold"])
        r = {"id": f"R{k}", "type": kind, "priority": rng.choice([0, 0, 1, 5])}
        if rng.random() < 0.35:
            r["group"] = rng.choice(["g1", "g2"])
        if kind == "percent_off":
            r.update(target=_target(rng, skus, cats), percent=rng.choice([10, 15, 25, 33.33, 40, 50]))
        elif kind == "fixed_off":
            r.update(target=_target(rng, skus, cats), amount=rng.choice([100, 300, 700, 1200]))
        elif kind == "buy_x_get_y":
            r.update(buy={"target": _target(rng, skus, cats), "qty": rng.randint(1, 2)},
                     get={"target": _target(rng, skus, cats), "qty": 1})
            if rng.random() < 0.3:
                r["max_applications"] = 1
        elif kind == "bundle_price":
            comps = [{"target": _target(rng, skus, cats), "qty": 1} for _ in range(rng.randint(2, 3))]
            r.update(components=comps, bundle_price=rng.choice([1000, 2000, 3000]))
        else:
            r.update(min_subtotal=rng.choice([2000, 4000, 6000, 8000]))
            if rng.random() < 0.5:
                r["percent"] = rng.choice([5, 10, 20])
            else:
                r["amount"] = rng.choice([300, 500, 1500])
        rules.append(r)
    return rules, cart


def load_rules(rng, n_rules=500, n_skus=2000, prefix=""):
    """A realistic-ish catalogue: mostly item %/fixed, some combos, a few order thresholds."""
    skus = [f"sku{i:04d}" for i in range(n_skus)]
    rules = []
    for k in range(n_rules):
        r = {"id": f"{prefix}r{k:04d}", "priority": rng.randint(0, 9)}
        if rng.random() < 0.4:
            r["group"] = f"campaign{rng.randint(0, 24)}"
        roll = rng.random()
        if roll < 0.55:
            r.update(type="percent_off", target=_target(rng, skus, CATS, 0.3), percent=rng.choice([5, 10, 15, 20, 25, 30]))
        elif roll < 0.75:
            r.update(type="fixed_off", target=_target(rng, skus, CATS, 0.3), amount=rng.choice([50, 100, 200, 500]))
        elif roll < 0.88:
            r.update(type="buy_x_get_y", buy={"target": _target(rng, skus, CATS, 0.3), "qty": rng.randint(1, 3)},
                     get={"target": _target(rng, skus, CATS, 0.3), "qty": 1}, max_applications=rng.choice([1, 2, 5]))
        elif roll < 0.97:
            r.update(type="bundle_price", bundle_price=rng.choice([1500, 3000, 5000]), max_applications=rng.choice([1, 2]),
                     components=[{"target": _target(rng, skus, CATS, 0.3), "qty": 1} for _ in range(rng.randint(2, 3))])
        else:
            r.update(type="order_threshold", min_subtotal=rng.choice([10000, 20000, 50000]))
            if rng.random() < 0.5:
                r["percent"] = rng.choice([5, 10])
            else:
                r["amount"] = rng.choice([500, 1000, 2500])
        rules.append(r)
    return rules


def load_cart(rng, n_lines=30, n_skus=2000):
    lines = []
    for i, s in enumerate(rng.sample(range(n_skus), n_lines)):
        lines.append({"line_id": f"l{i:02d}", "sku": f"sku{s:04d}", "category": CATS[s % len(CATS)],
                      "unit_price": rng.randint(2, 120) * 50, "qty": rng.randint(1, 3)})
    return lines

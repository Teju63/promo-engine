"""Brute-force reference pricer + greedy baseline. Deliberately independent of app/promo.

Works on individual units (not lines), tries every way of assigning units to promotion
applications, and returns the lowest total. Exponential, so only for small carts
(<= ~8 units). Its job is to be obviously correct, not fast.

Same business semantics as the engine:
  * each unit in at most one item-level application,
  * at most one rule per exclusivity group (item and order rules share groups),
  * at most one order-level threshold rule, measured on the post-item subtotal,
  * percent savings round down; cheapest-free for buy-x-get-y.
"""
from itertools import combinations


def _matches(target, unit):
    return unit["sku"] in target.get("skus", []) or unit["category"] in target.get("categories", [])


def _bp(percent):
    return round(percent * 100)


def expand(cart):
    units = []
    for li, ln in enumerate(cart):
        for _ in range(ln["qty"]):
            units.append({"idx": len(units), "line": li, "sku": ln["sku"],
                          "category": ln["category"], "price": ln["unit_price"]})
    return units


def _bundle_assignable(rule, chosen):
    comps = rule["components"]

    def place(ci, remaining):
        if ci == len(comps):
            return not remaining
        t, q = comps[ci]["target"], comps[ci]["qty"]
        elig = [u for u in remaining if _matches(t, u)]
        for pick in combinations(elig, q):
            ids = {u["idx"] for u in pick}
            if place(ci + 1, [u for u in remaining if u["idx"] not in ids]):
                return True
        return False

    return place(0, list(chosen))


def applications(rule, units):
    """Every (frozenset of unit idx, saving) application of one item-level rule."""
    t = rule["type"]
    out = []
    if t in ("percent_off", "fixed_off"):
        for u in units:
            if _matches(rule["target"], u):
                s = u["price"] * _bp(rule["percent"]) // 10_000 if t == "percent_off" else min(rule["amount"], u["price"])
                if s > 0:
                    out.append((frozenset([u["idx"]]), s))
    elif t == "buy_x_get_y":
        bx, gy = rule["buy"]["qty"], rule["get"]["qty"]
        for group in combinations(units, bx + gy):
            gets = sorted((u for u in group if _matches(rule["get"]["target"], u)), key=lambda u: u["price"])
            if len(gets) < gy:
                continue
            free = gets[:gy]
            free_ids = {u["idx"] for u in free}
            if all(_matches(rule["buy"]["target"], u) for u in group if u["idx"] not in free_ids):
                s = sum(u["price"] for u in free)
                if s > 0:
                    out.append((frozenset(u["idx"] for u in group), s))
    elif t == "bundle_price":
        size = sum(c["qty"] for c in rule["components"])
        for group in combinations(units, size):
            s = sum(u["price"] for u in group) - rule["bundle_price"]
            if s > 0 and _bundle_assignable(rule, group):
                out.append((frozenset(u["idx"] for u in group), s))
    return out


def _order_saving(rule, x):
    if rule.get("percent") is not None:
        return x * _bp(rule["percent"]) // 10_000
    return min(rule["amount"], x)


def best_total(rules, cart):
    units = expand(cart)
    subtotal = sum(u["price"] for u in units)
    item_rules = [r for r in rules if r["type"] != "order_threshold"]
    order_rules = [r for r in rules if r["type"] == "order_threshold"]
    apps = []
    for r in item_rules:
        for ids, s in applications(r, units):
            apps.append((r, ids, s))
    by_first = {}
    for a in apps:
        by_first.setdefault(min(a[1]), []).append(a)

    def ok(chosen):
        owner, uses = {}, {}
        for r, _, _ in chosen:
            uses[r["id"]] = uses.get(r["id"], 0) + 1
            if r.get("max_applications") and uses[r["id"]] > r["max_applications"]:
                return False
            g = r.get("group")
            if g is not None:
                if owner.setdefault(g, r["id"]) != r["id"]:
                    return False
        return True

    results = []   # (item_saving, groups_used)

    def rec(free, chosen, saving):
        if not free:
            if ok(chosen):
                results.append((saving, frozenset(r.get("group") for r, _, _ in chosen if r.get("group"))))
            return
        u = min(free)
        rec(free - {u}, chosen, saving)            # unit u gets no item promotion
        for r, ids, s in by_first.get(u, []):   # u is the smallest free unit, so it is min(ids)
            if ids <= free:
                chosen.append((r, ids, s))
                rec(free - ids, chosen, saving + s)
                chosen.pop()

    rec(frozenset(u["idx"] for u in units), [], 0)
    best = subtotal
    for saving, groups in results:
        x = subtotal - saving
        best = min(best, x)
        for o in order_rules:
            if x >= o["min_subtotal"] and (o.get("group") is None or o["group"] not in groups):
                best = min(best, x - _order_saving(o, x))
    return best


def greedy_total(rules, cart):
    """Baseline: repeatedly take the single biggest-saving application that still fits."""
    units = expand(cart)
    subtotal = sum(u["price"] for u in units)
    apps = [(r, ids, s) for r in rules if r["type"] != "order_threshold" for ids, s in applications(r, units)]
    apps.sort(key=lambda a: (-a[2], -a[0].get("priority", 0), a[0]["id"], sorted(a[1])))
    used, owner, uses, saving = set(), {}, {}, 0
    for r, ids, s in apps:
        if ids & used:
            continue
        g = r.get("group")
        if g is not None and owner.get(g, r["id"]) != r["id"]:
            continue
        if r.get("max_applications") and uses.get(r["id"], 0) >= r["max_applications"]:
            continue
        used |= ids
        uses[r["id"]] = uses.get(r["id"], 0) + 1
        if g is not None:
            owner[g] = r["id"]
        saving += s
    x = subtotal - saving
    best = x
    for o in rules:
        if o["type"] == "order_threshold" and x >= o["min_subtotal"] and (o.get("group") is None or o["group"] not in owner):
            best = min(best, x - _order_saving(o, x))
    return best

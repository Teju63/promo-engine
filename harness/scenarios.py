"""Worked examples from the brief, end to end through the API (both replicas)."""
import uuid

from common import call, publish_rules, replica

THREE = [{"sku": s, "category": "c", "unit_price": 1000, "qty": 1} for s in ("a", "b", "c")]


def check(name, cond, detail=""):
    print(f"  {'PASS' if cond else 'FAIL'} {name} {detail}")
    return cond


def version_replay():
    v12 = publish_rules([{"id": "Y", "type": "percent_off", "target": {"skus": ["a"]}, "percent": 40}], "v-old")
    st, q, _ = call("POST", replica(0), "/quotes", {"lines": THREE})
    v13 = publish_rules([{"id": "Y", "type": "percent_off", "target": {"skus": ["a"]}, "percent": 10}], "v-new")
    st, r, _ = call("GET", replica(1), f"/quotes/{q['quote_id']}/replay")
    st2, now, _ = call("POST", replica(1), "/quotes", {"lines": THREE})
    return check("version replay", r["match"] and r["version"] == v12 and r["replay_total"] == q["total"] == 2600
                 and now["version"] == v13 and now["total"] == 2900,
                 f"(quote on v{v12} total {q['total']}, replay {r['replay_total']} match={r['match']}; now v{v13} prices {now['total']})")


def spread_and_return():
    publish_rules([{"id": "T", "type": "order_threshold", "min_subtotal": 3000, "amount": 1000}], "spread")
    st, q, _ = call("POST", replica(0), "/quotes", {"customer_id": f"ret-{uuid.uuid4().hex[:6]}", "lines": THREE})
    split = [ln["discount"] for ln in q["lines"]]
    st, o, _ = call("POST", replica(1), "/orders", {"quote_id": q["quote_id"]})
    call("POST", replica(0), f"/orders/{o['order_id']}/confirm")
    st, ret, _ = call("POST", replica(1), f"/orders/{o['order_id']}/returns", {"line_id": "c", "qty": 1})
    st2, again, _ = call("POST", replica(0), f"/orders/{o['order_id']}/returns", {"line_id": "c", "qty": 1})
    return check("exact spread + partial return", split == [333, 333, 334] and ret["refund"] == 666 and st2 == 409,
                 f"(split {split}, refund {ret['refund']}, second return -> {st2})")


def nth_visit():
    publish_rules([{"id": "V3", "type": "percent_off", "target": {"skus": ["a"]}, "percent": 20,
                    "conditions": {"nth_visit_in_month": 3}}], "visits")
    cust = f"visit-{uuid.uuid4().hex[:6]}"
    totals = []
    for i in range(3):
        st, q, _ = call("POST", replica(i), "/quotes", {"customer_id": cust, "lines": THREE[:1]})
        totals.append(q["total"])
        st, o, _ = call("POST", replica(i + 1), "/orders", {"quote_id": q["quote_id"]})
        call("POST", replica(i), f"/orders/{o['order_id']}/confirm")
    return check("nth visit in month", totals == [1000, 1000, 800], f"(totals per visit {totals})")


def simulation():
    st, d, _ = call("POST", replica(0), "/rulesets", {"rules": [{"id": "DRAFT", "type": "percent_off",
                                                                 "target": {"categories": ["c"]}, "percent": 50}]})
    st, sim, _ = call("POST", replica(1), f"/rulesets/{d['version']}/simulate", {"days": 7})
    consistent = (sim["delta"] == sim["simulated_total"] - sim["actual_total"]
                  and sim["orders_cheaper"] + sim["orders_dearer"] <= sim["orders"]
                  and (sim["delta"] == 0 or sim["examples"]))
    return check("draft simulation over last week's orders", st == 200 and sim["orders"] > 0 and consistent,
                 f"({sim['orders']} orders, actual {sim['actual_total']}, under draft {sim['simulated_total']})")


def main():
    print("scenarios:")
    return all([version_replay(), spread_and_return(), nth_visit(), simulation()])


if __name__ == "__main__":
    raise SystemExit(0 if main() else 1)

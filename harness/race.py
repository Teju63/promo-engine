"""Once-per-30-days under contention, across both replicas.

1. 200 quotes for ONE customer all include the limited offer (quote is read-only, so all see it).
2. 200 POST /orders fire at once, alternating replicas, released by a barrier.
   Expect: exactly one order carries the offer; the other 199 are re-priced without it and the
   trace says why. Same customer, same instant, two replicas.
3. Lifecycle: cancel frees the claim at once; an abandoned (never confirmed) order frees it after
   the hold expires (checked when HOLD_MS is set, e.g. the compose stack uses 20 s).
4. Idempotency: re-posting the same quote returns the same order (200, same id).
"""
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from common import call, money_problems, publish_rules, replica

N = int(os.environ.get("RACE_N", "200"))
CART = [{"sku": "promo-item", "category": "deals", "unit_price": 4000, "qty": 1},
        {"sku": "filler", "category": "deals", "unit_price": 1000, "qty": 2}]
RULES = [{"id": "ONCE50", "type": "percent_off", "target": {"skus": ["promo-item"]}, "percent": 50,
          "limit": {"once_per_customer_days": 30}},
         {"id": "ALWAYS10", "type": "percent_off", "target": {"categories": ["deals"]}, "percent": 10}]


def quote(customer, i=0):
    st, q, _ = call("POST", replica(i), "/quotes", {"customer_id": customer, "branch_id": f"b{i % 2 + 4}", "lines": CART})
    assert st == 201, q
    return q


def applied(res, rule):
    return any(a["rule"] == rule for a in res["trace"]["applied"])


def contention():
    customer = f"race-{uuid.uuid4().hex[:8]}"
    # Warm-up: create the customer's claim row and free it again (order + cancel), so the race
    # runs against an existing row, the common case. Mutation check done while building this:
    # with the row lock removed from service._lock_claims, 200/200 orders got the offer here.
    st, warm, _ = call("POST", replica(0), "/orders", {"quote_id": quote(customer)["quote_id"]})
    call("POST", replica(1), f"/orders/{warm['order_id']}/cancel")
    quotes = [quote(customer, i) for i in range(N)]
    assert all(applied(q, "ONCE50") for q in quotes), "every quote should include the offer"
    barrier = threading.Barrier(N)

    def redeem(i):
        barrier.wait()
        return call("POST", replica(i), "/orders", {"quote_id": quotes[i]["quote_id"]})

    with ThreadPoolExecutor(N) as ex:
        results = list(ex.map(redeem, range(N)))
    statuses = {st for st, _, _ in results}
    orders = [o for _, o, _ in results]
    winners = [o for o in orders if applied(o["result"], "ONCE50")]
    losers = [o for o in orders if not applied(o["result"], "ONCE50")]
    explained = all(any(r["rule"] == "ONCE50" and r["reason"].startswith("customer_limit")
                        for r in o["result"]["trace"]["rejected"]) for o in losers)
    replicas = {rep for _, _, rep in results}
    bad_money = [p for o in orders for p in money_problems(o["result"])]
    ok = statuses == {201} and len(winners) == 1 and explained and not bad_money
    print(f"race: {N} concurrent redemptions via replicas {sorted(replicas)} -> offer granted {len(winners)}x, "
          f"repriced+explained {len(losers)}/{N - 1 if winners else N} {'PASS' if ok else 'FAIL'}")
    return ok, customer, winners[0] if winners else None


def lifecycle(customer, winner):
    ok = True
    st, again, _ = call("POST", replica(1), "/orders", {"quote_id": winner["quote_id"]})
    same = st == 200 and again["order_id"] == winner["order_id"]
    print(f"  idempotent re-post of winning quote -> {st}, same order: {same}")
    ok &= same
    st, c, _ = call("POST", replica(0), f"/orders/{winner['order_id']}/confirm")
    ok &= st == 200 and c["status"] == "confirmed"
    q = quote(customer)
    blocked = not applied(q, "ONCE50")
    print(f"  after confirm, new quote excludes offer: {blocked}")
    ok &= blocked

    c2 = f"cancel-{uuid.uuid4().hex[:8]}"
    st, o, _ = call("POST", replica(0), "/orders", {"quote_id": quote(c2)["quote_id"]})
    held = not applied(quote(c2), "ONCE50")
    call("POST", replica(1), f"/orders/{o['order_id']}/cancel")
    freed = applied(quote(c2), "ONCE50")
    print(f"  pending order holds offer: {held}; cancel frees it immediately: {freed}")
    ok &= held and freed

    hold_ms = int(os.environ.get("HOLD_MS", "0"))
    if hold_ms:
        c3 = f"abandon-{uuid.uuid4().hex[:8]}"
        call("POST", replica(0), "/orders", {"quote_id": quote(c3)["quote_id"]})
        time.sleep(hold_ms / 1000 + 1.5)
        q3 = quote(c3)
        st, o3, _ = call("POST", replica(1), "/orders", {"quote_id": q3["quote_id"]})
        expired = applied(q3, "ONCE50") and applied(o3["result"], "ONCE50")
        print(f"  abandoned order's claim expires after {hold_ms} ms with no API call: {expired}")
        ok &= expired
    else:
        print("  (abandon/expiry check skipped: set HOLD_MS to the server's CLAIM_HOLD_MS)")
    return ok


def main():
    publish_rules(RULES, "race")
    ok, customer, winner = contention()
    if winner:
        ok &= lifecycle(customer, winner)
    return ok


if __name__ == "__main__":
    raise SystemExit(0 if main() else 1)

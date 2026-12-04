"""Chaos: SIGKILL one replica while redemptions are in flight, then check nothing leaked.

A claim (reserved offer) and its order are written in one transaction, so a replica dying at
any point leaves either both or neither. After the kill, every customer whose offer is blocked
must have a real order holding it; any other outcome is a leaked claim.

    KILL_CMD="docker compose kill -s SIGKILL app2" RESTART_CMD="docker compose start app2" python harness/chaos.py
"""
import os
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from common import REPLICAS, call, publish_rules

RULES = [{"id": "CHAOS50", "type": "percent_off", "target": {"skus": ["x"]}, "percent": 50,
          "limit": {"once_per_customer_days": 30}}]
CART = [{"sku": "x", "category": "c", "unit_price": 1000, "qty": 1}]
N = 300


def main():
    kill, restart = os.environ.get("KILL_CMD"), os.environ.get("RESTART_CMD")
    if not kill:
        print("chaos: skipped (set KILL_CMD and RESTART_CMD)")
        return True
    publish_rules(RULES, "chaos")
    victim = REPLICAS[1]
    customers = [f"chaos-{uuid.uuid4().hex[:8]}" for _ in range(N)]
    quotes = [call("POST", REPLICAS[0], "/quotes", {"customer_id": c, "lines": CART})[1]["quote_id"] for c in customers]
    outcomes = {"ok": 0, "failed": 0}
    lock = threading.Lock()

    def redeem(i):
        try:
            st, _, _ = call("POST", victim if i % 2 else REPLICAS[0], "/orders", {"quote_id": quotes[i]}, timeout=5)
            key = "ok" if st in (200, 201) else "failed"
        except Exception:
            key = "failed"
        with lock:
            outcomes[key] += 1

    def killer():
        time.sleep(0.15)
        subprocess.run(kill, shell=True, check=False)

    with ThreadPoolExecutor(40) as ex:
        ex.submit(killer)
        list(ex.map(redeem, range(N)))
    leaked = 0
    for c in customers:
        st, q, _ = call("POST", REPLICAS[0], "/quotes", {"customer_id": c, "lines": CART})
        reasons = [r["reason"] for r in q["trace"]["rejected"] if r["rule"] == "CHAOS50"]
        if reasons:
            holder = reasons[0].rsplit(":", 1)[-1]
            st, o, _ = call("GET", REPLICAS[0], f"/orders/{holder}")
            leaked += st != 200
    if restart:
        subprocess.run(restart, shell=True, check=False)
        for _ in range(60):
            try:
                if call("GET", victim, "/healthz", timeout=2)[0] == 200:
                    break
            except Exception:
                time.sleep(0.5)
    ok = leaked == 0
    print(f"chaos: SIGKILL {victim} during {N} redemptions -> {outcomes['ok']} succeeded, {outcomes['failed']} failed "
          f"(client saw the crash), leaked claims without an order: {leaked} {'PASS' if ok else 'FAIL'}")
    return ok


if __name__ == "__main__":
    raise SystemExit(0 if main() else 1)

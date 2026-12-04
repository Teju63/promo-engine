"""Shared harness helpers: a keep-alive JSON client (stdlib only) and the money invariant checker."""
import http.client
import json
import os
import threading
from urllib.parse import urlparse

REPLICAS = os.environ.get("REPLICAS", "http://localhost:8001,http://localhost:8002").split(",")
_local = threading.local()


def call(method, base, path, body=None, timeout=60, raw=False):
    """Returns (status, json_body, replica_header). One keep-alive connection per thread per replica.
    raw=True returns the undecoded body (the load test decodes after the timed run)."""
    conns = getattr(_local, "conns", None)
    if conns is None:
        conns = _local.conns = {}
    u = urlparse(base)
    for attempt in (1, 2):
        conn = conns.get(base)
        if conn is None:
            conn = conns[base] = http.client.HTTPConnection(u.hostname, u.port, timeout=timeout)
        try:
            data = json.dumps(body).encode() if body is not None else None
            conn.request(method, path, body=data, headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            data = resp.read()
            if raw:
                return resp.status, data, resp.getheader("X-Replica")
            return resp.status, (json.loads(data) if data else None), resp.getheader("X-Replica")
        except (http.client.HTTPException, ConnectionError, OSError):
            conn.close()
            conns.pop(base, None)
            if attempt == 2:
                raise


def replica(i):
    return REPLICAS[i % len(REPLICAS)]


def publish_rules(rules, note="harness"):
    st, body, _ = call("POST", replica(0), "/rulesets", {"rules": rules, "note": note})
    assert st == 201, body
    v = body["version"]
    st, body, _ = call("POST", replica(1), f"/rulesets/{v}/publish")
    assert st == 200, body
    return v


def money_problems(res):
    """Every invariant a priced result must satisfy. Returns a list of violations (empty = good)."""
    p = []
    for ln in res["lines"]:
        if sum(u["discount"] for u in ln["units"]) != ln["discount"]:
            p.append(f"units of {ln['line_id']} do not sum to line discount")
        if any(u["discount"] < 0 or u["discount"] > ln["unit_price"] for u in ln["units"]):
            p.append(f"unit discount out of range on {ln['line_id']}")
        if ln["net"] != ln["gross"] - ln["discount"]:
            p.append(f"net != gross - discount on {ln['line_id']}")
    if sum(ln["discount"] for ln in res["lines"]) != res["total_discount"]:
        p.append("line discounts do not sum to total discount")
    if res["total_discount"] != res["item_discount"] + res["order_discount"]:
        p.append("item + order != total discount")
    if res["total"] != res["subtotal"] - res["total_discount"] or res["total"] < 0:
        p.append("total != subtotal - discount")
    if sum(a["saving"] for a in res["trace"]["applied"]) != res["total_discount"]:
        p.append("trace savings do not sum to total discount")
    order_level = [a for a in res["trace"]["applied"] if a.get("scope") == "order"]
    for a in order_level:
        if sum(x["amount"] for x in a["lines"]) != a["saving"]:
            p.append("order-level spread does not sum to its saving")
    return p


def pct(values, q):
    values = sorted(values)
    return values[min(len(values) - 1, int(q * len(values)))] if values else float("nan")

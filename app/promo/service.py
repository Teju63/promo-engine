"""Use cases: quote, replay, redeem/confirm/cancel, returns, rule-set versions, simulation.

Everything that touches Postgres lives here; pricing itself is engine.price() and never waits
on the database (compiled rule sets are cached in memory; versions are immutable).
"""
from __future__ import annotations

import hashlib
import json
import threading
import uuid

from . import engine
from .limits import Claim, blocked_reason
from .rules import RuleSet, compile_ruleset, validate_rules

ENGINE_VERSION = 1          # bump when pricing semantics change; replays name the engine they need
NOW_SQL = "(extract(epoch from now()) * 1000)::bigint"


class ServiceError(Exception):
    def __init__(self, status: int, code: str, detail: str = ""):
        super().__init__(code)
        self.status, self.code, self.detail = status, code, detail


def canonical_json(result: dict) -> str:
    return json.dumps(result, sort_keys=True, separators=(",", ":"))


def canonical_hash(result: dict) -> str:
    return hashlib.sha256(canonical_json(result).encode()).hexdigest()


def _lines(cart: list[dict]) -> list[engine.Line]:
    return [engine.Line(ln["line_id"], ln["sku"], ln["category"], ln["unit_price"], ln["qty"]) for ln in cart]


def _context(stored: dict) -> engine.Context:
    return engine.Context(stored.get("customer_id"), stored.get("visit_number"), dict(stored.get("unavailable", {})))


class Service:
    def __init__(self, pool, claim_hold_ms: int = 15 * 60_000, quote_ttl_ms: int = 30 * 60_000):
        self.pool = pool
        self.claim_hold_ms = claim_hold_ms
        self.quote_ttl_ms = quote_ttl_ms
        self._cache: dict[int, RuleSet] = {}
        self._cache_lock = threading.Lock()

    # ------------------------------------------------------------------ rule sets

    def ruleset(self, conn, version: int) -> RuleSet:
        rs = self._cache.get(version)
        if rs is not None:
            return rs
        row = conn.execute("SELECT rules FROM rulesets WHERE version = %s", (version,)).fetchone()
        if row is None:
            raise ServiceError(404, "ruleset_not_found", f"version {version}")
        rs = compile_ruleset(version, row[0])
        with self._cache_lock:
            if len(self._cache) >= 64:
                self._cache.pop(min(self._cache))
            self._cache[version] = rs
        return rs

    def create_ruleset(self, rules: list, note: str) -> dict:
        try:
            validate_rules(rules)
        except ValueError as e:        # pydantic.ValidationError is a ValueError
            raise ServiceError(400, "invalid_rules", str(e)) from e
        with self.pool.connection() as conn:
            version = conn.execute(
                f"INSERT INTO rulesets (rules, note, created_ms) VALUES (%s::jsonb, %s, {NOW_SQL}) RETURNING version",
                (json.dumps(rules), note)).fetchone()[0]
        return {"version": version, "rules": len(rules)}

    def get_ruleset(self, version: int) -> dict:
        with self.pool.connection() as conn:
            row = conn.execute("SELECT rules, note, created_ms FROM rulesets WHERE version = %s", (version,)).fetchone()
        if row is None:
            raise ServiceError(404, "ruleset_not_found")
        return {"version": version, "rules": row[0], "note": row[1], "created_ms": row[2]}

    def publish(self, version: int) -> dict:
        with self.pool.connection() as conn:
            if conn.execute("SELECT 1 FROM rulesets WHERE version = %s", (version,)).fetchone() is None:
                raise ServiceError(404, "ruleset_not_found")
            published_ms = conn.execute(
                f"UPDATE active_ruleset SET version = %s, published_ms = {NOW_SQL} WHERE id = 1 RETURNING published_ms",
                (version,)).fetchone()[0]
        return {"active_version": version, "published_ms": published_ms}

    def active(self) -> dict:
        with self.pool.connection() as conn:
            row = conn.execute("SELECT version, published_ms FROM active_ruleset WHERE id = 1").fetchone()
        return {"active_version": row[0], "published_ms": row[1]}

    # ------------------------------------------------------------------ quotes

    def _customer_context(self, conn, rs: RuleSet, lines, customer_id: str | None, now_ms: int,
                          visits: int) -> engine.Context:
        if not customer_id:
            return engine.Context()
        unavailable = {}
        limited = {r.id: r.limit_days for r in rs.relevant(lines) if r.limit_days}
        if limited:
            rows = conn.execute(
                "SELECT rule_id, status, order_id, claimed_ms, hold_expires_ms FROM offer_claims WHERE customer_id = %s",
                (customer_id,)).fetchall()
            for rule_id, *claim in rows:
                if rule_id in limited:
                    reason = blocked_reason(Claim(*claim), limited[rule_id], now_ms)
                    if reason:
                        unavailable[rule_id] = reason
        return engine.Context(customer_id, visits + 1, unavailable)

    def quote(self, cart: list[dict], customer_id: str | None, branch_id: str | None, version: int | None) -> dict:
        lines = _lines(cart)
        with self.pool.connection() as conn:
            # one round trip: active version, DB clock, and the customer's visits this month (UTC)
            active, now_ms, visits = conn.execute(
                f"SELECT a.version, n.now_ms, (SELECT count(*) FROM orders o WHERE o.customer_id = %s"
                "   AND o.status = 'confirmed' AND o.confirmed_ms >= n.month_ms)"
                f" FROM active_ruleset a, (SELECT {NOW_SQL} AS now_ms,"
                "   (extract(epoch from date_trunc('month', now() AT TIME ZONE 'UTC')) * 1000)::bigint AS month_ms) n"
                " WHERE a.id = 1", (customer_id,)).fetchone()
            preview = version is not None
            version = version if preview else active
            if version is None:
                raise ServiceError(409, "no_active_ruleset")
            rs = self.ruleset(conn, version)
            ctx = self._customer_context(conn, rs, lines, customer_id, now_ms, visits)
        result = engine.price(rs, lines, ctx)       # no connection held while pricing
        quote_id = "Q-" + uuid.uuid4().hex
        context = {"customer_id": ctx.customer_id, "visit_number": ctx.visit_number,
                   "unavailable": ctx.unavailable, "now_ms": now_ms, "engine": ENGINE_VERSION}
        blob = canonical_json(result)
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO quotes (id, version, preview, customer_id, branch_id, cart, context, result, result_hash, total, created_ms)"
                " VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, %s, %s, %s)",
                (quote_id, version, preview, customer_id, branch_id, json.dumps(cart), json.dumps(context),
                 blob, hashlib.sha256(blob.encode()).hexdigest(), result["total"], now_ms))
        return {"quote_id": quote_id, "preview": preview, **result}

    def get_quote(self, quote_id: str) -> dict:
        with self.pool.connection() as conn:
            row = conn.execute("SELECT preview, result, created_ms FROM quotes WHERE id = %s", (quote_id,)).fetchone()
        if row is None:
            raise ServiceError(404, "quote_not_found")
        return {"quote_id": quote_id, "preview": row[0], "created_ms": row[2], **row[1]}

    def replay(self, quote_id: str) -> dict:
        with self.pool.connection() as conn:
            row = conn.execute("SELECT version, cart, context, result, result_hash FROM quotes WHERE id = %s",
                               (quote_id,)).fetchone()
            if row is None:
                raise ServiceError(404, "quote_not_found")
            version, cart, context, original, original_hash = row
            rs = self.ruleset(conn, version)
        if context.get("engine") != ENGINE_VERSION:
            raise ServiceError(409, "engine_version_mismatch", f"quote priced by engine {context.get('engine')}")
        result = engine.price(rs, _lines(cart), _context(context))
        return {"quote_id": quote_id, "version": version, "match": canonical_hash(result) == original_hash,
                "original_total": original["total"], "replay_total": result["total"], "result": result}

    # ------------------------------------------------------------------ orders

    def redeem(self, quote_id: str) -> tuple[dict, bool]:
        """Turn a quote into a pending order. Limited offers are claimed here, under a row lock.
        Returns (order, created). Re-posting the same quote returns the same order."""
        with self.pool.connection() as conn:
            row = conn.execute(
                f"SELECT version, preview, customer_id, branch_id, cart, context, result, created_ms, {NOW_SQL}"
                " FROM quotes WHERE id = %s FOR UPDATE", (quote_id,)).fetchone()
            if row is None:
                raise ServiceError(404, "quote_not_found")
            version, preview, customer_id, branch_id, cart, context, result, created_ms, now_ms = row
            existing = conn.execute("SELECT id FROM orders WHERE quote_id = %s", (quote_id,)).fetchone()
            if existing:
                return self._order(conn, existing[0]), False
            if preview:
                raise ServiceError(409, "preview_quote", "quotes priced on an explicit version cannot be redeemed")
            if now_ms - created_ms > self.quote_ttl_ms:
                raise ServiceError(409, "quote_expired")
            rs = self.ruleset(conn, version)
            lines, ctx = _lines(cart), _context(context)
            order_id = "O-" + uuid.uuid4().hex
            claims, repriced = {}, False
            limited = {r.id: r.limit_days for r in rs.relevant(lines) if r.limit_days} if customer_id else {}
            if limited:
                claims = self._lock_claims(conn, customer_id, sorted(limited))
                while True:     # terminates: each round removes at least one rule
                    lost = {}
                    for a in result["trace"]["applied"]:
                        rid = a["rule"]
                        if rid in limited:
                            reason = blocked_reason(claims.get(rid), limited[rid], now_ms)
                            if reason:
                                lost[rid] = reason
                    if not lost:
                        break
                    ctx.unavailable.update(lost)
                    result = engine.price(rs, lines, ctx)
                    repriced = True
                for a in result["trace"]["applied"]:
                    if a["rule"] in limited:
                        conn.execute(
                            "UPDATE offer_claims SET status = 'reserved', order_id = %s, claimed_ms = %s, hold_expires_ms = %s"
                            " WHERE customer_id = %s AND rule_id = %s",
                            (order_id, now_ms, now_ms + self.claim_hold_ms, customer_id, a["rule"]))
            context = {**context, "unavailable": ctx.unavailable}
            conn.execute(
                "INSERT INTO orders (id, quote_id, customer_id, branch_id, version, status, cart, context, result, total, created_ms)"
                " VALUES (%s, %s, %s, %s, %s, 'pending', %s::jsonb, %s::jsonb, %s::jsonb, %s, %s)",
                (order_id, quote_id, customer_id, branch_id, version, json.dumps(cart), json.dumps(context),
                 json.dumps(result), result["total"], now_ms))
            order = self._order(conn, order_id)
        order["repriced"] = repriced
        return order, True

    def _lock_claims(self, conn, customer_id: str, rule_ids: list[str]) -> dict:
        """Create-if-missing then lock the gate rows, always in rule-id order (no deadlocks)."""
        values = ", ".join(["(%s, %s, 'free')"] * len(rule_ids))
        params = [p for rid in rule_ids for p in (customer_id, rid)]
        conn.execute(f"INSERT INTO offer_claims (customer_id, rule_id, status) VALUES {values} ON CONFLICT DO NOTHING",
                     params)
        marks = ", ".join(["%s"] * len(rule_ids))
        rows = conn.execute(
            "SELECT rule_id, status, order_id, claimed_ms, hold_expires_ms FROM offer_claims"
            f" WHERE customer_id = %s AND rule_id IN ({marks}) ORDER BY rule_id FOR UPDATE",
            [customer_id, *rule_ids]).fetchall()
        return {r[0]: Claim(*r[1:]) for r in rows}

    def _order(self, conn, order_id: str) -> dict:
        row = conn.execute("SELECT quote_id, status, customer_id, version, total, result, created_ms, confirmed_ms"
                           " FROM orders WHERE id = %s", (order_id,)).fetchone()
        if row is None:
            raise ServiceError(404, "order_not_found")
        quote_id, status, customer_id, version, total, result, created_ms, confirmed_ms = row
        return {"order_id": order_id, "quote_id": quote_id, "status": status, "customer_id": customer_id,
                "version": version, "total": total, "created_ms": created_ms, "confirmed_ms": confirmed_ms,
                "result": result}

    def get_order(self, order_id: str) -> dict:
        with self.pool.connection() as conn:
            return self._order(conn, order_id)

    def _lock_order(self, conn, order_id: str):
        row = conn.execute(f"SELECT status, customer_id, version, cart, result, {NOW_SQL} FROM orders WHERE id = %s FOR UPDATE",
                           (order_id,)).fetchone()
        if row is None:
            raise ServiceError(404, "order_not_found")
        return row

    def confirm(self, order_id: str) -> dict:
        """Payment succeeded: reserved claims become consumed (start of the N-day window)."""
        with self.pool.connection() as conn:
            status, customer_id, version, cart, result, now_ms = self._lock_order(conn, order_id)
            if status == "confirmed":
                return self._order(conn, order_id)
            if status == "cancelled":
                raise ServiceError(409, "order_cancelled")
            rs = self.ruleset(conn, version)
            limited_ids = {r.id for r in rs.rules if r.limit_days}
            limited = sorted(a["rule"] for a in result["trace"]["applied"] if a["rule"] in limited_ids)
            if limited:
                claims = self._lock_claims(conn, customer_id, limited)
                lost = [rid for rid in limited if claims[rid].order_id != order_id]
                if lost:   # hold expired and another order took the offer: price is no longer valid
                    raise ServiceError(409, "offer_claim_lost", f"re-quote; lost {lost}")
                marks = ", ".join(["%s"] * len(limited))
                conn.execute(
                    "UPDATE offer_claims SET status = 'consumed', claimed_ms = %s, hold_expires_ms = NULL"
                    f" WHERE customer_id = %s AND rule_id IN ({marks})", [now_ms, customer_id, *limited])
            conn.execute("UPDATE orders SET status = 'confirmed', confirmed_ms = %s WHERE id = %s", (now_ms, order_id))
            return self._order(conn, order_id)

    def cancel(self, order_id: str) -> dict:
        with self.pool.connection() as conn:
            status, customer_id, *_ = self._lock_order(conn, order_id)
            if status == "confirmed":
                raise ServiceError(409, "order_confirmed", "use returns")
            if status == "pending":
                conn.execute("UPDATE offer_claims SET status = 'free', order_id = NULL, hold_expires_ms = NULL"
                             " WHERE customer_id = %s AND order_id = %s AND status = 'reserved'", (customer_id, order_id))
                conn.execute("UPDATE orders SET status = 'cancelled' WHERE id = %s", (order_id,))
            return self._order(conn, order_id)

    def return_units(self, order_id: str, line_id: str, qty: int) -> dict:
        """Refund = what the customer actually paid for those units, discounts included.
        Units of a line can carry different discounts; we refund the cheapest-net units first."""
        with self.pool.connection() as conn:
            status, _, _, _, result, now_ms = self._lock_order(conn, order_id)
            if status != "confirmed":
                raise ServiceError(409, "order_not_confirmed")
            line = next((ln for ln in result["lines"] if ln["line_id"] == line_id), None)
            if line is None:
                raise ServiceError(404, "line_not_found")
            done = {u for (units,) in conn.execute("SELECT units FROM returns WHERE order_id = %s AND line_id = %s",
                                                   (order_id, line_id)).fetchall() for u in units}
            available = [u for u in line["units"] if u["unit"] not in done]
            if qty > len(available):
                raise ServiceError(409, "nothing_left_to_return", f"{len(available)} unit(s) returnable")
            chosen = sorted(available, key=lambda u: (u["net"], u["unit"]))[:qty]
            refund = sum(u["net"] for u in chosen)
            units = [u["unit"] for u in chosen]
            conn.execute("INSERT INTO returns (order_id, line_id, units, refund, created_ms) VALUES (%s, %s, %s::jsonb, %s, %s)",
                         (order_id, line_id, json.dumps(units), refund, now_ms))
        return {"order_id": order_id, "line_id": line_id, "units": units, "refund": refund}

    # ------------------------------------------------------------------ simulation

    def simulate(self, version: int, days: int) -> dict:
        """What would the last `days` of confirmed orders have cost under `version`?"""
        with self.pool.connection() as conn:
            rs = self.ruleset(conn, version)
            rows = conn.execute(
                f"SELECT id, cart, context, total FROM orders WHERE status = 'confirmed' AND confirmed_ms >= {NOW_SQL} - %s"
                " ORDER BY id", (days * 86_400_000,)).fetchall()
        actual = simulated = cheaper = dearer = 0
        per_rule: dict[str, int] = {}
        changed = []
        for order_id, cart, context, total in rows:
            res = engine.price(rs, _lines(cart), _context(context))
            actual += total
            simulated += res["total"]
            cheaper += res["total"] < total
            dearer += res["total"] > total
            for a in res["trace"]["applied"]:
                per_rule[a["rule"]] = per_rule.get(a["rule"], 0) + a["saving"]
            if res["total"] != total and len(changed) < 20:
                changed.append({"order_id": order_id, "actual": total, "simulated": res["total"]})
        return {"version": version, "days": days, "orders": len(rows), "actual_total": actual,
                "simulated_total": simulated, "delta": simulated - actual, "orders_cheaper": cheaper,
                "orders_dearer": dearer, "saving_by_rule": dict(sorted(per_rule.items(), key=lambda kv: -kv[1])),
                "examples": changed}

# P3: Promotion and pricing engine with best-price stacking

This service prices carts against versioned JSON promotion rules. It finds the lowest valid total with branch-and-bound (not greedy), explains every rule it applied or rejected, replays any old quote exactly, and enforces once-per-30-days offers across replicas.

See **DESIGN.md** for the design: the hard core, components, consistency model, failure modes, and what was left out.

## Run it

```bash
docker compose up --build -d                     # postgres + app1 + app2 + nginx
curl localhost:8080/healthz                      # through the load balancer
```

| Port | What |
|---|---|
| 8080 | nginx, round-robin over both replicas |
| 8001 / 8002 | app1 / app2 directly (the harness uses these to hit both replicas on purpose) |

To reset all data: `docker compose down -v`.

### Try it

```bash
# 1. create a rule set (draft), then publish it
curl -s -XPOST localhost:8080/rulesets -H 'content-type: application/json' -d '{"rules":[
  {"id":"X","type":"buy_x_get_y","buy":{"target":{"skus":["shirt"]},"qty":2},"get":{"target":{"skus":["cap"]},"qty":1}},
  {"id":"Y","type":"percent_off","target":{"skus":["shirt"]},"percent":40}]}'
curl -s -XPOST localhost:8080/rulesets/1/publish

# 2. quote: best price is 3400 (greedy would give 4000); trace says why
curl -s -XPOST localhost:8080/quotes -H 'content-type: application/json' -d '{"customer_id":"c1","lines":[
  {"sku":"shirt","category":"tops","unit_price":2000,"qty":2},{"sku":"cap","category":"acc","unit_price":1000,"qty":1}]}'

# 3. replay a quote under the version it was priced with
curl -s localhost:8080/quotes/<quote_id>/replay
```

### Tests

```bash
docker compose run --rm --no-deps app1 pytest -q                  # 31 unit tests: engine, money, limits
docker compose --profile harness run --rm harness                 # full harness against the running stack
```

The harness only needs Python 3 and the standard library, so it can also run from the host:

```bash
REPLICAS=http://localhost:8001,http://localhost:8002 HOLD_MS=20000 python3 harness/run_all.py
# chaos test (kills app2 with SIGKILL mid-redemption, then restarts it):
KILL_CMD="docker compose kill -s SIGKILL app2" RESTART_CMD="docker compose start app2" \
  REPLICAS=http://localhost:8001,http://localhost:8002 python3 harness/chaos.py
```

## Harness (`harness/`, separate from the app)

| Script | Checks |
|---|---|
| `oracle.py` | Independent brute-force pricer (unit-level, exhaustive) plus the greedy baseline |
| `offline_oracle_check.py` | Engine vs oracle on thousands of random small carts |
| `build_golden.py` → `golden/golden_carts.json` | 40 golden carts: 13 hand-worked (each cross-checked with the oracle) and 27 oracle-generated; greedy is wrong on 15 |
| `check_golden.py` | All 40 against the live service (each priced as a preview on its own draft version) |
| `scenarios.py` | Worked examples end to end: version replay, 333/333/334 spread, 666 partial refund, Nth visit, draft simulation |
| `determinism.py` | Same 30-line cart priced 1,000 times across both replicas → exactly 1 distinct result |
| `race.py` | 200 concurrent redemptions of a once-per-30-days offer by one customer across 2 replicas → exactly 1 succeeds; also covers idempotent re-post, cancel releases the offer, and an abandoned hold expires |
| `publish_midload.py` | New version published mid-load → 0 mixed quotes, 0 old-version quotes after publish; 200 replays match |
| `chaos.py` | SIGKILL a replica during 300 redemptions → 0 leaked claims |
| `load.py` | Open-loop 200 req/s, 30-line carts, 500 rules; p95 measured from the request's due time |
| `datagen.py` | Seeded generators for rules and carts |

`harness/results/local-run.txt` holds the last full run, with all 8 checks passing. Load result there: p50 6.8 ms, p95 17.1 ms, p99 40.7 ms at 200 req/s.

That run was on a 2-vCPU machine that was running both replicas, Postgres and the load generator at the same time.

### What profiling showed (load test)

The first load runs on that machine were erratic: p95 swung between 20 ms and over 500 ms from run to run. Tracing request latency over time showed queues building for a few seconds at a time, not slow pricing. Engine CPU is about 1.4 ms per quote.

The cause was Starlette's 40 worker threads per replica, all competing for the GIL while only 10 database connections existed. The fix was to cap worker threads at the DB pool size (`api.py`, lifespan). After the fix, five back-to-back runs gave p95 between 18 and 28 ms.

Two further gains in production:
- `psycopg[binary]` (C) replaces the pure-Python driver used in the dev sandbox.
- Replicas are stateless, so more cores or replicas scale linearly.

## API

| Method | Path | Notes |
|---|---|---|
| POST | `/rulesets` | `{"rules":[...], "note":""}` → draft version (validated; 400 with reasons) |
| GET | `/rulesets/{v}` | Rules of a version |
| POST | `/rulesets/{v}/publish` | Atomic switch of the live version |
| GET | `/rulesets/active` | Live version |
| POST | `/rulesets/{v}/simulate` | `{"days":7}`: what last week's confirmed orders would have cost under draft `v` |
| POST | `/quotes` | `{customer_id?, branch_id?, lines:[{line_id?, sku, category, unit_price, qty}], ruleset_version?}`. `ruleset_version` gives a preview on a draft, which cannot be redeemed |
| GET | `/quotes/{id}` | Stored quote |
| GET | `/quotes/{id}/replay` | Re-prices under the quote's version and returns `match` (SHA-256 of the canonical result) |
| POST | `/orders` | `{"quote_id"}`. Claims limited offers; re-prices if one was taken; idempotent per quote (201, then 200) |
| POST | `/orders/{id}/confirm` | Claims become consumed (30-day window starts); 409 if the hold expired and was taken |
| POST | `/orders/{id}/cancel` | Releases claims |
| POST | `/orders/{id}/returns` | `{"line_id","qty"}` → refund of what was paid for those units |

All money is integer minor units. Every quote contains `lines[].units[]` (per-unit discount, net, rules) and a trace:

```json
{"applied":[{"rule":"Y","units":["shirt#1","shirt#2"],"saving":1600,"applications":2}],
 "rejected":[{"rule":"X","reason":"worse_total"}],"version":12,
 "search":{"nodes":5,"complete":true,"patterns_truncated":false}}
```

Possible rejection reasons:
- `worse_total`
- `exclusive_with:<rule>`
- `insufficient_items`
- `threshold_not_met:…`
- `condition_not_met:nth_visit_in_month=…`
- `requires_customer`
- `customer_limit:once_per_30_days:redeemed_by:<order>`
- `customer_limit:held_by_pending_order:<order>`

## Rule JSON

Common fields: `id` (unique; also the identity of a customer limit across versions), `type`, `priority` (higher wins ties), `group` (exclusivity), `max_applications`, `conditions: {"nth_visit_in_month": N}`, `limit: {"once_per_customer_days": 30}`.

| type | fields |
|---|---|
| `percent_off` | `target: {skus:[], categories:[]}`, `percent` (≤ 2 decimals, rounded down per unit) |
| `fixed_off` | `target`, `amount` per unit (capped at the unit price) |
| `buy_x_get_y` | `buy: {target, qty}`, `get: {target, qty}`; the cheapest eligible units in each group are free |
| `bundle_price` | `components: [{target, qty}]`, `bundle_price`; saving spread over the component units by price |
| `order_threshold` | `min_subtotal` (after item discounts), `percent` or `amount` |

Tie-break: lowest total first, then the combination that gives the most units to the highest-priority rule, then the lower rule id. This is the lexicographic order over rules sorted by (priority desc, id asc).

## Known limits

- The search budget is 20,000 nodes per cart. About 1% of generated stress carts hit it and return the best answer found so far (still at least as good as greedy, with exact money), flagged `search.complete=false`.
- Combo patterns are capped at 48 per rule.
- Only one order-level promotion applies per cart, and item promotions never stack on the same unit.
- Returns refund the cheapest-net units first and do not claw back broken bundles or buy-X-get-Y deals.
- Replay is exact only within the same `ENGINE_VERSION`; a mismatch returns 409.
- "Nth visit" means exactly visit N in the UTC calendar month, counted from orders confirmed here.
- There is no authentication or publish approval workflow, and only one currency is supported.
- `CLAIM_HOLD_MS` is 20 s in compose so the harness can watch an abandoned claim expire. It should be 15 min in production.

## With another week

1. A tighter, group-aware bound (LP relaxation, or one Lagrangian multiplier per exclusivity group) to remove the budget-hit tail. Also move the search core to a compiled extension.
2. Stackable item promotions and multiple order-level promotions, with a defined application order.
3. Return clawback: re-price the remaining items when a bundle or BOGO is broken.
4. Keep previous engine versions loadable so replays survive algorithm changes.
5. Hypothesis-based property tests, a CI pipeline, auth and audit on publish, and an outbox for redemption events.

## Layout

```
app/promo/   api.py · service.py · engine.py · rules.py · money.py · limits.py
app/tests/   unit tests (pytest)
app/schema.sql
harness/     generators, oracle, golden pack, checks, results/
deploy/nginx.conf · docker-compose.yml · DESIGN.md
```

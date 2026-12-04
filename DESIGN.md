# P3 Promotion and pricing engine: design

## 1. The hard core (named before building)

1. **Best price is a packing problem.** Each unit can be used by one item promotion. There is at most one rule per exclusivity group, and some rules have an application cap. Greedy choices are wrong on adversarial carts. The engine has to be exact on the golden pack and finish inside the latency budget.
2. **Determinism.** The same cart must get the same total and trace on any replica, today and on replay months later. That includes how ties are broken.
3. **Versions.** Publishing must be atomic. No quote may mix two rule sets, and an old quote must replay byte for byte.
4. **Once per customer per 30 days**, enforced when two replicas redeem the same customer in the same second, without leaking a claim when an order is abandoned.
5. **Money.** Integer minor units everywhere. Discounts are spread over lines and units so that every sum is exact, and partial returns refund what was actually paid.

## 2. Components

```
            ┌────────── nginx :8080 (round robin, never retries POST) ──────────┐
            ▼                                                                   ▼
   ┌────────────────── app1 ──────────────────┐                 ┌──── app2 (identical, stateless) ───┐
   │ api.py      HTTP + validation (pydantic)  │                 │                                    │
   │ service.py  use cases, transactions       │                 │                                    │
   │ engine.py   pure pricing: options,        │                 │                                    │
   │             branch-and-bound, trace       │                 │                                    │
   │ rules.py    schema, compile, sku/category │                 │                                    │
   │             index (cache per version)     │                 │                                    │
   │ money.py    exact spread   limits.py claim│                 │                                    │
   └──────────────────────┬────────────────────┘                 └───────────────┬────────────────────┘
                          └──────────────► Postgres 16 ◄─────────────────────────┘
          rulesets (immutable) · active_ruleset (1 row) · quotes · orders · offer_claims · returns
```

`engine.price(ruleset, cart, context)` is a pure function with no I/O, no clock and no randomness. Everything stateful lives in `service.py`, so the risky algorithm can be tested in isolation (with the oracle, determinism tests and property tests) and replayed exactly.

## 3. Pricing algorithm

* **Index.** A compiled rule set maps sku → rules and category → rules. A 30-line cart against 500 rules evaluates about 90 relevant rules, not 500. Compiled versions are cached in memory forever, because versions never change. Pricing never waits on the database.
* **Options.** One application of a rule is a set of units plus a saving. Units within a line are interchangeable, so an option is "k units of line i", not named units. Buy-X-get-Y and bundle options are enumerated as line patterns. This is capped at 48 patterns per rule and 3,000 groups examined, and the trace reports any truncation.
* **Decomposition.** Options that share no line, group or rule are independent, so each connected component is solved separately. Most components have one option and need no search at all. Both the optimum and the tie-break decompose, because components share no constraint.
* **Branch and bound per component.**
  * The incumbent comes from a greedy pass, so the answer is never worse than greedy.
  * The upper bound is the smaller of: (a) for each unit left, the best saving per unit of any option that could still use it; and (b) the same bound with capped rules counted as applications left × best saving.
  * Pass 1, with options ordered by saving per unit, finds the best saving V\*.
  * Pass 2, with options in preference order (priority descending, then rule id ascending), returns the lexicographically first combination worth exactly V\*. This is the tie-break, and it is defined in terms of the rules, not the code path.
* **Order-level thresholds** are measured on the post-item subtotal. A larger item discount can push the cart below a threshold. For each candidate order rule, the item search is re-run with the cap `item_saving ≤ subtotal − threshold`. That search only happens if the cap binds, and only if an optimistic bound says the rule could win.
* **Budget.** The limit is 20,000 search nodes per cart, counted in nodes, not milliseconds. A wall-clock limit would let a busy replica return a different price than an idle one, and would break replay. If the budget runs out, the best answer found so far is returned with `search.complete=false`. That answer is still exact money and never worse than greedy.
* **Measured** (500 rules, 30-line carts, 4 generated catalogues × 300 carts): engine time p50 1.1–2.1 ms and p95 2.3–29 ms. The budget ran out on 13 of 1,200 carts (1.1%). A brute-force oracle (`harness/oracle.py`, written independently, unit-level and exhaustive) agreed with the engine on 20,000 random small carts, of which about 13% are carts where greedy is wrong.

## 4. Data model and consistency

| Table | Purpose | Consistency rule |
|---|---|---|
| `rulesets(version, rules jsonb)` | Every published or draft version | Insert-only, immutable |
| `active_ruleset(id=1, version)` | The live pointer | Publish is one `UPDATE`, so it is atomic for every replica |
| `quotes(id, version, cart, context, result, result_hash)` | Audit and replay | `context` freezes the customer facts used (visit number, unavailable offers), so replay is a pure re-run |
| `orders(id, quote_id UNIQUE, status, result)` | pending → confirmed / cancelled | One order per quote, which gives idempotent re-posts |
| `offer_claims(customer_id, rule_id) PK` | Gate row per limited offer: free / reserved(order, expiry) / consumed(at) | Changed only under `SELECT … FOR UPDATE`, locked in rule-id order |
| `returns(order_id, line_id, units)` | Units already refunded | Order row locked, so each unit is refunded once |

* **Quoting is read-only** for business state. It reads the active version, the DB clock and the visit count in one round trip. It reads claims, prices with no connection held, then inserts the quote.
* **Where the once-per-30-days claim is reserved.** At `POST /orders`, inside the order's transaction:
  1. Lock the gate rows.
  2. Any applied limited offer that another order now holds is marked unavailable, and the cart is re-priced on the same version. The trace explains why, for example `customer_limit:once_per_30_days:redeemed_by:O-…`.
  3. The claim becomes `reserved` with a hold expiry (15 minutes), and is written in the same transaction as the order.
* **Abandoned orders.** A reservation past its expiry is treated as free by every reader. That is lazy expiry: no sweeper job and no API call. Confirming turns it into `consumed`, which starts the 30-day window. Confirming fails with 409 if the hold expired and someone else took the offer. Cancelling frees it immediately.
* **Clocks.** All times come from Postgres `now()`, so replicas never disagree about expiry or month boundaries.

## 5. Failure modes

| Failure | What happens |
|---|---|
| Two replicas redeem the same offer in the same ms | Row lock serialises them. The second re-prices without the offer. Harness: 200 concurrent → exactly 1 granted. A mutation check (lock removed) gave 200 granted, so the test does detect the bug. |
| Replica killed (SIGKILL) mid-redemption | The transaction rolls back, so there is no claim without an order. The client retries the same quote and gets the same order or a new one. Harness: 300 redemptions, 0 leaked claims. |
| Order abandoned after reserving | Hold expires on its own, verified by the harness. |
| Publish during load | Each quote prices against one immutable compiled version picked once. Harness: 0 mixed quotes, 0 quotes on the old version after publish returned, 200/200 replays match. |
| Pathological cart (many overlapping combos) | Node budget. Best-found answer, flagged in the trace, deterministic. |
| Database down | Quotes and orders fail with 5xx. No pricing from a stale or unknown version (correctness is chosen over availability). |
| Engine logic changes | Quotes record `engine` version. Replay refuses a mismatch (409) instead of silently disagreeing. |

## 6. Left out on purpose (and the risk that remains)

* **At most one order-level promotion per cart.** This keeps the total monotonic in the item saving, which makes the threshold search exact. Risk: marketing cannot stack two order-level offers.
* **Item promotions never stack on the same unit.** No "stackable" item rules.
* **Returns refund the cheapest-net units first** and do not claw back a broken bundle or BOGO. Risk: a customer can keep the free item.
* **Old engine code is not kept**, so replay works across rule versions but not across engine releases.
* **Not built:** authentication, a publish approval workflow, multi-currency, and taxes.
* **Nth visit** means exactly visit N in the UTC calendar month, counted from orders confirmed in this system.

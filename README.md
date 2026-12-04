# Promotion and Pricing Engine

A small API for calculating the best price for a shopping cart. Give it a cart and a set of promotion rules, and it finds the lowest valid total, explains which rules it used, and saves the quote so it can be checked later.

The service is designed to return the same answer across replicas and when a quote is replayed. It uses PostgreSQL to store rules, quotes, and orders.

## What it can do

- Compare overlapping promotions and choose the best valid combination instead of applying them greedily.
- Explain applied and rejected promotions in the quote response.
- Publish immutable rule-set versions and replay quotes against the version originally used.
- Enforce limited offers when orders are placed, including once-per-customer time limits.
- Split discounts precisely across units using integer minor currency units.

## Design model

The diagram shows how a request moves through the system. Nginx distributes requests between two identical, stateless app replicas. Both replicas use PostgreSQL for shared state.

![Architecture diagram: client requests flow through Nginx to two app replicas and shared PostgreSQL storage](docs/architecture.svg)

Inside each app, `api.py` handles HTTP requests, `service.py` coordinates workflows and database transactions, and the pricing and rules modules calculate and validate promotions. See [DESIGN.md](DESIGN.md) for the deeper design, consistency guarantees, and trade-offs.

## Run it locally

You need Docker Desktop with Docker Compose enabled. From the project folder, start the services:

```bash
docker compose up --build -d
```

Check that the API is healthy:

```bash
curl http://localhost:18080/healthz
```

A healthy response looks like:

```json
{"ok":true,"replica":"app1"}
```

This project is an API, not a web storefront, and it does not include an interactive `/docs` page. Use `curl` or an API client to send requests.

| Address | What it is |
|---|---|
| `http://localhost:18080` | Nginx load balancer and main API address |
| `http://localhost:18001` | App replica 1 directly |
| `http://localhost:18002` | App replica 2 directly |

These host ports avoid common local port conflicts. If you change the port mappings in `docker-compose.yml`, use those new ports in the commands below.

To stop the services without deleting saved data:

```bash
docker compose down
```

To also delete the database volume and all saved data, run `docker compose down -v`.

## Try a promotion and quote

The following Git Bash commands create a 40% discount for shirts, publish it, and price two shirts at 2000 minor units each.

First, create the rule set:

```bash
curl -sS -X POST http://localhost:18080/rulesets \
  -H 'content-type: application/json' \
  -d '{"rules":[{"id":"shirt-sale","type":"percent_off","target":{"skus":["shirt"]},"percent":40}],"note":"Demo discount"}'
```

The response includes the rule-set version. On a fresh database it will be `1`; publish that version:

```bash
curl -sS -X POST http://localhost:18080/rulesets/1/publish
```

Now request a quote:

```bash
curl -sS -X POST http://localhost:18080/quotes \
  -H 'content-type: application/json' \
  -d '{"customer_id":"customer-1","lines":[{"sku":"shirt","category":"tops","unit_price":2000,"qty":2}]}'
```

The response includes the quote ID, the discount breakdown, and the total. For this example, the subtotal is `4000`, the discount is `1600`, and the final total is `2400`.

Use the returned `quote_id` to replay the quote and check that the result matches:

```bash
curl -sS http://localhost:18080/quotes/<quote_id>/replay
```

The replay response includes `"match": true` when the saved and recalculated results agree.

## Place and confirm an order

Create an order from a quote using its `quote_id`:

```bash
curl -sS -X POST http://localhost:18080/orders \
  -H 'content-type: application/json' \
  -d '{"quote_id":"<quote_id>"}'
```

Orders start as `pending`. Use the returned `order_id` to confirm or cancel the order:

```bash
curl -sS -X POST http://localhost:18080/orders/<order_id>/confirm
```

Confirming consumes any limited-offer claims. Cancelling releases them.

## Run tests

Run the app's unit tests in Docker:

```bash
docker compose run --rm --no-deps app1 pytest -q
```

With the service stack running, run the end-to-end harness:

```bash
docker compose --profile harness run --rm harness
```

The harness includes checks for pricing correctness, deterministic results across replicas, concurrent offer claims, publishing during traffic, replay, and load behavior. Its scripts and sample results are in [`harness/`](harness/).

## Promotion rules

Supported rule types:

| Type | What it does |
|---|---|
| `percent_off` | Takes a percentage off matching items |
| `fixed_off` | Takes a fixed amount off each matching item |
| `buy_x_get_y` | Makes eligible items free when the required items are purchased |
| `bundle_price` | Sets a price for a group of items |
| `order_threshold` | Applies a discount when the post-item-discount subtotal meets a threshold |

Items cannot receive multiple item discounts. At most one order-level promotion applies to a cart. When two valid combinations have the same total, priority and rule ID decide the tie.

## API at a glance

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/healthz` | Check service health |
| `POST` | `/rulesets` | Create a draft rule set |
| `GET` | `/rulesets/{version}` | Read a rule set |
| `GET` | `/rulesets/active` | Find the active version |
| `POST` | `/rulesets/{version}/publish` | Publish a rule set |
| `POST` | `/rulesets/{version}/simulate` | Simulate a draft against recent confirmed orders |
| `POST` | `/quotes` | Price a cart |
| `GET` | `/quotes/{id}` | Read a saved quote |
| `GET` | `/quotes/{id}/replay` | Recalculate a quote and compare the result |
| `POST` | `/orders` | Create an order from a quote |
| `POST` | `/orders/{id}/confirm` | Confirm a pending order |
| `POST` | `/orders/{id}/cancel` | Cancel a pending order |
| `POST` | `/orders/{id}/returns` | Return units and calculate a refund |

## Important limits

- The pricing search has a budget of 20,000 nodes per cart. If it reaches the budget, it returns the best result found and marks `search.complete` as `false`.
- Combination patterns are capped at 48 per rule.
- Returns refund the cheapest-net units first; breaking a bundle or buy-X-get-Y deal does not claw back its discount.
- Replay requires the same engine version. A different engine version returns a conflict rather than silently changing the result.
- Authentication, approval workflows for publishing, taxes, and multiple currencies are not included.
- The Compose setup uses a 20-second hold for limited-offer claims so the harness can test expiry. A production setup should use a longer hold.

## Project layout

```text
app/promo/       API, pricing engine, rules, money, limits, and service logic
app/tests/       Unit tests
app/schema.sql   PostgreSQL schema
harness/         Integration, concurrency, determinism, and load checks
deploy/          Nginx configuration
docs/            Architecture diagram
DESIGN.md        Detailed design notes
```

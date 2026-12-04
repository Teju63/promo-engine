-- Promotion engine schema. Loaded by the postgres container on first start
-- (docker-entrypoint-initdb.d). All times are epoch milliseconds taken from the database clock,
-- so two replicas never disagree about "now".

CREATE TABLE IF NOT EXISTS rulesets (
    version      BIGSERIAL PRIMARY KEY,
    rules        JSONB  NOT NULL,          -- immutable once written
    note         TEXT   NOT NULL DEFAULT '',
    created_ms   BIGINT NOT NULL
);

-- Exactly one row. Publishing = one UPDATE of this row, so it is atomic for every replica.
CREATE TABLE IF NOT EXISTS active_ruleset (
    id           SMALLINT PRIMARY KEY CHECK (id = 1),
    version      BIGINT REFERENCES rulesets(version),
    published_ms BIGINT
);
INSERT INTO active_ruleset (id, version, published_ms) VALUES (1, NULL, NULL) ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS quotes (
    id           TEXT PRIMARY KEY,
    version      BIGINT  NOT NULL REFERENCES rulesets(version),
    preview      BOOLEAN NOT NULL,         -- priced on an explicitly chosen (draft) version
    customer_id  TEXT,
    branch_id    TEXT,
    cart         JSONB  NOT NULL,
    context      JSONB  NOT NULL,          -- customer facts used for pricing, frozen for replay
    result       JSONB  NOT NULL,
    result_hash  TEXT   NOT NULL,          -- sha256 of canonical JSON of result
    total        BIGINT NOT NULL,
    created_ms   BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    id           TEXT PRIMARY KEY,
    quote_id     TEXT   NOT NULL UNIQUE REFERENCES quotes(id),   -- one order per quote: natural idempotency
    customer_id  TEXT,
    branch_id    TEXT,
    version      BIGINT NOT NULL,
    status       TEXT   NOT NULL CHECK (status IN ('pending', 'confirmed', 'cancelled')),
    cart         JSONB  NOT NULL,
    context      JSONB  NOT NULL,
    result       JSONB  NOT NULL,
    total        BIGINT NOT NULL,
    created_ms   BIGINT NOT NULL,
    confirmed_ms BIGINT
);
CREATE INDEX IF NOT EXISTS orders_customer_confirmed ON orders (customer_id, confirmed_ms) WHERE status = 'confirmed';
CREATE INDEX IF NOT EXISTS orders_confirmed ON orders (confirmed_ms) WHERE status = 'confirmed';

-- One gate row per (customer, limited offer). Redemptions lock this row (SELECT ... FOR UPDATE),
-- so two replicas redeeming the same offer for the same customer are serialised here.
--   reserved: held by a pending order until hold_expires_ms (abandoned orders free it lazily)
--   consumed: order confirmed at claimed_ms; blocks the offer for the rule's window
--   free:     nothing held
CREATE TABLE IF NOT EXISTS offer_claims (
    customer_id     TEXT   NOT NULL,
    rule_id         TEXT   NOT NULL,
    status          TEXT   NOT NULL CHECK (status IN ('free', 'reserved', 'consumed')),
    order_id        TEXT,
    claimed_ms      BIGINT,
    hold_expires_ms BIGINT,
    PRIMARY KEY (customer_id, rule_id)
);

CREATE TABLE IF NOT EXISTS returns (
    id          BIGSERIAL PRIMARY KEY,
    order_id    TEXT   NOT NULL REFERENCES orders(id),
    line_id     TEXT   NOT NULL,
    units       JSONB  NOT NULL,
    refund      BIGINT NOT NULL,
    created_ms  BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS returns_order ON returns (order_id);

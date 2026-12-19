-- Rail gateway (MOCK payment network): its own data, in its own schema.
-- In production this is the gateway team's own database; the bank never
-- reads these tables, only the gateway's API.
CREATE SCHEMA IF NOT EXISTS rail_gateway;

CREATE TABLE IF NOT EXISTS rail_gateway.rail_payments (
    payment_ref      TEXT PRIMARY KEY,          -- the bank's idempotency key
    rail             TEXT NOT NULL CHECK (rail IN ('ach', 'rtp', 'fednow')),
    beneficiary_id   TEXT NOT NULL,
    amount_cents     BIGINT NOT NULL CHECK (amount_cents > 0),
    currency         CHAR(3) NOT NULL,
    rail_reference   TEXT NOT NULL UNIQUE,
    outcome          TEXT NOT NULL CHECK (outcome IN ('settled', 'rejected')),
    reason           TEXT NOT NULL DEFAULT '',
    times_received   INTEGER NOT NULL DEFAULT 1,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

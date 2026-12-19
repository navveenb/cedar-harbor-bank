-- Cedar Harbor Bank (educational simulator) - database schema.
--
-- Safe to run more than once. Money is always BIGINT cents, never a float.
-- The ledger is append-only: triggers below reject UPDATE, DELETE and TRUNCATE.

CREATE TABLE IF NOT EXISTS customers (
    id          TEXT PRIMARY KEY,
    full_name   TEXT NOT NULL,
    email       TEXT NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS accounts (
    id              TEXT PRIMARY KEY CHECK (id ~ '^acc_[a-z0-9_]{1,40}$'),
    customer_id     TEXT REFERENCES customers (id),
    name            TEXT NOT NULL,
    kind            TEXT NOT NULL CHECK (kind IN ('customer', 'internal')),
    currency        CHAR(3) NOT NULL DEFAULT 'USD',
    -- Only internal bank accounts (for example the funding account) may go negative.
    allow_negative  BOOLEAN NOT NULL DEFAULT false,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (kind = 'internal' OR customer_id IS NOT NULL),
    CHECK (kind = 'internal' OR NOT allow_negative)
);

-- One row per business event that moves money. Never updated.
CREATE TABLE IF NOT EXISTS ledger_transactions (
    id                      BIGSERIAL PRIMARY KEY,
    kind                    TEXT NOT NULL CHECK (kind IN (
                                'deposit', 'transfer', 'hold', 'hold_capture',
                                'hold_release', 'reversal')),
    description             TEXT NOT NULL DEFAULT '',
    -- The hold being captured or released, or the transaction being reversed.
    related_transaction_id  BIGINT REFERENCES ledger_transactions (id),
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK ((kind IN ('hold_capture', 'hold_release', 'reversal'))
           = (related_transaction_id IS NOT NULL))
);

-- A hold is resolved at most once, and a transaction is reversed at most once.
CREATE UNIQUE INDEX IF NOT EXISTS ledger_transactions_one_resolution
    ON ledger_transactions (related_transaction_id)
    WHERE kind IN ('hold_capture', 'hold_release', 'reversal');

-- Double entry: the entries of one transaction sum to zero in each layer.
-- 'pending' holds authorised money that has not moved yet; 'posted' is final.
CREATE TABLE IF NOT EXISTS ledger_entries (
    id              BIGSERIAL PRIMARY KEY,
    transaction_id  BIGINT NOT NULL REFERENCES ledger_transactions (id),
    account_id      TEXT NOT NULL REFERENCES accounts (id),
    layer           TEXT NOT NULL CHECK (layer IN ('pending', 'posted')),
    amount_cents    BIGINT NOT NULL CHECK (amount_cents <> 0),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ledger_entries_by_transaction
    ON ledger_entries (transaction_id);

-- V3 (Part 15): one index shaped like the history query (app/ledger.py
-- history_query): rows of one account, newest first by time. It serves the
-- first page, every next page and statement periods ("my February
-- transactions") by reading only the rows it returns.
-- scripts/perf_lab.py shows the plans before and after. Cost: every new entry
-- updates this index, and it takes disk and memory.
-- On a large live table, build it with CREATE INDEX CONCURRENTLY instead
-- (that cannot run inside this multi-statement script; see Part 18).
CREATE INDEX IF NOT EXISTS ledger_entries_account_created
    ON ledger_entries (account_id, created_at DESC, id DESC);
-- V2's history index (account_id, id DESC) is now covered by the one above
-- (the balance query also finds an account's rows through it). An index that
-- nothing needs still slows every insert, so it goes.
DROP INDEX IF EXISTS ledger_entries_account_history;

-- Remembers the outcome of each money-moving request, per client and key.
CREATE TABLE IF NOT EXISTS idempotency_keys (
    client_id       TEXT NOT NULL,
    key             TEXT NOT NULL,
    request_hash    TEXT NOT NULL,
    status_code     INTEGER,
    response_body   JSONB,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (client_id, key)
);

-- Immutability: ledger rows can be inserted, never changed or removed.
CREATE OR REPLACE FUNCTION reject_ledger_change() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'ledger rows are immutable: % on % is not allowed; post a reversal instead',
        TG_OP, TG_TABLE_NAME
        USING ERRCODE = 'restrict_violation';
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS ledger_entries_immutable ON ledger_entries;
CREATE TRIGGER ledger_entries_immutable
    BEFORE UPDATE OR DELETE ON ledger_entries
    FOR EACH ROW EXECUTE FUNCTION reject_ledger_change();

DROP TRIGGER IF EXISTS ledger_entries_no_truncate ON ledger_entries;
CREATE TRIGGER ledger_entries_no_truncate
    BEFORE TRUNCATE ON ledger_entries
    FOR EACH STATEMENT EXECUTE FUNCTION reject_ledger_change();

DROP TRIGGER IF EXISTS ledger_transactions_immutable ON ledger_transactions;
CREATE TRIGGER ledger_transactions_immutable
    BEFORE UPDATE OR DELETE ON ledger_transactions
    FOR EACH ROW EXECUTE FUNCTION reject_ledger_change();

DROP TRIGGER IF EXISTS ledger_transactions_no_truncate ON ledger_transactions;
CREATE TRIGGER ledger_transactions_no_truncate
    BEFORE TRUNCATE ON ledger_transactions
    FOR EACH STATEMENT EXECUTE FUNCTION reject_ledger_change();

-- Balance check at commit time: a transaction whose entries do not sum to zero
-- in every layer is rejected, even if application code has a bug.
CREATE OR REPLACE FUNCTION check_transaction_balanced() RETURNS trigger AS $$
DECLARE
    unbalanced_layer TEXT;
BEGIN
    SELECT layer INTO unbalanced_layer
      FROM ledger_entries
     WHERE transaction_id = NEW.transaction_id
     GROUP BY layer
    HAVING SUM(amount_cents) <> 0
     LIMIT 1;
    IF unbalanced_layer IS NOT NULL THEN
        RAISE EXCEPTION 'ledger transaction % is unbalanced in layer %',
            NEW.transaction_id, unbalanced_layer
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS ledger_entries_balanced ON ledger_entries;
CREATE CONSTRAINT TRIGGER ledger_entries_balanced
    AFTER INSERT ON ledger_entries
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION check_transaction_balanced();

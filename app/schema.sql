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
                                'hold_release', 'reversal', 'interest')),  -- V8: interest
    description             TEXT NOT NULL DEFAULT '',
    -- The hold being captured or released, or the transaction being reversed.
    related_transaction_id  BIGINT REFERENCES ledger_transactions (id),
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK ((kind IN ('hold_capture', 'hold_release', 'reversal'))
           = (related_transaction_id IS NOT NULL))
);

-- A hold is resolved at most once, and a transaction is reversed at most once.
-- migration-safety: reviewed (V1: created with the table, before any rows existed)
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

-- migration-safety: reviewed (V1: created with the table, before any rows existed)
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
-- migration-safety: reviewed (V3: simulator tables are small; a live bank uses CONCURRENTLY)
CREATE INDEX IF NOT EXISTS ledger_entries_account_created
    ON ledger_entries (account_id, created_at DESC, id DESC);
-- V2's history index (account_id, id DESC) is now covered by the one above
-- (the balance query also finds an account's rows through it). An index that
-- nothing needs still slows every insert, so it goes.
DROP INDEX IF EXISTS ledger_entries_account_history;

-- V4 (Part 16): payments to payees at other banks, sent over a (mock) rail.
-- The money is held in the ledger (pending layer) until the rail's outcome.
CREATE TABLE IF NOT EXISTS payments (
    id                   BIGSERIAL PRIMARY KEY,
    from_account_id      TEXT NOT NULL REFERENCES accounts (id),
    rail                 TEXT NOT NULL CHECK (rail IN ('ach', 'rtp', 'fednow')),
    beneficiary_id       TEXT NOT NULL,      -- synthetic payee id, never a real account number
    amount_cents         BIGINT NOT NULL CHECK (amount_cents > 0),
    currency             CHAR(3) NOT NULL DEFAULT 'USD',
    description          TEXT NOT NULL DEFAULT '',
    status               TEXT NOT NULL CHECK (status IN ('pending', 'sent', 'settled', 'failed')),
    hold_transaction_id  BIGINT NOT NULL UNIQUE REFERENCES ledger_transactions (id),
    rail_reference       TEXT,
    failure_reason       TEXT,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- V5 (Part 17): the payment saga's log, one line per step or attempt. Append-only.
CREATE TABLE IF NOT EXISTS payment_saga_steps (
    id          BIGSERIAL PRIMARY KEY,
    payment_id  BIGINT NOT NULL REFERENCES payments (id),
    step        TEXT NOT NULL,
    outcome     TEXT NOT NULL,
    detail      TEXT NOT NULL DEFAULT '',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- migration-safety: reviewed (V5: created with its new table)
CREATE INDEX IF NOT EXISTS payment_saga_steps_by_payment ON payment_saga_steps (payment_id, id);

-- Transactional outbox, also used as the work queue (app/outbox.py, ADR 0016).
CREATE TABLE IF NOT EXISTS outbox_events (
    id               BIGSERIAL PRIMARY KEY,
    event_id         UUID NOT NULL UNIQUE DEFAULT gen_random_uuid(),
    topic            TEXT NOT NULL,
    payload          JSONB NOT NULL,
    -- Events from outside carry the sender's id, so a redelivery is dropped.
    dedupe_key       TEXT UNIQUE,
    status           TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'done', 'dead')),
    attempts         INTEGER NOT NULL DEFAULT 0,
    next_attempt_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    locked_by        TEXT,
    locked_until     TIMESTAMPTZ,
    last_error       TEXT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    processed_at     TIMESTAMPTZ
);
-- Workers look only at waiting rows; the partial index stays small as done rows pile up.
-- migration-safety: reviewed (V4: created with its new table)
CREATE INDEX IF NOT EXISTS outbox_events_ready
    ON outbox_events (next_attempt_at, id) WHERE status = 'pending';

-- Idempotent consumers: one row per (consumer, event) that has been handled.
CREATE TABLE IF NOT EXISTS processed_events (
    consumer      TEXT NOT NULL,
    event_id      UUID NOT NULL,
    processed_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (consumer, event_id)
);

-- Events that failed too often: inspect with `python -m app.cli dead-letters`, then replay.
CREATE TABLE IF NOT EXISTS dead_letters (
    id           BIGSERIAL PRIMARY KEY,
    outbox_id    BIGINT NOT NULL REFERENCES outbox_events (id),
    event_id     UUID NOT NULL,
    topic        TEXT NOT NULL,
    payload      JSONB NOT NULL,
    attempts     INTEGER NOT NULL,
    last_error   TEXT,
    failed_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    replayed_at  TIMESTAMPTZ
);

-- The MOCK rail's own records (app/rails.py). In a real bank this is the
-- partner's database, not ours; it lives here only so the simulator can run.
CREATE TABLE IF NOT EXISTS mock_rail_payments (
    payment_ref      TEXT PRIMARY KEY,
    rail             TEXT NOT NULL,
    beneficiary      TEXT NOT NULL,
    amount_cents     BIGINT NOT NULL,
    rail_reference   TEXT NOT NULL,
    outcome          TEXT NOT NULL,
    reason           TEXT NOT NULL DEFAULT '',
    times_received   INTEGER NOT NULL DEFAULT 1,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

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

-- =====================================================================
-- V6 (Parts 19 to 23): AI integration. Everything AI is SIMULATED.
-- =====================================================================

-- Audit rows are append-only, like the ledger.
CREATE OR REPLACE FUNCTION reject_audit_change() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'audit rows are append-only: % on % is not allowed', TG_OP, TG_TABLE_NAME
        USING ERRCODE = 'restrict_violation';
END;
$$ LANGUAGE plpgsql;

-- Part 19: one row per attempt the AI gateway makes. No prompt text, only its hash.
-- Cost in micro-dollars (1,000,000 = $1.00), energy in milliwatt-hours: simulated.
CREATE TABLE IF NOT EXISTS ai_calls (
    id             BIGSERIAL PRIMARY KEY,
    use_case       TEXT NOT NULL,
    task           TEXT NOT NULL,
    model          TEXT NOT NULL,
    provider       TEXT NOT NULL,
    difficulty     TEXT NOT NULL,
    tokens_in      INTEGER NOT NULL,
    tokens_out     INTEGER NOT NULL,
    usd_micros     BIGINT NOT NULL,
    energy_mwh     BIGINT NOT NULL,
    latency_ms     INTEGER NOT NULL,
    outcome        TEXT NOT NULL,
    prompt_sha256  TEXT NOT NULL,
    ref            TEXT NOT NULL DEFAULT '',
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- migration-safety: reviewed (V6: created with its new table)
CREATE INDEX IF NOT EXISTS ai_calls_by_use_case ON ai_calls (use_case, created_at);

-- Part 20: fraud. Batch features (a nightly job in a real bank), with their age.
CREATE TABLE IF NOT EXISTS fraud_account_features (
    account_id         TEXT PRIMARY KEY REFERENCES accounts (id),
    usual_debit_cents  BIGINT,             -- average card debit over 30 days; NULL if none
    account_age_days   INTEGER NOT NULL,
    computed_at        TIMESTAMPTZ NOT NULL
);

-- Every fraud decision, with its reasons in plain words and the model version.
CREATE TABLE IF NOT EXISTS fraud_decisions (
    id             BIGSERIAL PRIMARY KEY,
    subject        TEXT NOT NULL CHECK (subject IN ('card_authorization', 'payment')),
    account_id     TEXT NOT NULL REFERENCES accounts (id),
    amount_cents   BIGINT NOT NULL,
    counterparty   TEXT NOT NULL,
    outcome        TEXT NOT NULL CHECK (outcome IN ('approve', 'review', 'decline')),
    decided_by     TEXT NOT NULL CHECK (decided_by IN ('hard_rule', 'rules_and_model', 'rules_only')),
    score_bp       INTEGER CHECK (score_bp BETWEEN 0 AND 10000),  -- model score x 10,000
    model_version  TEXT,
    reasons        JSONB NOT NULL,
    features       JSONB NOT NULL,
    enforced       BOOLEAN NOT NULL,     -- false in shadow mode: recorded, not acted on
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Card authorisations (debit cards, MOCK card network). An approval is a ledger hold.
CREATE TABLE IF NOT EXISTS card_authorizations (
    id                   BIGSERIAL PRIMARY KEY,
    account_id           TEXT NOT NULL REFERENCES accounts (id),
    merchant_id          TEXT NOT NULL,
    amount_cents         BIGINT NOT NULL CHECK (amount_cents > 0),
    currency             CHAR(3) NOT NULL DEFAULT 'USD',
    channel              TEXT NOT NULL CHECK (channel IN ('chip', 'contactless', 'online')),
    location             TEXT NOT NULL,
    status               TEXT NOT NULL CHECK (status IN ('approved', 'declined')),
    decline_code         TEXT,
    fraud_decision_id    BIGINT REFERENCES fraud_decisions (id),
    hold_transaction_id  BIGINT UNIQUE REFERENCES ledger_transactions (id),
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK ((status = 'approved') = (hold_transaction_id IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS card_authorizations_by_account
    ON card_authorizations (account_id, created_at);

-- Part 21: KYC. A decision is made by a rule or a person, never by a model:
-- the CHECK below holds even if application code has a bug.
CREATE TABLE IF NOT EXISTS kyc_applications (
    id               BIGSERIAL PRIMARY KEY,
    full_name        TEXT NOT NULL,
    date_of_birth    DATE NOT NULL,
    address          TEXT NOT NULL,
    document_sha256  TEXT NOT NULL,       -- the document itself lives in a document store
    mode             TEXT NOT NULL CHECK (mode IN ('off', 'shadow', 'assist')),
    status           TEXT NOT NULL CHECK (status IN (
                         'in_review', 'approved', 'rejected', 'more_info_needed')),
    decided_by       TEXT,
    reasons          JSONB NOT NULL DEFAULT '[]',
    extraction       JSONB,               -- what the model read, with confidence per field
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    decided_at       TIMESTAMPTZ,
    CHECK (status = 'in_review' OR decided_by LIKE 'rule:%' OR decided_by LIKE 'person:%')
);

CREATE TABLE IF NOT EXISTS kyc_reviews (
    id              BIGSERIAL PRIMARY KEY,
    application_id  BIGINT NOT NULL UNIQUE REFERENCES kyc_applications (id),
    reasons         JSONB NOT NULL,
    status          TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed')),
    reviewer        TEXT,
    decision        TEXT,
    note            TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    closed_at       TIMESTAMPTZ
);

-- Part 22: support assistant. The semantic cache holds answers to public FAQ
-- questions only; hand-overs wait here for a person.
CREATE TABLE IF NOT EXISTS support_answer_cache (
    id          BIGSERIAL PRIMARY KEY,
    question    TEXT NOT NULL,
    embedding   JSONB NOT NULL,
    answer      JSONB NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS support_handoffs (
    id           BIGSERIAL PRIMARY KEY,
    customer_id  TEXT,
    question     TEXT NOT NULL,
    reason       TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'waiting' CHECK (status IN ('waiting', 'done')),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Part 23: disputes. Synthetic customer messages, the cases, and the audit trail.
CREATE TABLE IF NOT EXISTS customer_messages (
    id           BIGSERIAL PRIMARY KEY,
    customer_id  TEXT NOT NULL REFERENCES customers (id),
    channel      TEXT NOT NULL,
    body         TEXT NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS dispute_cases (
    id                      BIGSERIAL PRIMARY KEY,
    account_id              TEXT NOT NULL REFERENCES accounts (id),
    authorization_id        BIGINT NOT NULL REFERENCES card_authorizations (id),
    customer_statement      TEXT NOT NULL,
    notice_date             DATE NOT NULL,
    -- Deadlines come from rules (app/dispute_deadlines.py), set once, never by the agent.
    provisional_credit_due  DATE NOT NULL,
    investigation_due       DATE NOT NULL,
    deadline_rule           TEXT NOT NULL,
    status                  TEXT NOT NULL CHECK (status IN (
                                'preparing', 'ready_for_review', 'needs_attention', 'decided')),
    agent_state             JSONB NOT NULL DEFAULT '{}',   -- the agent's memory between steps
    case_file               JSONB,
    decided_by              TEXT CHECK (decided_by IS NULL OR decided_by LIKE 'person:%'),
    decision                TEXT,
    decision_note           TEXT,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE OR REPLACE FUNCTION keep_dispute_deadlines() RETURNS trigger AS $$
BEGIN
    IF (NEW.notice_date, NEW.provisional_credit_due, NEW.investigation_due, NEW.deadline_rule)
       IS DISTINCT FROM
       (OLD.notice_date, OLD.provisional_credit_due, OLD.investigation_due, OLD.deadline_rule) THEN
        RAISE EXCEPTION 'dispute deadlines are set once, by rules'
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS dispute_cases_keep_deadlines ON dispute_cases;
CREATE TRIGGER dispute_cases_keep_deadlines
    BEFORE UPDATE ON dispute_cases
    FOR EACH ROW EXECUTE FUNCTION keep_dispute_deadlines();

CREATE TABLE IF NOT EXISTS dispute_steps (
    id          BIGSERIAL PRIMARY KEY,
    case_id     BIGINT NOT NULL REFERENCES dispute_cases (id),
    step_no     INTEGER NOT NULL,
    actor       TEXT NOT NULL CHECK (actor IN ('agent', 'rules', 'person')),
    action      TEXT NOT NULL,
    detail      JSONB NOT NULL DEFAULT '{}',
    usd_micros  BIGINT NOT NULL DEFAULT 0,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS dispute_steps_by_case ON dispute_steps (case_id, id);

-- Part 23 contrast: compliance case summaries, a fixed workflow.
CREATE TABLE IF NOT EXISTS compliance_summaries (
    id          BIGSERIAL PRIMARY KEY,
    account_id  TEXT NOT NULL REFERENCES accounts (id),
    facts       JSONB NOT NULL,
    summary     JSONB NOT NULL,
    status      TEXT NOT NULL CHECK (status IN ('for_analyst', 'needs_attention')),
    model       TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

DO $$
DECLARE t TEXT;
BEGIN
    FOREACH t IN ARRAY ARRAY['ai_calls', 'fraud_decisions', 'dispute_steps'] LOOP
        EXECUTE format('DROP TRIGGER IF EXISTS %I_append_only ON %I', t, t);
        EXECUTE format('CREATE TRIGGER %I_append_only BEFORE UPDATE OR DELETE ON %I'
                       ' FOR EACH ROW EXECUTE FUNCTION reject_audit_change()', t, t);
    END LOOP;
END $$;

-- =====================================================================
-- V7 (Part 31): the trace travels with the event, so the worker's span joins
-- the API request's trace (W3C traceparent, as a message header would carry it).
-- =====================================================================
ALTER TABLE outbox_events ADD COLUMN IF NOT EXISTS traceparent TEXT;

-- =====================================================================
-- V7 (Part 26): one writer region at a time. Fencing (app/fencing.py).
-- =====================================================================

-- At most one row. No row: a single-region database, writes as before (V1 to
-- V6). With a row: every write must carry this database's epoch and a lease
-- that has not run out, and nothing is written once the database is fenced.
CREATE TABLE IF NOT EXISTS write_fence (
    id                INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    region            TEXT NOT NULL,
    epoch             BIGINT NOT NULL CHECK (epoch > 0),
    accepting_writes  BOOLEAN NOT NULL,
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- The token arrives as two session settings, set by the app's connection pool
-- (app/fencing.py, FencedPool): chb.fence_epoch and chb.lease_until (Unix
-- seconds). The check runs once per statement, in the database, under every
-- write path: a forgotten check in application code cannot skip it.
CREATE OR REPLACE FUNCTION check_write_fence() RETURNS trigger AS $$
DECLARE
    fence        write_fence%ROWTYPE;
    token_epoch  BIGINT;
    token_until  DOUBLE PRECISION;
BEGIN
    SELECT * INTO fence FROM write_fence WHERE id = 1;
    IF NOT FOUND THEN
        RETURN NULL;  -- fencing not switched on: one region
    END IF;
    IF NOT fence.accepting_writes THEN
        RAISE EXCEPTION 'fenced: database % was fenced at epoch %; writes go to the new primary',
            fence.region, fence.epoch USING ERRCODE = 'read_only_sql_transaction';
    END IF;
    token_epoch := NULLIF(current_setting('chb.fence_epoch', true), '')::BIGINT;
    token_until := NULLIF(current_setting('chb.lease_until', true), '')::DOUBLE PRECISION;
    IF token_epoch IS NULL OR token_until IS NULL THEN
        RAISE EXCEPTION 'fenced: this write carries no fencing token'
            USING ERRCODE = 'read_only_sql_transaction';
    END IF;
    IF token_epoch <> fence.epoch THEN
        RAISE EXCEPTION 'fenced: token epoch % does not match database % at epoch %',
            token_epoch, fence.region, fence.epoch USING ERRCODE = 'read_only_sql_transaction';
    END IF;
    IF token_until <= extract(epoch FROM clock_timestamp()) THEN
        RAISE EXCEPTION 'fenced: the lease for epoch % ran out % s ago', token_epoch,
            round((extract(epoch FROM clock_timestamp()) - token_until)::numeric, 2)
            USING ERRCODE = 'read_only_sql_transaction';
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

-- =====================================================================
-- V8 (Parts 28 and 32): daily interest on savings accounts.
-- =====================================================================

-- A new kind of ledger transaction, "interest". New databases get it from the
-- CREATE TABLE above. An existing database still has the old CHECK, so it is
-- replaced the safe way (expand and contract, ADR 0018): add the new
-- constraint NOT VALID (no table scan under a heavy lock), then VALIDATE it
-- (scans without blocking writes). Runs once: skipped when already done.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                    WHERE conname = 'ledger_transactions_kind_check'
                      AND pg_get_constraintdef(oid) LIKE '%interest%') THEN
        ALTER TABLE ledger_transactions DROP CONSTRAINT IF EXISTS ledger_transactions_kind_check;
        ALTER TABLE ledger_transactions ADD CONSTRAINT ledger_transactions_kind_check
            CHECK (kind IN ('deposit', 'transfer', 'hold', 'hold_capture', 'hold_release',
                            'reversal', 'interest')) NOT VALID;
        ALTER TABLE ledger_transactions VALIDATE CONSTRAINT ledger_transactions_kind_check;
    END IF;
END $$;

-- Which accounts earn interest, and at what annual rate (basis points: 425 = 4.25%).
-- Owned by app/interest.py. Rates are illustrative.
CREATE TABLE IF NOT EXISTS savings_accounts (
    account_id       TEXT PRIMARY KEY REFERENCES accounts (id),
    annual_rate_bp   INTEGER NOT NULL CHECK (annual_rate_bp BETWEEN 0 AND 2000),
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- One row per account and day: what was accrued, the fraction of a cent
-- carried to the next day, and the ledger transaction that paid it (NULL when
-- the day's interest was under one cent). The primary key makes the daily job
-- safe to run twice. Append-only, like the ledger.
CREATE TABLE IF NOT EXISTS interest_accruals (
    account_id             TEXT NOT NULL REFERENCES accounts (id),
    accrual_date           DATE NOT NULL,
    balance_cents          BIGINT NOT NULL,
    annual_rate_bp         INTEGER NOT NULL,
    interest_cents         BIGINT NOT NULL CHECK (interest_cents >= 0),
    carry_units            BIGINT NOT NULL CHECK (carry_units >= 0),
    ledger_transaction_id  BIGINT REFERENCES ledger_transactions (id),
    created_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (account_id, accrual_date),
    CHECK ((interest_cents > 0) = (ledger_transaction_id IS NOT NULL))
);
DROP TRIGGER IF EXISTS interest_accruals_append_only ON interest_accruals;
CREATE TRIGGER interest_accruals_append_only BEFORE UPDATE OR DELETE ON interest_accruals
    FOR EACH ROW EXECUTE FUNCTION reject_audit_change();

-- Keep this block last: it puts the write fence on every table above (V7),
-- including the tables V8 added.
DO $$
DECLARE t TEXT;
BEGIN
    FOR t IN SELECT tablename FROM pg_tables
              WHERE schemaname = current_schema() AND tablename <> 'write_fence' LOOP
        EXECUTE format('DROP TRIGGER IF EXISTS %I_write_fence ON %I', t, t);
        EXECUTE format('CREATE TRIGGER %I_write_fence BEFORE INSERT OR UPDATE OR DELETE ON %I'
                       ' FOR EACH STATEMENT EXECUTE FUNCTION check_write_fence()', t, t);
    END LOOP;
END $$;

CREATE SCHEMA ingestion;
CREATE SCHEMA reporting;
CREATE SCHEMA app;

CREATE TABLE ingestion.account (
    account_id text PRIMARY KEY,
    signed_up_at timestamptz NOT NULL,
    received_at timestamptz NOT NULL CHECK (received_at >= signed_up_at)
);

CREATE TABLE ingestion.subscription_term (
    account_id text NOT NULL REFERENCES ingestion.account,
    effective_month date NOT NULL CHECK (extract(day FROM effective_month) = 1),
    plan_name text NOT NULL,
    included_sends bigint NOT NULL CHECK (included_sends >= 0),
    base_cents bigint NOT NULL CHECK (base_cents >= 0),
    excess_unit_cents integer NOT NULL CHECK (excess_unit_cents > 0),
    agreed_at timestamptz NOT NULL,
    received_at timestamptz NOT NULL CHECK (received_at >= agreed_at),
    PRIMARY KEY (account_id, effective_month)
);

CREATE TABLE ingestion.daily_usage (
    account_id text NOT NULL REFERENCES ingestion.account,
    usage_day date NOT NULL,
    environment text NOT NULL CHECK (environment IN ('sandbox', 'production')),
    accepted_sends bigint NOT NULL CHECK (accepted_sends > 0),
    first_send_at timestamptz NOT NULL,
    received_at timestamptz NOT NULL,
    PRIMARY KEY (account_id, usage_day, environment),
    CHECK ((first_send_at AT TIME ZONE 'UTC')::date = usage_day),
    CHECK ((received_at AT TIME ZONE 'UTC')::date > usage_day)
);

CREATE TABLE ingestion.invoice (
    invoice_id text PRIMARY KEY,
    account_id text NOT NULL REFERENCES ingestion.account,
    issued_at timestamptz NOT NULL,
    issue_month date NOT NULL,
    due_on date NOT NULL,
    received_at timestamptz NOT NULL CHECK (received_at >= issued_at),
    UNIQUE (account_id, issue_month),
    CHECK (issue_month = date_trunc('month', issued_at AT TIME ZONE 'UTC')::date),
    CHECK (due_on >= (issued_at AT TIME ZONE 'UTC')::date)
);

CREATE TABLE ingestion.invoice_line (
    invoice_id text NOT NULL REFERENCES ingestion.invoice,
    kind text NOT NULL CHECK (kind IN ('base', 'overage')),
    service_month date NOT NULL CHECK (extract(day FROM service_month) = 1),
    quantity bigint NOT NULL CHECK (quantity > 0),
    unit_cents bigint NOT NULL CHECK (unit_cents >= 0),
    amount_cents bigint GENERATED ALWAYS AS (quantity * unit_cents) STORED,
    received_at timestamptz NOT NULL,
    PRIMARY KEY (invoice_id, kind),
    CHECK (kind <> 'base' OR quantity = 1)
);

CREATE TABLE ingestion.payment_attempt (
    attempt_id text PRIMARY KEY,
    invoice_id text NOT NULL REFERENCES ingestion.invoice,
    outcome_at timestamptz NOT NULL,
    outcome text NOT NULL CHECK (outcome IN ('failed', 'succeeded')),
    decline_reason text,
    attempted_cents bigint NOT NULL CHECK (attempted_cents > 0),
    received_at timestamptz NOT NULL CHECK (received_at >= outcome_at),
    CHECK ((outcome = 'failed') = (decline_reason IS NOT NULL))
);

CREATE UNIQUE INDEX one_collection_per_invoice
    ON ingestion.payment_attempt (invoice_id) WHERE outcome = 'succeeded';
CREATE INDEX attempt_history ON ingestion.payment_attempt (invoice_id, outcome_at);

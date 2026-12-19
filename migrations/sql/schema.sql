CREATE SCHEMA ingestion;
CREATE SCHEMA reporting;
CREATE SCHEMA app;
SET LOCAL search_path = ingestion, pg_catalog;

CREATE DOMAIN usd AS numeric(16,2);
CREATE DOMAIN month_start AS date CHECK (extract(day FROM VALUE)=1);
CREATE DOMAIN territory AS text CHECK (VALUE IN ('East','Central','West','National'));
CREATE DOMAIN team AS text CHECK (VALUE IN ('Engineering','Sales','Marketing','Delivery','Procurement','Finance'));
CREATE DOMAIN cost_type AS text CHECK (VALUE IN ('Hosting','Consulting','Marketing','Software'));

CREATE TABLE employees (
 employee_id int PRIMARY KEY, display_name text NOT NULL, department team NOT NULL,
 job_title text NOT NULL, region territory NOT NULL, manager_id int REFERENCES employees,
 hired_on date NOT NULL, departed_on date CHECK(departed_on>=hired_on)
);
CREATE TABLE customers (
 customer_id int PRIMARY KEY, legal_name text UNIQUE NOT NULL, parent_id int REFERENCES customers,
 industry text NOT NULL, segment text NOT NULL, state char(2) NOT NULL, sales_region territory NOT NULL,
 owner_id int NOT NULL REFERENCES employees, created_on date NOT NULL
);
CREATE TABLE products (
 product_id int PRIMARY KEY, sku text UNIQUE NOT NULL, name text NOT NULL, family text NOT NULL,
 billing_unit text NOT NULL CHECK(billing_unit IN ('workspace_month','project')),
 list_price usd NOT NULL CHECK(list_price>0), launched_on date NOT NULL, retired_on date CHECK(retired_on>launched_on)
);
CREATE TABLE opportunities (
 opportunity_id int PRIMARY KEY, customer_id int NOT NULL REFERENCES customers, name text NOT NULL,
 deal_type text NOT NULL CHECK(deal_type IN ('new','expansion','renewal')),
 lead_source text NOT NULL, campaign text, opened_at timestamptz NOT NULL, competitor text, loss_reason text
);
CREATE TABLE opportunity_history (
 event_id bigint PRIMARY KEY, opportunity_id int NOT NULL REFERENCES opportunities,
 changed_at timestamptz NOT NULL, owner_id int NOT NULL REFERENCES employees, region territory NOT NULL,
 stage text NOT NULL CHECK(stage IN ('qualified','proposal','negotiation','won','lost')),
 expected_close date NOT NULL, estimated_value usd NOT NULL CHECK(estimated_value>=0),
 probability_pct int NOT NULL CHECK(probability_pct BETWEEN 0 AND 100), change_reason text,
 CHECK(stage!='won' OR probability_pct=100), CHECK(stage!='lost' OR probability_pct=0)
);
CREATE INDEX deal_as_of ON opportunity_history(opportunity_id,changed_at DESC,event_id DESC);
CREATE UNIQUE INDEX terminal_event ON opportunity_history(opportunity_id) WHERE stage IN ('won','lost');
CREATE TABLE contracts (
 contract_id int PRIMARY KEY, contract_number text NOT NULL UNIQUE, opportunity_id int UNIQUE NOT NULL REFERENCES opportunities,
 signed_on date NOT NULL, starts_on date NOT NULL, ends_before date NOT NULL, prior_contract_id int REFERENCES contracts,
 notice_days int NOT NULL CHECK(notice_days>=0), auto_renew boolean NOT NULL,
 payment_terms_days int NOT NULL CHECK(payment_terms_days>=0), CHECK(signed_on<=starts_on AND starts_on<ends_before)
);
CREATE TABLE contract_lines (
 line_id int PRIMARY KEY, contract_id int NOT NULL REFERENCES contracts, product_id int NOT NULL REFERENCES products,
 units int NOT NULL CHECK(units>0), term_months int NOT NULL CHECK(term_months>0),
 list_unit_price usd NOT NULL CHECK(list_unit_price>0), agreed_unit_price usd NOT NULL CHECK(agreed_unit_price>=0),
 discount_reason text, accepted_on date
);
CREATE TABLE revenue_entries (
 entry_id bigint PRIMARY KEY, line_id int NOT NULL REFERENCES contract_lines,
 service_month month_start NOT NULL, accounting_month month_start NOT NULL, posted_at timestamptz NOT NULL,
 amount usd NOT NULL CHECK(amount<>0), correction_of bigint REFERENCES revenue_entries, memo text NOT NULL,
 CHECK(amount>0 OR correction_of IS NOT NULL)
);
CREATE INDEX earned ON revenue_entries(accounting_month,line_id);
CREATE TABLE vendors (
 vendor_id int PRIMARY KEY, legal_name text UNIQUE NOT NULL, category cost_type NOT NULL,
 owner_id int NOT NULL REFERENCES employees, payment_terms_days int NOT NULL CHECK(payment_terms_days>=0),
 approved_on date NOT NULL, inactive_on date CHECK(inactive_on>approved_on)
);
CREATE TABLE vendor_invoices (
 invoice_id bigint PRIMARY KEY, vendor_id int NOT NULL REFERENCES vendors, invoice_number text NOT NULL,
 issued_on date NOT NULL, received_at timestamptz NOT NULL, due_on date NOT NULL CHECK(due_on>=issued_on),
 total usd NOT NULL CHECK(total<>0), review_status text NOT NULL CHECK(review_status IN ('pending','held','validated','void')),
 requested_by int NOT NULL REFERENCES employees, approved_by int REFERENCES employees,
 approver_role_at_decision text, decided_at timestamptz CHECK(decided_at>=received_at), hold_reason text,
 credit_for bigint REFERENCES vendor_invoices, UNIQUE(vendor_id,invoice_number),
 CHECK((total<0)=(credit_for IS NOT NULL)), CHECK(review_status!='held' OR hold_reason IS NOT NULL),
 CHECK((approved_by IS NULL)=(approver_role_at_decision IS NULL)),
 CHECK(review_status!='validated' OR (approved_by IS NOT NULL AND decided_at IS NOT NULL))
);
CREATE TABLE expense_entries (
 expense_id bigint PRIMARY KEY, invoice_id bigint NOT NULL REFERENCES vendor_invoices,
 source_line_no int NOT NULL CHECK(source_line_no>0), department team NOT NULL, product_id int REFERENCES products,
 category cost_type NOT NULL, description text NOT NULL, quantity numeric(14,3), unit text,
 unit_price numeric(14,4), amount usd NOT NULL CHECK(amount<>0),
 allocation_basis text NOT NULL CHECK(allocation_basis IN ('direct','metered','shared','percentage')),
 service_month month_start NOT NULL, accounting_month month_start NOT NULL, posted_at timestamptz NOT NULL,
 CHECK((quantity IS NULL)=(unit_price IS NULL) AND (quantity IS NULL)=(unit IS NULL)),
 CHECK(quantity IS NULL OR amount=round(quantity*unit_price,2)),
 CHECK(allocation_basis!='metered' OR quantity IS NOT NULL),
 CHECK(allocation_basis!='percentage' OR quantity IS NULL)
);
CREATE INDEX spending ON expense_entries(accounting_month,department,category);
CREATE INDEX bill_details ON expense_entries(invoice_id);
CREATE TABLE financial_plans (
 plan_id int PRIMARY KEY, month month_start NOT NULL, kind text NOT NULL CHECK(kind IN ('bookings','revenue','budget')),
 region territory, product_id int REFERENCES products, department team, category cost_type, amount usd NOT NULL CHECK(amount>=0),
 version int NOT NULL CHECK(version>0), approved_at timestamptz NOT NULL, approved_by int NOT NULL REFERENCES employees,
 revision_reason text,
 CHECK(CASE WHEN kind='budget' THEN region IS NULL AND product_id IS NULL AND department IS NOT NULL AND category IS NOT NULL
 ELSE region IS NOT NULL AND product_id IS NOT NULL AND department IS NULL AND category IS NULL END),
 UNIQUE NULLS NOT DISTINCT(month,kind,region,product_id,department,category,version)
);
CREATE TABLE app.dataset (
 singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton), profile text NOT NULL, seed int NOT NULL,
 version text NOT NULL, cutoff timestamptz NOT NULL, last_month month_start NOT NULL, counts jsonb NOT NULL
);
RESET search_path;

CREATE TABLE app.investigation (
    id uuid PRIMARY KEY,
    thread_id uuid NOT NULL,
    issuer text NOT NULL,
    subject text NOT NULL,
    department text NOT NULL,
    required_reports text[] NOT NULL,
    request_key text NOT NULL,
    question text NOT NULL,
    parent_id uuid REFERENCES app.investigation(id),
    state text NOT NULL DEFAULT 'queued'
        CHECK (state IN ('queued','running','awaiting_clarification','succeeded','failed','expired','cancelled')),
    created_at timestamptz NOT NULL DEFAULT now(),
    available_at timestamptz NOT NULL DEFAULT now(),
    deadline timestamptz NOT NULL DEFAULT now() + interval '30 minutes',
    lease_until timestamptz,
    lease_id uuid,
    attempts integer NOT NULL DEFAULT 0,
    checkpoint jsonb,
    clarifications jsonb NOT NULL DEFAULT '[]',
    event_number integer NOT NULL DEFAULT 0,
    traceparent text,
    refresh_cutoff timestamptz,
    answer jsonb,
    access_scope text,
    UNIQUE (issuer, subject, request_key)
);

CREATE INDEX investigation_queue
    ON app.investigation(created_at) WHERE state IN ('queued','running');

CREATE INDEX investigation_recent
    ON app.investigation(issuer, subject, created_at);

CREATE INDEX investigation_thread
    ON app.investigation(issuer, subject, thread_id, created_at);

CREATE INDEX investigation_deadline
    ON app.investigation(deadline) WHERE state IN ('queued','running','awaiting_clarification');

CREATE TABLE app.investigation_event (
    investigation_id uuid REFERENCES app.investigation ON DELETE CASCADE,
    number integer NOT NULL,
    stage text NOT NULL,
    PRIMARY KEY (investigation_id, number)
);

CREATE TABLE app.provider_budget (
    minute timestamptz PRIMARY KEY,
    requests integer NOT NULL,
    tokens integer NOT NULL
);

CREATE TABLE app.investigation_audit (
    investigation_id uuid NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT now(),
    department text NOT NULL,
    outcome text NOT NULL,
    evidence_ids jsonb,
    catalog_revision text
);

CREATE FUNCTION app.record_job_state() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' OR NEW.state IS DISTINCT FROM OLD.state THEN
        UPDATE app.investigation SET event_number = event_number + 1 WHERE id = NEW.id
            RETURNING event_number INTO NEW.event_number;
        INSERT INTO app.investigation_event VALUES (NEW.id, NEW.event_number, NEW.state);
    END IF;
    RETURN NULL;
END $$;

CREATE TRIGGER record_job_state AFTER INSERT OR UPDATE OF state ON app.investigation
    FOR EACH ROW EXECUTE FUNCTION app.record_job_state();

CREATE TABLE reporting.cache_revision (
    namespace uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    revision bigint NOT NULL DEFAULT 1
);

INSERT INTO reporting.cache_revision DEFAULT VALUES;

CREATE FUNCTION reporting.advance_cache_revision() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
    UPDATE reporting.cache_revision SET revision = revision + 1;
    RETURN NULL;
END $$;

CREATE TABLE app.analytics_identity (
  issuer text NOT NULL, subject text NOT NULL,
  employee_id int NOT NULL REFERENCES ingestion.employees,
  audience text NOT NULL CHECK(audience IN ('finance','department','sales','regional','procurement')),
  region ingestion.territory,
  PRIMARY KEY(issuer,subject),
  CHECK ((audience='regional')=(region IS NOT NULL))
);

CREATE TABLE app.report_access (
  request_id uuid PRIMARY KEY, logged_at timestamptz NOT NULL DEFAULT now(),
  issuer text, subject text, report_id text NOT NULL, status int NOT NULL
);

CREATE TRIGGER advance_cache_revision AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE
ON app.analytics_identity FOR EACH STATEMENT EXECUTE FUNCTION reporting.advance_cache_revision();

CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public;

CREATE TABLE reporting.evidence (
  evidence_id text PRIMARY KEY,
  content text NOT NULL,
  catalog_revision text NOT NULL,
  document_hash text NOT NULL,
  page int NOT NULL CHECK (page > 0),
  effective_on date NOT NULL,
  embedding public.vector(384) NOT NULL,
  terms tsvector GENERATED ALWAYS AS (to_tsvector('pg_catalog.english', content)) STORED,
  readers text[] NOT NULL DEFAULT '{}'
);

CREATE INDEX evidence_terms ON reporting.evidence USING gin (terms);

CREATE TABLE app.provider_attempt (
    investigation_id uuid REFERENCES app.investigation(id) ON DELETE CASCADE,
    number int CHECK (number BETWEEN 1 AND 3),
    reserved_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    input_tokens int CHECK (input_tokens >= 0),
    output_tokens int CHECK (output_tokens >= 0),
    PRIMARY KEY (investigation_id, number)
);

CREATE TRIGGER advance_cache_revision AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE
ON ingestion.employees FOR EACH STATEMENT EXECUTE FUNCTION reporting.advance_cache_revision();

CREATE TRIGGER advance_cache_revision AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE
ON ingestion.customers FOR EACH STATEMENT EXECUTE FUNCTION reporting.advance_cache_revision();

CREATE TRIGGER advance_cache_revision AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE
ON ingestion.products FOR EACH STATEMENT EXECUTE FUNCTION reporting.advance_cache_revision();

CREATE TRIGGER advance_cache_revision AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE
ON ingestion.opportunities FOR EACH STATEMENT EXECUTE FUNCTION reporting.advance_cache_revision();

CREATE TRIGGER advance_cache_revision AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE
ON ingestion.opportunity_history FOR EACH STATEMENT EXECUTE FUNCTION reporting.advance_cache_revision();

CREATE TRIGGER advance_cache_revision AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE
ON ingestion.contracts FOR EACH STATEMENT EXECUTE FUNCTION reporting.advance_cache_revision();

CREATE TRIGGER advance_cache_revision AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE
ON ingestion.contract_lines FOR EACH STATEMENT EXECUTE FUNCTION reporting.advance_cache_revision();

CREATE TRIGGER advance_cache_revision AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE
ON ingestion.revenue_entries FOR EACH STATEMENT EXECUTE FUNCTION reporting.advance_cache_revision();

CREATE TRIGGER advance_cache_revision AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE
ON ingestion.vendors FOR EACH STATEMENT EXECUTE FUNCTION reporting.advance_cache_revision();

CREATE TRIGGER advance_cache_revision AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE
ON ingestion.vendor_invoices FOR EACH STATEMENT EXECUTE FUNCTION reporting.advance_cache_revision();

CREATE TRIGGER advance_cache_revision AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE
ON ingestion.expense_entries FOR EACH STATEMENT EXECUTE FUNCTION reporting.advance_cache_revision();

CREATE TRIGGER advance_cache_revision AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE
ON ingestion.financial_plans FOR EACH STATEMENT EXECUTE FUNCTION reporting.advance_cache_revision();

CREATE ROLE fin_report_owner NOLOGIN;
CREATE ROLE fin_report_api NOLOGIN;
CREATE ROLE fin_audit_writer NOLOGIN;

CREATE TABLE app.employee (
    issuer text NOT NULL,
    subject text NOT NULL,
    team text NOT NULL CHECK (team IN ('product', 'finance', 'payments')),
    PRIMARY KEY (issuer, subject)
);
CREATE TABLE app.assignment (
    issuer text NOT NULL,
    subject text NOT NULL,
    account_id text NOT NULL REFERENCES ingestion.account,
    PRIMARY KEY (issuer, subject, account_id),
    FOREIGN KEY (issuer, subject) REFERENCES app.employee ON DELETE CASCADE
);
CREATE TABLE app.report_access (
    request_id uuid PRIMARY KEY,
    logged_at timestamptz NOT NULL DEFAULT now(),
    issuer text, subject text, report_id text NOT NULL, status integer NOT NULL
);
GRANT USAGE ON SCHEMA app TO fin_audit_writer, fin_report_owner;
GRANT INSERT ON app.report_access TO fin_audit_writer;
GRANT SELECT ON app.employee, app.assignment TO fin_report_owner;
GRANT USAGE ON SCHEMA ingestion TO fin_report_owner;
GRANT SELECT ON ingestion.invoice, ingestion.invoice_line, ingestion.payment_attempt,
    ingestion.daily_usage, ingestion.subscription_term TO fin_report_owner;
GRANT USAGE ON SCHEMA reporting TO fin_report_api, fin_report_owner;

CREATE FUNCTION reporting.employee_team() RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    SELECT team FROM app.employee
    WHERE issuer = current_setting('fin.issuer', true)
      AND subject = current_setting('fin.subject', true)
$$;
CREATE FUNCTION reporting.assigned(target text) RETURNS boolean
LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
    SELECT EXISTS (SELECT FROM app.assignment WHERE account_id = target
        AND issuer = current_setting('fin.issuer', true)
        AND subject = current_setting('fin.subject', true))
$$;
ALTER FUNCTION reporting.employee_team() OWNER TO fin_report_owner;
ALTER FUNCTION reporting.assigned(text) OWNER TO fin_report_owner;
REVOKE ALL ON FUNCTION reporting.employee_team(), reporting.assigned(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION reporting.employee_team() TO fin_report_api;
ALTER TABLE ingestion.invoice ENABLE ROW LEVEL SECURITY;
CREATE POLICY report_scope ON ingestion.invoice FOR SELECT TO fin_report_owner
    USING (reporting.assigned(account_id));
ALTER TABLE ingestion.invoice_line ENABLE ROW LEVEL SECURITY;
CREATE POLICY report_scope ON ingestion.invoice_line FOR SELECT TO fin_report_owner
    USING (EXISTS (SELECT FROM ingestion.invoice i WHERE i.invoice_id = invoice_line.invoice_id));
ALTER TABLE ingestion.payment_attempt ENABLE ROW LEVEL SECURITY;
CREATE POLICY report_scope ON ingestion.payment_attempt FOR SELECT TO fin_report_owner
    USING (EXISTS (SELECT FROM ingestion.invoice i WHERE i.invoice_id = payment_attempt.invoice_id));
ALTER TABLE ingestion.daily_usage ENABLE ROW LEVEL SECURITY;
CREATE POLICY report_scope ON ingestion.daily_usage FOR SELECT TO fin_report_owner
    USING (reporting.employee_team() = 'product' OR reporting.assigned(account_id));
ALTER TABLE ingestion.subscription_term ENABLE ROW LEVEL SECURITY;
CREATE POLICY report_scope ON ingestion.subscription_term FOR SELECT TO fin_report_owner
    USING (reporting.employee_team() = 'product' OR reporting.assigned(account_id));

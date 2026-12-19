DO $$ BEGIN
    CREATE ROLE fin_report_api NOLOGIN;
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

GRANT USAGE ON SCHEMA reporting TO fin_report_api;

DO $$ BEGIN
    CREATE ROLE fin_job_store NOLOGIN;
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

GRANT USAGE ON SCHEMA app TO fin_job_store;

GRANT SELECT, INSERT, UPDATE ON app.investigation TO fin_job_store;

GRANT SELECT, INSERT ON app.investigation_event TO fin_job_store;

GRANT SELECT, INSERT, UPDATE, DELETE ON app.provider_budget TO fin_job_store;

GRANT INSERT ON app.investigation_audit TO fin_job_store;

GRANT SELECT ON reporting.cache_revision TO fin_report_api;

REVOKE ALL ON FUNCTION reporting.advance_cache_revision() FROM PUBLIC;

DO $$ BEGIN
  CREATE ROLE fin_analytics_owner NOLOGIN;
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

DO $$ BEGIN
  CREATE ROLE fin_audit_writer NOLOGIN;
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

GRANT USAGE ON SCHEMA ingestion, app, reporting TO fin_analytics_owner;

GRANT USAGE ON SCHEMA app TO fin_audit_writer;

GRANT INSERT ON app.report_access TO fin_audit_writer;

GRANT SELECT ON app.analytics_identity,app.dataset TO fin_analytics_owner;

CREATE POLICY employee_directory ON ingestion.employees FOR SELECT TO fin_analytics_owner USING(true);

CREATE POLICY product_catalog ON ingestion.products FOR SELECT TO fin_analytics_owner USING(true);

CREATE POLICY vendor_scope ON ingestion.vendors FOR SELECT TO fin_analytics_owner USING (
  EXISTS (SELECT 1 FROM reporting.current_scope() s
          WHERE s.audience IN ('finance','department') OR (s.audience='procurement' AND s.employee_id=owner_id))
);

CREATE POLICY spend_scope ON ingestion.expense_entries FOR SELECT TO fin_analytics_owner USING (
  EXISTS (SELECT 1 FROM reporting.current_scope() s WHERE s.audience IN ('finance','procurement')
          OR (s.audience='department' AND s.department=expense_entries.department))
);

CREATE POLICY bill_scope ON ingestion.vendor_invoices FOR SELECT TO fin_analytics_owner USING (
  EXISTS (SELECT 1 FROM ingestion.vendors v WHERE v.vendor_id=vendor_invoices.vendor_id)
);

CREATE POLICY customer_scope ON ingestion.customers FOR SELECT TO fin_analytics_owner USING (
  EXISTS (SELECT 1 FROM reporting.current_scope() s WHERE s.audience='finance'
          OR (s.audience='sales' AND s.employee_id=owner_id)
          OR (s.audience='regional' AND s.region=sales_region))
);

CREATE POLICY opportunity_scope ON ingestion.opportunities FOR SELECT TO fin_analytics_owner USING (
  EXISTS (SELECT 1 FROM ingestion.customers c WHERE c.customer_id=opportunities.customer_id)
);

CREATE POLICY contract_scope ON ingestion.contracts FOR SELECT TO fin_analytics_owner USING (
  EXISTS (SELECT 1 FROM ingestion.opportunities o WHERE o.opportunity_id=contracts.opportunity_id)
);

CREATE POLICY line_scope ON ingestion.contract_lines FOR SELECT TO fin_analytics_owner USING (
  EXISTS (SELECT 1 FROM ingestion.contracts c WHERE c.contract_id=contract_lines.contract_id)
);

CREATE POLICY revenue_scope ON ingestion.revenue_entries FOR SELECT TO fin_analytics_owner USING (
  EXISTS (SELECT 1 FROM ingestion.contract_lines l WHERE l.line_id=revenue_entries.line_id)
);

CREATE POLICY budget_scope ON ingestion.financial_plans FOR SELECT TO fin_analytics_owner USING (
  kind='budget' AND EXISTS (
    SELECT 1 FROM reporting.current_scope() s
    WHERE s.audience='finance' OR (s.audience='department' AND s.department=financial_plans.department)
  )
);

GRANT SELECT ON ingestion.employees,ingestion.products,ingestion.vendors,ingestion.expense_entries,
  ingestion.vendor_invoices,ingestion.customers,ingestion.opportunities,ingestion.contracts,
  ingestion.contract_lines,ingestion.revenue_entries,ingestion.financial_plans TO fin_analytics_owner;

ALTER FUNCTION reporting.current_scope() OWNER TO fin_analytics_owner;

ALTER FUNCTION reporting.dataset_window() OWNER TO fin_analytics_owner;

ALTER FUNCTION reporting.amounts(text,date,date,timestamptz) OWNER TO fin_analytics_owner;

ALTER FUNCTION reporting.access_version() OWNER TO fin_analytics_owner;

REVOKE ALL ON FUNCTION reporting.current_scope(),reporting.dataset_window(),
  reporting.amounts(text,date,date,timestamptz) FROM PUBLIC;

GRANT EXECUTE ON FUNCTION reporting.current_scope(),reporting.dataset_window(),
  reporting.amounts(text,date,date,timestamptz) TO fin_report_api;

REVOKE ALL ON FUNCTION reporting.access_version() FROM PUBLIC;

GRANT EXECUTE ON FUNCTION reporting.access_version() TO fin_report_api;

GRANT SELECT ON ingestion.opportunity_history TO fin_analytics_owner;

CREATE POLICY history_scope ON ingestion.opportunity_history FOR SELECT TO fin_analytics_owner
USING (EXISTS (
  SELECT FROM ingestion.opportunities o WHERE o.opportunity_id = opportunity_history.opportunity_id
));

CREATE POLICY target_scope ON ingestion.financial_plans FOR SELECT TO fin_analytics_owner
USING (kind IN ('bookings', 'revenue') AND EXISTS (
  SELECT FROM reporting.current_scope() s
  WHERE s.audience = 'finance' OR (s.audience = 'regional' AND s.region = financial_plans.region)
));

ALTER FUNCTION reporting.entity_names(text, text) OWNER TO fin_analytics_owner;

ALTER FUNCTION reporting.investigation_facts(text, date, date, timestamptz) OWNER TO fin_analytics_owner;

REVOKE ALL ON FUNCTION reporting.entity_names(text, text),
  reporting.investigation_facts(text, date, date, timestamptz) FROM PUBLIC;

GRANT EXECUTE ON FUNCTION reporting.entity_names(text, text),
  reporting.investigation_facts(text, date, date, timestamptz) TO fin_report_api;

ALTER TABLE reporting.evidence ENABLE ROW LEVEL SECURITY;

GRANT SELECT ON reporting.evidence TO fin_report_api;

ALTER FUNCTION reporting.invoice_approval(text, text) OWNER TO fin_analytics_owner;

REVOKE ALL ON FUNCTION reporting.invoice_approval(text, text) FROM PUBLIC;

GRANT EXECUTE ON FUNCTION reporting.invoice_approval(text, text) TO fin_report_api;

GRANT SELECT, INSERT, UPDATE ON app.provider_attempt TO fin_job_store;

GRANT SELECT ON reporting.evidence TO fin_analytics_owner;

CREATE POLICY evidence_read ON reporting.evidence
FOR SELECT TO fin_report_api, fin_analytics_owner
USING (EXISTS (
    SELECT FROM reporting.current_scope() s
    WHERE readers && ARRAY[
        'company', 'audience:' || s.audience, 'department:' || s.department
    ]
));

ALTER TABLE ingestion.employees ENABLE ROW LEVEL SECURITY;

ALTER TABLE ingestion.customers ENABLE ROW LEVEL SECURITY;

ALTER TABLE ingestion.products ENABLE ROW LEVEL SECURITY;

ALTER TABLE ingestion.opportunities ENABLE ROW LEVEL SECURITY;

ALTER TABLE ingestion.opportunity_history ENABLE ROW LEVEL SECURITY;

ALTER TABLE ingestion.contracts ENABLE ROW LEVEL SECURITY;

ALTER TABLE ingestion.contract_lines ENABLE ROW LEVEL SECURITY;

ALTER TABLE ingestion.revenue_entries ENABLE ROW LEVEL SECURITY;

ALTER TABLE ingestion.vendors ENABLE ROW LEVEL SECURITY;

ALTER TABLE ingestion.vendor_invoices ENABLE ROW LEVEL SECURITY;

ALTER TABLE ingestion.expense_entries ENABLE ROW LEVEL SECURITY;

ALTER TABLE ingestion.financial_plans ENABLE ROW LEVEL SECURITY;

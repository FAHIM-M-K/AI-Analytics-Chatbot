CREATE FUNCTION reporting.current_scope()
RETURNS TABLE(employee_id int, audience text, department text, region text, scope_key text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
  SELECT i.employee_id,i.audience,e.department::text,i.region::text,
    md5(jsonb_build_array(i.employee_id,i.audience,e.department,i.region)::text)
  FROM app.analytics_identity i JOIN ingestion.employees e USING(employee_id)
  WHERE i.issuer=current_setting('fin.issuer',true)
    AND i.subject=current_setting('fin.subject',true)
    AND e.hired_on<=current_date AND (e.departed_on IS NULL OR e.departed_on>current_date)
$$;

CREATE FUNCTION reporting.dataset_window()
RETURNS TABLE(cutoff timestamptz,last_month date,first_month date)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
  SELECT d.cutoff,d.last_month::date,
    CASE WHEN d.profile='fixture' THEN date '2026-10-01' ELSE date '2025-01-01' END
  FROM app.dataset d WHERE EXISTS(SELECT 1 FROM reporting.current_scope())
$$;

CREATE FUNCTION reporting.amounts(metric text, start_on date, end_before date, known_at timestamptz)
RETURNS TABLE(month date, department text, vendor text, product text, customer text, category text, amount numeric)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
  SELECT e.accounting_month::date,e.department::text,v.legal_name,p.name,NULL::text,e.category::text,
    CASE WHEN metric='product_net' THEN -e.amount ELSE e.amount END::numeric
  FROM ingestion.expense_entries e JOIN ingestion.vendor_invoices b USING(invoice_id)
  JOIN ingestion.vendors v USING(vendor_id) LEFT JOIN ingestion.products p USING(product_id)
  WHERE (metric='posted_spend' OR (metric='product_net' AND p.product_id IS NOT NULL
    AND EXISTS(SELECT 1 FROM reporting.current_scope() s WHERE s.audience='finance')))
    AND e.accounting_month>=start_on AND e.accounting_month<end_before
    AND e.posted_at<known_at
  UNION ALL
  SELECT r.accounting_month::date,NULL,NULL,p.name,c.legal_name,NULL,r.amount::numeric
  FROM ingestion.revenue_entries r JOIN ingestion.contract_lines l USING(line_id)
  JOIN ingestion.products p USING(product_id) JOIN ingestion.contracts k USING(contract_id)
  JOIN ingestion.opportunities o USING(opportunity_id) JOIN ingestion.customers c USING(customer_id)
  WHERE (metric='earned_revenue' OR (metric='product_net'
    AND EXISTS(SELECT 1 FROM reporting.current_scope() s WHERE s.audience='finance')))
    AND r.accounting_month>=start_on AND r.accounting_month<end_before
    AND r.posted_at<known_at
  UNION ALL
  SELECT date_trunc('month',k.signed_on::timestamp)::date,NULL,NULL,p.name,c.legal_name,NULL,
    l.units::numeric*l.term_months*l.agreed_unit_price
  FROM ingestion.contract_lines l JOIN ingestion.products p USING(product_id)
  JOIN ingestion.contracts k USING(contract_id) JOIN ingestion.opportunities o USING(opportunity_id)
  JOIN ingestion.customers c USING(customer_id)
  WHERE metric='bookings' AND k.signed_on>=start_on AND k.signed_on<end_before
    AND k.signed_on<(known_at AT TIME ZONE 'UTC')::date
  UNION ALL
  SELECT b.month::date,b.department::text,NULL,NULL,NULL,b.category::text,
    coalesce(actual.amount,0)-b.amount
  FROM (
    SELECT DISTINCT ON (f.month,f.department,f.category) f.month,f.department,f.category,f.amount
    FROM ingestion.financial_plans f
    WHERE metric='budget_variance' AND f.kind='budget' AND f.month>=start_on
      AND f.month<end_before AND f.approved_at<known_at
    ORDER BY f.month,f.department,f.category,f.approved_at DESC,f.version DESC
  ) b LEFT JOIN LATERAL (
    SELECT sum(e.amount) AS amount FROM ingestion.expense_entries e
    WHERE e.accounting_month=b.month AND e.department=b.department AND e.category=b.category
      AND e.posted_at<known_at
  ) actual ON true
$$;

CREATE FUNCTION reporting.entity_names(field text, term text)
RETURNS TABLE(id int, name text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
  SELECT c.customer_id, c.legal_name FROM ingestion.customers c
  WHERE field = 'customer' AND strpos(lower(c.legal_name), lower(term)) > 0
  UNION ALL
  SELECT v.vendor_id, v.legal_name FROM ingestion.vendors v
  WHERE field = 'vendor' AND strpos(lower(v.legal_name), lower(term)) > 0
    AND EXISTS (
      SELECT FROM reporting.current_scope() s
      WHERE s.audience <> 'department' OR EXISTS (
        SELECT FROM ingestion.vendor_invoices b JOIN ingestion.expense_entries e USING (invoice_id)
        WHERE b.vendor_id = v.vendor_id AND e.department = s.department
      )
    )
$$;

CREATE FUNCTION reporting.investigation_facts(metric text, start_on date, end_before date, known_at timestamptz)
RETURNS TABLE(
  month date, department text, vendor text, product text, customer text, category text,
  stage text, region text, loss_reason text, invoice text, customer_id int,
  amount numeric, component_one numeric, component_two numeric
)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp
SET TimeZone='UTC' AS $$
  WITH current_audience AS (
    SELECT audience FROM reporting.current_scope()
  ), months AS (
    SELECT m::date AS month, least(m + interval '1 month', known_at) AS snapshot
    FROM generate_series(start_on::timestamptz, end_before::timestamptz - interval '1 day', interval '1 month') m
    WHERE m < known_at
  ), sales_actuals AS (
    SELECT date_trunc('month', k.signed_on::timestamp)::date AS month,
           h.region, l.product_id, l.units::numeric * l.term_months * l.agreed_unit_price AS amount
    FROM ingestion.contracts k JOIN ingestion.contract_lines l USING (contract_id)
    JOIN ingestion.opportunity_history h ON h.opportunity_id = k.opportunity_id AND h.stage = 'won'
    WHERE metric = 'bookings_vs_target' AND k.signed_on >= start_on AND k.signed_on < end_before
      AND k.signed_on::timestamptz < known_at
    UNION ALL
    SELECT r.accounting_month, h.region, l.product_id, r.amount
    FROM ingestion.revenue_entries r JOIN ingestion.contract_lines l USING (line_id)
    JOIN ingestion.contracts k USING (contract_id)
    JOIN ingestion.opportunity_history h ON h.opportunity_id = k.opportunity_id AND h.stage = 'won'
    WHERE metric = 'revenue_vs_target' AND r.accounting_month >= start_on AND r.accounting_month < end_before
      AND r.posted_at < known_at
  ), targets AS (
    SELECT DISTINCT ON (f.month, f.region, f.product_id) f.month, f.region, f.product_id, f.amount
    FROM ingestion.financial_plans f
    WHERE (metric = 'bookings_vs_target' AND f.kind = 'bookings'
       OR metric = 'revenue_vs_target' AND f.kind = 'revenue')
      AND f.month >= start_on AND f.month < end_before AND f.approved_at < known_at
    ORDER BY f.month, f.region, f.product_id, f.approved_at DESC, f.version DESC
  ), budgets AS (
    SELECT DISTINCT ON (f.month, f.department, f.category) f.month, f.department, f.category, f.amount
    FROM ingestion.financial_plans f
    WHERE metric = 'budget_variance' AND f.kind = 'budget'
      AND f.month >= start_on AND f.month < end_before AND f.approved_at < known_at
    ORDER BY f.month, f.department, f.category, f.approved_at DESC, f.version DESC
  )
  SELECT a.month, a.department, a.vendor, a.product, a.customer, a.category,
         NULL::text, NULL::text, NULL::text, NULL::text, c.customer_id, a.amount,
         NULL::numeric, NULL::numeric
  FROM reporting.amounts(metric, start_on, end_before, known_at) a
  LEFT JOIN ingestion.customers c ON c.legal_name = a.customer
  WHERE metric IN ('posted_spend', 'earned_revenue', 'bookings', 'product_net')

  UNION ALL
  SELECT a.month, NULL, a.vendor, a.product, NULL, a.category, NULL, NULL, NULL, NULL, NULL,
         a.amount, CASE WHEN a.category IS NULL THEN a.amount ELSE 0 END,
         CASE WHEN a.category IS NOT NULL THEN -a.amount ELSE 0 END
  FROM reporting.amounts('product_net', start_on, end_before, known_at) a
  WHERE metric = 'product_comparison'

  UNION ALL
  SELECT e.accounting_month, e.department, v.legal_name, p.name, NULL, e.category,
         NULL, NULL, NULL, CASE WHEN metric = 'invoice_breakdown' THEN b.invoice_number END, NULL,
         e.amount, CASE WHEN metric = 'hosting_usage' THEN e.quantity END, NULL
  FROM ingestion.expense_entries e JOIN ingestion.vendor_invoices b USING (invoice_id)
  JOIN ingestion.vendors v USING (vendor_id) LEFT JOIN ingestion.products p USING (product_id)
  WHERE e.accounting_month >= start_on AND e.accounting_month < end_before AND e.posted_at < known_at
    AND (metric = 'hosting_usage' AND e.category = 'Hosting' AND e.unit = 'block'
      AND e.allocation_basis = 'metered'
      OR metric = 'invoice_breakdown' AND EXISTS (
        SELECT FROM current_audience WHERE audience IN ('finance', 'procurement')
      ))

  UNION ALL
  SELECT m.month, NULL, NULL, NULL, c.legal_name, NULL, h.stage, h.region, NULL, NULL,
         c.customer_id, h.estimated_value, NULL, NULL
  FROM months m CROSS JOIN ingestion.opportunities o JOIN ingestion.customers c USING (customer_id)
  CROSS JOIN LATERAL (
    SELECT e.stage, e.region, e.estimated_value FROM ingestion.opportunity_history e
    WHERE e.opportunity_id = o.opportunity_id AND e.changed_at < m.snapshot
    ORDER BY e.changed_at DESC, e.event_id DESC LIMIT 1
  ) h
  WHERE metric = 'open_pipeline' AND h.stage NOT IN ('won', 'lost')
    AND EXISTS (SELECT FROM current_audience WHERE audience IN ('finance', 'regional', 'sales'))

  UNION ALL
  SELECT date_trunc('month', h.changed_at)::date, NULL, NULL, NULL, c.legal_name, NULL,
         NULL, h.region, coalesce(o.loss_reason, 'Unrecorded'), NULL, c.customer_id, 1, NULL, NULL
  FROM ingestion.opportunity_history h JOIN ingestion.opportunities o USING (opportunity_id)
  JOIN ingestion.customers c USING (customer_id)
  WHERE metric = 'lost_deals' AND h.stage = 'lost'
    AND h.changed_at >= start_on::timestamptz AND h.changed_at < least(end_before::timestamptz, known_at)
    AND EXISTS (SELECT FROM current_audience WHERE audience IN ('finance', 'regional', 'sales'))

  UNION ALL
  SELECT t.month, NULL, NULL, p.name, NULL, NULL, NULL, t.region, NULL, NULL, NULL,
         coalesce(a.amount, 0) - t.amount, coalesce(a.amount, 0), t.amount
  FROM targets t JOIN ingestion.products p USING (product_id)
  LEFT JOIN LATERAL (
    SELECT sum(s.amount) AS amount FROM sales_actuals s
    WHERE s.month = t.month AND s.region = t.region AND s.product_id = t.product_id
  ) a ON true

  UNION ALL
  SELECT b.month, b.department, NULL, NULL, NULL, b.category, NULL, NULL, NULL, NULL, NULL,
         coalesce(a.amount, 0) - b.amount, coalesce(a.amount, 0), b.amount
  FROM budgets b
  LEFT JOIN LATERAL (
    SELECT sum(e.amount) AS amount FROM ingestion.expense_entries e
    WHERE e.accounting_month = b.month AND e.department = b.department AND e.category = b.category
      AND e.posted_at < known_at
  ) a ON true
$$;

CREATE FUNCTION reporting.invoice_approval(invoice_ref text, vendor_name text)
RETURNS TABLE (
  invoice_number text, vendor text, issued_on date, total numeric, review_status text,
  requested_by int, approved_by int, approver_role_at_decision text, decided_at timestamptz
)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
  SELECT b.invoice_number, v.legal_name, b.issued_on, b.total, b.review_status,
         b.requested_by, b.approved_by, b.approver_role_at_decision, b.decided_at
  FROM ingestion.vendor_invoices b JOIN ingestion.vendors v USING (vendor_id)
  WHERE EXISTS (
    SELECT FROM reporting.current_scope() WHERE audience IN ('finance', 'procurement')
  )
    AND lower(b.invoice_number) = lower(invoice_ref)
    AND (vendor_name IS NULL OR lower(v.legal_name) = lower(vendor_name))
  ORDER BY v.legal_name
  LIMIT 2
$$;

CREATE FUNCTION reporting.access_version()
RETURNS text LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
  SELECT md5(jsonb_build_array(
    s.scope_key,
    CASE WHEN s.audience IN ('regional','sales') THEN
      (SELECT array_agg(c.customer_id ORDER BY c.customer_id) FROM ingestion.customers c) END,
    CASE WHEN s.audience='procurement' THEN
      (SELECT array_agg(v.vendor_id ORDER BY v.vendor_id) FROM ingestion.vendors v) END,
    (SELECT jsonb_agg(jsonb_build_array(e.evidence_id, e.document_hash) ORDER BY e.evidence_id)
       FROM reporting.evidence e)
  )::text)
  FROM reporting.current_scope() s
$$;

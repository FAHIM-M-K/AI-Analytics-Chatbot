CREATE FUNCTION reporting.activation(p_start timestamptz, p_stop timestamptz, p_cutoff timestamptz)
RETURNS TABLE (plan_name text, eligible bigint, activated bigint)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
#variable_conflict use_column
BEGIN
    IF reporting.employee_team() IS DISTINCT FROM 'product' THEN
        RAISE insufficient_privilege;
    END IF;
    RETURN QUERY
WITH first_use AS (
    SELECT account_id,
           min(first_send_at) FILTER (WHERE environment = 'sandbox') AS tested_at,
           min(first_send_at) FILTER (WHERE environment = 'production') AS live_at
    FROM ingestion.daily_usage
    WHERE first_send_at < p_cutoff
    GROUP BY account_id
)
SELECT term.plan_name, count(*) AS eligible,
       count(*) FILTER (WHERE live_at BETWEEN tested_at AND tested_at + interval '168 hours') AS activated
FROM first_use
JOIN LATERAL (
    SELECT plan_name FROM ingestion.subscription_term t
    WHERE t.account_id = first_use.account_id
      AND t.effective_month <= (tested_at AT TIME ZONE 'UTC')::date
    ORDER BY effective_month DESC LIMIT 1
) term ON true
WHERE tested_at >= p_start AND tested_at < p_stop
  AND tested_at + interval '168 hours' < p_cutoff
GROUP BY term.plan_name
ORDER BY term.plan_name;
END;
$$;
ALTER FUNCTION reporting.activation(timestamptz, timestamptz, timestamptz) OWNER TO fin_report_owner;
REVOKE ALL ON FUNCTION reporting.activation(timestamptz, timestamptz, timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION reporting.activation(timestamptz, timestamptz, timestamptz) TO fin_report_api;

CREATE FUNCTION reporting.overages(p_month date, p_cutoff timestamptz)
RETURNS TABLE (account_id text, excess_units numeric, billed_cents numeric, collected_cents numeric)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
#variable_conflict use_column
BEGIN
    IF reporting.employee_team() IS DISTINCT FROM 'finance' THEN
        RAISE insufficient_privilege;
    END IF;
    RETURN QUERY
WITH usage_by_account AS (
    SELECT account_id, sum(accepted_sends) AS used
    FROM ingestion.daily_usage
    WHERE usage_day >= p_month AND usage_day < CAST(p_month AS date) + interval '1 month'
    GROUP BY account_id
), charges AS (
    SELECT i.account_id, sum(l.amount_cents) AS billed,
           sum(CASE WHEN EXISTS (
               SELECT 1 FROM ingestion.payment_attempt p
               WHERE p.invoice_id = i.invoice_id AND p.outcome = 'succeeded' AND p.outcome_at < p_cutoff
           ) THEN l.amount_cents ELSE 0 END) AS collected
    FROM ingestion.invoice_line l JOIN ingestion.invoice i USING (invoice_id)
    WHERE l.kind = 'overage' AND l.service_month = p_month AND i.issued_at < p_cutoff
    GROUP BY i.account_id
)
SELECT u.account_id, u.used - t.included_sends AS excess_units,
       coalesce(c.billed, 0) AS billed_cents, coalesce(c.collected, 0) AS collected_cents
FROM usage_by_account u
JOIN LATERAL (
    SELECT included_sends FROM ingestion.subscription_term
    WHERE account_id = u.account_id AND effective_month <= p_month
    ORDER BY effective_month DESC LIMIT 1
) t ON true
LEFT JOIN charges c USING (account_id)
WHERE u.used > t.included_sends
ORDER BY u.account_id;
END;
$$;
ALTER FUNCTION reporting.overages(date, timestamptz) OWNER TO fin_report_owner;
REVOKE ALL ON FUNCTION reporting.overages(date, timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION reporting.overages(date, timestamptz) TO fin_report_api;

CREATE FUNCTION reporting.recovery(p_start timestamptz, p_close timestamptz, p_cutoff timestamptz)
RETURNS TABLE (invoice_id text, original_cents numeric, recovered_cents bigint, remaining_cents numeric, latest_outcome text)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
#variable_conflict use_column
BEGIN
    IF reporting.employee_team() IS DISTINCT FROM 'payments' THEN
        RAISE insufficient_privilege;
    END IF;
    RETURN QUERY
WITH balances AS (
    SELECT i.invoice_id, sum(l.amount_cents) AS original_cents
    FROM ingestion.invoice i JOIN ingestion.invoice_line l USING (invoice_id)
    WHERE i.issued_at >= p_start AND i.issued_at < p_close
      AND NOT EXISTS (
          SELECT 1 FROM ingestion.payment_attempt p
          WHERE p.invoice_id = i.invoice_id AND p.outcome = 'succeeded' AND p.outcome_at < p_close
      )
    GROUP BY i.invoice_id
)
SELECT b.invoice_id, b.original_cents,
       coalesce(p.paid, 0) AS recovered_cents, b.original_cents - coalesce(p.paid, 0) AS remaining_cents,
       last_attempt.outcome AS latest_outcome
FROM balances b
LEFT JOIN LATERAL (
    SELECT attempted_cents AS paid FROM ingestion.payment_attempt
    WHERE invoice_id = b.invoice_id AND outcome = 'succeeded' AND outcome_at < p_cutoff
) p ON true
LEFT JOIN LATERAL (
    SELECT outcome FROM ingestion.payment_attempt
    WHERE invoice_id = b.invoice_id AND outcome_at < p_cutoff
    ORDER BY outcome_at DESC, attempt_id DESC LIMIT 1
) last_attempt ON true
ORDER BY b.invoice_id;
END;
$$;
ALTER FUNCTION reporting.recovery(timestamptz, timestamptz, timestamptz) OWNER TO fin_report_owner;
REVOKE ALL ON FUNCTION reporting.recovery(timestamptz, timestamptz, timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION reporting.recovery(timestamptz, timestamptz, timestamptz) TO fin_report_api;

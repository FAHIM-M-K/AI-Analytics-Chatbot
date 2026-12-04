WITH usage_by_account AS (
    SELECT account_id, sum(accepted_sends) AS used
    FROM ingestion.daily_usage
    WHERE usage_day >= :month AND usage_day < CAST(:month AS date) + interval '1 month'
    GROUP BY account_id
), charges AS (
    SELECT i.account_id, sum(l.amount_cents) AS billed,
           sum(CASE WHEN EXISTS (
               SELECT 1 FROM ingestion.payment_attempt p
               WHERE p.invoice_id = i.invoice_id AND p.outcome = 'succeeded' AND p.outcome_at < :cutoff
           ) THEN l.amount_cents ELSE 0 END) AS collected
    FROM ingestion.invoice_line l JOIN ingestion.invoice i USING (invoice_id)
    WHERE l.kind = 'overage' AND l.service_month = :month AND i.issued_at < :cutoff
    GROUP BY i.account_id
)
SELECT u.account_id, u.used - t.included_sends AS excess_units,
       coalesce(c.billed, 0) AS billed_cents, coalesce(c.collected, 0) AS collected_cents
FROM usage_by_account u
JOIN LATERAL (
    SELECT included_sends FROM ingestion.subscription_term
    WHERE account_id = u.account_id AND effective_month <= :month
    ORDER BY effective_month DESC LIMIT 1
) t ON true
LEFT JOIN charges c USING (account_id)
WHERE u.used > t.included_sends
ORDER BY u.account_id

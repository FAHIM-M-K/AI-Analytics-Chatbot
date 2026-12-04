WITH first_use AS (
    SELECT account_id,
           min(first_send_at) FILTER (WHERE environment = 'sandbox') AS tested_at,
           min(first_send_at) FILTER (WHERE environment = 'production') AS live_at
    FROM ingestion.daily_usage
    WHERE first_send_at < :cutoff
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
WHERE tested_at >= :start AND tested_at < :stop
  AND tested_at + interval '168 hours' < :cutoff
GROUP BY term.plan_name
ORDER BY term.plan_name

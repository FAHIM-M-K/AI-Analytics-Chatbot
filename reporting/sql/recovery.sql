-- Start with the invoices that were still unpaid at the original close.
WITH unpaid_invoices AS (
    SELECT invoice.invoice_id, SUM(line.amount_cents) AS original_cents
    FROM ingestion.invoice AS invoice
    JOIN ingestion.invoice_line AS line USING (invoice_id)
    WHERE invoice.issued_at >= :start
      AND invoice.issued_at < :close
      AND NOT EXISTS (
          SELECT 1
          FROM ingestion.payment_attempt AS payment
          WHERE payment.invoice_id = invoice.invoice_id
            AND payment.outcome = 'succeeded'
            AND payment.outcome_at < :close
      )
    GROUP BY invoice.invoice_id
),
-- An invoice can have several declines and at most one successful full payment.
payments_before_cutoff AS (
    SELECT payment.invoice_id, payment.attempted_cents AS recovered_cents
    FROM ingestion.payment_attempt AS payment
    JOIN unpaid_invoices USING (invoice_id)
    WHERE payment.outcome = 'succeeded'
      AND payment.outcome_at < :cutoff
),
latest_attempt AS (
    SELECT DISTINCT ON (payment.invoice_id) payment.invoice_id, payment.outcome
    FROM ingestion.payment_attempt AS payment
    JOIN unpaid_invoices USING (invoice_id)
    WHERE payment.outcome_at < :cutoff
    ORDER BY payment.invoice_id, payment.outcome_at DESC, payment.attempt_id DESC
)
SELECT unpaid.invoice_id,
       unpaid.original_cents,
       COALESCE(paid.recovered_cents, 0) AS recovered_cents,
       unpaid.original_cents - COALESCE(paid.recovered_cents, 0) AS remaining_cents,
       latest.outcome AS latest_outcome
FROM unpaid_invoices AS unpaid
LEFT JOIN payments_before_cutoff AS paid USING (invoice_id)
LEFT JOIN latest_attempt AS latest USING (invoice_id)
ORDER BY unpaid.invoice_id

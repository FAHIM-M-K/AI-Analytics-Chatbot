"""Company-wide business definitions for the current sales and spending model."""

BUSINESS_TERMS = {
    "bookings": (
        "Signed bookings",
        "The contracted value of the lines signed during the reporting period. The full signed value of a 12-month workspace subscription counts in the month of signature, even though the related revenue is earned over the service term.",
    ),
    "earned_revenue": (
        "Earned revenue",
        "Revenue recorded in the accounting month for services the company has earned. An annual workspace subscription earns revenue over its service term. A one-time implementation earns revenue when the customer accepts the work.",
    ),
    "open_pipeline": (
        "Open pipeline",
        "The estimated value of deals still open at the snapshot. Each deal contributes its latest known amount, without probability weighting. The snapshot is the earlier of month-end or the requested cutoff.",
    ),
    "posted_spend": (
        "Posted vendor spend",
        "Supplier costs recorded in the accounting month. A posted credit reduces spend, while an invoice still on hold contributes nothing. Use the payment ledger to determine what was paid.",
    ),
    "budget_variance": (
        "Spending above budget",
        "The difference between posted vendor spend and the latest budget approved before the reporting cutoff, matched by month, department, and cost category. A positive difference means overspend. Spending without an approved budget is reviewed separately.",
    ),
    "service_month": (
        "Service month",
        "The month a charge covers. For example, consulting work completed in October has an October service month even if Finance records its cost against November.",
    ),
    "accounting_month": (
        "Accounting month",
        "The reporting period Finance assigns a posting to. If an October consulting charge is assigned to the November accounting month, it appears in November spend.",
    ),
    "posting_cutoff": (
        "Posting cutoff",
        "The timestamp that determines which postings a report can use. A November report run with a December 1 cutoff can differ from a November report run with a December 5 cutoff if more entries were posted in between.",
    ),
}

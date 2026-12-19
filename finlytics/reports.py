"""Reviewed sources and definitions shared by the planner and SQL compiler."""

from sqlalchemy import text

from .glossary import BUSINESS_TERMS

CATALOG = {
    "posted_spend": (
        *BUSINESS_TERMS["posted_spend"],
        ("month", "department", "vendor", "product", "category"),
    ),
    "earned_revenue": (
        *BUSINESS_TERMS["earned_revenue"],
        ("month", "customer", "product"),
    ),
    "bookings": (
        *BUSINESS_TERMS["bookings"],
        ("month", "customer", "product"),
    ),
    "product_net": (
        "Revenue after assigned vendor costs",
        "Earned revenue minus product-assigned vendor expenses. Excludes shared costs, payroll and overhead. This is not operating profit.",
        ("month", "product"),
    ),
    "budget_variance": (
        *BUSINESS_TERMS["budget_variance"],
        ("month", "department", "category"),
    ),
    "product_comparison": (
        "Product performance",
        "Compare earned revenue, assigned vendor costs and the difference in the same snapshot. Compare months with chronological grouping. Shared costs, payroll and overhead are excluded.",
        ("month", "product"),
    ),
    "hosting_usage": (
        "Metered hosting usage",
        "Posted hosting blocks and their cost by accounting month. Includes metered credits. Block rates can differ by supplier. Customer-level usage is unavailable.",
        ("month", "department", "vendor", "product"),
    ),
    "open_pipeline": (
        *BUSINESS_TERMS["open_pipeline"],
        ("month", "region", "stage", "customer"),
    ),
    "lost_deals": (
        "Lost deals",
        "Count deals that moved to lost in the selected months, by the recorded reason or sales region.",
        ("month", "region", "loss_reason", "customer"),
    ),
    "bookings_vs_target": (
        "Bookings versus target",
        "Signed contract line value compared with the latest approved bookings target by product and close region. Positive variance means above target.",
        ("month", "region", "product"),
    ),
    "revenue_vs_target": (
        "Earned revenue versus target",
        "Earned revenue compared with the latest approved revenue target by product and close region. Positive variance means above target.",
        ("month", "region", "product"),
    ),
    "invoice_breakdown": (
        "Posted invoice allocations",
        "Posted allocations by invoice, vendor, department, product or category. Credits reduce spend. Held invoices have no posted allocations.",
        ("month", "invoice", "vendor", "department", "category", "product"),
    ),
}
SALES = ("earned_revenue", "bookings", "open_pipeline", "lost_deals")

COMPONENTS = {
    "budget_variance": ("actual", "budget"),
    "product_comparison": ("revenue", "assigned_cost"),
    "bookings_vs_target": ("actual", "target"),
    "revenue_vs_target": ("actual", "target"),
    "hosting_usage": ("blocks",),
}


REPORTS_BY_AUDIENCE = {
    "finance": tuple(CATALOG),
    "sales": SALES,
    "regional": (*SALES, "bookings_vs_target", "revenue_vs_target"),
    "department": ("posted_spend", "budget_variance", "hosting_usage"),
    "procurement": ("posted_spend", "hosting_usage", "invoice_breakdown"),
}


def allowed_reports(audience):
    return REPORTS_BY_AUDIENCE.get(audience, ())


def authorized_scope(conn):
    row = (
        conn.execute(
            text("""
        SELECT department, audience, reporting.access_version() AS version
        FROM reporting.current_scope()
    """)
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        return None, [], None
    return row["department"], list(allowed_reports(row["audience"])), row["version"]

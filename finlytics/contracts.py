from datetime import date
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from .glossary import BUSINESS_TERMS


class Question(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    question: str = Field(min_length=3, max_length=1000)


class CatalogEntry(BaseModel):
    report_id: str
    title: str


Metric = Literal[
    "posted_spend",
    "earned_revenue",
    "bookings",
    "product_net",
    "budget_variance",
    "product_comparison",
    "hosting_usage",
    "open_pipeline",
    "lost_deals",
    "bookings_vs_target",
    "revenue_vs_target",
    "invoice_breakdown",
]
Dimension = Literal[
    "month",
    "department",
    "vendor",
    "product",
    "customer",
    "category",
    "stage",
    "region",
    "loss_reason",
    "invoice",
]


class Filter(BaseModel):
    model_config = ConfigDict(extra="forbid")
    field: Dimension
    value: str = Field(min_length=1, max_length=100)


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    kind: Literal[
        "query",
        "policy",
        "invoice_review",
        "definition",
        "clarify",
        "unsupported",
    ]
    metric: Metric | None = None
    start: date | None = None
    end: date | None = None
    cutoff: AwareDatetime | None = None
    group_by: list[Dimension] = Field(default_factory=list, max_length=2)
    filters: list[Filter] = Field(default_factory=list, max_length=4)
    limit: int = Field(default=20, ge=1, le=100)
    order: Literal["largest", "smallest", "chronological"] = "largest"
    selection: Literal["new", "inherit", "all"] = "new"
    policy_document: Literal["hosting-variance", "pipeline-review"] | None = None
    policy_topic: Literal["close", "budget", "product", "scope", "authority", "holds"] | None = None
    invoice_ref: str | None = Field(default=None, min_length=1, max_length=80)
    policy_vendor: str | None = Field(default=None, min_length=1, max_length=100)
    term: str | None = Field(default=None, max_length=60)
    message: str | None = Field(default=None, max_length=400)

    @model_validator(mode="after")
    def check_query(self):
        if self.kind == "definition" and self.term not in BUSINESS_TERMS:
            raise ValueError("Choose a term from the business glossary")
        if self.kind == "invoice_review" and not self.invoice_ref:
            raise ValueError("Invoice review requires an invoice reference")
        if self.kind == "policy" and bool(self.policy_topic) == bool(self.policy_document):
            raise ValueError("A policy question requires one finance topic or department document")
        if self.kind != "query":
            return self
        if not self.metric or not self.start or not self.end:
            raise ValueError("Query requires a metric, start and end")
        if self.start.day != 1 or self.end.day != 1 or not self.start < self.end:
            raise ValueError("Use an inclusive month start and exclusive month end")
        if len(set(self.group_by)) != len(self.group_by):
            raise ValueError("Duplicate grouping")
        if len({item.field for item in self.filters}) != len(self.filters):
            raise ValueError("Duplicate filter field")
        if self.order == "chronological" and "month" not in self.group_by:
            raise ValueError("Chronological order requires month grouping")
        if self.selection == "all" and any(item.field == "customer" for item in self.filters):
            raise ValueError("All customers cannot include a customer filter")
        return self

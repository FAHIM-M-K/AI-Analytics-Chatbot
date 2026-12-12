from datetime import date, timezone
from decimal import Decimal
from typing import Generic, TypeVar

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator


class Question(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    question: str = Field(min_length=3, max_length=1000)


class Dates(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cutoff: AwareDatetime


class RecoveryDates(Dates):
    start: AwareDatetime
    close: AwareDatetime

    @model_validator(mode="after")
    def ordered(self):
        if not self.start < self.close <= self.cutoff:
            raise ValueError("Expected start < close <= cutoff")
        return self


class ActivationDates(Dates):
    start: AwareDatetime
    stop: AwareDatetime

    @model_validator(mode="after")
    def ordered(self):
        if not self.start < self.stop <= self.cutoff:
            raise ValueError("Expected start < stop <= cutoff")
        return self


class OverageDates(Dates):
    month: date

    @model_validator(mode="after")
    def completed_month(self):
        cutoff_month = self.cutoff.astimezone(timezone.utc).date().replace(day=1)
        if self.month.day != 1 or cutoff_month <= self.month:
            raise ValueError("Select the first day of a completed UTC month")
        return self


class Recovery(BaseModel):
    invoice_id: str
    original_cents: int
    recovered_cents: int
    remaining_cents: int
    latest_outcome: str | None


class Overage(BaseModel):
    account_id: str
    excess_units: int
    billed_cents: int
    collected_cents: int


class Activation(BaseModel):
    plan_name: str
    eligible: int
    activated: int

    @property
    def raw_percent(self):
        return Decimal(100) * self.activated / self.eligible


class ActivationResult(Activation):
    activation_percent: Decimal


Row = TypeVar("Row")


class CatalogEntry(BaseModel):
    report_id: str
    title: str


class Report(BaseModel, Generic[Row]):
    report_id: str
    rows: list[Row]
    units: str
    cutoff: AwareDatetime
    metric_version: int
    dataset_revision: str
    request_id: str

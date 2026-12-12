"""Reviewed reporting interfaces shared by the API and offline evaluation."""
import json
from pathlib import Path

REPORTING_DIR = Path(__file__).resolve().parents[1] / "reporting"
CATALOG = json.loads((REPORTING_DIR / "metrics_v1.json").read_text(encoding="utf-8"))

ARGUMENTS = {
    "activation": ("start", "stop", "cutoff"),
    "overages": ("month", "cutoff"),
    "recovery": ("start", "close", "cutoff"),
}

SIGNATURES = {
    "activation": "reporting.activation(start timestamptz,stop timestamptz,cutoff timestamptz) -> plan_name, eligible, activated",
    "recovery": "reporting.recovery(start timestamptz,close timestamptz,cutoff timestamptz) -> invoice_id, original_cents, recovered_cents, remaining_cents, latest_outcome",
    "overages": "reporting.overages(month date,cutoff timestamptz) -> account_id, excess_units, billed_cents, collected_cents",
}

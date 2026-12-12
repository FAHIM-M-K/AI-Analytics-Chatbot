"""Score answers against reviewed SQL and the requested reporting window."""

from collections import Counter
from decimal import Decimal
from pathlib import Path

from sqlalchemy import text

from finlytics.query_execution import validated_dates
from finlytics.workflow import COLLECTION_PERCENTAGES

NEGATIVE_TARGETS = {"clarify", "unsupported"}
REFERENCE_SQL = Path(__file__).resolve().parents[1] / "reporting" / "sql"


def normalized(rows):
    # Ignore row order and scalar aliases. Preserve duplicate rows and detail column names.
    return Counter(
        tuple(
            (
                key if len(row) > 1 else "",
                Decimal(str(value))
                if isinstance(value, (int, float, Decimal))
                else value,
            )
            for key, value in sorted(row.items())
        )
        for row in rows
    )


def expected_rows(engine, case):
    if case["target"] in NEGATIVE_TARGETS:
        return []

    report = case["report"]
    reference = (REFERENCE_SQL / f"{report}.sql").read_text(encoding="utf-8")
    target = case["target"]
    projection = {
        "rows": "*",
        "share": COLLECTION_PERCENTAGES["collection_share"],
        "mean": COLLECTION_PERCENTAGES["mean_account_collection_rate"],
    }.get(target, target)
    dates = validated_dates(report, case["dates"]).model_dump()
    # Both the SQL and the projection come from checked-in evaluation files.
    query = text(f"SELECT {projection} FROM ({reference.strip().rstrip(';')}) source")
    with engine.begin() as connection:
        connection.exec_driver_sql("SET TRANSACTION READ ONLY")
        return [dict(row) for row in connection.execute(query, dates).mappings()]


def answer_matches(answer, case, expected):
    if case["target"] in NEGATIVE_TARGETS:
        return answer["status"] == case["target"] and not answer.get("rows")

    report = case["report"]
    return (
        answer["status"] == "answered"
        and answer["report"] == report
        and validated_dates(report, answer["dates"])
        == validated_dates(report, case["dates"])
        and normalized(answer["rows"]) == normalized(expected)
    )

import pytest
from finlytics.query_execution import QueryDenied, compile_draft


@pytest.mark.parametrize(
    "statement",
    [
        "DELETE FROM reporting.recovery",
        "SELECT * FROM ingestion.invoice",
        "SELECT * FROM reporting.recovery('2026-10-01','2026-11-01','2026-11-08')",
        "SELECT * FROM reporting.overages('2026-10-01','2026-11-08'); SELECT 3",
        "SELECT * FROM reporting.overages('2026-10-01','2026-11-08') JOIN ingestion.invoice ON true",
    ],
)
def test_query_outside_finance_contract_is_denied(statement):
    with pytest.raises(QueryDenied):
        compile_draft(statement, {"overages"})


def test_percentage_over_authorized_report():
    query = compile_draft(
        "SELECT round(100.0 * sum(collected_cents) / nullif(sum(billed_cents),0),2) "
        "FROM reporting.overages('2026-10-01','2026-11-08T00:00:00Z')",
        {"overages"},
    )
    assert query.report == "overages"
    assert query.dates["month"] == "2026-10-01"


def test_postgres_utc_offset_in_model_arguments():
    from finlytics.query_execution import validated_dates

    dates = validated_dates(
        "overages", {"month": "2026-10-01", "cutoff": "2026-11-08T00:00:00+00"}
    )
    assert dates.cutoff.isoformat() == "2026-11-08T00:00:00+00:00"

def test_custom_sql_must_match_requested_grouping():
    from finlytics.workflow import Action, planned_query

    action = Action(kind="sql", calculation="custom_sql", result_shape="overall",
                    sql="SELECT billed_cents FROM reporting.overages('2026-10-01','2026-11-08T00:00:00Z')")
    with pytest.raises(ValueError, match="grouping"):
        planned_query(action, {"overages"})

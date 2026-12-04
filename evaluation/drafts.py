"""Run the application's retrieval and SQL-draft path on the five development questions."""
import json
from pathlib import Path
from time import perf_counter
from uuid import NAMESPACE_URL, uuid5

from dotenv import dotenv_values
from sqlalchemy import create_engine

from evaluation.baseline import EMPLOYEE
from evaluation.baseline_cases import CASES
from finlytics.sql_draft import DraftUnavailable, prepare_context, generate_draft


def evaluate():
    settings = dotenv_values(".local/api.env")
    issuer = settings["OIDC_ISSUER"]
    engine = create_engine(settings["REPORT_DATABASE_URL"])
    results = []
    try:
        for case, (report, question, _) in CASES.items():
            # The case label selects a test employee. The search gets only their identity and question.
            employee_id = uuid5(NAMESPACE_URL, issuer + "/" + EMPLOYEE[report])
            identity = {"issuer": issuer, "subject": str(employee_id)}
            started = perf_counter()
            context = prepare_context(engine, identity, question)
            result = {"case": case, "question": question, "context": context.model_dump()}
            try:
                result["draft"] = generate_draft(context).model_dump()
            except DraftUnavailable as error:
                result["error"] = str(error)
            result["elapsed_seconds"] = round(perf_counter() - started, 2)
            results.append(result)
            Path(".local/draft-results.json").write_text(json.dumps(results, indent=2))
            print(case, result.get("error") or result["draft"]["status"], flush=True)
    finally:
        engine.dispose()


if __name__ == "__main__":
    evaluate()

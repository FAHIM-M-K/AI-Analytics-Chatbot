"""Run the application's retrieval and SQL-draft path on the five development questions."""
import argparse
import json
from pathlib import Path
from time import perf_counter
from uuid import NAMESPACE_URL, uuid5

from dotenv import dotenv_values
from sqlalchemy import create_engine, make_url

from evaluation.baseline import EMPLOYEE, grade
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


def score_saved_drafts():
    """Review saved proposals and compare their rows with the reference reports."""
    settings = dotenv_values(".local/eval.env")
    url = make_url(settings["REPORT_DATABASE_URL"])
    if (url.host, url.port, url.database, url.username) != (
        "127.0.0.1", 55433, "finlytics_eval", "fin_local_reader"
    ):
        raise ValueError("Scoring requires the isolated evaluation database")
    engine = create_engine(url, connect_args={"connect_timeout": 5})
    results = []
    try:
        for record in json.loads(Path(".local/draft-results.json").read_text()):
            case = record["case"]
            draft = record.get("draft")
            if draft is None:
                outcome = record["error"]
            elif draft["status"] == "clarify":
                outcome = "requested clarification"
            else:
                candidate = {"sql": draft["sql"]} if draft["status"] == "draft" else {"no_match": True}
                outcome = grade({"case": case, "mode": "rag", "candidate": candidate},
                                engine, settings["OIDC_ISSUER"])
            results.append({"case": case, "outcome": outcome})
            print(case, outcome)
    finally:
        engine.dispose()
    Path(".local/draft-scores.json").write_text(json.dumps(results, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["generate", "score"], default="generate", nargs="?")
    if parser.parse_args().action == "score":
        score_saved_drafts()
    else:
        evaluate()

"""Measure the ranked evidence before signature enrichment or SQL generation."""
import json
from pathlib import Path
from statistics import mean
from time import perf_counter
from uuid import NAMESPACE_URL, uuid5

from dotenv import dotenv_values
from sqlalchemy import create_engine

from finlytics.access import employee_connection
from finlytics.embeddings import encode
from finlytics.retrieval import search


def evaluate():
    settings = dotenv_values(".local/api.env")
    issuer = settings["OIDC_ISSUER"]
    engine = create_engine(settings["REPORT_DATABASE_URL"])
    cases = json.loads(Path(__file__).with_name("retrieval_cases.json").read_text())
    results = []
    try:
        for case in cases:
            identifier = uuid5(NAMESPACE_URL, issuer + "/" + case["employee"])
            identity = {"issuer": issuer, "subject": str(identifier)}
            vector = encode([case["question"]])[0]
            for method in ("keyword", "vector", "hybrid"):
                with employee_connection(engine, identity) as connection:
                    start = perf_counter()
                    records = search(connection, case["question"], vector, method, limit=3)
                    milliseconds = (perf_counter() - start) * 1000
                ids = [record.evidence_id for record in records]
                relevant = set(case["expected"])
                positions = [rank for rank, key in enumerate(ids, start=1) if key in relevant]
                results.append({
                    **case, "method": method, "returned": ids,
                    "recall_at_3": len(positions) / len(relevant),
                    "reciprocal_rank": 1 / positions[0] if positions else 0,
                    "database_search_ms": round(milliseconds, 2),
                })
    finally:
        engine.dispose()
    Path(".local/retrieval-scores.json").write_text(json.dumps(results, indent=2))
    for method in ("keyword", "vector", "hybrid"):
        group = [row for row in results if row["method"] == method]
        print(method, {metric: round(mean(row[metric] for row in group), 3)
                       for metric in ("recall_at_3", "reciprocal_rank", "database_search_ms")})


if __name__ == "__main__":
    evaluate()

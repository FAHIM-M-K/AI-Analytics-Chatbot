"""Evaluate clause ranking within a known document, before citation selection."""

import argparse
import json
import os
from pathlib import Path
from statistics import mean

from finlytics.evidence.embeddings import MODEL_REVISION, encode
from finlytics.evidence.policy_document import DOCUMENTS, reviewed_clauses, verified_pdf
from finlytics.evidence.retrieval import ranked_clauses

CASES = json.loads(Path(__file__).with_name("retrieval_cases.json").read_text(encoding="utf-8"))


def score(ranking, relevant):
    hits = len(set(ranking[:3]) & relevant)
    first = next((i for i, key in enumerate(ranking, 1) if key in relevant), None)
    return {
        "Hit@1": float(bool(ranking) and ranking[0] in relevant),
        "Precision@3": hits / 3,
        "Recall@3": hits / len(relevant),
        "MRR": 1 / first if first else 0.0,
    }


def rankings(rows):
    result = {"hybrid": [row["evidence_id"] for row in rows]}
    for method in ("keyword", "vector"):
        field = method + "_rank"
        pairs = [(row[field], row["evidence_id"]) for row in rows if row[field] is not None]
        result[method] = [key for _, key in sorted(pairs)]
    return result


def evaluate(conn=None):
    clauses = {doc: reviewed_clauses(verified_pdf(document_id=doc), doc) for doc in CASES}
    questions = [(doc, question, [f"{doc}-v1.{key}" for key in labels])
                 for doc, cases in CASES.items() for question, labels in cases]
    vectors = encode([q for _, q, _ in questions])
    if conn is None:
        import numpy as np
        matrices = {doc: np.asarray(encode([row["content"] for row in records.values()]))
                    for doc, records in clauses.items()}
    results = []
    for (doc, question, labels), vector in zip(questions, vectors, strict=True):
        ids = list(clauses[doc])
        if not labels or not set(labels).issubset(ids):
            raise ValueError(f"Invalid relevance labels for {question}")
        if conn is None:
            # Both vectors are L2 normalized by the production encoder.
            similarities = matrices[doc] @ vector
            ranked = {"vector": [key for _, key in sorted(zip(-similarities, ids, strict=True))]}
        else:
            rows = ranked_clauses(conn, question, vector, DOCUMENTS[doc].digest, ids, limit=len(ids))
            ranked = rankings(rows)
            if set(ranked["vector"]) != set(ids):
                raise RuntimeError(f"Incomplete demo finance index for {doc}. Check seed and access.")
        results.append({"document": doc, "question": question, "relevant": labels, "rankings": ranked})
    metrics = {}
    for method in results[0]["rankings"]:
        values = [score(r["rankings"][method], set(r["relevant"])) for r in results]
        metrics[method] = {k: round(mean(v[k] for v in values), 4) for k in values[0]}
    return {"mode": "offline-vector" if conn is None else "postgres-finance",
            "model_revision": MODEL_REVISION, "questions": len(results), "metrics": metrics, "cases": results}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline-vector", action="store_true", help="Score local PDF embeddings only")
    parser.add_argument("--json", action="store_true", help="Include per-question rankings")
    args = parser.parse_args()
    if args.offline_vector:
        report = evaluate()
    else:
        from sqlalchemy import create_engine
        from deployment.setup import subject
        from finlytics.access import employee_connection, require_scope

        identity = {"issuer": os.environ["OIDC_ISSUER"], "subject": subject("finance")}
        with employee_connection(create_engine(os.environ["REPORT_DATABASE_URL"]), identity) as connection:
            require_scope(connection)
            report = evaluate(connection)
    if not args.json:
        report.pop("cases")
    print(json.dumps(report, indent=2))

"""Rank only the evidence visible to the employee's PostgreSQL transaction."""
import json
import re
from collections import defaultdict
from typing import Literal

from pydantic import BaseModel
from sqlalchemy import text

Method = Literal["keyword", "vector", "hybrid"]


class Evidence(BaseModel):
    evidence_id: str
    content: str
    catalog_revision: str


def search(connection, question: str, vector: list[float], method: Method = "hybrid", limit: int = 5):
    # The RLS policy on reporting.evidence applies before either branch returns rows.
    candidate_limit = limit * 3
    rankings = []
    if method in ("keyword", "hybrid"):
        words = re.findall(r"\w+", question)
        query = " OR ".join(words)
        keyword_rows = connection.execute(text("""
            WITH question AS (SELECT websearch_to_tsquery('english', :query) AS terms)
            SELECT evidence_id, content, catalog_revision
            FROM reporting.evidence, question
            WHERE reporting.evidence.terms @@ question.terms
            ORDER BY ts_rank_cd(reporting.evidence.terms, question.terms) DESC, evidence_id
            LIMIT :limit
        """), {"query": query, "limit": candidate_limit}).mappings()
        rankings.append(list(keyword_rows))
    if method in ("vector", "hybrid"):
        semantic_rows = connection.execute(text("""
            SELECT evidence_id, content, catalog_revision FROM reporting.evidence
            ORDER BY embedding <=> CAST(:embedding AS vector), evidence_id
            LIMIT :limit
        """), {"embedding": json.dumps(vector), "limit": candidate_limit}).mappings()
        rankings.append(list(semantic_rows))

    evidence = {}
    scores = defaultdict(float)
    for ranking in rankings:
        for position, row in enumerate(ranking, start=1):
            key = row["evidence_id"]
            evidence[key] = Evidence.model_validate(row)
            scores[key] += 1 / (60 + position)
    ordered = sorted(evidence, key=lambda key: (-scores[key], key))
    return [evidence[key] for key in ordered[:limit]]


def add_function_signatures(connection, ranked):
    """Always include the callable interface for each retrieved report, subject to RLS."""
    signature_ids = sorted({row.evidence_id.split(".")[0] + ".interface" for row in ranked})
    if not signature_ids:
        return []
    rows = connection.execute(text("""
        SELECT evidence_id, content, catalog_revision FROM reporting.evidence
        WHERE evidence_id = ANY(:ids) ORDER BY evidence_id
    """), {"ids": signature_ids}).mappings()
    signatures = [Evidence.model_validate(row) for row in rows]
    return signatures + [row for row in ranked if row.evidence_id not in signature_ids]

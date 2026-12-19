"""Rank authorized policy clauses with PostgreSQL text search and pgvector."""

import json
import re

from sqlalchemy import text


def search(connection, question, vector, document_hash, allowed_ids):
    keywords = " OR ".join(re.findall(r"\w+", question))
    return (
        connection.execute(
            text("""
            WITH policy AS (
                SELECT * FROM reporting.evidence
                WHERE document_hash = :document_hash AND evidence_id = ANY(:allowed_ids)
            ), query AS (
                SELECT websearch_to_tsquery('english', :keywords) AS terms
            ), rankings AS (
                SELECT evidence_id, dense_rank() OVER (
                    ORDER BY ts_rank_cd(policy.terms, query.terms) DESC
                ) AS position
                FROM policy CROSS JOIN query WHERE policy.terms @@ query.terms
                UNION ALL
                SELECT evidence_id, dense_rank() OVER (
                    ORDER BY embedding OPERATOR(public.<=>) CAST(:vector AS public.vector)
                )
                FROM policy
            )
            SELECT evidence_id FROM rankings
            GROUP BY evidence_id
            ORDER BY sum(1.0 / (60 + position)) DESC, evidence_id
            LIMIT 1
        """),
            {
                "keywords": keywords,
                "vector": json.dumps(vector),
                "document_hash": document_hash,
                "allowed_ids": allowed_ids,
            },
        )
        .mappings()
        .one_or_none()
    )


def load_clauses(connection, document_hash, ids):
    rows = connection.execute(
        text("""
            SELECT evidence_id, page, content, catalog_revision, effective_on
            FROM reporting.evidence
            WHERE document_hash = :hash AND evidence_id = ANY(:ids)
        """),
        {"hash": document_hash, "ids": ids},
    ).mappings()
    return {row["evidence_id"]: row for row in rows}

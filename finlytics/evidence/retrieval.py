"""Rank authorized policy clauses with PostgreSQL text search and pgvector."""

import json
import re

from sqlalchemy import text


def search(connection, question, vector, document_hash, allowed_ids):
    rows = ranked_clauses(connection, question, vector, document_hash, allowed_ids, limit=1)
    return rows[0] if rows else None


def ranked_clauses(connection, question, vector, document_hash, allowed_ids, *, limit):
    """Return fused results and each component rank for the same authorized candidates."""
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
                SELECT evidence_id, 'keyword' AS method, dense_rank() OVER (
                    ORDER BY ts_rank_cd(policy.terms, query.terms) DESC
                ) AS position
                FROM policy CROSS JOIN query WHERE policy.terms @@ query.terms
                UNION ALL
                SELECT evidence_id, 'vector' AS method, dense_rank() OVER (
                    ORDER BY embedding OPERATOR(public.<=>) CAST(:vector AS public.vector)
                )
                FROM policy
            )
            SELECT evidence_id,
                   max(position) FILTER (WHERE method = 'keyword') AS keyword_rank,
                   max(position) FILTER (WHERE method = 'vector') AS vector_rank
            FROM rankings
            GROUP BY evidence_id
            ORDER BY sum(1.0 / (60 + position)) DESC, evidence_id
            LIMIT :limit
        """),
            {
                "keywords": keywords,
                "vector": json.dumps(vector),
                "document_hash": document_hash,
                "allowed_ids": allowed_ids,
                "limit": limit,
            },
        )
        .mappings()
        .all()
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

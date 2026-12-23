"""Verify the published policy and evaluate recorded approvals."""

import json
import re
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import text

from .. import telemetry
from ..access import employee_connection, require_scope
from .embeddings import encode
from .policy_document import (
    DOCUMENTS,
    EFFECTIVE_ON,
    FINANCE_ID,
    MANAGEMENT_READERS,
    PolicyUnavailable,
    reviewed_clauses,
    verified_pdf,
)
from .retrieval import load_clauses, search
from ..query_execution import ClarificationNeeded, resolve_name

POLICIES_ROUTE = "/v1/policies"
SECTION_REFERENCE = re.compile(r"\b(?:section|clause)\s+(\d+\.\d+)\b", re.IGNORECASE)
TOPICS = {
    "close": ("Monthly spend reporting", ("close", "spend")),
    "budget": ("Budget variance", ("budgets",)),
    "product": ("Assigned product costs", ("product-costs",)),
    "scope": ("Invoice totals and department access", ("scope",)),
    "authority": ("Approval authority", ("authority", "independence")),
    "holds": ("Invoice exceptions", ("holds", "credits", "escalation")),
}


def document_clauses(document_id):
    return reviewed_clauses(verified_pdf(document_id=document_id), document_id)


def prepare_policy_index(document_id=FINANCE_ID):
    document = DOCUMENTS[document_id]
    clauses = list(document_clauses(document_id).values())
    vectors = encode([clause["content"] for clause in clauses])
    if len(vectors) != len(clauses) or any(len(vector) != 384 for vector in vectors):
        raise PolicyUnavailable("Invalid policy embedding dimensions.")
    return [
        {
            **clause,
            "version": f"{document_id}-v1",
            "hash": document.digest,
            "effective_on": EFFECTIVE_ON,
            "vector": json.dumps(vector),
            "readers": list(
                MANAGEMENT_READERS
                if clause["evidence_id"].endswith(f".{document.restricted_clause}")
                else document.readers
            ),
        }
        for clause, vector in zip(clauses, vectors, strict=True)
    ]


def publish_policy(conn, records=None):
    if records is None:
        records = prepare_policy_index()
    conn.execute(
        text("""
        INSERT INTO reporting.evidence
            (evidence_id, content, catalog_revision, document_hash, page, effective_on, embedding, readers)
        VALUES (:evidence_id, :content, :version, :hash, :page, :effective_on,
                CAST(:vector AS public.vector), :readers)
        ON CONFLICT (evidence_id) DO UPDATE SET
            content = EXCLUDED.content, catalog_revision = EXCLUDED.catalog_revision,
            document_hash = EXCLUDED.document_hash, page = EXCLUDED.page,
            effective_on = EXCLUDED.effective_on, embedding = EXCLUDED.embedding
    """),
        records,
    )


def approval_decision(invoice):
    if invoice["issued_on"] < EFFECTIVE_ON:
        raise PolicyUnavailable("No verified policy version applies to this invoice date.")
    if invoice["total"] < 0:
        return (
            "separate_review",
            "Credit notes require separate review against the original invoice.",
            "credits",
        )
    status = invoice["review_status"]
    if status in ("pending", "held", "void"):
        descriptions = {
            "pending": "The invoice is awaiting an approval decision.",
            "held": "The invoice remains on hold and has no completed approval decision.",
            "void": "The invoice is void and outside the approval decision for a payable bill.",
        }
        return status, descriptions[status], "holds"
    approver, role = invoice["approved_by"], invoice["approver_role_at_decision"]
    if not approver or not role or not invoice["decided_at"]:
        return "missing", "The approval record is incomplete.", "authority"
    if approver == invoice["requested_by"]:
        return "incorrect", "The requester approved their own invoice.", "independence"
    authorized = role == "Finance director" or (
        role == "Department lead" and invoice["total"] <= Decimal("10000.00")
    )
    if authorized:
        return (
            "valid",
            f"The recorded independent {role} had approval authority for this amount.",
            "authority",
        )
    return "incorrect", f"The recorded {role} lacked approval authority for this amount.", "authority"


def policy_pdf(conn, document_id):
    require_scope(conn)
    document = DOCUMENTS[document_id]
    keys = {f"{document_id}-v1.{clause}" for clause in document.clauses.values()}
    if load_clauses(conn, document.digest, sorted(keys)).keys() != keys:
        raise HTTPException(403, "Access to the complete policy is required")
    return verified_pdf(document_id=document_id)


def review_invoice(conn, plan):
    audience = conn.scalar(text("SELECT audience FROM reporting.current_scope()"))
    if audience not in ("finance", "procurement"):
        return None
    vendor = resolve_name(conn, "vendor", plan.policy_vendor).name if plan.policy_vendor else None
    rows = (
        conn.execute(
            text("SELECT * FROM reporting.invoice_approval(:invoice, :vendor)"),
            {"invoice": plan.invoice_ref, "vendor": vendor},
        )
        .mappings()
        .all()
    )
    if len(rows) > 1:
        raise ClarificationNeeded("Which supplier issued the invoice?")
    return rows[0] if rows else None


def citation(key, page, reviewed, document_id):
    version = f"{document_id}-v1"
    if (
        not page
        or page["catalog_revision"] != version
        or page["effective_on"] != EFFECTIVE_ON
        or page["page"] != reviewed[key]["page"]
        or page["content"] != reviewed[key]["content"]
    ):
        raise PolicyUnavailable("The matching policy clause is unavailable or needs review.")
    return {
        "id": key,
        "excerpt": page["content"],
        "page": page["page"],
        "url": f"{POLICIES_ROUTE}/{document_id}/clauses/{key.removeprefix(version + '.')}",
        "version": version,
        "effective_on": EFFECTIVE_ON.isoformat(),
        "clause": page["content"].splitlines()[0],
        "document_hash": DOCUMENTS[document_id].digest,
    }


def preview_clause(engine, identity, topic, expected_scope=None, *, document_id=FINANCE_ID):
    document = DOCUMENTS[document_id]
    with employee_connection(engine, identity) as conn:
        require_scope(conn, expected_scope)
        key = f"{document_id}-v1.{topic}"
        page = load_clauses(conn, document.digest, [key]).get(key)
    if not page or topic not in document.clauses.values():
        return None
    reviewed = document_clauses(document_id)
    return citation(key, page, reviewed, document_id)


@telemetry.span("evidence.policy")
def answer_policy(engine, identity, plan, question, expected_scope):
    is_review = plan.kind == "invoice_review"
    document_id = FINANCE_ID if is_review else plan.policy_document or FINANCE_ID
    document = DOCUMENTS[document_id]
    version = f"{document_id}-v1"
    reviewed = document_clauses(document_id)
    vector = None if is_review else encode([question])[0]
    rows = []
    with employee_connection(engine, identity) as conn:
        conn.exec_driver_sql("SET LOCAL statement_timeout = '3s'")
        require_scope(conn, expected_scope)
        if is_review:
            summary, rows, clauses = invoice_result(review_invoice(conn, plan))
            ids = [f"{version}.{clause}" for clause in clauses]
        else:
            summary, clauses = TOPICS.get(plan.policy_topic, (document.title, ()))
            allowed_ids = [f"{version}.{clause}" for clause in clauses] or list(reviewed)
            section = SECTION_REFERENCE.search(question)
            if section:
                key = f"{version}.{document.clauses.get(section[1])}"
                if key not in reviewed:
                    raise PolicyUnavailable("The requested procedure clause is unavailable.")
                summary = document.title
                allowed_ids = [key]
            best = search(conn, question, vector, document.digest, allowed_ids)
            if best is None:
                raise PolicyUnavailable("The matching policy clause is unavailable.")
            ids = (
                list(dict.fromkeys((allowed_ids[0], best["evidence_id"])))
                if clauses
                else [best["evidence_id"]]
            )
        pages = load_clauses(conn, document.digest, ids)
        if not is_review:
            ids = [key for key in ids if key in pages]
    citations = [citation(key, pages.get(key), reviewed, document_id) for key in ids]
    return {
        "status": "answered",
        "report": plan.kind,
        "summary": summary,
        "rows": rows,
        "message": "\n\n".join(item["excerpt"] for item in citations),
        "evidence_ids": ids,
        "citations": citations,
        "catalog_revision": version,
        "units": "USD" if rows else None,
        "plan": plan.model_dump(mode="json"),
    }


def invoice_result(invoice):
    if invoice is None:
        return (
            "I can explain the general approval rule. No invoice record is available to review under your current access.",
            [],
            ("authority",),
        )
    outcome, summary, clause = approval_decision(invoice)
    row = {
        "invoice": invoice["invoice_number"],
        "vendor": invoice["vendor"],
        "issued_on": invoice["issued_on"].isoformat(),
        "total": str(invoice["total"]),
        "recorded_role": invoice["approver_role_at_decision"],
        "decided_at": invoice["decided_at"].isoformat() if invoice["decided_at"] else None,
        "verdict": outcome,
    }
    return summary, [row], (clause, "scope")

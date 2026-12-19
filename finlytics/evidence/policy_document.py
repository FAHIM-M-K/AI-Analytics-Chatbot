"""Load the reviewed vendor policy and index its numbered clauses."""

import os
import re
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from hashlib import sha256
from io import BytesIO
from pathlib import Path

from pypdf import PdfReader

FINANCE_ID = "vendor-spend-close"
VERSION = f"{FINANCE_ID}-v1"
DOCUMENT_HASH = "45a734e9cc263d71bc9ad7f63d3d8490490eaf23da3d33f7cf74e994f7ccec2a"
EFFECTIVE_ON = date(2025, 1, 1)
PROCEDURE_READERS = ("audience:finance", "audience:department", "audience:procurement")
CLAUSES = {
    "1.1": "close",
    "1.2": "spend",
    "1.3": "budgets",
    "1.4": "product-costs",
    "2.1": "scope",
    "2.2": "authority",
    "2.3": "independence",
    "2.4": "holds",
    "2.5": "credits",
    "2.6": "escalation",
}


@dataclass(frozen=True)
class Document:
    title: str
    filename: str
    digest: str
    clauses: dict[str, str]
    readers: tuple[str, ...]
    pages: int = 1
    restricted_clause: str | None = None


MANAGEMENT_READERS = ("audience:regional", "audience:finance")
DOCUMENTS = {
    FINANCE_ID: Document(
        "Vendor Spend and Month-End Close",
        "vendor_spend_and_month_end_close.pdf",
        DOCUMENT_HASH,
        CLAUSES,
        PROCEDURE_READERS,
        pages=2,
    ),
    "hosting-variance": Document(
        "Hosting Cost Allocation and Variance Review",
        "hosting_cost_variance_review.pdf",
        "5c5bfe85f6fca0cc629c64fe96974c0b91a14570716402f9287b681cb8a15555",
        {
            "1.1": "reconciliation",
            "1.2": "rate-and-usage",
            "1.3": "shared-costs",
            "1.4": "escalation",
        },
        ("department:Engineering", "audience:finance"),
    ),
    "pipeline-review": Document(
        "Pipeline Review and Deal Handoff",
        "pipeline_review_and_deal_handoff.pdf",
        "4aa499ac20459c7ed491c7604216137d6ab1a5ecbb8567592d6739d93ce70846",
        {
            "1.1": "snapshot",
            "1.2": "movement",
            "1.3": "handoff",
            "1.4": "manager-review",
        },
        ("audience:sales", *MANAGEMENT_READERS),
        restricted_clause="manager-review",
    ),
}
SECTION = re.compile(r"^(\d+)\.\s+\S")
CLAUSE = re.compile(r"^(\d+\.\d+)\s+\S")
FOOTER = re.compile(r"^(?:FIN-AP-01\b|(?:ENG|SAL)-01\b|Page \d+\b)")


class PolicyUnavailable(ValueError):
    pass


def verify_hash(data, document_id=FINANCE_ID):
    if sha256(data).hexdigest() != DOCUMENTS[document_id].digest:
        raise PolicyUnavailable("The procedure PDF needs review.")


def policy_path(document_id=FINANCE_ID):
    override = os.getenv("FINLYTICS_POLICY_PDF") if document_id == FINANCE_ID else None
    return (
        Path(override)
        if override
        else (Path(__file__).resolve().parents[2] / "reporting/policies" / DOCUMENTS[document_id].filename)
    )


def verified_pdf(path=None, *, document_id=FINANCE_ID):
    try:
        data = (path or policy_path(document_id)).read_bytes()
    except OSError as error:
        raise PolicyUnavailable("The procedure PDF is unavailable.") from error
    verify_hash(data, document_id)
    return data


@lru_cache(maxsize=3)
def reviewed_clauses(data, document_id=FINANCE_ID):
    verify_hash(data, document_id)
    pages = PdfReader(BytesIO(data)).pages
    if len(pages) != DOCUMENTS[document_id].pages:
        raise PolicyUnavailable("The procedure PDF has the wrong page count.")
    return extract_clauses((page.extract_text() or "" for page in pages), document_id)


def extract_clauses(pages, document_id=FINANCE_ID):
    clauses = DOCUMENTS[document_id].clauses
    version = f"{document_id}-v1"
    sections = {}
    current = None
    in_body = False
    for page_number, page in enumerate(pages, 1):
        for line in page.splitlines():
            line = " ".join(line.split())
            if not line or line == "Finance Operations" or FOOTER.match(line):
                continue
            if SECTION.match(line):
                in_body = True
                current = None
            elif in_body and (match := CLAUSE.match(line)) and match[1] in clauses:
                current = match[1]
                if current in sections:
                    raise PolicyUnavailable(f"Unexpected policy clause {current}.")
                sections[current] = (page_number, [line])
            elif current:
                sections[current][1].append(line)

    if sections.keys() != clauses.keys() or any(len(lines) < 2 for _, lines in sections.values()):
        raise PolicyUnavailable("The PDF is missing one or more reviewed clauses.")
    return {
        f"{version}.{clauses[number]}": {
            "evidence_id": f"{version}.{clauses[number]}",
            "page": page,
            "content": "\n".join(lines),
        }
        for number, (page, lines) in sections.items()
    }

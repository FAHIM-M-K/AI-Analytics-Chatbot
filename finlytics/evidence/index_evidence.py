"""Publish the reviewed evidence atomically. Run after applying migrations."""
import hashlib
import json
import os

from sqlalchemy import create_engine, text

from .embeddings import MODEL_NAME, MODEL_REVISION, encode
from ..reports import CATALOG, REPORTING_DIR, SIGNATURES


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def reviewed_records():
    examples = json.loads((REPORTING_DIR / "retrieval_examples.json").read_text(encoding="utf-8"))
    for report, metric in CATALOG["metrics"].items():
        sections = {
            "definition": " ".join([metric["population"], metric["calculation"], metric["units"]]),
            "interface": SIGNATURES[report],
            "dates": metric["parameters"] + " Through a day means before midnight starting the next UTC day.",
            "relationship": examples[report]["relationship"],
            "example": examples[report]["example"],
            "missing": metric["missing"],
        }
        for section, description in sections.items():
            content = f"{report} {section}. {description}"
            yield {
                "id": f"{report}.{section}",
                "report": report,
                "content": content,
                "hash": fingerprint(f"{MODEL_NAME}:{MODEL_REVISION}:{content}"),
            }


def publish(engine):
    records = list(reviewed_records())
    manifest = [(row["id"], row["hash"]) for row in records]
    revision = fingerprint(json.dumps([CATALOG["version"], manifest]))
    with engine.begin() as connection:
        connection.execute(text("SELECT pg_advisory_xact_lock(7341004)"))
        existing = dict(connection.execute(text(
            "SELECT evidence_id, content_hash FROM reporting.evidence"
        )).tuples().all())
        changed = [row for row in records if existing.get(row["id"]) != row["hash"]]
        if changed:
            vectors = encode([row["content"] for row in changed])
            for row, vector in zip(changed, vectors, strict=True):
                connection.execute(text("""
                    INSERT INTO reporting.evidence
                        (evidence_id, report_id, content, content_hash, catalog_revision, embedding)
                    VALUES (:id, :report, :content, :hash, :revision, CAST(:vector AS vector))
                    ON CONFLICT (evidence_id) DO UPDATE SET content = excluded.content,
                        report_id = excluded.report_id, content_hash = excluded.content_hash,
                        catalog_revision = excluded.catalog_revision, embedding = excluded.embedding
                """), {**row, "revision": revision, "vector": json.dumps(vector)})
        ids = [row["id"] for row in records]
        connection.execute(text("DELETE FROM reporting.evidence WHERE NOT (evidence_id = ANY(:ids))"), {"ids": ids})
        connection.execute(text("UPDATE reporting.evidence SET catalog_revision = :r WHERE catalog_revision <> :r"),
                           {"r": revision})
    return {"revision": revision, "records": len(records), "embedded": len(changed)}


if __name__ == "__main__":
    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        print(publish(engine))
    finally:
        engine.dispose()

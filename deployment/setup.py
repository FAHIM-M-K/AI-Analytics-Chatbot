"""Initialize an isolated release database and a matching Keycloak realm."""

import json
import os
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from alembic import command
from alembic.config import Config
from psycopg import sql
from psycopg.types.json import Jsonb
from sqlalchemy import create_engine

from finlytics.evidence.policy_document import DOCUMENTS
from finlytics.evidence.policy import prepare_policy_index, publish_policy
from scripts.generate_data import CUTOFF, LAST, generate

EMPLOYEES = {
    "finance": (1, "finance", None),
    "engineering": (2, "department", None),
    "sales_east": (5, "sales", None),
    "sales_west": (7, "sales", None),
    "procurement": (3, "procurement", None),
    "manager": (4, "regional", "East"),
}
CLIENT_ID = "finlytics-web"


def subject(username):
    return str(uuid5(NAMESPACE_URL, f"finlytics-release/{username}"))


def write_realm(path, origin, password):
    clients = []
    for client_id, redirect in (
        (CLIENT_ID, "/"),
        ("finlytics-docs", "/docs/oauth2-redirect"),
    ):
        clients.append(
            {
                "clientId": client_id,
                "publicClient": True,
                "standardFlowEnabled": True,
                "directAccessGrantsEnabled": False,
                "redirectUris": [origin + redirect],
                "webOrigins": [origin],
                "attributes": {
                    "pkce.code.challenge.method": "S256",
                    "post.logout.redirect.uris": origin + "/",
                },
                "protocolMappers": [
                    {
                        "name": "Finlytics API audience",
                        "protocol": "openid-connect",
                        "protocolMapper": "oidc-audience-mapper",
                        "config": {
                            "included.custom.audience": "finlytics-api",
                            "access.token.claim": "true",
                        },
                    }
                ],
            }
        )
    realm = {
        "realm": "finlytics",
        "enabled": True,
        "sslRequired": "external",
        "registrationAllowed": False,
        "accessTokenLifespan": 300,
        "clients": clients,
        "users": [
            {
                "id": subject(username),
                "username": username,
                "firstName": username.title(),
                "lastName": "Analyst",
                "email": f"{username}@finlytics.example",
                "emailVerified": True,
                "enabled": True,
                "credentials": [{"type": "password", "value": password, "temporary": False}],
            }
            for username in EMPLOYEES
        ],
    }
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(realm), encoding="utf-8")
    temporary.replace(path)


def seed(connection, profile, number=42):
    """Caller owns the transaction. Never mix different releases in one database."""
    db = connection.connection.driver_connection
    with db.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(7341008)")
        cur.execute("SET LOCAL TIME ZONE 'UTC'")
        cur.execute("SET LOCAL search_path = ingestion, pg_catalog")
        version = "sales-spending-2"
        cur.execute("SELECT profile,seed,version,counts FROM app.dataset")
        existing = cur.fetchone()
        if existing and existing[:3] != (profile, number, version):
            raise ValueError("Use a fresh database for a different seed or profile")
        if existing:
            counts = existing[3]
        else:
            rows = generate(profile, number)
            counts = {name: len(batch) for name, batch in rows.items()}
            for table, batch in rows.items():
                with cur.copy(sql.SQL("COPY {} FROM STDIN").format(sql.Identifier(table))) as stream:
                    for row in batch:
                        stream.write_row(row)
        for table, count in counts.items():
            cur.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table)))
            if cur.fetchone()[0] != count:
                raise ValueError(f"Incomplete dataset: {table}")
        cur.execute(
            """
            SELECT 'invoice' FROM vendor_invoices i LEFT JOIN expense_entries e USING(invoice_id)
            GROUP BY i.invoice_id HAVING CASE WHEN i.review_status='validated'
                THEN sum(e.amount) IS DISTINCT FROM i.total ELSE count(e.expense_id)>0 END
            UNION ALL
            SELECT 'contract' FROM opportunity_history h LEFT JOIN contracts c USING(opportunity_id)
            LEFT JOIN contract_lines l USING(contract_id) WHERE h.stage='won'
            GROUP BY h.event_id HAVING sum(units*term_months*agreed_unit_price) IS DISTINCT FROM h.estimated_value
            UNION ALL
            SELECT 'revenue' FROM contract_lines l JOIN contracts c USING(contract_id)
            LEFT JOIN revenue_entries r USING(line_id)
            GROUP BY l.line_id,c.starts_on,c.ends_before
            HAVING sum(r.amount) IS DISTINCT FROM l.units*l.agreed_unit_price*
                (SELECT count(*) FROM generate_series(c.starts_on::timestamp,
                least(c.ends_before-1,%s::date)::timestamp,interval '1 month') AS m
                WHERE m<c.starts_on + l.term_months*interval '1 month')
            UNION ALL
            SELECT 'future posting' FROM (
                SELECT posted_at FROM revenue_entries UNION ALL SELECT posted_at FROM expense_entries
            ) p WHERE posted_at>=%s
        """,
            (LAST, CUTOFF),
        )
        invalid = cur.fetchone()
        if invalid:
            raise ValueError(f"Failed reconciliation: {invalid[0]}")
        if not existing:
            cur.execute(
                "INSERT INTO app.dataset(profile,seed,version,cutoff,last_month,counts) VALUES (%s,%s,%s,%s,%s,%s)",
                (profile, number, version, CUTOFF, LAST, Jsonb(counts)),
            )
        return counts


SERVICE_ROLES = {
    "finlytics_report": "fin_report_api",
    "finlytics_jobs": "fin_job_store",
    "finlytics_audit": "fin_audit_writer",
}


def configure_service_roles(connection, password, roles=SERVICE_ROLES):
    with connection.connection.driver_connection.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(7341008)")
        for username, role in roles.items():
            login = sql.Identifier(username)
            cur.execute("SELECT EXISTS(SELECT 1 FROM pg_roles WHERE rolname=%s)", (username,))
            if not cur.fetchone()[0]:
                cur.execute(sql.SQL("CREATE ROLE {} LOGIN").format(login))
            cur.execute(sql.SQL("GRANT {} TO {}").format(sql.Identifier(role), login))
            cur.execute(sql.SQL("ALTER ROLE {} PASSWORD {}").format(login, sql.Literal(password)))


def connect_demo_identities(connection, issuer):
    with connection.connection.driver_connection.cursor() as cur:
        cur.executemany(
            """INSERT INTO app.analytics_identity
               (issuer,subject,employee_id,audience,region) VALUES (%s,%s,%s,%s,%s)
               ON CONFLICT (issuer,subject) DO NOTHING""",
            [(issuer, subject(name), *scope) for name, scope in EMPLOYEES.items()],
        )


def main():
    command.upgrade(Config("alembic.ini"), "head")
    profile = os.getenv("FINLYTICS_SEED")
    policy_index = [clause for document_id in DOCUMENTS for clause in prepare_policy_index(document_id)]
    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        with engine.begin() as connection:
            publish_policy(connection, policy_index)
            password = os.getenv("RELEASE_SERVICE_PASSWORD")
            if password:
                configure_service_roles(connection, password)
            if profile:
                print(seed(connection, profile))
                if os.getenv("OIDC_ISSUER"):
                    connect_demo_identities(connection, os.environ["OIDC_ISSUER"])
    finally:
        engine.dispose()
    if profile and os.getenv("RELEASE_DEMO_PASSWORD"):
        write_realm(
            Path("/realm/finlytics-realm.json"),
            os.environ["RELEASE_APP_ORIGIN"],
            os.environ["RELEASE_DEMO_PASSWORD"],
        )


if __name__ == "__main__":
    main()

"""Initialize an isolated release database and a matching Keycloak realm."""
import json
import os
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from alembic import command
from alembic.config import Config
from psycopg import sql
from sqlalchemy import create_engine, text

from finlytics.evidence.index_evidence import publish
from scripts.generate_data import COLUMNS, row_batches

EMPLOYEES = {"payments": "payments", "finance": "finance", "product": "product"}
CLIENT_ID = "finlytics-web"


def subject(username):
    return str(uuid5(NAMESPACE_URL, f"finlytics-release/{username}"))


def write_realm(path, origin, password):
    clients = []
    for client_id, redirect in (
        (CLIENT_ID, "/"),
        ("finlytics-docs", "/docs/oauth2-redirect"),
    ):
        clients.append({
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
            "protocolMappers": [{
                "name": "Finlytics API audience",
                "protocol": "openid-connect",
                "protocolMapper": "oidc-audience-mapper",
                "config": {
                    "included.custom.audience": "finlytics-api",
                    "access.token.claim": "true",
                },
            }],
        })
    realm = {
        "realm": "finlytics",
        "enabled": True,
        "sslRequired": "external",
        "registrationAllowed": False,
        "accessTokenLifespan": 300,
        "clients": clients,
        "users": [{
            "id": subject(username),
            "username": username,
            "firstName": username.title(),
            "lastName": "Analyst",
            "email": f"{username}@finlytics.example",
            "emailVerified": True,
            "enabled": True,
            "credentials": [{"type": "password", "value": password, "temporary": False}],
        } for username in EMPLOYEES],
    }
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(realm), encoding="utf-8")
    temporary.replace(path)


def seed(connection):
    if connection.scalar(text("SELECT EXISTS (SELECT FROM ingestion.account)")):
        return
    db = connection.connection.driver_connection
    with db.cursor() as cursor:
        for table, rows in row_batches():
            columns = sql.SQL(", ").join(map(sql.Identifier, COLUMNS[table].split(",")))
            with cursor.copy(
                sql.SQL("COPY ingestion.{} ({}) FROM STDIN").format(sql.Identifier(table), columns)
            ) as copy:
                for row in rows:
                    copy.write_row(row)


def configure_database(engine, issuer, password):
    roles = {
        "finlytics_report": "fin_report_api",
        "finlytics_audit": "fin_audit_writer",
        "finlytics_jobs": "fin_job_store",
    }
    with engine.begin() as connection:
        connection.execute(text("SELECT pg_advisory_xact_lock(7341008)"))
        db = connection.connection.driver_connection
        for login, group in roles.items():
            if not connection.scalar(text("SELECT 1 FROM pg_roles WHERE rolname=:login"), {"login": login}):
                db.execute(sql.SQL("CREATE ROLE {} LOGIN IN ROLE {}").format(
                    sql.Identifier(login), sql.Identifier(group)
                ))
            db.execute(sql.SQL("ALTER ROLE {} PASSWORD {}").format(
                sql.Identifier(login), sql.Literal(password)
            ))
        seed(connection)
        connection.execute(text("""
            INSERT INTO app.employee (issuer, subject, team)
            VALUES (:issuer, :subject, :team)
            ON CONFLICT (issuer, subject) DO NOTHING
        """), [{"issuer": issuer, "subject": subject(user), "team": team} for user, team in EMPLOYEES.items()])


def main():
    command.upgrade(Config("alembic.ini"), "head")
    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        configure_database(engine, os.environ["OIDC_ISSUER"], os.environ["RELEASE_SERVICE_PASSWORD"])
        print(publish(engine))
    finally:
        engine.dispose()
    write_realm(Path("/realm/finlytics-realm.json"), os.environ["RELEASE_APP_ORIGIN"], os.environ["RELEASE_DEMO_PASSWORD"])


if __name__ == "__main__":
    main()

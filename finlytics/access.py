"""A report read sees one employee and one consistent database snapshot."""

from contextlib import contextmanager

from fastapi import HTTPException
from sqlalchemy import text

from .reports import authorized_scope


@contextmanager
def employee_connection(engine, identity):
    with engine.begin() as connection:
        connection.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        protected = connection.execute(
            text("""
            SELECT row_security_active('reporting.evidence'::regclass),
                   set_config('fin.issuer', :issuer, true),
                   set_config('fin.subject', :subject, true)
        """),
            identity,
        ).scalar_one()
        if not protected:
            raise HTTPException(503, "The reporting connection must enforce row-level security")
        yield connection


def permissions(db, employee):
    with employee_connection(db, employee) as conn:
        return authorized_scope(conn)


def check_scope(job, scope):
    team, reports, access_scope = scope
    if (
        not access_scope
        or access_scope != job["access_scope"]
        or team != job["department"]
        or not set(job["required_reports"]).issubset(reports)
    ):
        raise HTTPException(403, "Access to this investigation has changed")


def require_scope(conn, expected_scope=None):
    team, reports, scope = authorized_scope(conn)
    if not scope:
        raise HTTPException(403, "Missing analytics access")
    if expected_scope is not None and scope != expected_scope:
        raise HTTPException(403, "Access to this investigation has changed")
    return team, reports, scope

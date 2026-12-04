"""A report read sees one employee and one consistent database snapshot."""
from contextlib import contextmanager

from sqlalchemy import text


@contextmanager
def employee_connection(engine, identity):
    with engine.begin() as connection:
        connection.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        connection.execute(text("""
            SELECT set_config('fin.issuer', :issuer, true),
                   set_config('fin.subject', :subject, true)
        """), identity)
        yield connection

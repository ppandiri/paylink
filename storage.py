"""Database transactions, schema versions and the durable outbox."""
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from flask import current_app


def now():
    return int(time.time())


class Database:
    def __init__(self, connection, postgres):
        self.connection = connection
        self.postgres = postgres
        self.lock = " FOR UPDATE" if postgres else ""

    def execute(self, sql, params=()):
        return self.connection.execute(sql.replace("?", "%s") if self.postgres else sql, params)


@contextmanager
def db(write=False):
    url = current_app.config["DATABASE_URL"]
    if url:
        import psycopg
        from psycopg.rows import dict_row

        connection = psycopg.connect(url, row_factory=dict_row, connect_timeout=5)
    else:
        connection = sqlite3.connect(current_app.config["DATABASE"], timeout=10)
        connection.row_factory = sqlite3.Row
    try:
        with connection:
            if not url:
                connection.execute("PRAGMA foreign_keys = ON")
                if write:
                    connection.execute("BEGIN IMMEDIATE")
            yield Database(connection, bool(url))
    finally:
        connection.close()


def migrate():
    with db(write=True) as conn:
        if conn.postgres:
            conn.execute("SELECT pg_advisory_xact_lock(78431909)")
        conn.execute("CREATE TABLE IF NOT EXISTS schema_versions (version TEXT PRIMARY KEY)")
        for path in sorted(Path(__file__).with_name("migrations").glob("*.sql")):
            if conn.execute("SELECT 1 FROM schema_versions WHERE version=?", (path.name,)).fetchone():
                continue
            for statement in path.read_text().split(";"):
                if statement.strip():
                    conn.execute(statement)
            conn.execute("INSERT INTO schema_versions VALUES (?)", (path.name,))
        mode = current_app.config["PAYLINK_MODE"]
        conn.execute("INSERT INTO deployment_environment VALUES (1,?) ON CONFLICT(singleton) DO NOTHING", (mode,))
        check_environment(conn)


def check_environment(conn):
    row = conn.execute("SELECT mode FROM deployment_environment WHERE singleton=1").fetchone()
    if not row or row["mode"] != current_app.config["PAYLINK_MODE"]:
        raise RuntimeError("Use a separate database for each Paylink environment")


def audit(conn, merchant, action, subject):
    conn.execute("INSERT INTO audit_events(merchant, action, subject, created) VALUES (?,?,?,?)",
                 (merchant, action, subject, now()))


def enqueue(conn, merchant, kind, subject, key, delay=0, data=None):
    conn.execute(
        "INSERT INTO jobs(merchant, kind, subject, job_key, due, data) VALUES (?,?,?,?,?,?) "
        "ON CONFLICT(job_key) DO NOTHING",
        (merchant, kind, subject, key, now() + delay, data),
    )

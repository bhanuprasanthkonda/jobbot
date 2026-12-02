from jobbot import db


def test_migrate_is_idempotent(conn):
    assert db.pending_migrations(conn) == []
    assert db.migrate(conn) == []
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"postings", "scores", "tailored", "applications", "companies", "model_usage"} <= tables

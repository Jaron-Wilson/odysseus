"""app.db runs in WAL mode with a busy timeout (core/database.py set_sqlite_pragma).

Asked for 2026-11-29 (server-side speed): with the default rollback journal a
reader waited on every writer, so the sidebar's chat list stalled while a chat
stream saved its reply, and a second writer failed with "database is locked"
at once instead of waiting.
"""
import sqlite3
import threading

from sqlalchemy import create_engine, text

import core.database  # noqa: F401  (registers the connect listener on every Engine)


def _pragma(engine, name):
    with engine.connect() as c:
        return c.execute(text(f"PRAGMA {name}")).scalar()


def test_an_on_disk_database_is_in_wal_mode_with_a_busy_timeout(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path / 'app.db'}", connect_args={"check_same_thread": False})
    assert _pragma(eng, "journal_mode") == "wal"
    assert _pragma(eng, "busy_timeout") == core.database.SQLITE_BUSY_TIMEOUT_MS
    assert _pragma(eng, "foreign_keys") == 1
    assert _pragma(eng, "synchronous") == 1           # NORMAL
    eng.dispose()


def test_an_in_memory_database_is_left_alone():
    eng = create_engine("sqlite://")
    assert _pragma(eng, "journal_mode") == "memory"
    assert _pragma(eng, "foreign_keys") == 1
    eng.dispose()


def test_a_reader_is_not_blocked_by_an_open_write_transaction(tmp_path):
    path = tmp_path / "app.db"
    eng = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    with eng.begin() as c:
        c.execute(text("CREATE TABLE t (x INTEGER)"))
        c.execute(text("INSERT INTO t VALUES (1)"))
    writer = eng.raw_connection()
    try:
        cur = writer.cursor()
        cur.execute("BEGIN IMMEDIATE")
        cur.execute("INSERT INTO t VALUES (2)")
        got = {}

        def read():
            r = sqlite3.connect(str(path), timeout=0)
            got["n"] = r.execute("SELECT count(*) FROM t").fetchone()[0]
            r.close()

        th = threading.Thread(target=read)
        th.start()
        th.join(5)
        assert got.get("n") == 1          # the committed row, read without waiting
        writer.rollback()
    finally:
        writer.close()
        eng.dispose()


def test_wal_can_be_turned_off(tmp_path, monkeypatch):
    monkeypatch.setattr(core.database, "SQLITE_WAL", False)
    eng = create_engine(f"sqlite:///{tmp_path / 'app.db'}")
    assert _pragma(eng, "journal_mode") == "delete"
    eng.dispose()

import sqlite3
from pathlib import Path

import pytest

from utils.db import close_all_pools, open_db_connection


def test_open_db_connection_pooling_and_pragmas(tmp_path: Path):
    db_path = tmp_path / "test.db"
    with open_db_connection(db_path) as conn:
        conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute("INSERT INTO users (name) VALUES ('Alice')")

    # Second open returns pooled connection
    with open_db_connection(db_path) as conn:
        row = conn.execute("SELECT name FROM users WHERE id = 1").fetchone()
        assert row["name"] == "Alice"
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert mode.lower() == "wal"


def test_open_db_connection_nested_rollback(tmp_path: Path):
    db_path = tmp_path / "test_nested.db"
    with open_db_connection(db_path) as conn:
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, title TEXT)")

    # Test that an exception in outer block rolls back everything, including nested block
    with pytest.raises(RuntimeError), open_db_connection(db_path) as conn1:
        conn1.execute("INSERT INTO items (title) VALUES ('Outer 1')")
        with open_db_connection(db_path) as conn2:
            conn2.execute("INSERT INTO items (title) VALUES ('Inner')")
        raise RuntimeError("Outer failure")

    with open_db_connection(db_path) as conn:
        count = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        assert count == 0


def test_open_db_connection_nested_commit(tmp_path: Path):
    db_path = tmp_path / "test_nested_commit.db"
    with open_db_connection(db_path) as conn:
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, title TEXT)")

    with open_db_connection(db_path) as conn1:
        conn1.execute("INSERT INTO items (title) VALUES ('Outer')")
        with open_db_connection(db_path) as conn2:
            conn2.execute("INSERT INTO items (title) VALUES ('Inner')")

    with open_db_connection(db_path) as conn:
        rows = [r[0] for r in conn.execute("SELECT title FROM items ORDER BY id ASC").fetchall()]
        assert rows == ["Outer", "Inner"]


def test_close_all_pools(tmp_path: Path):
    db_path = tmp_path / "test_close.db"
    with open_db_connection(db_path) as conn:
        conn.execute("CREATE TABLE t (x INT)")
        conn.execute("INSERT INTO t VALUES (42)")

    close_all_pools()

    # Re-opening establishes a valid fresh connection
    with open_db_connection(db_path) as conn:
        val = conn.execute("SELECT x FROM t").fetchone()[0]
        assert val == 42


def test_dead_thread_connections_cleanup(tmp_path: Path):
    import threading

    from utils.db import _registry_lock, _thread_conns

    db_path = tmp_path / "test_dead_thread.db"
    worker_tid = None

    def worker():
        nonlocal worker_tid
        worker_tid = threading.get_ident()
        with open_db_connection(db_path) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS test_t (id INT)")

    t = threading.Thread(target=worker)
    t.start()
    t.join()

    # The worker thread is now dead. Calling open_db_connection on current thread prunes dead thread conns.
    with open_db_connection(db_path) as conn:
        conn.execute("SELECT 1")

    with _registry_lock:
        assert worker_tid not in _thread_conns


def test_open_db_connection_inner_savepoint_rollback(tmp_path: Path):
    db_path = tmp_path / "test_sp.db"
    with open_db_connection(db_path) as conn:
        conn.execute("CREATE TABLE records (id INTEGER PRIMARY KEY, val TEXT)")

    with open_db_connection(db_path) as conn1:
        conn1.execute("INSERT INTO records (val) VALUES ('outer')")
        try:
            with open_db_connection(db_path) as conn2:
                conn2.execute("INSERT INTO records (val) VALUES ('inner_fail')")
                raise ValueError("Inner error")
        except ValueError:
            pass
        conn1.execute("INSERT INTO records (val) VALUES ('outer_after')")

    with open_db_connection(db_path) as conn:
        rows = [r[0] for r in conn.execute("SELECT val FROM records ORDER BY id ASC").fetchall()]
        assert rows == ["outer", "outer_after"]


@pytest.mark.skipif(
    not hasattr(sqlite3.Connection, "enable_load_extension"), reason="this Python cannot load SQLite extensions"
)
def test_sqlite_vec_loaded(tmp_path: Path):
    db_path = tmp_path / "test_vec.db"
    with open_db_connection(db_path) as conn:
        version = conn.execute("SELECT vec_version()").fetchone()[0]
        assert version.startswith("v")


# Memory's meaning search needs sqlite-vec. On CI's macOS runner, uv picked python.org's Python, which
# cannot load SQLite extensions; the load failed with no message and six recall tests failed instead.


def test_vector_search_loads_on_this_python() -> None:
    """If this fails, north and its tests run on a Python that cannot load SQLite extensions: use uv's own."""
    from utils.db import load_vector_search

    conn = sqlite3.connect(":memory:")
    assert load_vector_search(conn) == ""
    distance = conn.execute("SELECT vec_distance_cosine('[1, 0]', '[1, 0]')").fetchone()[0]
    assert distance == pytest.approx(0.0)


def test_a_python_that_cannot_load_extensions_says_why_once(monkeypatch, caplog) -> None:
    import utils.db as db

    class NoExtensions:  # python.org's macOS sqlite3.Connection has no enable_load_extension
        pass

    monkeypatch.setattr(db, "_vector_search_warned", False)
    with caplog.at_level("WARNING", logger="utils.db"):
        first = db.load_vector_search(NoExtensions())  # type: ignore[arg-type]
        second = db.load_vector_search(NoExtensions())  # type: ignore[arg-type]

    assert first == second == db.VECTOR_SEARCH_FIX
    assert "--managed-python" in first
    assert [record.getMessage() for record in caplog.records].count(f"Vector search is off: {first}") == 1

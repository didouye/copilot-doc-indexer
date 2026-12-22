from indexer import db



def test_connection_is_safe_across_threads(tmp_path):
    """Web requests and the indexing thread must not share one SQLite transaction state."""
    import threading
    conn = db.connect(tmp_path / "app.db")
    for i in range(300):
        conn.execute("INSERT INTO events(ts, level, message) VALUES(?,?,?)", (i, "info", "x"))
    conn.commit()
    errors = []

    def reader():
        try:
            for _ in range(200):
                for _row in conn.execute("SELECT * FROM events"):
                    pass
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    def writer():
        try:
            for i in range(200):
                conn.execute("UPDATE events SET message=? WHERE id=?", (str(i), i % 50 + 1))
                conn.commit()
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    ts = [threading.Thread(target=f) for f in (reader, writer, reader, writer)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert errors == []
    # an unfinished transaction in one thread does not leak into another one
    conn.execute("UPDATE events SET message='uncommitted' WHERE id=1")
    seen = []
    t = threading.Thread(target=lambda: seen.append(conn.execute("SELECT message FROM events WHERE id=1").fetchone()[0]))
    t.start(); t.join()
    assert seen[0] != "uncommitted"
    conn.rollback()

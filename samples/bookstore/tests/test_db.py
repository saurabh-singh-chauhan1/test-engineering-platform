from bookstore.db import connect


def test_connect_creates_the_tables(tmp_path):
    conn = connect(str(tmp_path / "shop.db"))
    names = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"books", "orders", "order_lines"} <= names

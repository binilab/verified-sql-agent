import pytest


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT COUNT(*) FROM orders",
        "SELECT order_status, COUNT(*) AS n FROM orders GROUP BY order_status ORDER BY n DESC",
        "WITH t AS (SELECT order_id FROM orders) SELECT COUNT(*) FROM t",
        "SELECT o.order_id FROM orders o JOIN customers c ON o.customer_id = c.customer_id",
        "SELECT order_id FROM orders UNION SELECT order_id FROM order_items",
        "SELECT strftime('%Y-%m', order_purchase_timestamp) AS m, COUNT(*) FROM orders GROUP BY m",
        "SELECT COUNT(*) FROM orders;",
    ],
)
def test_valid_read_queries_pass(guard, sql):
    report = guard.check(sql)
    assert report.ok, report.feedback()


@pytest.mark.parametrize(
    ("sql", "code"),
    [
        ("", "EMPTY_SQL"),
        ("SELEC * FROM orders", "SYNTAX_ERROR"),
        ("SELECT 1; DROP TABLE orders", "MULTIPLE_STATEMENTS"),
        ("DELETE FROM orders", "NOT_READ_ONLY"),
        ("UPDATE orders SET order_status = 'canceled'", "NOT_READ_ONLY"),
        ("INSERT INTO sellers VALUES ('x', '0', 'a', 'SP')", "NOT_READ_ONLY"),
        ("DROP TABLE orders", "NOT_READ_ONLY"),
        ("CREATE TABLE t (a INT)", "NOT_READ_ONLY"),
        ("ATTACH DATABASE 'other.db' AS other", "NOT_READ_ONLY"),
        ("PRAGMA query_only = OFF", "NOT_READ_ONLY"),
        ("VACUUM", "NOT_READ_ONLY"),
        ("WITH t AS (SELECT 1) DELETE FROM orders", "NOT_READ_ONLY"),
        ("SELECT load_extension('evil.so')", "FORBIDDEN_FUNCTION"),
        ("SELECT name FROM pragma_table_info('orders')", "FORBIDDEN_FUNCTION"),
        ("SELECT * FROM sqlite_master", "UNKNOWN_TABLE"),
        (
            "SELECT * FROM sqlite_master "
            "WHERE EXISTS (WITH sqlite_master AS (SELECT 1) SELECT 1 FROM sqlite_master)",
            "UNKNOWN_TABLE",
        ),
        ("SELECT * FROM order", "UNKNOWN_TABLE"),
        ("SELECT * FROM ordr", "UNKNOWN_TABLE"),
        ("SELECT customer_uniq_id FROM customers", "UNKNOWN_COLUMN"),
        ("SELECT o.price FROM orders o", "UNKNOWN_COLUMN"),
    ],
)
def test_unsafe_or_invalid_queries_are_blocked(guard, sql, code):
    report = guard.check(sql)
    assert not report.ok
    assert code in report.codes(), report.feedback()


def test_unknown_names_come_with_suggestions(guard):
    # 비슷한 이름을 알려줘야 LLM이 한 번에 고칠 수 있다.
    assert "orders" in guard.check("SELECT * FROM ordr").feedback()
    assert (
        "customers.customer_unique_id"
        in guard.check("SELECT customer_uniq_id FROM customers").feedback()
    )


def test_ambiguous_column_is_reported(guard):
    report = guard.check(
        "SELECT order_id FROM orders o JOIN order_items i ON o.order_id = i.order_id"
    )
    assert report.codes() == {"AMBIGUOUS_COLUMN"}
    assert "orders" in report.feedback() and "order_items" in report.feedback()

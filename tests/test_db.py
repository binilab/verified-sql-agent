import pytest

from sqlagent.db import QueryError, QueryTimeout, ReadOnlyDatabase


@pytest.fixture
def db(mini_db_path):
    return ReadOnlyDatabase(mini_db_path, timeout_s=1.0, max_rows=3)


def test_select_returns_columns_and_rows(db):
    result = db.execute("SELECT order_id, order_status FROM orders ORDER BY order_id")
    assert result.columns == ["order_id", "order_status"]
    assert result.rows[0] == ("o1", "delivered")


def test_result_is_truncated_at_max_rows(db):
    result = db.execute("SELECT * FROM order_items")
    assert result.row_count == 3
    assert result.truncated is True


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM orders",
        "UPDATE orders SET order_status = 'canceled'",
        "INSERT INTO sellers VALUES ('s9', '0', 'x', 'SP')",
        "DROP TABLE orders",
        "CREATE TEMP TABLE t AS SELECT 1",
        "ATTACH DATABASE ':memory:' AS other",
        "PRAGMA query_only = OFF",
        "SELECT load_extension('evil')",
        "SELECT randomblob(1000000000)",
    ],
)
def test_db_layer_blocks_anything_but_reads(db, mini_db_path, sql):
    # 검증기를 거치지 않고 실행기를 직접 호출해도 막혀야 한다(심층 방어 확인).
    with pytest.raises(QueryError):
        db.execute(sql)
    count = ReadOnlyDatabase(mini_db_path).execute("SELECT COUNT(*) FROM orders").rows[0][0]
    assert count == 4


def test_long_running_query_is_interrupted(mini_db_path):
    db = ReadOnlyDatabase(mini_db_path, timeout_s=0.2)
    infinite = (
        "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) SELECT MAX(x) FROM c"
    )
    with pytest.raises(QueryTimeout):
        db.execute(infinite)


def test_column_types_reflect_real_schema(db):
    types = db.column_types()
    assert types["order_items"]["price"] == "REAL"
    assert "customer_unique_id" in types["customers"]


def test_markdown_rendering(db):
    text = db.execute("SELECT order_id, price FROM order_items ORDER BY price DESC").to_markdown(
        max_rows=2
    )
    assert "| order_id | price |" in text
    assert "| o2 | 200 |" in text
    assert "1행 더 있음" in text

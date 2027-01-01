import time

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
        "SELECT * FROM sqlite_master",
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


def test_single_huge_function_call_cannot_bypass_the_timeout(mini_db_path):
    # 함수 한 번이 수 GB 문자열을 만들면 progress handler가 호출되지 않아 시간 제한이 무력해진다.
    db = ReadOnlyDatabase(mini_db_path, timeout_s=1.0)
    started = time.monotonic()
    try:
        # 값 길이 제한을 넘기면 printf는 NULL을 돌려준다 (SQLite 버전에 따라 오류일 수도 있음).
        result = db.execute(
            "SELECT SUM(LENGTH(printf('%*d', 900000000, order_item_id))) FROM order_items"
        )
        assert result.rows == [(None,)]
    except QueryError:
        pass
    assert time.monotonic() - started < 3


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


def test_markdown_escapes_and_truncates_large_cells(db):
    res = db.execute("SELECT 'a|b\nc' AS txt, printf('%*d', 1000, 1) AS big")
    rendered = res.to_markdown()
    assert "a\\|b c" in rendered
    assert len(rendered) < 1000


def test_to_records_keeps_duplicate_columns(db):
    res = db.execute(
        "SELECT o.order_id, oi.order_id FROM orders o "
        "JOIN order_items oi ON o.order_id = oi.order_id LIMIT 1"
    )
    records = res.to_records()
    assert list(records[0].keys()) == ["order_id", "order_id_2"]

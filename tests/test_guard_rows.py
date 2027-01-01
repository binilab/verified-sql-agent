"""행이 복제되는지에 대한 판단이 실제 실행 결과와 같은지 확인한다.

결제 테이블을 여러 방법으로 줄여 상품과 조인하고, 상품 한 행이 실제로 몇 번 나오는지 DB에서 센다.
"""

import sqlite3

import pytest

from sqlagent.db import ReadOnlyDatabase

# 이름 → (결제를 줄이는 방법, 결과에 있는 컬럼)
REDUCED = {
    "그대로": ("SELECT * FROM order_payments", {"type"}),
    "주문 DISTINCT": ("SELECT DISTINCT order_id FROM order_payments", set()),
    "주문·수단 DISTINCT": ("SELECT DISTINCT order_id, payment_type FROM order_payments", {"type"}),
    "주문별 집계": (
        "SELECT order_id, MAX(payment_type) AS payment_type FROM order_payments GROUP BY order_id",
        {"type"},
    ),
    "주문·수단별 집계": (
        "SELECT order_id, payment_type, COUNT(*) AS n FROM order_payments "
        "GROUP BY order_id, payment_type",
        {"type"},
    ),
    "ROW_NUMBER": (
        "SELECT order_id, payment_type, ROW_NUMBER() OVER "
        "(PARTITION BY order_id ORDER BY payment_sequential) AS n FROM order_payments",
        {"type", "n"},
    ),
    "RANK": (
        "SELECT order_id, payment_type, RANK() OVER "
        "(PARTITION BY order_id ORDER BY payment_type DESC) AS n FROM order_payments",
        {"type", "n"},
    ),
    "첫 결제": (
        "SELECT order_id, payment_type FROM order_payments WHERE payment_sequential = 1",
        {"type"},
    ),
}
CONDITIONS = {"": set(), "AND x.payment_type = 'voucher'": {"type"}, "AND x.n = 1": {"n"}}
CASES = [
    pytest.param(reduced, condition, grouped, nested, id=f"{name}-{condition}-{grouped}-{nested}")
    for name, (reduced, columns) in REDUCED.items()
    for condition, needed in CONDITIONS.items()
    for grouped in (False, True)
    for nested in (False, True)
    if needed <= columns and (not grouped or "type" in columns)
]


@pytest.fixture(scope="module")
def db(mini_db_path, tmp_path_factory) -> ReadOnlyDatabase:
    path = tmp_path_factory.mktemp("rows") / "rows.db"
    path.write_bytes(mini_db_path.read_bytes())
    with sqlite3.connect(path) as conn:
        # o2는 바우처 두 장과 카드로 나눠 결제한 주문이 된다.
        conn.execute("INSERT INTO order_payments VALUES ('o2', 3, 'voucher', 1, 5.0)")
    conn.close()
    return ReadOnlyDatabase(path)


@pytest.mark.parametrize(("reduced", "condition", "grouped", "nested"), CASES)
def test_verdict_matches_the_data(guard, db, reduced, condition, grouped, nested):
    joined = f"FROM order_items oi JOIN ({reduced}) x ON x.order_id = oi.order_id {condition}"
    column = ", x.payment_type" if grouped else ""
    if nested:
        by = " GROUP BY payment_type" if grouped else ""
        sql = f"WITH j AS (SELECT oi.price{column} {joined}) SELECT SUM(price) FROM j{by}"
    else:
        by = " GROUP BY x.payment_type" if grouped else ""
        sql = f"SELECT SUM(oi.price) {joined}{by}"
    most = f"SELECT COUNT(*) AS n {joined} GROUP BY oi.order_id, oi.order_item_id{column}"
    repeated = db.execute(f"SELECT MAX(n) FROM ({most})").rows[0][0] > 1

    db.execute(sql)
    assert ("FANOUT_AGGREGATION" in guard.check(sql).codes()) is repeated

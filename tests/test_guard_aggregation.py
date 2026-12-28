"""집계 오류 규칙 테스트.

'실행은 되지만 숫자가 틀리는' SQL을 잡는지, 그리고 올바르게 고친 SQL은 통과시키는지 함께 확인한다.
오탐이 많으면 에이전트가 정상 SQL을 계속 고치느라 루프를 돌기 때문에 통과 케이스도 중요하다.
"""

import pytest

from sqlagent.db import ReadOnlyDatabase

DELIVERED = "o.order_status NOT IN ('canceled', 'unavailable')"

FANOUT_SUM = f"""
SELECT SUM(oi.price) FROM orders o
JOIN order_items oi ON o.order_id = oi.order_id
JOIN order_payments p ON p.order_id = o.order_id
WHERE {DELIVERED}
"""

FIXED_WITH_CTE = f"""
WITH item_totals AS (
    SELECT order_id, SUM(price) AS items_value FROM order_items GROUP BY order_id
), payment_totals AS (
    SELECT order_id, SUM(payment_value) AS paid FROM order_payments GROUP BY order_id
)
SELECT SUM(it.items_value), SUM(pt.paid)
FROM item_totals it
JOIN payment_totals pt ON pt.order_id = it.order_id
JOIN orders o ON o.order_id = it.order_id
WHERE {DELIVERED}
"""


def test_fanout_rule_protects_against_a_real_wrong_answer(guard, mini_db_path):
    # 픽스처 데이터에서 정답 매출은 380인데, 결제 테이블을 바로 조인하면 580이 나온다.
    db = ReadOnlyDatabase(mini_db_path)
    assert db.execute(FANOUT_SUM).rows[0][0] == 580.0
    assert db.execute(FIXED_WITH_CTE).rows[0][0] == 380.0

    assert "FANOUT_AGGREGATION" in guard.check(FANOUT_SUM).codes()
    assert guard.check(FIXED_WITH_CTE).ok


@pytest.mark.parametrize(
    ("sql", "code", "blocks"),
    [
        (FANOUT_SUM, "FANOUT_AGGREGATION", True),
        # USING 조인도 같은 규칙으로 잡힌다.
        (
            "SELECT SUM(price) FROM order_items JOIN order_payments USING (order_id) "
            "JOIN orders USING (order_id) WHERE order_status = 'delivered'",
            "FANOUT_AGGREGATION",
            True,
        ),
        # 상품 금액을 주문 단위로 합쳐도, 결제 수단별로 나누면 결제가 2건인 주문은 두 번 더해진다.
        (
            "WITH it AS (SELECT order_id, SUM(price) AS v FROM order_items GROUP BY order_id) "
            "SELECT p.payment_type, SUM(it.v) FROM it "
            "JOIN order_payments p ON p.order_id = it.order_id "
            "JOIN orders o ON o.order_id = it.order_id "
            f"WHERE {DELIVERED} GROUP BY p.payment_type",
            "FANOUT_AGGREGATION",
            True,
        ),
        # 조건부 합계여도 '더해지는 값'(oi.price)이 결제 조인으로 복제되면 오답이다.
        (
            "SELECT SUM(CASE WHEN p.payment_type = 'credit_card' THEN oi.price END) "
            "FROM order_items oi JOIN order_payments p ON p.order_id = oi.order_id",
            "FANOUT_AGGREGATION",
            True,
        ),
        # grain 컬럼을 버린 CTE는 여전히 행이 중복될 수 있다.
        (
            "WITH pay AS (SELECT order_id, payment_value FROM order_payments) "
            "SELECT SUM(pay.payment_value) FROM pay "
            "JOIN order_items oi ON oi.order_id = pay.order_id",
            "FANOUT_AGGREGATION",
            True,
        ),
        # COUNT·AVG는 의도에 따라 맞을 수 있어 경고만 한다.
        (
            "SELECT COUNT(o.order_id) FROM orders o "
            "JOIN order_items oi ON o.order_id = oi.order_id",
            "FANOUT_AGGREGATION",
            False,
        ),
        (
            "SELECT AVG(r.review_score) FROM order_reviews r "
            "JOIN order_items oi ON oi.order_id = r.order_id",
            "FANOUT_AGGREGATION",
            False,
        ),
        # 상품 속성(무게)을 판매 행마다 더하는 것은 '판매된 총 무게'일 수 있어 경고만 한다.
        (
            "SELECT SUM(p.product_weight_g) FROM order_items oi "
            "JOIN products p ON p.product_id = oi.product_id",
            "FANOUT_AGGREGATION",
            False,
        ),
        ("SELECT COUNT(DISTINCT customer_id) FROM orders", "CUSTOMER_ID_COUNT", True),
        (
            "SELECT c.customer_id, COUNT(*) FROM customers c "
            "JOIN orders o ON o.customer_id = c.customer_id GROUP BY c.customer_id",
            "CUSTOMER_ID_GROUPING",
            False,
        ),
        (
            "SELECT COUNT(CASE WHEN order_status = 'canceled' THEN 1 END) / COUNT(*) FROM orders",
            "INTEGER_DIVISION",
            True,
        ),
        (
            "SELECT SUM(CASE WHEN order_status = 'canceled' THEN 1 ELSE 0 END) / COUNT(*) "
            "FROM orders",
            "INTEGER_DIVISION",
            True,
        ),
        ("SELECT SUM(price) FROM order_items", "REVENUE_WITHOUT_STATUS", False),
        ("SELECT order_id FROM orders LIMIT 5", "LIMIT_WITHOUT_ORDER", False),
    ],
)
def test_aggregation_mistakes_are_detected(guard, sql, code, blocks):
    report = guard.check(sql)
    assert code in report.codes(), report.feedback()
    assert report.ok is not blocks


@pytest.mark.parametrize(
    "sql",
    [
        FIXED_WITH_CTE,
        # 1:N의 'N' 쪽(상품)을 집계하고 '1' 쪽(주문·판매자)만 조인하면 안전하다.
        "SELECT s.seller_state, SUM(oi.price) FROM order_items oi "
        "JOIN sellers s ON s.seller_id = oi.seller_id "
        f"JOIN orders o ON o.order_id = oi.order_id WHERE {DELIVERED} GROUP BY s.seller_state",
        # 상수 조건으로 결제 1건만 남기면 중복이 생기지 않는다.
        "SELECT SUM(oi.price) FROM order_items oi "
        "JOIN order_payments p ON p.order_id = oi.order_id AND p.payment_sequential = 1 "
        f"JOIN orders o ON o.order_id = oi.order_id WHERE {DELIVERED}",
        "SELECT COUNT(DISTINCT o.order_id) FROM orders o "
        "JOIN order_items oi ON o.order_id = oi.order_id",
        "SELECT COUNT(DISTINCT c.customer_unique_id) FROM customers c",
        # 주문 상태는 조건으로만 쓰였고, 더해지는 값은 상품 가격이라 중복이 없다.
        "SELECT SUM(CASE WHEN o.order_status = 'delivered' THEN oi.price END) AS delivered_revenue "
        "FROM order_items oi JOIN orders o ON o.order_id = oi.order_id",
        # 판매 상품 행 단위 계산식 (판매 상품 1행 = 조인 결과 1행)
        "SELECT SUM(oi.price * oi.order_item_id * p.product_photos_qty) AS weighted "
        "FROM order_items oi JOIN products p ON p.product_id = oi.product_id "
        f"JOIN orders o ON o.order_id = oi.order_id WHERE {DELIVERED}",
        "SELECT COUNT(CASE WHEN order_status = 'canceled' THEN 1 END) * 1.0 / COUNT(*) FROM orders",
        "SELECT AVG(CASE WHEN order_delivered_customer_date > order_estimated_delivery_date "
        "THEN 1.0 ELSE 0.0 END) FROM orders WHERE order_delivered_customer_date IS NOT NULL",
        # 집계 결과 1행짜리 서브쿼리와의 CROSS JOIN은 행을 늘리지 않는다.
        "SELECT oi.order_id, oi.price - a.avg_price AS diff FROM order_items oi "
        "CROSS JOIN (SELECT AVG(price) AS avg_price FROM order_items) a ORDER BY diff DESC",
        "SELECT AVG(x.n) FROM "
        "(SELECT order_id, COUNT(*) AS n FROM order_items GROUP BY order_id) x "
        "JOIN orders o ON o.order_id = x.order_id",
    ],
)
def test_correct_queries_are_not_flagged(guard, sql):
    report = guard.check(sql)
    assert report.issues == [], report.feedback()


def test_disable_only_aggregation(mini_db_path):
    from fakes import ScriptedLLM
    from sqlagent.agent import SQLAgent

    db = ReadOnlyDatabase(mini_db_path)
    on = SQLAgent(ScriptedLLM([]), db)
    off = SQLAgent(ScriptedLLM([]), db, agg_guard=False)
    assert on.system == off.system
    assert not on.guard.check(FANOUT_SUM).ok
    assert off.guard.check(FANOUT_SUM).ok
    for sql in (
        "DELETE FROM orders",
        "SELECT 1; SELECT 2",
        "SELECT load_extension('x')",
        "SELECT * FROM missing",
        "SELECT missing FROM orders",
    ):
        assert not off.guard.check(sql).ok

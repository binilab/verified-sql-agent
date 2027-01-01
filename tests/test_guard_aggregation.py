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
        # 조인은 CTE 안에서 하고 합계는 밖에서 내도 같은 오답이다.
        (
            "WITH joined AS (SELECT oi.order_id, oi.price, p.payment_type FROM order_items oi "
            "JOIN order_payments p ON p.order_id = oi.order_id), "
            "card AS (SELECT order_id, price FROM joined WHERE payment_type = 'credit_card') "
            "SELECT SUM(price) FROM card",
            "FANOUT_AGGREGATION",
            True,
        ),
        # 두 컬럼을 DISTINCT해도 한 컬럼으로만 조인하면 결제 수단 수만큼 복제된다.
        (
            "SELECT SUM(oi.price) FROM order_items oi "
            "JOIN (SELECT DISTINCT order_id, payment_type FROM order_payments) p "
            "ON p.order_id = oi.order_id",
            "FANOUT_AGGREGATION",
            True,
        ),
        # RANK()는 같은 순위가 여러 행일 수 있다.
        (
            "WITH p AS (SELECT order_id, RANK() OVER (PARTITION BY order_id ORDER BY payment_type) "
            "AS rk FROM order_payments) SELECT SUM(oi.price) FROM order_items oi "
            "JOIN p ON p.order_id = oi.order_id AND p.rk = 1",
            "FANOUT_AGGREGATION",
            True,
        ),
        # 본문이 NULL인 리뷰는 짝이 있는 행이라, 주문이 리뷰 수만큼 복제된다.
        (
            "SELECT COUNT(o.order_id) FROM orders o LEFT JOIN order_reviews r "
            "ON r.order_id = o.order_id WHERE r.review_comment_message IS NULL",
            "FANOUT_AGGREGATION",
            False,
        ),
        # DISTINCT로 중복을 지우면 가격이 같은 다른 상품까지 빠진다.
        (
            "SELECT SUM(DISTINCT oi.price) FROM order_items oi "
            "JOIN order_payments p ON p.order_id = oi.order_id",
            "DISTINCT_MERGES_ROWS",
            True,
        ),
        (
            "SELECT SUM(price) FROM (SELECT DISTINCT oi.order_id, oi.product_id, oi.price "
            "FROM order_items oi JOIN order_payments p ON p.order_id = oi.order_id)",
            "DISTINCT_MERGES_ROWS",
            True,
        ),
        (
            "SELECT COUNT(*) FROM (SELECT DISTINCT customer_id FROM orders)",
            "CUSTOMER_ID_COUNT",
            True,
        ),
        # CTE 컬럼, 서브쿼리, NULLIF, ELSE 없는 CASE, 윈도 합계도 정수로 계산된다.
        (
            "WITH s AS (SELECT COUNT(*) AS n, SUM(order_status = 'canceled') AS c FROM orders) "
            "SELECT c / n FROM s",
            "INTEGER_DIVISION",
            True,
        ),
        (
            "SELECT (SELECT COUNT(*) FROM orders WHERE order_status = 'canceled') "
            "/ (SELECT COUNT(*) FROM orders)",
            "INTEGER_DIVISION",
            True,
        ),
        (
            "SELECT SUM(CASE WHEN order_status = 'canceled' THEN 1 END) / NULLIF(COUNT(*), 0) "
            "FROM orders",
            "INTEGER_DIVISION",
            True,
        ),
        (
            "SELECT payment_type, COUNT(*) * 100 / SUM(COUNT(*)) OVER () FROM order_payments "
            "GROUP BY payment_type",
            "INTEGER_DIVISION",
            True,
        ),
        (
            "SELECT COUNT(*) FILTER (WHERE order_status = 'canceled') / COUNT(*) FROM orders",
            "INTEGER_DIVISION",
            True,
        ),
        # 상수로 나눠도 집계한 값이면 평균을 내려는 것이다.
        (
            "WITH t AS (SELECT COUNT(*) AS n FROM orders) SELECT n / 30 FROM t",
            "INTEGER_DIVISION",
            True,
        ),
        ("SELECT AVG(payment_installments / 12) FROM order_payments", "INTEGER_DIVISION", True),
        # GROUP BY 컬럼을 SELECT에서 빼면 출력 컬럼만으로 유일 키가 없어 조인 시 행이 복제된다.
        (
            "WITH pay AS (SELECT order_id, SUM(payment_value) AS paid "
            "FROM order_payments GROUP BY order_id, payment_type) "
            "SELECT SUM(oi.price) FROM order_items oi JOIN pay ON pay.order_id = oi.order_id",
            "FANOUT_AGGREGATION",
            True,
        ),
        # UNION ALL은 중복 행이 남을 수 있으므로 조인 후 합산하면 차단해야 한다.
        (
            "WITH pay AS ("
            "SELECT order_id FROM order_payments WHERE payment_type = 'credit_card' "
            "UNION ALL "
            "SELECT order_id FROM order_payments WHERE payment_type = 'voucher') "
            "SELECT SUM(oi.price) FROM order_items oi JOIN pay ON pay.order_id = oi.order_id",
            "FANOUT_AGGREGATION",
            True,
        ),
        # FILTER가 붙은 윈도 함수는 1행 집계가 아니므로 조인 시 행이 복제된다.
        (
            "WITH pay AS ("
            "SELECT order_id, COUNT(*) FILTER (WHERE payment_type = 'voucher') OVER () AS n "
            "FROM order_payments) "
            "SELECT SUM(oi.price) FROM order_items oi JOIN pay ON pay.order_id = oi.order_id",
            "FANOUT_AGGREGATION",
            True,
        ),
        ("SELECT SUM(price) FROM order_items", "REVENUE_WITHOUT_STATUS", False),
        ("SELECT order_id FROM orders LIMIT 5", "LIMIT_WITHOUT_ORDER", False),
        (
            "SELECT * FROM (SELECT seller_id, COUNT(*) AS n FROM order_items "
            "GROUP BY seller_id LIMIT 5) ORDER BY n DESC",
            "LIMIT_WITHOUT_ORDER",
            False,
        ),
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
        # 중복을 먼저 없앤 결과를 조인하면 행이 복제되지 않는다.
        "WITH card AS (SELECT DISTINCT order_id FROM order_payments "
        "WHERE payment_type = 'credit_card') SELECT SUM(oi.price) FROM card "
        "JOIN order_items oi ON oi.order_id = card.order_id "
        f"JOIN orders o ON o.order_id = card.order_id WHERE {DELIVERED}",
        "WITH p AS (SELECT order_id, ROW_NUMBER() OVER (PARTITION BY order_id "
        "ORDER BY payment_sequential) AS rn FROM order_payments) "
        "SELECT SUM(oi.price) FROM order_items oi JOIN p ON p.order_id = oi.order_id AND p.rn = 1 "
        f"JOIN orders o ON o.order_id = oi.order_id WHERE {DELIVERED}",
        # 결제 수단별로 나눠 더하므로, 한 그룹 안에서는 주문이 한 번씩만 나온다.
        "SELECT p.payment_type, SUM(oi.price) FROM order_items oi "
        "JOIN (SELECT DISTINCT order_id, payment_type FROM order_payments) p "
        "ON p.order_id = oi.order_id JOIN orders o ON o.order_id = oi.order_id "
        f"WHERE {DELIVERED} GROUP BY p.payment_type",
        # 주문 상태는 주문마다 하나라, 함께 묶어도 주문 단위로 유일하다.
        "WITH t AS (SELECT o.order_id, o.order_status, COUNT(*) AS n FROM orders o "
        "JOIN order_items oi ON oi.order_id = o.order_id GROUP BY o.order_id, o.order_status) "
        "SELECT SUM(p.paid) FROM t JOIN (SELECT order_id, SUM(payment_value) AS paid "
        "FROM order_payments GROUP BY order_id) p ON p.order_id = t.order_id",
        # 결제 키의 두 컬럼을 서로 다른 테이블과 조인해도 한 행으로 정해진다.
        "SELECT SUM(oi.price) FROM order_items oi JOIN orders o ON o.order_id = oi.order_id "
        "JOIN (SELECT order_id, MAX(payment_sequential) AS s FROM order_payments "
        "GROUP BY order_id) m ON m.order_id = o.order_id JOIN order_payments p "
        f"ON p.order_id = o.order_id AND p.payment_sequential = m.s WHERE {DELIVERED}",
        "SELECT SUM(oi.price) FROM order_items oi JOIN orders o ON o.order_id = oi.order_id "
        "JOIN order_payments p ON p.order_id = o.order_id WHERE p.payment_sequential = "
        "(SELECT MAX(q.payment_sequential) FROM order_payments q WHERE q.order_id = p.order_id) "
        f"AND {DELIVERED}",
        # 기간만 적어 둔 CTE는 1행이라, 조건 없이 조인해도 행을 늘리지 않는다.
        "WITH period AS (SELECT '2018-01-01' AS start, '2018-02-01' AS stop) "
        "SELECT SUM(oi.price) FROM order_items oi JOIN orders o ON o.order_id = oi.order_id "
        "CROSS JOIN period WHERE o.order_purchase_timestamp >= period.start "
        f"AND o.order_purchase_timestamp < period.stop AND {DELIVERED}",
        # 괄호로 묶은 조인
        "SELECT SUM(oi.price) FROM (order_items oi JOIN orders o ON o.order_id = oi.order_id) "
        f"WHERE {DELIVERED}",
        # 상품 순번까지 남기고 DISTINCT하면 복제된 행만 지워진다.
        "WITH a AS (SELECT DISTINCT oi.order_id, oi.order_item_id, oi.price FROM order_items oi "
        "JOIN order_payments p ON p.order_id = oi.order_id "
        f"JOIN orders o ON o.order_id = oi.order_id WHERE {DELIVERED}) SELECT SUM(price) FROM a",
        "SELECT COUNT(o.order_id) FROM orders o LEFT JOIN order_reviews r "
        "ON r.order_id = o.order_id WHERE r.review_id IS NULL",
        # 구간이나 순서를 구하는 정수 나눗셈
        "SELECT (CAST(strftime('%m', order_purchase_timestamp) AS INTEGER) + 2) / 3 AS quarter, "
        "COUNT(*) FROM orders GROUP BY quarter",
        "WITH r AS (SELECT payment_value, ROW_NUMBER() OVER (ORDER BY payment_value) AS rn, "
        "COUNT(*) OVER () AS n FROM order_payments) "
        "SELECT AVG(payment_value) FROM r WHERE rn IN ((n + 1) / 2, (n + 2) / 2)",
        "SELECT payment_value FROM order_payments ORDER BY payment_value "
        "LIMIT 1 OFFSET (SELECT (COUNT(*) - 1) / 2 FROM order_payments)",
        # 결과가 한 행이거나 있는지만 보는 LIMIT은 정렬이 필요 없다.
        "SELECT COUNT(*) FROM orders LIMIT 1",
        "SELECT (SELECT t.product_category_name_english FROM category_translation t "
        "WHERE t.product_category_name = p.product_category_name LIMIT 1) FROM products p",
        "SELECT COUNT(*) FROM orders o WHERE EXISTS "
        "(SELECT 1 FROM order_reviews r WHERE r.order_id = o.order_id LIMIT 1)",
        "SELECT AVG(x.n) FROM "
        "(SELECT order_id, COUNT(*) AS n FROM order_items GROUP BY order_id) x "
        "JOIN orders o ON o.order_id = x.order_id",
    ],
)
def test_correct_queries_are_not_flagged(guard, sql):
    report = guard.check(sql)
    assert report.issues == [], report.feedback()


def test_repeated_rows_are_followed_through_many_ctes(guard):
    """단계마다 컬럼을 다시 분석하면 단계 수에 따라 시간이 몇 배씩 늘어난다."""
    columns = "order_id, order_item_id, product_id, seller_id, price, freight_value"
    steps = ", ".join(f"t{n} AS (SELECT {columns} FROM t{n - 1})" for n in range(1, 13))
    report = guard.check(
        "WITH t0 AS (SELECT oi.* FROM order_items oi "
        f"JOIN order_payments p ON p.order_id = oi.order_id), {steps} SELECT SUM(price) FROM t12"
    )
    assert "FANOUT_AGGREGATION" in report.codes()


def test_unusual_sql_does_not_crash_the_guard(guard):
    guard.check("SELECT (SELECT COUNT(*) FROM orders) / (SELECT FROM orders)")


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

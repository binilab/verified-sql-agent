"""집계 오류 탐지 규칙.

문법도 맞고 실행도 되지만 '숫자가 틀리는' SQL을 잡아낸다.
Text-to-SQL에서 가장 위험한 실패는 에러가 아니라 그럴듯한 오답이기 때문이다.

  FANOUT_AGGREGATION       1:N 조인으로 행이 복제된 상태에서 SUM/AVG/COUNT
  DISTINCT_MERGES_ROWS     중복을 없애려다 값이 같은 다른 행까지 합친 합계 (SUM(DISTINCT 가격) 등)
  CUSTOMER_ID_COUNT        주문 단위 ID(customer_id)로 고객 수 집계
  CUSTOMER_ID_GROUPING     customer_id로 '고객별' 그룹핑 (사실상 주문별)
  INTEGER_DIVISION         SQLite 정수 나눗셈으로 비율이 0이 되는 문제
  REVENUE_WITHOUT_STATUS   취소·불가 주문을 걸러내지 않은 금액 합계
  LIMIT_WITHOUT_ORDER      정렬 없는 LIMIT (상위 N개가 매번 달라질 수 있음)

행이 복제되는지, 서브쿼리 결과가 무엇으로 유일한지는 rows.py가 판단한다.
"""

from __future__ import annotations

from sqlglot import exp

from sqlagent.guard.report import Issue, Severity
from sqlagent.guard.rows import QueryRows, Repeat, SelectRows
from sqlagent.semantic import Catalog

# 카탈로그의 매출(GMV) 정의 = SUM(price), 취소·불가 제외.
# 결제액(payment_value)은 주문 상태와 무관한 별도 지표라 검사하지 않는다.
REVENUE_COLUMNS = frozenset({"price"})
_INTEGER_TYPES = frozenset({"INTEGER", "INT", "BIGINT", "SMALLINT", "TINYINT"})
# 안쪽 값이 정수면 결과도 정수인 식
_KEEPS_TYPE = (
    exp.Paren, exp.Window, exp.Filter, exp.Sum, exp.Min, exp.Max, exp.Abs, exp.Neg,
)  # fmt: skip
Schema = dict[str, dict[str, str]]


def lint(qualified: exp.Expression, schema: Schema, catalog: Catalog) -> list[Issue]:
    query = QueryRows(qualified, catalog)
    issues: list[Issue] = []
    for rows in query.selects():
        issues += _fanout_issues(rows)
        issues += _customer_id_issues(rows)
        issues += _integer_division_issues(rows, schema)
    issues += _revenue_status_issues(qualified)
    issues += _limit_without_order_issues(query)
    return list(dict.fromkeys(issues))  # 순서를 유지한 채 중복 제거


# ---------------------------------------------------------------------------
# 1. 중복 집계 (fan-out)
# ---------------------------------------------------------------------------
def _fanout_issues(rows: SelectRows) -> list[Issue]:
    """집계하는 값이 속한 행이 조인으로 복제되는지 본다."""
    found: list[Issue] = []
    for agg in rows.scope.find_all(exp.Sum, exp.Avg, exp.Count):
        arg = agg.this
        if arg is None or isinstance(arg, exp.Star):
            continue  # COUNT(*)는 의도가 '행 수'일 수 있다
        # 조건(CASE WHEN ..., 비교식)에만 쓰인 컬럼은 '더해지는 값'이 아니므로 제외한다.
        columns = [c for c in _measured_columns(arg) if rows.owns(c)]
        if isinstance(arg, exp.Distinct):
            # COUNT(DISTINCT ...)는 중복에 안전하지만, 합계와 평균은 값이 같은 다른 행이 빠진다.
            if columns and not isinstance(agg, exp.Count):
                found.append(_merged_issue(agg))
            continue

        window = agg.parent if isinstance(agg.parent, exp.Window) else None
        # 묶는 컬럼은 그룹 안에서 값이 하나다. 결제 수단별로 나눠 더하면 수단끼리는 겹치지 않는다.
        grouped = rows.grouped_columns(
            window.args.get("partition_by") or [] if window else rows.group
        )
        repeats = [rows.repeat_of(column, grouped) for column in columns]
        # 계산식(price * weight 등)에 쓰인 값 중 하나라도 복제되지 않으면,
        # 조인된 각 행이 그 테이블의 한 행에 정확히 대응하므로 중복이 아니다.
        if repeats and all(repeats):
            found.append(_fanout_issue(agg, repeats[0]))
        elif (
            columns and not isinstance(agg, exp.Count) and all(_is_merged(rows, c) for c in columns)
        ):
            found.append(_merged_issue(agg))
    return found


def _fanout_issue(agg: exp.Expression, repeat: Repeat) -> Issue:
    func = agg.key.upper()
    message = (
        f"{agg.sql(dialect='sqlite')} — '{repeat.blocker}' 조인 때문에 '{repeat.origin}'의 행이 "
        f"여러 번 반복되어 값이 부풀려집니다. '{repeat.blocker}'을(를) 조인 키 단위로 먼저 "
        "집계한 CTE를 만든 뒤 조인하세요."
    )
    if func == "COUNT":
        message += " (건수를 세려는 것이면 COUNT(DISTINCT ...)를 쓰세요.)"
    # 거래 기록(fact)의 측정값을 복제된 채 SUM하면 확실한 오답이라 차단한다.
    # AVG·COUNT, 그리고 상품 무게처럼 속성(dimension)을 판매 행마다 더하는 것은
    # 의도일 수 있어 경고로 둔다.
    blocks = func == "SUM" and not repeat.is_dimension
    return Issue("FANOUT_AGGREGATION", Severity.ERROR if blocks else Severity.WARNING, message)


def _is_merged(rows: SelectRows, column: exp.Column) -> bool:
    inner = rows.query.of(rows.sources[column.table])
    return inner is not None and inner.merges_rows_of(column.name) is not None


def _merged_issue(agg: exp.Expression) -> Issue:
    return Issue(
        "DISTINCT_MERGES_ROWS",
        Severity.ERROR if isinstance(agg, exp.Sum) else Severity.WARNING,
        f"{agg.sql(dialect='sqlite')} — DISTINCT나 GROUP BY로 중복을 없애면서 값이 같은 "
        "다른 행까지 하나로 합쳐집니다. 가격이 같은 상품이 두 개면 하나만 더해집니다. "
        "중복을 만드는 테이블을 조인하기 전에 조인 키 단위로 줄이세요.",
    )


def _measured_columns(arg: exp.Expression):
    """집계 함수 인자에서 실제로 합산·평균되는 값을 이루는 컬럼만 고른다."""
    for column in arg.find_all(exp.Column):
        child, parent = column, column.parent
        is_condition = False
        while parent is not None and child is not arg:
            # CASE WHEN <조건> THEN <값> / IIF(<조건>, ...)의 조건 부분, 또는 비교식 안의 컬럼
            if isinstance(parent, exp.If) and parent.this is child:
                is_condition = True
                break
            if isinstance(parent, exp.Predicate):
                is_condition = True
                break
            child, parent = parent, parent.parent
        if not is_condition:
            yield column


# ---------------------------------------------------------------------------
# 2. 고객 수를 주문 단위 ID로 세는 실수
# ---------------------------------------------------------------------------
def _customer_id_issues(rows: SelectRows) -> list[Issue]:
    issues = []
    for count in rows.scope.find_all(exp.Count):
        counted = count.this
        if isinstance(counted, exp.Distinct):
            uses_order_id = any(c.name == "customer_id" for c in counted.find_all(exp.Column))
        else:
            uses_order_id = _lists_distinct_customer_ids(rows)
        if uses_order_id:
            issues.append(
                Issue(
                    "CUSTOMER_ID_COUNT",
                    Severity.ERROR,
                    "customer_id는 주문마다 새로 발급되는 ID라 고객 수가 아니라 주문 수가 됩니다. "
                    "고객 수는 customers.customer_unique_id로 세세요.",
                )
            )
    if any(isinstance(e, exp.Column) and e.name == "customer_id" for e in rows.group):
        issues.append(
            Issue(
                "CUSTOMER_ID_GROUPING",
                Severity.WARNING,
                "customer_id로 그룹핑하면 고객별이 아니라 주문별 집계가 됩니다. "
                "고객별 분석은 customers.customer_unique_id로 그룹핑하세요.",
            )
        )
    return issues


def _lists_distinct_customer_ids(rows: SelectRows) -> bool:
    """SELECT COUNT(*) FROM (SELECT DISTINCT customer_id ...)처럼 서브쿼리에서 미리 줄인 경우."""
    if len(rows.sources) != 1:
        return False
    inner = rows.query.of(next(iter(rows.sources.values())))
    if inner is None or not inner.is_distinct or len(inner.select.expressions) != 1:
        return False
    column = inner.select.expressions[0].unalias()
    return isinstance(column, exp.Column) and column.name == "customer_id"


# ---------------------------------------------------------------------------
# 3. SQLite 정수 나눗셈
# ---------------------------------------------------------------------------
def _integer_division_issues(rows: SelectRows, schema: Schema) -> list[Issue]:
    issues = []
    for div in rows.scope.find_all(exp.Div):
        if (
            _is_integer(div.this, rows, schema)
            and _is_integer(div.expression, rows, schema)
            and not _is_bucket(div, rows)
        ):
            issues.append(
                Issue(
                    "INTEGER_DIVISION",
                    Severity.ERROR,
                    f"{div.sql(dialect='sqlite')} — SQLite는 정수끼리 나누면 소수점을 버려 "
                    "비율이 0이 됩니다. 분자에 1.0을 곱하거나 CAST(... AS REAL)을 쓰세요.",
                )
            )
    return issues


def _is_integer(node: exp.Expression | None, rows: SelectRows, schema: Schema) -> bool:
    """SQLite에서 정수로 계산되는 식인가. CTE와 서브쿼리의 컬럼은 안쪽 식까지 따라간다."""

    def check(child: exp.Expression | None) -> bool:
        return _is_integer(child, rows, schema)

    def check_branches(branches: list[exp.Expression | None]) -> bool:
        values = [b for b in branches if b is not None and not isinstance(b, exp.Null)]
        return bool(values) and all(check(b) for b in values)

    if isinstance(node, exp.Column):
        source = rows.sources.get(node.table)
        if isinstance(source, exp.Table):
            column_type = schema.get(source.name.lower(), {}).get(node.name.lower(), "")
            return column_type.upper() in _INTEGER_TYPES
        inner = rows.query.of(source)
        return inner is not None and _is_integer(inner.projection(node.name), inner, schema)
    if isinstance(node, exp.Subquery):
        inner = rows.query.of_subquery(node)
        selected = inner.select.expressions if inner else []
        return len(selected) == 1 and _is_integer(selected[0].unalias(), inner, schema)
    if isinstance(node, exp.Literal):
        return node.is_int
    if isinstance(node, exp.Cast):
        return node.to.this.name in {"INT", "BIGINT", "SMALLINT", "TINYINT"}
    if isinstance(node, exp.Count | exp.RowNumber | exp.Predicate | exp.Connector | exp.Not):
        return True  # 비교식은 0이나 1이다
    if isinstance(node, _KEEPS_TYPE):
        return check(node.this)
    if isinstance(node, exp.Distinct):
        return all(check(e) for e in node.expressions)
    if isinstance(node, exp.Add | exp.Sub | exp.Mul | exp.Mod):
        return check(node.left) and check(node.right)
    if isinstance(node, exp.Nullif):
        return check(node.this)
    if isinstance(node, exp.Coalesce):
        return check_branches([node.this, *node.expressions])
    if isinstance(node, exp.If):
        return check_branches([node.args.get("true"), node.args.get("false")])
    if isinstance(node, exp.Case):
        branches = [branch.args.get("true") for branch in node.args.get("ifs") or []]
        return check_branches([*branches, node.args.get("default")])
    return False


def _is_bucket(div: exp.Expression, rows: SelectRows) -> bool:
    """비율이 아니라 구간이나 순서를 구하려고 일부러 몫만 쓰는 나눗셈인가.

    (월 + 2) / 3으로 분기를 구하거나, (행 수 + 1) / 2로 중앙값의 위치를 찾는 계산이다.
    """
    if not isinstance(div.expression.unnest(), exp.Literal):
        return False
    if div.find_ancestor(exp.Offset, exp.Limit):
        return True
    parent = div.parent
    while parent is not None and not isinstance(parent, exp.Select):
        if isinstance(parent, exp.Predicate):
            return True  # WHERE rn = (n + 1) / 2
        if isinstance(parent, exp.Sum | exp.Avg):
            return False  # AVG(x / 12)는 잘린 값을 평균 낸다
        parent = parent.parent
    return not _is_aggregated(div.this, rows)


def _is_aggregated(node: exp.Expression, rows: SelectRows) -> bool:
    if node.find(exp.AggFunc):
        return True
    for column in node.find_all(exp.Column):
        inner = rows.query.of(rows.sources.get(column.table))
        origin = inner.projection(column.name) if inner else None
        if origin is not None and _is_aggregated(origin, inner):
            return True
    return False


# ---------------------------------------------------------------------------
# 4. 매출 기준(주문 상태) 누락
# ---------------------------------------------------------------------------
def _revenue_status_issues(tree: exp.Expression) -> list[Issue]:
    sums_revenue = any(
        c.name in REVENUE_COLUMNS for s in tree.find_all(exp.Sum) for c in s.find_all(exp.Column)
    )
    mentions_status = any(c.name == "order_status" for c in tree.find_all(exp.Column))
    if sums_revenue and not mentions_status:
        return [
            Issue(
                "REVENUE_WITHOUT_STATUS",
                Severity.WARNING,
                "매출(상품 가격) 합계에 주문 상태 조건이 없습니다. 회사 매출 기준은 "
                "canceled·unavailable 주문 제외입니다. 의도한 것이 아니라면 조건을 추가하고, "
                "의도했다면 가정에 밝히세요.",
            )
        ]
    return []


# ---------------------------------------------------------------------------
# 5. 정렬 없는 LIMIT
# ---------------------------------------------------------------------------
def _limit_without_order_issues(query: QueryRows) -> list[Issue]:
    for scope in query.scopes:
        node = scope.expression
        if not node.args.get("limit") or node.args.get("order"):
            continue
        rows = query.of(scope)
        if isinstance(node.parent, exp.Exists) or (rows and rows.has_one_row()):
            continue  # 있는지만 보거나 결과가 한 행이면 정렬이 필요 없다
        return [
            Issue(
                "LIMIT_WITHOUT_ORDER",
                Severity.WARNING,
                "ORDER BY 없이 LIMIT을 쓰면 어떤 행이 나올지 보장되지 않습니다. "
                "상위 N개를 원하면 정렬 기준을 지정하세요.",
            )
        ]
    return []

"""집계 오류 탐지 규칙.

문법도 맞고 실행도 되지만 '숫자가 틀리는' SQL을 잡아낸다.
Text-to-SQL에서 가장 위험한 실패는 에러가 아니라 그럴듯한 오답이기 때문이다.

  FANOUT_AGGREGATION       1:N 조인으로 행이 복제된 상태에서 SUM/AVG/COUNT
  CUSTOMER_ID_COUNT        주문 단위 ID(customer_id)로 고객 수 집계
  CUSTOMER_ID_GROUPING     customer_id로 '고객별' 그룹핑 (사실상 주문별)
  INTEGER_DIVISION         SQLite 정수 나눗셈으로 비율이 0이 되는 문제
  REVENUE_WITHOUT_STATUS   취소·불가 주문을 걸러내지 않은 금액 합계
  LIMIT_WITHOUT_ORDER      정렬 없는 LIMIT (상위 N개가 매번 달라질 수 있음)
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

from sqlglot import exp
from sqlglot.optimizer.scope import Scope, traverse_scope

from sqlagent.guard.report import Issue, Severity
from sqlagent.semantic import Catalog

# 카탈로그의 매출(GMV) 정의 = SUM(price), 취소·불가 제외.
# 결제액(payment_value)은 주문 상태와 무관한 별도 지표라 검사하지 않는다.
REVENUE_COLUMNS = frozenset({"price"})
_INTEGER_TYPES = frozenset({"INTEGER", "INT", "BIGINT", "SMALLINT", "TINYINT"})
# 어떤 컬럼 조합으로도 유일하지 않은 파생 테이블을 표시하는 값
_NEVER_UNIQUE = frozenset({"<not-unique>"})


def lint(
    original: exp.Expression,
    qualified: exp.Expression,
    schema: dict[str, dict[str, str]],
    catalog: Catalog,
) -> list[Issue]:
    issues: list[Issue] = []
    for scope in traverse_scope(qualified):
        if isinstance(scope.expression, exp.Select):
            issues += _FanoutChecker(scope, catalog).issues()
            issues += _customer_id_issues(scope)
    issues += _revenue_status_issues(qualified)
    issues += _integer_division_issues(original, schema)
    issues += _limit_without_order_issues(original)
    return list(dict.fromkeys(issues))  # 순서를 유지한 채 중복 제거


# ---------------------------------------------------------------------------
# 1. 중복 집계 (fan-out)
# ---------------------------------------------------------------------------
@dataclass
class _JoinGraph:
    # (별칭A, 별칭B) → (A쪽 조인 컬럼, B쪽 조인 컬럼)
    edges: dict[tuple[str, str], tuple[set[str], set[str]]] = field(default_factory=dict)
    # 별칭 → 상수와 '=' 비교된 컬럼 (예: payment_sequential = 1 이면 결제 1건으로 고정됨)
    fixed: dict[str, set[str]] = field(default_factory=dict)

    def add_edge(self, a: str, col_a: str, b: str, col_b: str) -> None:
        if (b, a) in self.edges:
            a, col_a, b, col_b = b, col_b, a, col_a
        cols_a, cols_b = self.edges.setdefault((a, b), (set(), set()))
        cols_a.add(col_a)
        cols_b.add(col_b)

    def neighbors(self, alias: str):
        for (a, b), (cols_a, cols_b) in self.edges.items():
            if a == alias:
                yield b, cols_b
            elif b == alias:
                yield a, cols_a


class _FanoutChecker:
    """한 SELECT 범위 안에서 집계 대상 테이블의 행이 조인으로 복제되는지 판단한다.

    판단 기준: 집계 컬럼이 속한 테이블에서 조인을 따라가다가
    '조인 컬럼만으로는 한 행이 특정되지 않는 테이블'(grain 불충족)을 만나면,
    원래 테이블의 한 행이 여러 번 나타난다 → SUM/AVG/COUNT가 부풀려진다.
    """

    def __init__(self, scope: Scope, catalog: Catalog):
        self.scope = scope
        self.catalog = catalog
        # scope.sources에는 FROM에 없는 앞선 CTE까지 포함되므로, 실제로 FROM/JOIN에 쓴 것만 본다.
        self.sources = {alias: src for alias, (_node, src) in scope.selected_sources.items()}
        self.graph = self._build_graph()

    def issues(self) -> list[Issue]:
        if len(self.sources) < 2:
            return []
        found: list[Issue] = []
        for agg in self.scope.find_all(exp.Sum, exp.Avg, exp.Count):
            arg = agg.this
            if isinstance(arg, exp.Star | exp.Distinct) or arg is None:
                continue  # COUNT(*)는 의도가 '행 수'일 수 있고, DISTINCT는 중복에 안전하다
            # 조건(CASE WHEN ..., 비교식)에만 쓰인 컬럼은 '더해지는 값'이 아니므로 제외한다.
            aliases = sorted({c.table for c in _measured_columns(arg) if c.table in self.sources})
            blockers = {alias: self._find_multiplier(alias) for alias in aliases}
            # 계산식(price * weight 등)에 쓰인 테이블 중 하나라도 복제되지 않으면,
            # 조인된 각 행이 그 테이블의 한 행에 정확히 대응하므로 중복이 아니다.
            if aliases and all(blockers.values()):
                found.append(self._issue(agg, aliases[0], blockers[aliases[0]]))
        return found

    def _build_graph(self) -> _JoinGraph:
        graph = _JoinGraph()
        select = self.scope.expression
        conditions = [join.args.get("on") for join in select.args.get("joins") or []]
        where = select.args.get("where")
        conditions.append(where.this if where else None)

        for condition in conditions:
            for eq in _conjuncts(condition):
                if not isinstance(eq, exp.EQ):
                    continue
                left, right = eq.left, eq.right
                if self._is_source_column(left) and self._is_source_column(right):
                    if left.table != right.table:
                        graph.add_edge(left.table, left.name, right.table, right.name)
                elif self._is_source_column(left) and isinstance(right, exp.Literal):
                    graph.fixed.setdefault(left.table, set()).add(left.name)
                elif self._is_source_column(right) and isinstance(left, exp.Literal):
                    graph.fixed.setdefault(right.table, set()).add(right.name)
        return graph

    def _is_source_column(self, node: exp.Expression) -> bool:
        return isinstance(node, exp.Column) and node.table in self.sources

    def _is_unique(self, alias: str, join_columns: set[str]) -> bool:
        keys = self._unique_keys(alias)
        if keys is None:
            return True  # 판단할 수 없으면 오탐을 피하려고 '유일'로 간주
        return keys <= join_columns | self.graph.fixed.get(alias, set())

    def _unique_keys(self, alias: str) -> frozenset[str] | None:
        source = self.sources[alias]
        if isinstance(source, exp.Table):
            grain = self.catalog.grain_of(source.name)
            return frozenset(grain) if grain else None
        if isinstance(source, Scope):
            return _derived_unique_keys(source, self.catalog)
        return None

    def _find_multiplier(self, start: str) -> str | None:
        """start 테이블의 행을 복제시키는 테이블 별칭을 찾는다. 없으면 None."""
        visited = {start}
        queue = deque([start])
        while queue:
            current = queue.popleft()
            for other, other_cols in self.graph.neighbors(current):
                if other in visited:
                    continue
                if not self._is_unique(other, other_cols):
                    return other
                visited.add(other)
                queue.append(other)
        # 조인 조건 없이 붙은 테이블(CROSS JOIN)은 1행짜리가 아니면 모든 행을 복제한다.
        for alias in self.sources:
            if alias not in visited and not self._is_unique(alias, set()):
                return alias
        return None

    def _issue(self, agg: exp.Expression, alias: str, blocker: str) -> Issue:
        func = agg.key.upper()
        source_name = self._display_name(alias)
        blocker_name = self._display_name(blocker)
        message = (
            f"{agg.sql(dialect='sqlite')} — '{blocker_name}' 조인 때문에 '{source_name}'의 행이 "
            f"여러 번 반복되어 값이 부풀려집니다. '{blocker_name}'을(를) 조인 키 단위로 먼저 "
            "집계한 CTE를 만든 뒤 조인하세요."
        )
        if func == "COUNT":
            message += " (건수를 세려는 것이면 COUNT(DISTINCT ...)를 쓰세요.)"
        # 거래 기록(fact)의 측정값을 복제된 채 SUM하면 확실한 오답이라 차단한다.
        # AVG·COUNT, 그리고 상품 무게처럼 속성(dimension)을 판매 행마다 더하는 것은
        # 의도일 수 있어 경고로 둔다.
        source = self.sources[alias]
        is_dimension = isinstance(source, exp.Table) and self.catalog.is_dimension(source.name)
        severity = Severity.ERROR if func == "SUM" and not is_dimension else Severity.WARNING
        return Issue("FANOUT_AGGREGATION", severity, message)

    def _display_name(self, alias: str) -> str:
        source = self.sources[alias]
        return source.name if isinstance(source, exp.Table) else f"{alias}(서브쿼리)"


def _derived_unique_keys(child: Scope, catalog: Catalog) -> frozenset[str] | None:
    """CTE·서브쿼리 결과가 어떤 출력 컬럼 기준으로 유일한지 추론한다."""
    select = child.expression
    if not isinstance(select, exp.Select):
        return None

    outputs: dict[tuple[str, str], str] = {}
    for projection in select.expressions:
        inner = projection.this if isinstance(projection, exp.Alias) else projection
        if isinstance(inner, exp.Column):
            outputs[(inner.table, inner.name)] = projection.alias_or_name

    group = select.args.get("group")
    if group:
        keys = set()
        for expression in group.expressions:
            if (
                not isinstance(expression, exp.Column)
                or (expression.table, expression.name) not in outputs
            ):
                return None
            keys.add(outputs[(expression.table, expression.name)])
        return frozenset(keys)

    if any(select.find_all(exp.AggFunc)) and not select.args.get("joins"):
        return frozenset()  # GROUP BY 없는 집계 → 결과 1행 → 무엇과 조인해도 복제되지 않음

    selected = {alias: src for alias, (_node, src) in child.selected_sources.items()}
    if len(selected) == 1 and not select.args.get("joins"):
        ((alias, source),) = selected.items()
        if isinstance(source, exp.Table):
            grain = catalog.grain_of(source.name)
            if grain and all((alias, g) in outputs for g in grain):
                return frozenset(outputs[(alias, g)] for g in grain)
            if grain:
                return _NEVER_UNIQUE  # grain 컬럼을 일부 버렸으므로 행이 중복될 수 있다
    return None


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


def _conjuncts(node: exp.Expression | None):
    if node is None:
        return
    if isinstance(node, exp.Paren):
        yield from _conjuncts(node.this)
    elif isinstance(node, exp.And):
        yield from _conjuncts(node.left)
        yield from _conjuncts(node.right)
    else:
        yield node


# ---------------------------------------------------------------------------
# 2. 고객 수를 주문 단위 ID로 세는 실수
# ---------------------------------------------------------------------------
def _customer_id_issues(scope: Scope) -> list[Issue]:
    issues = []
    for count in scope.find_all(exp.Count):
        if isinstance(count.this, exp.Distinct) and any(
            c.name == "customer_id" for c in count.this.find_all(exp.Column)
        ):
            issues.append(
                Issue(
                    "CUSTOMER_ID_COUNT",
                    Severity.ERROR,
                    "customer_id는 주문마다 새로 발급되는 ID라 고객 수가 아니라 주문 수가 됩니다. "
                    "고객 수는 customers.customer_unique_id로 세세요.",
                )
            )
    group = scope.expression.args.get("group")
    if group and any(
        isinstance(e, exp.Column) and e.name == "customer_id" for e in group.expressions
    ):
        issues.append(
            Issue(
                "CUSTOMER_ID_GROUPING",
                Severity.WARNING,
                "customer_id로 그룹핑하면 고객별이 아니라 주문별 집계가 됩니다. "
                "고객별 분석은 customers.customer_unique_id로 그룹핑하세요.",
            )
        )
    return issues


# ---------------------------------------------------------------------------
# 3. SQLite 정수 나눗셈
# ---------------------------------------------------------------------------
def _integer_division_issues(
    tree: exp.Expression, schema: dict[str, dict[str, str]]
) -> list[Issue]:
    column_types: dict[str, str] = {}
    for cols in schema.values():
        for name, typ in cols.items():
            # 같은 이름이 테이블마다 다른 타입이면 판단하지 않는다.
            column_types[name] = (
                typ.upper() if column_types.get(name, typ.upper()) == typ.upper() else ""
            )

    def is_integer(node: exp.Expression | None) -> bool:
        if node is None:
            return False
        if isinstance(node, exp.Paren):
            return is_integer(node.this)
        if isinstance(node, exp.Count):
            return True
        if isinstance(node, exp.Literal):
            return node.is_int
        if isinstance(node, exp.Column):
            return column_types.get(node.name.lower(), "") in _INTEGER_TYPES
        if isinstance(node, exp.Cast):
            return node.to.this.name in {"INT", "BIGINT", "SMALLINT", "TINYINT"}
        if isinstance(node, exp.Sum | exp.Min | exp.Max | exp.Abs):
            return is_integer(node.this)
        if isinstance(node, exp.Add | exp.Sub | exp.Mul | exp.Mod):
            return is_integer(node.left) and is_integer(node.right)
        if isinstance(node, exp.Case):
            branches = [branch.args.get("true") for branch in node.args.get("ifs") or []]
            branches.append(node.args.get("default"))
            return all(is_integer(b) for b in branches)
        return False

    issues = []
    for div in tree.find_all(exp.Div):
        if is_integer(div.this) and is_integer(div.expression):
            issues.append(
                Issue(
                    "INTEGER_DIVISION",
                    Severity.ERROR,
                    f"{div.sql(dialect='sqlite')} — SQLite는 정수끼리 나누면 소수점을 버려 "
                    "비율이 0이 됩니다. 분자에 1.0을 곱하거나 CAST(... AS REAL)을 쓰세요.",
                )
            )
    return issues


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
def _limit_without_order_issues(tree: exp.Expression) -> list[Issue]:
    if tree.args.get("limit") and not tree.args.get("order"):
        return [
            Issue(
                "LIMIT_WITHOUT_ORDER",
                Severity.WARNING,
                "ORDER BY 없이 LIMIT을 쓰면 어떤 행이 나올지 보장되지 않습니다. "
                "상위 N개를 원하면 정렬 기준을 지정하세요.",
            )
        ]
    return []

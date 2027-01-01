"""SELECT 하나가 어떤 행을 만드는지 분석한다.

집계 규칙(aggregation.py)이 물어보는 것은 세 가지다.
  - 조인 때문에 이 테이블의 행이 복제되는가
  - 서브쿼리·CTE의 결과는 어떤 컬럼 조합으로 유일한가
  - 안쪽에서 이미 복제된 행을 바깥에서 집계하고 있지 않은가

판단할 수 없으면 '복제 없음'으로 본다.
정상 SQL을 막으면 에이전트가 불필요한 수정을 반복하기 때문이다.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from functools import cached_property

from sqlglot import exp
from sqlglot.optimizer.scope import Scope, traverse_scope

from sqlagent.semantic import Catalog

Key = frozenset[str]
ColumnRef = tuple[str, str]  # (별칭, 컬럼)
# 별칭마다 값이 하나로 정해진 컬럼 (예: payment_sequential = 1, GROUP BY p.payment_type)
Fixed = dict[str, set[str]]


@dataclass(frozen=True)
class Repeat:
    """한 테이블의 행이 조인으로 복제된 상황."""

    origin: str  # 복제되는 쪽
    blocker: str  # 복제를 일으키는 쪽
    is_dimension: bool
    varying: Key  # 복제된 행끼리 값이 다를 수 있는 출력 컬럼
    split_by: Key | None  # 이 출력 컬럼까지 정해지면 복제가 아니다. 출력에 없으면 None


class QueryRows:
    """쿼리 안의 SELECT를 한 번씩만 분석해 두고, 바깥 SELECT가 안쪽 결과를 물어볼 수 있게 한다."""

    def __init__(self, qualified: exp.Expression, catalog: Catalog):
        self.catalog = catalog
        self.scopes = list(traverse_scope(qualified))
        self._by_expression = {id(scope.expression): scope for scope in self.scopes}
        self._rows: dict[int, SelectRows] = {}

    def selects(self) -> list[SelectRows]:
        return [rows for scope in self.scopes if (rows := self.of(scope))]

    def of(self, source: object) -> SelectRows | None:
        """SELECT를 분석한 결과. 테이블이나 UNION이면 None."""
        if not isinstance(source, Scope) or not isinstance(source.expression, exp.Select):
            return None
        if id(source) not in self._rows:
            self._rows[id(source)] = SelectRows(source, self)
        return self._rows[id(source)]

    def of_subquery(self, node: exp.Expression) -> SelectRows | None:
        """식 안에 괄호로 들어간 스칼라 서브쿼리."""
        return self.of(self._by_expression.get(id(node.unnest())))


class SelectRows:
    def __init__(self, scope: Scope, query: QueryRows):
        self.scope = scope
        self.query = query
        self.select: exp.Select = scope.expression
        # scope.sources에는 FROM에 없는 앞선 CTE까지 들어 있어서, 실제로 FROM/JOIN에 쓴 것만 본다.
        self.sources = {alias: src for alias, (_node, src) in scope.selected_sources.items()}
        self.fixed: Fixed = {}
        self._joined: dict[tuple[str, str], set[str]] = {}  # (별칭, 상대) → 별칭 쪽 조인 컬럼
        self._equal: list[tuple[ColumnRef, ColumnRef]] = []
        self._null_checked: set[ColumnRef] = set()  # LEFT JOIN한 테이블에 IS NULL을 건 컬럼
        self._read_conditions()
        self.names = self._output_names()

    # ------------------------------------------------------------------
    # 조건 읽기
    # ------------------------------------------------------------------
    def _read_conditions(self) -> None:
        joins = list(self.scope.find_all(exp.Join))  # FROM (a JOIN b ON ...)처럼 묶은 것도 읽는다
        where = self.select.args.get("where")
        left_joined = {join.alias_or_name for join in joins if join.side == "LEFT"}
        for root in [*(join.args.get("on") for join in joins), where.this if where else None]:
            for condition in conjuncts(root):
                if isinstance(condition, exp.EQ):
                    self._read_equality(condition.left, condition.right)
                    self._read_equality(condition.right, condition.left)
                elif isinstance(condition, exp.Is) and isinstance(condition.expression, exp.Null):
                    column = condition.this
                    if self.owns(column) and column.table in left_joined:
                        self._null_checked.add((column.table, column.name))

    def _read_equality(self, column: exp.Expression, other: exp.Expression) -> None:
        if not self.owns(column):
            return
        if self.owns(other):
            if column.table != other.table:
                self._joined.setdefault((column.table, other.table), set()).add(column.name)
                self._equal.append(((column.table, column.name), (other.table, other.name)))
        elif isinstance(other, exp.Literal | exp.Column | exp.Subquery):
            # 상수, 바깥 쿼리의 컬럼, 스칼라 서브쿼리는 비교하는 행마다 값이 하나다.
            self.fixed.setdefault(column.table, set()).add(column.name)

    def owns(self, node: object) -> bool:
        return isinstance(node, exp.Column) and node.table in self.sources

    def _output_names(self) -> dict[ColumnRef, str]:
        """출력에 있는 컬럼과 그 이름. 조인에서 같다고 한 컬럼도 같은 출력으로 본다."""
        names: dict[ColumnRef, str] = {}
        for projection in self.select.expressions:
            column = projection.unalias()
            if self.owns(column):
                names.setdefault((column.table, column.name), projection.alias_or_name)
        size = -1
        while size != len(names):
            size = len(names)
            for a, b in self._equal:
                if a in names:
                    names.setdefault(b, names[a])
        return names

    # ------------------------------------------------------------------
    # 조인으로 행이 복제되는가
    # ------------------------------------------------------------------
    def keys_of(self, alias: str) -> list[Key] | None:
        """한 행을 가리키는 컬럼 조합들. 없으면 빈 리스트, 모르면 None."""
        source = self.sources[alias]
        if isinstance(source, exp.Table):
            grain = self.query.catalog.grain_of(source.name)
            return [frozenset(grain)] if grain else None
        if isinstance(source, Scope) and isinstance(source.expression, exp.SetOperation):
            # UNION은 중복을 없앤다. UNION ALL은 행이 중복될 수 있으므로 유일 키가 없다.
            operation = source.expression
            return [frozenset(operation.named_selects)] if operation.args.get("distinct") else []
        rows = self.query.of(source)
        return rows.output_keys if rows else None

    def unreached(self, start: str, grouped: Fixed | None = None) -> tuple[set[str], list[str]]:
        """start의 한 행에서 출발해, 행이 하나로 정해지는 테이블을 차례로 이어 간다.

        끝까지 이어지지 않는 테이블이 남으면 그 테이블이 start의 행을 복제한다.
        """
        grouped = grouped or {}
        reached = {start}
        found = True
        while found:
            found = False
            for alias in self.sources.keys() - reached:
                columns = self._join_columns(alias, reached) | grouped.get(alias, set())
                if self._is_one_row(alias, columns):
                    reached.add(alias)
                    found = True
        rest = [alias for alias in self.sources if alias not in reached]
        rest.sort(key=lambda alias: not self._join_columns(alias, reached))  # 이어진 것을 먼저
        return reached, rest

    def _join_columns(self, alias: str, others: Iterable[str]) -> set[str]:
        return {c for other in others for c in self._joined.get((alias, other), ())}

    def _is_one_row(self, alias: str, columns: set[str]) -> bool:
        keys = self.keys_of(alias)
        if keys is None or self._is_unmatched(alias):
            return True
        known = columns | self.fixed.get(alias, set())
        return any(key <= known for key in keys)

    def _is_unmatched(self, alias: str) -> bool:
        """LEFT JOIN 뒤 조인 컬럼이나 키가 NULL인, 곧 짝이 없는 행만 남겼는가."""
        required = self._join_columns(alias, self.sources).union(*(self.keys_of(alias) or []))
        return any(a == alias and column in required for a, column in self._null_checked)

    def repeat_of(self, column: exp.Column, grouped: Fixed | None = None) -> Repeat | None:
        """이 컬럼이 속한 행이 복제되면 그 이유를, 아니면 None을 돌려준다."""
        alias = column.table
        reached, rest = self.unreached(alias, grouped)
        if rest:
            same = {name for (a, _), name in self.names.items() if a in reached}
            return Repeat(
                origin=self._display_name(alias),
                blocker=self._display_name(rest[0]),
                is_dimension=self._is_dimension(alias, column.name),
                varying=frozenset(n for (a, _), n in self.names.items() if a in rest) - same,
                split_by=self._missing_names(reached, rest),
            )

        # 이 SELECT에서는 복제되지 않아도, 안쪽 서브쿼리에서 이미 복제된 행일 수 있다.
        inner = self.query.of(self.sources[alias])
        repeat = inner.output_repeats.get(column.name) if inner else None
        if repeat is None:
            return None
        known = self.fixed.get(alias, set()) | (grouped or {}).get(alias, set())
        if repeat.split_by is not None and repeat.split_by <= known:
            return None
        varying = (self.names.get((alias, name)) for name in repeat.varying)
        return replace(
            repeat,
            varying=frozenset(name for name in varying if name),
            split_by=self._rename(alias, repeat.split_by),
        )

    def _missing_names(self, reached: set[str], rest: list[str]) -> Key | None:
        names: set[str] = set()
        for alias in rest:
            known = self._join_columns(alias, reached) | self.fixed.get(alias, set())
            options = [self._rename(alias, key - known) for key in self.keys_of(alias) or []]
            found = next((option for option in options if option is not None), None)
            if found is None:
                return None
            names |= found
        return frozenset(names)

    def _rename(self, alias: str, columns: Key | None) -> Key | None:
        """이 SELECT의 출력 이름으로 바꾼다. 출력에 없는 컬럼이 있으면 None."""
        if columns is None or any((alias, c) not in self.names for c in columns):
            return None
        return frozenset(self.names[alias, c] for c in columns)

    # ------------------------------------------------------------------
    # 바깥 SELECT가 보는 결과
    # ------------------------------------------------------------------
    @property
    def group(self) -> list[exp.Expression]:
        group = self.select.args.get("group")
        return group.expressions if group else []

    @property
    def is_distinct(self) -> bool:
        return bool(self.select.args.get("distinct"))

    def is_one_aggregated_row(self) -> bool:
        """GROUP BY 없이 집계만 해서 결과가 한 행인가."""
        return not self.group and any(
            agg.find_ancestor(exp.Window) is None for agg in self.scope.find_all(exp.AggFunc)
        )

    def has_one_row(self) -> bool:
        """집계했거나, 키를 상수로 정해 둬서 결과가 많아야 한 행인가."""
        return self.is_one_aggregated_row() or any(
            any(key <= self.fixed.get(alias, set()) for key in self.keys_of(alias) or [])
            and not self.unreached(alias)[1]
            for alias in self.sources
        )

    @cached_property
    def output_keys(self) -> list[Key] | None:
        """결과의 한 행을 가리키는 출력 컬럼 조합들. 없으면 빈 리스트, 모르면 None."""
        if self.is_one_aggregated_row() or not self.select.args.get("from_"):
            return [frozenset()]  # SELECT '2018-01-01' AS start처럼 FROM이 없어도 한 행이다
        outputs = {p.unalias().sql(): p.alias_or_name for p in self.select.expressions}
        if len(set(outputs.values())) < len(outputs):
            return None  # 이름이 같은 출력 컬럼이 둘이면 어느 쪽을 가리키는지 알 수 없다
        if self.group:
            return self._keys_after_merge({e.sql(): e for e in self.group}, outputs)

        keys: list[Key] = []
        combined: set[str] = set()  # 모든 테이블의 키를 합치면 항상 한 행을 가리킨다
        has_every_key = True
        unknown = False
        for alias in self.sources:
            source_keys = self.keys_of(alias)
            if source_keys is None:
                unknown = True
                continue
            fixed = self.fixed.get(alias, set())
            renamed = [self._rename(alias, key - fixed) for key in source_keys]
            renamed = [key for key in renamed if key is not None]
            if not renamed:
                has_every_key = False
                continue
            combined |= renamed[0]
            if not self.unreached(alias)[1]:
                keys += renamed  # 복제되지 않았으니 원래 키가 결과에서도 키다
        if has_every_key and not unknown:
            keys.append(frozenset(combined))
        keys += self._row_number_keys(outputs)
        if self.is_distinct:
            projections = {p.unalias().sql(): p.unalias() for p in self.select.expressions}
            keys += self._keys_after_merge(projections, outputs)
        return None if unknown and not keys else keys

    def _keys_after_merge(
        self, merged_by: dict[str, exp.Expression], outputs: dict[str, str]
    ) -> list[Key]:
        """GROUP BY나 DISTINCT로 묶은 식들이 유일하다. 키가 들어 있으면 거기에 딸린 컬럼은 뺀다.

        예) GROUP BY o.order_id, o.order_status — 상태는 주문마다 하나라 order_id만으로 유일하다.
        """
        candidates = [set(merged_by)]
        for alias in self.sources:
            reached, _ = self.unreached(alias)
            others = {s for s, e in merged_by.items() if not _depends_only_on(e, reached)}
            for key in self.keys_of(alias) or []:
                found = self._merged_expressions(alias, key, merged_by)
                if found is not None:
                    candidates.append(found | others)
        return [frozenset(outputs[s] for s in c) for c in candidates if c <= outputs.keys()]

    def _merged_expressions(
        self, alias: str, key: Key, merged_by: dict[str, exp.Expression]
    ) -> set[str] | None:
        found = set()
        for column in key - self.fixed.get(alias, set()):
            same = self._same_columns((alias, column))
            match = next(
                (s for s, e in merged_by.items() if self.owns(e) and (e.table, e.name) in same),
                None,
            )
            if match is None:
                return None
            found.add(match)
        return found

    def _same_columns(self, column: ColumnRef) -> set[ColumnRef]:
        same = {column}
        size = 0
        while size != len(same):
            size = len(same)
            same |= {b for a, b in self._equal if a in same}
        return same

    def _row_number_keys(self, outputs: dict[str, str]) -> list[Key]:
        """ROW_NUMBER()는 PARTITION BY 안에서 겹치지 않아, 바깥에서 rn = 1을 걸면 한 행만 남는다.

        RANK()는 같은 순위가 여러 행일 수 있어 넣지 않는다.
        """
        keys = []
        for projection in self.select.expressions:
            window = projection.unalias()
            if isinstance(window, exp.Window) and isinstance(window.this, exp.RowNumber):
                parts = [outputs.get(e.sql()) for e in window.args.get("partition_by") or []]
                if all(parts):
                    keys.append(frozenset([*parts, projection.alias_or_name]))
        return keys

    @cached_property
    def output_repeats(self) -> dict[str, Repeat]:
        """안쪽에서 이미 복제된 행의 출력 컬럼들. 묶거나 집계했으면 더는 복제가 아니다."""
        if self.group or self.is_one_aggregated_row():
            return {}
        repeats = {}
        for projection in self.select.expressions:
            column = projection.unalias()
            repeat = self.repeat_of(column) if self.owns(column) else None
            if repeat and self.is_distinct:
                # 복제된 행끼리 다른 값이 출력에 없으면 DISTINCT가 한 행으로 합친다.
                repeat = replace(repeat, split_by=repeat.varying) if repeat.varying else None
            if repeat:
                repeats[projection.alias_or_name] = repeat
        return repeats

    def merges_rows_of(self, name: str) -> str | None:
        """DISTINCT나 GROUP BY로 줄이면서 서로 다른 행까지 합친 컬럼이면 원래 테이블 이름.

        예) SELECT DISTINCT order_id, price — 한 주문에 가격이 같은 상품 두 개가 한 행이 된다.
        """
        column = self.projection(name)
        if not self.owns(column):
            return None
        if self.group:
            merged_by = {e.sql(): e for e in self.group}
        elif self.is_distinct:
            merged_by = {p.unalias().sql(): p.unalias() for p in self.select.expressions}
        else:
            return None
        keys = self.keys_of(column.table)
        if column.sql() not in merged_by or not keys:
            return None
        if any(self._merged_expressions(column.table, key, merged_by) is not None for key in keys):
            return None
        return self._display_name(column.table)

    def projection(self, name: str) -> exp.Expression | None:
        found = next((p for p in self.select.expressions if p.alias_or_name == name), None)
        return found.unalias() if found else None

    def grouped_columns(self, expressions: Iterable[exp.Expression]) -> Fixed:
        columns: Fixed = {}
        for expression in expressions:
            if self.owns(expression):
                columns.setdefault(expression.table, set()).add(expression.name)
        return columns

    # ------------------------------------------------------------------
    # 이름과 종류
    # ------------------------------------------------------------------
    def _display_name(self, alias: str) -> str:
        source = self.sources[alias]
        return source.name if isinstance(source, exp.Table) else f"{alias}(서브쿼리)"

    def _is_dimension(self, alias: str, column: str) -> bool:
        source = self.sources[alias]
        if isinstance(source, exp.Table):
            return self.query.catalog.is_dimension(source.name)
        inner = self.query.of(source)
        origin = inner.projection(column) if inner else None
        return (
            inner is not None
            and inner.owns(origin)
            and inner._is_dimension(origin.table, origin.name)
        )


def conjuncts(node: exp.Expression | None) -> Iterator[exp.Expression]:
    """AND로 이어진 조건을 하나씩 나눈다. OR로 이어진 조건은 통째로 돌려준다."""
    if isinstance(node, exp.Paren):
        yield from conjuncts(node.this)
    elif isinstance(node, exp.And):
        yield from conjuncts(node.left)
        yield from conjuncts(node.right)
    elif node is not None:
        yield node


def _depends_only_on(expression: exp.Expression, aliases: set[str]) -> bool:
    """이 식의 값이 주어진 테이블의 한 행만 정해지면 하나로 정해지는가."""
    if isinstance(expression, exp.Window):
        if expression.args.get("order"):
            return False
        return all(_depends_only_on(e, aliases) for e in expression.args.get("partition_by") or [])
    return all(column.table in aliases for column in expression.find_all(exp.Column))

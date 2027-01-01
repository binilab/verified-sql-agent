"""LLM이 생성한 SQL을 실행 전에 정적으로 검증한다.

검사 순서
  1. 문법: sqlglot으로 파싱되는가
  2. 문장 수: 정확히 한 문장인가 (`SELECT 1; DROP TABLE ...` 차단)
  3. 종류: 읽기 전용 조회(SELECT/WITH/UNION)인가, 내부에 쓰기 구문이 없는가
  4. 함수: 파일 접근·확장 로딩 함수를 쓰지 않는가
  5. 스키마: 존재하는 테이블·컬럼만 참조하는가 (없으면 비슷한 이름을 제안)
  6. 집계: 실행은 되지만 숫자가 틀리는 패턴이 없는가 (aggregation.py)

문제를 발견하면 '무엇이 왜 틀렸고 어떻게 고치는지'를 메시지로 남겨
에이전트가 그대로 LLM에게 전달해 SQL을 고치게 한다.
"""

from __future__ import annotations

import difflib
import re

import sqlglot
from sqlglot import exp
from sqlglot.errors import OptimizeError, ParseError
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import build_scope

from sqlagent.db import DENIED_FUNCTIONS
from sqlagent.guard.aggregation import lint
from sqlagent.guard.report import GuardReport, Issue, Severity
from sqlagent.semantic import Catalog

_WRITE_NODE_NAMES = (
    "Insert", "Update", "Delete", "Merge", "Drop", "Create", "Alter", "TruncateTable",
    "Command", "Pragma", "Attach", "Detach", "Transaction", "Commit", "Rollback", "Set", "Use",
)  # fmt: skip
WRITE_NODES = tuple(getattr(exp, name) for name in _WRITE_NODE_NAMES if hasattr(exp, name))

_UNRESOLVED_COLUMN = re.compile(
    r"Column '(?P<a>[^']+)' could not be resolved|Unknown column: (?P<b>\S+)"
)


class SQLGuard:
    def __init__(
        self, column_types: dict[str, dict[str, str]], catalog: Catalog, *, agg_guard: bool = True
    ):
        self.agg_guard = agg_guard
        self.schema = {
            table.lower(): {col.lower(): typ for col, typ in cols.items()}
            for table, cols in column_types.items()
        }
        self.catalog = catalog
        self._all_columns = sorted(
            f"{table}.{col}" for table, cols in self.schema.items() for col in cols
        )

    def check(self, sql: str) -> GuardReport:
        sql = sql.strip().rstrip(";").strip()
        report = GuardReport(sql=sql)
        if not sql:
            report.issues.append(_error("EMPTY_SQL", "SQL이 비어 있습니다."))
            return report

        tree = self._parse_single_statement(sql, report)
        if tree is None:
            return report

        self._check_read_only(tree, report)
        self._check_functions(tree, report)
        self._check_tables(tree, report)
        if not report.ok:
            return report

        qualified = self._qualify(tree, report)
        if qualified is not None and self.agg_guard:
            # 6. 실행은 되지만 숫자가 틀리는 SQL인지 검사 (aggregation.py)
            report.issues.extend(lint(qualified, self.schema, self.catalog))
        return report

    # ---- 1~2. 문법과 문장 수 ----
    def _parse_single_statement(self, sql: str, report: GuardReport) -> exp.Expression | None:
        try:
            statements = [s for s in sqlglot.parse(sql, read="sqlite") if s is not None]
        except ParseError as exc:
            first_line = str(exc).splitlines()[0]
            report.issues.append(_error("SYNTAX_ERROR", f"SQL 문법 오류: {first_line}"))
            return None
        if len(statements) != 1:
            report.issues.append(
                _error(
                    "MULTIPLE_STATEMENTS", "SQL은 한 문장만 실행할 수 있습니다. 하나로 합치세요."
                )
            )
            return None
        return statements[0]

    # ---- 3. 읽기 전용 여부 ----
    def _check_read_only(self, tree: exp.Expression, report: GuardReport) -> None:
        write_node = next(tree.find_all(*WRITE_NODES), None)
        if not isinstance(tree, exp.Query) or write_node is not None:
            kind = type(write_node or tree).__name__.upper()
            report.issues.append(
                _error(
                    "NOT_READ_ONLY",
                    f"읽기 전용 조회(SELECT)만 허용됩니다. {kind} 구문은 실행할 수 없습니다.",
                )
            )

    # ---- 4. 위험 함수 ----
    def _check_functions(self, tree: exp.Expression, report: GuardReport) -> None:
        for func in tree.find_all(exp.Func):
            name = (func.name if isinstance(func, exp.Anonymous) else func.sql_name()).lower()
            if name in DENIED_FUNCTIONS:
                report.issues.append(
                    _error("FORBIDDEN_FUNCTION", f"{name}() 함수는 보안상 사용할 수 없습니다.")
                )

    # ---- 5-1. 테이블 존재 여부 ----
    def _check_tables(self, tree: exp.Expression, report: GuardReport) -> None:
        root = build_scope(tree)
        if root is not None:
            for scope in root.traverse():
                visible_ctes = {name.lower() for name in scope.cte_sources}
                for table in scope.tables:
                    self._check_table_node(table, visible_ctes, report)
            return
        cte_names = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}
        for table in tree.find_all(exp.Table):
            self._check_table_node(table, cte_names, report)

    def _check_table_node(
        self, table: exp.Table, visible_ctes: set[str], report: GuardReport
    ) -> None:
        if isinstance(table.this, exp.Func):
            # pragma_table_info() 같은 테이블 함수로 메타데이터나 파일에 접근하는 것을 막는다.
            func_name = table.this.name or table.this.sql_name()
            report.issues.append(
                _error("FORBIDDEN_FUNCTION", f"테이블 함수 {func_name}()는 사용할 수 없습니다.")
            )
            return
        name = table.name.lower()
        if name in self.schema or (name in visible_ctes and not name.startswith("sqlite_")):
            return
        hint = _suggest(name, list(self.schema))
        report.issues.append(_error("UNKNOWN_TABLE", f"'{name}' 테이블이 없습니다.{hint}"))

    # ---- 5-2. 컬럼 존재 여부 ----
    def _qualify(self, tree: exp.Expression, report: GuardReport) -> exp.Expression | None:
        """모든 컬럼에 소속 테이블을 붙인다. 존재하지 않는 컬럼이 있으면 여기서 걸린다."""
        try:
            return qualify(
                tree.copy(),
                schema=self.schema,
                dialect="sqlite",
                validate_qualify_columns=True,
                quote_identifiers=False,
            )
        except OptimizeError as exc:
            message = str(exc)
            match = _UNRESOLVED_COLUMN.search(message)
            if match:
                column = (match.group("a") or match.group("b")).split(".")[-1].lower()
                report.issues.append(self._column_issue(tree, column))
            else:
                report.issues.append(_analysis_skipped(message))
        except Exception as exc:  # 파서가 지원하지 않는 문법이면 실행 단계(DB)에 판단을 맡긴다.
            report.issues.append(_analysis_skipped(str(exc)))
        return None

    def _column_issue(self, tree: exp.Expression, column: str) -> Issue:
        # sqlglot은 '없는 컬럼'과 '여러 테이블에 있는 컬럼'을 같은 오류로 알려 주므로 직접 구분한다.
        used_tables = {t.name.lower() for t in tree.find_all(exp.Table)}
        owners = sorted(t for t in used_tables if column in self.schema.get(t, {}))
        if len(owners) >= 2:
            return _error(
                "AMBIGUOUS_COLUMN",
                f"'{column}' 컬럼이 {', '.join(owners)}에 모두 있습니다. 테이블 별칭을 붙이세요.",
            )
        hint = _suggest(column, self._all_columns, key=lambda c: c.split(".")[-1])
        return _error("UNKNOWN_COLUMN", f"'{column}' 컬럼을 찾을 수 없습니다.{hint}")


def _error(code: str, message: str) -> Issue:
    return Issue(code, Severity.ERROR, message)


def _analysis_skipped(detail: str) -> Issue:
    return Issue(
        "ANALYSIS_SKIPPED",
        Severity.WARNING,
        f"정적 분석을 일부 건너뛰었습니다 ({detail[:80]}). 결과를 한 번 더 확인하세요.",
    )


def _suggest(name: str, candidates: list[str], key=lambda c: c) -> str:
    by_key: dict[str, list[str]] = {}
    for candidate in candidates:
        by_key.setdefault(key(candidate), []).append(candidate)
    close = difflib.get_close_matches(name, list(by_key), n=3, cutoff=0.6)
    if not close:
        return ""
    names = [c for k in close for c in by_key[k]][:4]
    return f" 비슷한 이름: {', '.join(names)}"

"""읽기 전용 SQL 실행기.

SQL 검증기를 통과한 쿼리라도 DB 계층에서 한 번 더 막는다(심층 방어).
검증기에 구멍이 있어도 데이터가 바뀌거나 서버가 멈추지 않게 하는 것이 목적이다.

  1) mode=ro URI 연결     — 파일을 읽기 전용으로 연다.
  2) PRAGMA query_only    — SQLite 엔진이 쓰기 문장을 거부한다.
  3) authorizer 콜백      — SELECT/READ/허용 함수 외 모든 동작(ATTACH, PRAGMA 등)을 거부한다.
  4) progress handler     — 제한 시간을 넘긴 쿼리를 중단한다.
  5) 값 길이 제한          — 함수 한 번으로 거대한 문자열을 만들어 4)를 우회하는 것을 막는다.
  6) fetchmany            — 결과 행 수를 제한한다.
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

# 파일 접근, 확장 로딩, 대용량 메모리 할당이 가능한 함수는 차단한다.
DENIED_FUNCTIONS = frozenset(
    {"load_extension", "readfile", "writefile", "edit", "fts3_tokenizer", "zeroblob", "randomblob"}
)
# progress handler는 SQLite 명령 사이에서만 호출되므로, printf('%*d', 900000000, x)처럼
# C 함수 한 번이 오래 걸리면 시간 제한이 듣지 않는다. 값 하나의 최대 크기를 제한해 막는다.
MAX_VALUE_BYTES = 1_000_000
MAX_CELL_CHARS = 500
MAX_MARKDOWN_CHARS = 30_000
_PROGRESS_INTERVAL = 1_000
_ALLOWED_ACTIONS = frozenset(
    {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
)


class QueryError(Exception):
    """DB가 쿼리를 거부했거나 실행 중 오류가 난 경우."""


class QueryTimeout(QueryError):
    """제한 시간을 넘겨 중단된 경우."""


@dataclass(frozen=True)
class QueryResult:
    columns: list[str]
    rows: list[tuple]
    truncated: bool
    elapsed_ms: float

    @property
    def row_count(self) -> int:
        return len(self.rows)

    def to_records(self) -> list[dict]:
        seen: dict[str, int] = {}
        unique_cols: list[str] = []
        for col in self.columns:
            count = seen.get(col, 0) + 1
            seen[col] = count
            unique_cols.append(col if count == 1 else f"{col}_{count}")
        return [dict(zip(unique_cols, row, strict=True)) for row in self.rows]

    def to_markdown(self, max_rows: int = 20) -> str:
        if not self.columns:
            return "(결과 없음)"
        header = "| " + " | ".join(_format_cell(c) for c in self.columns) + " |"
        divider = "| " + " | ".join("---" for _ in self.columns) + " |"
        body = [
            "| " + " | ".join(_format_cell(v) for v in row) + " |" for row in self.rows[:max_rows]
        ]
        lines = [header, divider, *body]
        if not self.rows:
            lines.append("(0행)")
        notes = []
        if self.row_count > max_rows:
            notes.append(f"{self.row_count - max_rows}행 더 있음")
        if self.truncated:
            notes.append("행 수 제한으로 잘림")
        if notes:
            lines.append(f"... ({', '.join(notes)})")
        rendered = "\n".join(lines)
        if len(rendered) > MAX_MARKDOWN_CHARS:
            return rendered[:MAX_MARKDOWN_CHARS] + "\n... (출력 길이 제한으로 잘림)"
        return rendered


def _format_cell(value) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, float):
        return f"{value:,.4f}".rstrip("0").rstrip(".")
    text = str(value).replace("\r", " ").replace("\n", " ").replace("|", "\\|")
    if len(text) > MAX_CELL_CHARS:
        return text[:MAX_CELL_CHARS] + "..."
    return text


def _authorizer(action: int, arg1, arg2, _db_name, _source) -> int:
    if action not in _ALLOWED_ACTIONS:
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_READ and (arg1 or "").lower().startswith("sqlite_"):
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_FUNCTION and (arg2 or "").lower() in DENIED_FUNCTIONS:
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


class ReadOnlyDatabase:
    def __init__(self, db_path: Path, timeout_s: float = 5.0, max_rows: int = 1000):
        if not Path(db_path).exists():
            raise FileNotFoundError(
                f"DB 파일이 없습니다: {db_path} (sqlagent build-db로 먼저 생성)"
            )
        self.db_path = Path(db_path)
        self.timeout_s = timeout_s
        self.max_rows = max_rows

    def _connect(self, guarded: bool = True) -> sqlite3.Connection:
        uri = f"file:{quote(str(self.db_path.resolve()))}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_VALUE_BYTES)
        conn.execute("PRAGMA query_only = ON")
        if guarded:
            conn.set_authorizer(_authorizer)
        return conn

    def execute(self, sql: str, params: tuple = ()) -> QueryResult:
        conn = self._connect()
        deadline = time.monotonic() + self.timeout_s
        # SQLite VM 명령 1천 개마다 호출되며, 0이 아닌 값을 반환하면 쿼리가 중단된다.
        conn.set_progress_handler(lambda: int(time.monotonic() > deadline), _PROGRESS_INTERVAL)
        started = time.perf_counter()
        try:
            cursor = conn.execute(sql, params)
            rows = cursor.fetchmany(self.max_rows + 1)
            columns = [d[0] for d in cursor.description] if cursor.description else []
        except sqlite3.OperationalError as exc:
            if "interrupted" in str(exc):
                raise QueryTimeout(f"제한 시간 {self.timeout_s}초를 넘겨 중단했습니다.") from exc
            raise QueryError(str(exc)) from exc
        except sqlite3.DatabaseError as exc:
            raise QueryError(str(exc)) from exc
        finally:
            conn.close()

        truncated = len(rows) > self.max_rows
        return QueryResult(
            columns=columns,
            rows=rows[: self.max_rows],
            truncated=truncated,
            elapsed_ms=(time.perf_counter() - started) * 1000,
        )

    def column_types(self) -> dict[str, dict[str, str]]:
        """테이블별 {컬럼: 타입}. 프롬프트와 검증기가 실제 스키마를 기준으로 동작하도록 한다."""
        conn = self._connect(guarded=False)
        try:
            table_sql = (
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )
            tables = [r[0] for r in conn.execute(table_sql)]
            return {
                t: {r[1]: r[2] for r in conn.execute("SELECT * FROM pragma_table_info(?)", (t,))}
                for t in tables
            }
        finally:
            conn.close()

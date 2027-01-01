"""검증 기반 Text-to-SQL 에이전트.

    질문 ─▶ [1. SQL 에이전트 루프] ─▶ 최종 SQL ─▶ [2. 답변 생성] ─▶ [3. 수치 근거 검증] ─▶ 응답
              │ LLM이 도구를 골라 호출: 값 확인 / 시험 실행 / 제출 / 거절
              └ 검증기·DB 오류는 이유와 함께 LLM에게 돌려줘 스스로 고치게 한다 (자동 복구)

LLM은 SQL을 '제안'만 하고, 실행 여부는 항상 코드(SQLGuard + 읽기 전용 DB)가 결정한다.
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from sqlagent.config import DB_PATH
from sqlagent.db import QueryError, QueryResult, ReadOnlyDatabase
from sqlagent.grounding import find_ungrounded_numbers
from sqlagent.guard import SQLGuard
from sqlagent.llm import LLMClient, LLMError, LLMResponse, Usage, create_llm
from sqlagent.prompts import (
    ANSWER_INSTRUCTIONS,
    TOOLS,
    build_answer_prompt,
    build_sql_agent_system,
)
from sqlagent.semantic import Catalog

Status = Literal["answered", "declined", "failed"]


@dataclass
class Step:
    """에이전트가 호출한 도구 한 번의 기록. 평가와 화면의 '추론 과정' 표시에 쓴다."""

    tool: str
    input: dict[str, Any]
    outcome: str  # ok | blocked | db_error | invalid | submitted | declined
    detail: str = ""


@dataclass
class AgentResult:
    question: str
    status: Status
    answer: str | None = None
    sql: str | None = None
    result: QueryResult | None = None
    assumptions: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    decline_reason: str | None = None
    error: str | None = None
    steps: list[Step] = field(default_factory=list)
    ungrounded_numbers: list[str] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    latency_s: float = 0.0
    error_feedback_sent: bool = False

    @property
    def guard_blocks(self) -> int:
        return sum(s.outcome == "blocked" for s in self.steps)

    @property
    def db_errors(self) -> int:
        return sum(s.outcome == "db_error" for s in self.steps)

    @property
    def recovered(self) -> bool:
        """한 번 이상 막히거나 실패했지만 결국 답을 낸 경우."""
        return self.status == "answered" and self.error_feedback_sent

    def to_dict(self, max_rows: int = 50) -> dict[str, Any]:
        data = asdict(self)
        data["result"] = (
            {
                "columns": self.result.columns,
                "rows": [list(r) for r in self.result.rows[:max_rows]],
                "row_count": self.result.row_count,
                "truncated": self.result.truncated,
            }
            if self.result
            else None
        )
        return data


@dataclass
class _Submitted:
    sql: str
    assumptions: list[str]
    result: QueryResult
    warnings: list[str]


@dataclass
class _Declined:
    reason: str


class SQLAgent:
    def __init__(
        self,
        llm: LLMClient,
        db: ReadOnlyDatabase,
        catalog: Catalog | None = None,
        max_steps: int = 8,
        preview_rows: int = 20,
        *,
        agg_guard: bool = True,
    ):
        self.llm = llm
        self.db = db
        self.catalog = catalog or Catalog.load()
        self.column_types = db.column_types()
        self.guard = SQLGuard(self.column_types, self.catalog, agg_guard=agg_guard)
        self.system = build_sql_agent_system(self.catalog, self.column_types)
        self.max_steps = max_steps
        self.preview_rows = preview_rows

    def ask(self, question: str) -> AgentResult:
        started = time.perf_counter()
        result = AgentResult(question=question, status="failed")
        try:
            outcome = self._run_sql_loop(question, result)
            if isinstance(outcome, _Declined):
                result.status = "declined"
                result.decline_reason = outcome.reason
            elif isinstance(outcome, _Submitted):
                result.sql = outcome.sql
                result.result = outcome.result
                result.assumptions = outcome.assumptions
                result.warnings = outcome.warnings
                result.answer = self._write_answer(question, outcome, result)
                result.status = "answered"
                # 답변 속 숫자가 실제 조회 결과에 있는지 확인 (답변 단계의 환각 탐지)
                result.ungrounded_numbers = find_ungrounded_numbers(
                    result.answer, outcome.result, context=f"{question}\n{outcome.sql}"
                )
                if result.ungrounded_numbers:
                    result.warnings.append(
                        f"답변의 수치 {', '.join(result.ungrounded_numbers)}는 조회 결과에서 "
                        "직접 확인되지 않습니다. 파생 계산이거나 오류일 수 있으니 결과표를 "
                        "확인하세요."
                    )
        except LLMError as exc:
            result.error = str(exc)
        except Exception as exc:  # 서비스 경계: 어떤 오류든 '실패' 결과로 돌려준다
            result.status = "failed"
            result.error = f"예상치 못한 오류: {type(exc).__name__}"
        result.latency_s = time.perf_counter() - started
        return result

    # ------------------------------------------------------------------
    # 1단계: 도구 호출 루프
    # ------------------------------------------------------------------
    def _call(self, result: AgentResult, **kwargs) -> LLMResponse:
        try:
            response = self.llm.create(**kwargs)
        except LLMError:
            result.usage.add(Usage(calls=1, missing_usage=1))
            raise
        result.usage.add(response.usage)
        return response

    def _run_sql_loop(self, question: str, result: AgentResult) -> _Submitted | _Declined | None:
        messages: list[dict] = [{"role": "user", "content": question}]
        nudged = False

        for _ in range(self.max_steps):
            response = self._call(result, system=self.system, messages=messages, tools=TOOLS)
            if response.stop_reason == "failed":
                result.error = "모델 응답이 완료되지 않았습니다."
                return None
            if response.stop_reason == "refusal":
                result.error = "모델이 요청 처리를 거절했습니다."
                return None
            if response.stop_reason == "max_tokens":
                result.error = "응답이 최대 길이를 넘어 중단되었습니다."
                return None

            # thinking 블록까지 포함해 응답을 그대로 이어 붙여야 다음 호출에서 맥락이 유지된다.
            messages.append({"role": "assistant", "content": response.content})
            tool_uses = [b for b in response.content if getattr(b, "type", None) == "tool_use"]

            if not tool_uses:
                if nudged:
                    result.error = "최종 SQL을 제출하지 않고 대화를 끝냈습니다."
                    return None
                nudged = True
                messages.append(
                    {
                        "role": "user",
                        "content": "submit_sql 또는 decline 도구로 작업을 마무리하세요.",
                    }
                )
                continue

            tool_results = []
            final: _Submitted | _Declined | None = None
            for block in tool_uses:
                content, is_error, terminal = self._handle_tool(block.name, block.input, result)
                tool_results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": content,
                        "is_error": is_error,
                    }
                )
                final = final or terminal
                if final is not None:
                    return final
            result.error_feedback_sent |= result.guard_blocks + result.db_errors > 0
            messages.append({"role": "user", "content": tool_results})
            nudged = False  # 도구를 다시 쓰기 시작했으면 마무리 안내 기회를 다시 준다

        result.error = f"{self.max_steps}번의 시도 안에 최종 SQL을 제출하지 못했습니다."
        return None

    def _handle_tool(
        self, name: str, args: dict[str, Any], result: AgentResult
    ) -> tuple[str, bool, _Submitted | _Declined | None]:
        """도구 하나를 실행하고 (LLM에게 돌려줄 내용, 오류 여부, 종료 신호)를 반환한다."""
        if not isinstance(args, dict):
            args = {}
        if name == "list_column_values":
            return (*self._list_column_values(args, result), None)
        if name == "run_sql":
            content, is_error, _ = self._validate_and_run(name, args, result)
            return content, is_error, None
        if name == "submit_sql":
            content, is_error, executed = self._validate_and_run(name, args, result)
            if is_error or executed is None:
                return content, True, None
            report, query_result = executed
            raw = args.get("assumptions") or []
            assumptions = [str(a) for a in raw] if isinstance(raw, list) else [str(raw)]
            result.steps[-1].outcome = "submitted"
            warnings = [w.message for w in report.warnings]
            return content, False, _Submitted(report.sql, assumptions, query_result, warnings)
        if name == "decline":
            reason = str(args.get("reason", "")).strip() or "답변할 수 없는 질문입니다."
            result.steps.append(Step(name, args, "declined", reason))
            return "거절 처리했습니다.", False, _Declined(reason)

        result.steps.append(Step(name, args, "invalid", "알 수 없는 도구"))
        return f"'{name}'은(는) 없는 도구입니다.", True, None

    def _validate_and_run(self, tool: str, args: dict[str, Any], result: AgentResult):
        sql = str(args.get("sql", ""))
        report = self.guard.check(sql)
        if not report.ok:
            result.steps.append(Step(tool, args, "blocked", report.feedback()))
            return report.feedback(), True, None
        try:
            query_result = self.db.execute(report.sql)
        except QueryError as exc:
            message = f"[DB 오류] {exc}\nSQL을 고쳐 다시 시도하세요."
            result.steps.append(Step(tool, args, "db_error", message))
            return message, True, None

        summary = f"{query_result.row_count}행" + (
            " (행 수 제한으로 잘림)" if query_result.truncated else ""
        )
        result.steps.append(Step(tool, args, "ok", summary))
        content = f"결과 {summary}\n{query_result.to_markdown(self.preview_rows)}"
        if report.warnings:
            content += "\n\n" + report.feedback()
        return content, False, (report, query_result)

    def _list_column_values(self, args: dict[str, Any], result: AgentResult) -> tuple[str, bool]:
        table, column = str(args.get("table", "")).lower(), str(args.get("column", "")).lower()
        keyword = str(args.get("keyword", ""))
        # 식별자는 파라미터로 바인딩할 수 없으므로 실제 스키마에 있는 이름인지 먼저 확인한다.
        if column not in self.column_types.get(table, {}):
            result.steps.append(Step("list_column_values", args, "invalid", "없는 테이블/컬럼"))
            return f"{table}.{column} 컬럼이 없습니다. 스키마를 다시 확인하세요.", True
        sql = (
            f'SELECT "{column}" AS value, COUNT(*) AS n FROM "{table}" '
            f"WHERE ? = '' OR \"{column}\" LIKE '%' || ? || '%' "
            "GROUP BY 1 ORDER BY n DESC LIMIT 50"
        )
        try:
            values = self.db.execute(sql, (keyword, keyword))
        except QueryError as exc:
            result.steps.append(Step("list_column_values", args, "db_error", str(exc)))
            return f"[DB 오류] {exc}", True
        result.steps.append(Step("list_column_values", args, "ok", f"{values.row_count}개 값"))
        return values.to_markdown(max_rows=50), False

    # ------------------------------------------------------------------
    # 2단계: 조회 결과를 근거로 답변 작성
    # ------------------------------------------------------------------
    def _write_answer(self, question: str, submitted: _Submitted, result: AgentResult) -> str:
        prompt = build_answer_prompt(
            question,
            submitted.sql,
            submitted.result.to_markdown(max_rows=50),
            submitted.assumptions,
            submitted.warnings,
        )
        response = self._call(
            result,
            system=ANSWER_INSTRUCTIONS,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=4000,
        )
        if response.stop_reason in {"refusal", "max_tokens", "failed"}:
            raise LLMError(f"답변 생성 중단 ({response.stop_reason})")
        text = "".join(
            b.text for b in response.content if getattr(b, "type", None) == "text"
        ).strip()
        if not text:
            raise LLMError("모델이 빈 답변을 반환했습니다.")
        return text


def create_agent(
    model: str | None = None,
    db_path: Path | None = None,
    *,
    provider: str | None = None,
    agg_guard: bool = True,
) -> SQLAgent:
    return SQLAgent(
        create_llm(provider, model), ReadOnlyDatabase(db_path or DB_PATH), agg_guard=agg_guard
    )

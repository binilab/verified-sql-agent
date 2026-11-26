from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class Severity(StrEnum):
    ERROR = "error"  # 실행하지 않고 LLM에게 수정을 요청
    WARNING = "warning"  # 실행은 하되 답변에 주의사항으로 표시


@dataclass(frozen=True)
class Issue:
    code: str
    severity: Severity
    message: str


@dataclass
class GuardReport:
    sql: str
    issues: list[Issue] = field(default_factory=list)

    @property
    def errors(self) -> list[Issue]:
        return [i for i in self.issues if i.severity == Severity.ERROR]

    @property
    def warnings(self) -> list[Issue]:
        return [i for i in self.issues if i.severity == Severity.WARNING]

    @property
    def ok(self) -> bool:
        return not self.errors

    def codes(self) -> set[str]:
        return {i.code for i in self.issues}

    def feedback(self) -> str:
        """LLM에게 돌려줄 검증 결과. 무엇이 왜 문제인지와 고치는 방법을 함께 준다."""
        lines: list[str] = []
        if self.errors:
            lines.append("[검증 실패] SQL을 실행하지 않았습니다. 아래 문제를 고쳐 다시 시도하세요.")
            lines.extend(f"- ({i.code}) {i.message}" for i in self.errors)
        if self.warnings:
            lines.append("[검증 경고] 실행은 했지만 의도와 맞는지 확인하세요.")
            lines.extend(f"- ({i.code}) {i.message}" for i in self.warnings)
        return "\n".join(lines) if lines else "[검증 통과]"

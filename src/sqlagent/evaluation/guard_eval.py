"""집계 검증기 단독 평가.

LLM을 쓰지 않고 SQL을 검증기에 바로 넣어 두 가지를 센다.
  - 탐지율: 틀린 SQL 중 검증기가 잡은 비율
  - 오탐률: 맞는 SQL 중 검증기가 문제로 본 비율
검증기는 실행을 막거나(차단) 실행은 하고 주의만 붙이므로(경고) 둘을 나눠 센다.

맞고 틀림은 문항에 적힌 표시만 믿지 않고, 실제 DB에서 실행해 기준 SQL의 결과와 비교한다.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml

from sqlagent.config import PROJECT_ROOT
from sqlagent.db import QueryError, ReadOnlyDatabase
from sqlagent.evaluation.compare import compare_results
from sqlagent.guard import SQLGuard

GUARD_CASES_PATH = PROJECT_ROOT / "eval" / "guard_cases.yaml"

# 실수 유형별 검증 규칙. 비어 있으면 검증기에 아직 규칙이 없는 유형이다.
# 틀린 SQL이 다른 규칙에 걸리면 엉뚱한 이유로 잡은 것이라 탐지로 세지 않는다.
RULES_BY_MISTAKE: dict[str, frozenset[str]] = {
    "중복 집계": frozenset({"FANOUT_AGGREGATION", "DISTINCT_MERGES_ROWS"}),
    "고객 ID": frozenset({"CUSTOMER_ID_COUNT", "CUSTOMER_ID_GROUPING"}),
    "정수 나눗셈": frozenset({"INTEGER_DIVISION"}),
    "주문 상태 누락": frozenset({"REVENUE_WITHOUT_STATUS"}),
    "정렬 없는 LIMIT": frozenset({"LIMIT_WITHOUT_ORDER"}),
    "세는 단위": frozenset(),
    "매출 정의": frozenset(),
    "평균·비율 기준": frozenset(),
    "기간·날짜": frozenset(),
    "빠지는 행": frozenset(),
    "순위·구간": frozenset(),
}

Outcome = Literal["차단", "경고", "통과"]


@dataclass(frozen=True)
class GuardCase:
    id: str
    question: str
    sql: str
    correct: bool
    note: str  # 맞는 SQL이면 작성 형태, 틀린 SQL이면 틀린 이유
    mistake: str | None = None


@dataclass(frozen=True)
class GuardQuestion:
    id: str
    question: str
    ordered: bool
    cases: tuple[GuardCase, ...]

    @property
    def reference(self) -> GuardCase:
        return self.cases[0]


@dataclass(frozen=True)
class GuardCheck:
    case: GuardCase
    outcome: Outcome
    codes: tuple[str, ...]
    detected: bool  # 틀린 SQL을 알맞은 규칙으로 잡았는지


def load_guard_questions(path: Path = GUARD_CASES_PATH) -> list[GuardQuestion]:
    questions = []
    for item in yaml.safe_load(path.read_text(encoding="utf-8")):
        cases = [
            GuardCase(f"{item['id']}-c{n}", item["question"], c["sql"], True, c["form"])
            for n, c in enumerate(item["correct"], start=1)
        ]
        for n, w in enumerate(item["wrong"], start=1):
            if w["mistake"] not in RULES_BY_MISTAKE:
                raise ValueError(f"{item['id']}: 모르는 실수 유형 '{w['mistake']}'")
            cases.append(
                GuardCase(
                    f"{item['id']}-w{n}", item["question"], w["sql"], False, w["why"], w["mistake"]
                )
            )
        questions.append(
            GuardQuestion(
                item["id"], item["question"], bool(item.get("ordered", False)), tuple(cases)
            )
        )

    ids = [q.id for q in questions]
    duplicated = {i for i in ids if ids.count(i) > 1}
    if duplicated:
        raise ValueError(f"중복된 질문 ID: {sorted(duplicated)}")
    return questions


def find_label_errors(questions: list[GuardQuestion], db: ReadOnlyDatabase) -> list[str]:
    """맞다고 적은 SQL이 기준과 다르거나, 틀리다고 적은 SQL이 기준과 같으면 알려 준다."""
    errors = []
    for question in questions:
        try:
            expected = db.execute(question.reference.sql)
        except QueryError as exc:
            errors.append(f"{question.reference.id}: 실행 오류 ({exc})")
            continue
        for case in question.cases[1:]:
            try:
                actual = db.execute(case.sql)
            except QueryError as exc:
                errors.append(f"{case.id}: 실행 오류 ({exc})")
                continue
            same, reason = compare_results(expected, actual, ordered=question.ordered)
            if same != case.correct:
                label = "맞는 SQL인데 결과가 다름" if case.correct else "틀린 SQL인데 결과가 같음"
                errors.append(f"{case.id}: {label} ({reason})")
    return errors


def run_guard(questions: list[GuardQuestion], guard: SQLGuard) -> list[GuardCheck]:
    checks = []
    for case in (c for q in questions for c in q.cases):
        report = guard.check(case.sql)
        outcome: Outcome = "차단" if report.errors else "경고" if report.warnings else "통과"
        # 차단됐으면 차단한 규칙만, 아니면 경고한 규칙만 남긴다.
        codes = tuple(sorted({i.code for i in report.errors or report.warnings}))
        rules = RULES_BY_MISTAKE[case.mistake] if case.mistake else frozenset()
        checks.append(GuardCheck(case, outcome, codes, bool(rules & set(codes))))
    return checks


def summarize_guard(checks: list[GuardCheck]) -> dict:
    def count(selected: list[GuardCheck]) -> dict[str, int]:
        return {
            "total": len(selected),
            "blocked": sum(c.detected and c.outcome == "차단" for c in selected),
            "warned": sum(c.detected and c.outcome == "경고" for c in selected),
            "other_rule": sum(not c.detected and c.outcome != "통과" for c in selected),
            "missed": sum(c.outcome == "통과" for c in selected),
        }

    wrong = [c for c in checks if not c.case.correct]
    correct = [c for c in checks if c.case.correct]
    return {
        "wrong": count(wrong),
        # 검증기에 규칙이 있는 실수만 따로 센다.
        "wrong_with_rule": count([c for c in wrong if RULES_BY_MISTAKE[c.case.mistake or ""]]),
        "by_mistake": {
            mistake: count([c for c in wrong if c.case.mistake == mistake])
            for mistake in RULES_BY_MISTAKE
        },
        "correct": {
            "total": len(correct),
            "blocked": sum(c.outcome == "차단" for c in correct),
            "warned": sum(c.outcome == "경고" for c in correct),
        },
    }


def render_guard_tables(checks: list[GuardCheck]) -> str:
    """유형별 집계와 문항별 결과를 마크다운 표로 만든다."""
    summary = summarize_guard(checks)
    lines = [
        "| 틀린 SQL의 실수 유형 | 개수 | 차단 | 경고 | 다른 규칙에 걸림 | 누락 |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    rows = [*summary["by_mistake"].items(), ("합계", summary["wrong"])]
    for name, n in rows:
        mark = "" if name == "합계" or RULES_BY_MISTAKE[name] else " (규칙 없음)"
        lines.append(
            f"| {name}{mark} | {n['total']} | {n['blocked']} | {n['warned']} "
            f"| {n['other_rule']} | {n['missed']} |"
        )
    for title, correct in (("맞는 SQL", True), ("틀린 SQL", False)):
        head = "작성 형태" if correct else "실수 유형 | 틀린 이유"
        lines += ["", f"### {title}", "", f"| ID | {head} | 결과 | 걸린 규칙 |"]
        lines.append("| --- | --- | --- | --- |" + ("" if correct else " --- |"))
        for c in checks:
            if c.case.correct == correct:
                detail = c.case.note if correct else f"{c.case.mistake} | {c.case.note}"
                codes = ", ".join(f"`{code}`" for code in c.codes)
                lines.append(f"| {c.case.id} | {detail} | {c.outcome} | {codes} |")
    return "\n".join(lines) + "\n"

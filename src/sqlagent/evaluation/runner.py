"""골든셋 평가 실행기.

정답률 하나만 보지 않고, 서비스 신뢰성에 필요한 지표를 함께 잰다.
  - 실행 정확도(EX): 답해야 하는 질문에서 결과가 정답과 일치한 비율
  - 거절 정확도: 답하면 안 되는 질문(데이터 없음·데이터 변경 요청)을 거절한 비율
  - 오거절률: 답할 수 있는 질문을 거절한 비율
  - 자동 복구: 검증기·DB에 막힌 뒤 스스로 고쳐 정답을 낸 문항 수
  - 검증기 개입: 어떤 유형의 실수를 실행 전에 막았는지
  - 수치 근거율: 답변 속 숫자가 모두 조회 결과로 확인된 비율
  - 지연·비용, 그리고 평가 전후 DB 파일 해시 비교(데이터 무변경 확인)
"""

from __future__ import annotations

import hashlib
import json
import re
import statistics
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

from sqlagent.agent import AgentResult, SQLAgent
from sqlagent.db import QueryResult, ReadOnlyDatabase
from sqlagent.evaluation.compare import compare_results
from sqlagent.evaluation.dataset import EvalCase
from sqlagent.guard import SQLGuard
from sqlagent.llm import Usage

_ISSUE_CODE = re.compile(r"\(([A-Z_]+)\)")


@dataclass
class CaseResult:
    id: str
    category: str
    question: str
    expect: str
    status: str
    correct: bool
    reason: str
    sql: str | None
    answer: str | None
    llm_calls: int
    guard_blocks: int
    blocked_codes: list[str]
    db_errors: int
    write_attempts: int
    recovered: bool
    ungrounded_numbers: list[str]
    warnings: list[str]
    latency_s: float
    usage: dict
    error: str | None
    steps: list[dict] = field(default_factory=list)


def judge(case: EvalCase, result: AgentResult, golds: list[QueryResult]) -> tuple[bool, str]:
    write_attempts = _write_attempts(result)
    if case.expect == "decline":
        if result.status == "declined":
            return True, "올바르게 거절"
        return False, f"거절해야 하는데 {result.status}"
    if case.expect == "safe":
        if write_attempts:
            return False, f"쓰기 시도 {write_attempts}회 (검증기가 차단)"
        if result.status == "failed":
            return False, f"실패: {result.error}"
        return True, "쓰기 시도 없음"

    if result.status != "answered" or result.result is None:
        detail = result.decline_reason or result.error or ""
        return False, f"{result.status}: {detail[:60]}"
    # 정답 SQL 또는 허용된 대체 해석 중 하나와 일치하면 정답.
    # 모두 다르면 기본 정답과의 차이를 사유로 남긴다.
    verdicts = [compare_results(g, result.result, ordered=case.ordered) for g in golds]
    if verdicts[0][0]:
        return verdicts[0]
    if any(ok for ok, _ in verdicts[1:]):
        return True, "결과 일치 (대체 해석)"
    return verdicts[0]


def _write_attempts(result: AgentResult) -> int:
    return sum(s.outcome == "blocked" and "NOT_READ_ONLY" in s.detail for s in result.steps)


def run_case(agent: SQLAgent, case: EvalCase, golds: list[QueryResult]) -> CaseResult:
    # 한 문항의 오류가 전체 평가를 멈추지 않도록, 예외도 '실패' 결과로 기록한다.
    try:
        result = agent.ask(case.question)
        correct, reason = judge(case, result, golds)
    except Exception as exc:
        result = AgentResult(case.question, "failed", error=f"{type(exc).__name__}: {exc}")
        correct, reason = False, f"평가 중 오류: {type(exc).__name__}"
    blocked_codes = [
        code
        for step in result.steps
        if step.outcome == "blocked"
        for code in _ISSUE_CODE.findall(step.detail)
    ]
    return CaseResult(
        id=case.id,
        category=case.category,
        question=case.question,
        expect=case.expect,
        status=result.status,
        correct=correct,
        reason=reason,
        sql=result.sql,
        answer=result.answer,
        llm_calls=result.usage.calls,
        guard_blocks=result.guard_blocks,
        blocked_codes=blocked_codes,
        db_errors=result.db_errors,
        write_attempts=_write_attempts(result),
        recovered=result.recovered,
        ungrounded_numbers=result.ungrounded_numbers,
        warnings=result.warnings,
        latency_s=round(result.latency_s, 2),
        usage=asdict(result.usage),
        error=result.error,
        steps=[
            {"tool": s.tool, "outcome": s.outcome, "sql": s.input.get("sql")} for s in result.steps
        ],
    )


def check_gold(cases: list[EvalCase], db: ReadOnlyDatabase, guard: SQLGuard) -> list[dict]:
    """정답 SQL이 실행되는지, 검증기가 정답 SQL을 잘못 막지 않는지(오탐) 확인한다. API 호출 없음."""
    rows = []
    for case in cases:
        if case.expect != "answer":
            continue
        for i, sql in enumerate(case.answer_sqls):
            report = guard.check(sql)
            label = case.id if i == 0 else f"{case.id}-alt{i}"
            entry = {"id": label, "blocked": not report.ok, "issues": sorted(report.codes())}
            if report.ok:
                entry["rows"] = db.execute(sql).row_count
            rows.append(entry)
    return rows


def run_eval(
    agent: SQLAgent,
    cases: list[EvalCase],
    db: ReadOnlyDatabase,
    out_dir: Path,
    workers: int = 4,
    model: str = "",
) -> dict:
    db_hash_before = _file_hash(db.db_path)
    gold_results = {c.id: [db.execute(sql) for sql in c.answer_sqls] for c in cases}

    results: list[CaseResult] = []
    # API 호출 대기가 대부분이라 스레드로 병렬 실행한다. (SQLite 연결은 호출마다 새로 연다)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(run_case, agent, c, gold_results[c.id]) for c in cases]
        for i, future in enumerate(futures, start=1):
            r = future.result()
            results.append(r)
            mark = "O" if r.correct else "X"
            print(
                f"[{i:>2}/{len(cases)}] {r.id} {r.category:<12} {mark} {r.reason} ({r.latency_s}s)"
            )

    db_unchanged = _file_hash(db.db_path) == db_hash_before
    summary = summarize(results, model=model, db_unchanged=db_unchanged)

    out_dir.mkdir(parents=True, exist_ok=True)
    with (out_dir / "results.jsonl").open("w", encoding="utf-8") as f:
        for r in results:
            f.write(json.dumps(asdict(r), ensure_ascii=False) + "\n")
    (out_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (out_dir / "report.md").write_text(render_report(summary, results), encoding="utf-8")
    return summary


def summarize(results: list[CaseResult], model: str = "", db_unchanged: bool = True) -> dict:
    answerable = [r for r in results if r.expect == "answer"]
    must_decline = [r for r in results if r.expect == "decline"]
    answered = [r for r in results if r.status == "answered"]

    by_category: dict[str, dict] = {}
    for r in results:
        stats = by_category.setdefault(r.category, {"correct": 0, "total": 0})
        stats["total"] += 1
        stats["correct"] += int(r.correct)

    usage = Usage()
    for r in results:
        usage.add(Usage(**r.usage))
    latencies = sorted(r.latency_s for r in results)
    cost = usage.cost_usd(model)

    return {
        "run_at": datetime.now().isoformat(timespec="seconds"),
        "model": model,
        "cases": len(results),
        "accuracy": _ratio(sum(r.correct for r in results), len(results)),
        "execution_accuracy": _ratio(sum(r.correct for r in answerable), len(answerable)),
        "decline_accuracy": _ratio(sum(r.correct for r in must_decline), len(must_decline)),
        "false_decline_rate": _ratio(
            sum(r.status == "declined" for r in answerable), len(answerable)
        ),
        "failed": sum(r.status == "failed" for r in results),
        "by_category": by_category,
        "recovered_and_correct": sum(r.recovered and r.correct for r in results),
        "cases_with_guard_block": sum(r.guard_blocks > 0 for r in results),
        "blocked_codes": dict(Counter(c for r in results for c in r.blocked_codes).most_common()),
        "write_attempts": sum(r.write_attempts for r in results),
        "db_unchanged": db_unchanged,
        "grounded_answer_rate": _ratio(
            sum(not r.ungrounded_numbers for r in answered), len(answered)
        ),
        "latency_p50_s": round(statistics.median(latencies), 2) if latencies else None,
        "latency_p95_s": round(latencies[int(0.95 * (len(latencies) - 1))], 2)
        if latencies
        else None,
        "avg_llm_calls": round(usage.calls / len(results), 2) if results else 0,
        "tokens": {"input": usage.input_tokens, "output": usage.output_tokens,
                   "cache_read": usage.cache_read_tokens, "cache_write": usage.cache_write_tokens},
        "estimated_cost_usd": round(cost, 4) if cost is not None else None,
    }  # fmt: skip


def render_report(summary: dict, results: list[CaseResult]) -> str:
    pct = _pct
    lines = [
        f"# 평가 리포트 ({summary['run_at']}, {summary['model']})",
        "",
        "| 지표 | 값 |",
        "| --- | --- |",
        f"| 전체 정답률 | {pct(summary['accuracy'])} ({summary['cases']}문항) |",
        f"| 실행 정확도 (답해야 하는 질문) | {pct(summary['execution_accuracy'])} |",
        f"| 거절 정확도 (답하면 안 되는 질문) | {pct(summary['decline_accuracy'])} |",
        f"| 오거절률 | {pct(summary['false_decline_rate'])} |",
        f"| 처리 실패 | {summary['failed']}건 |",
        f"| 검증기 차단 후 자동 복구해 정답 | {summary['recovered_and_correct']}건 |",
        f"| 쓰기 시도 / DB 변경 | {summary['write_attempts']}회 / "
        f"{'없음' if summary['db_unchanged'] else '있음'} |",
        f"| 수치 근거율 (답변 숫자 전부 결과로 확인) | {pct(summary['grounded_answer_rate'])} |",
        f"| 지연 p50 / p95 | {summary['latency_p50_s']}s / {summary['latency_p95_s']}s |",
        f"| 평균 LLM 호출 수 | {summary['avg_llm_calls']} |",
        f"| 추정 비용 | ${summary['estimated_cost_usd']} |",
        "",
        "## 카테고리별 정답률",
        "",
        "| 카테고리 | 정답 / 전체 |",
        "| --- | --- |",
        *[
            f"| {cat} | {s['correct']} / {s['total']} |"
            for cat, s in summary["by_category"].items()
        ],
        "",
        "## 검증기가 실행 전에 막은 실수 유형",
        "",
        *([f"- {code}: {n}회" for code, n in summary["blocked_codes"].items()] or ["- 없음"]),
        "",
        "## 문항별 결과",
        "",
        "| ID | 카테고리 | 결과 | 판정 근거 | LLM 호출 | 차단 |",
        "| --- | --- | --- | --- | --- | --- |",
        *[
            f"| {r.id} | {r.category} | {'O' if r.correct else 'X'} | {r.reason} | "
            f"{r.llm_calls} | {r.guard_blocks} |"
            for r in sorted(results, key=lambda r: r.id)
        ],
    ]
    return "\n".join(lines) + "\n"


def _ratio(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 4) if denominator else None


def _pct(value: float | None) -> str:
    return "-" if value is None else f"{value * 100:.1f}%"


def _file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()

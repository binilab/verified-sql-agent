"""검증기 단독 평가 테스트.

CI에는 원본 데이터가 없어 문항의 맞고 틀림을 확인할 수 없다. 대신 모든 문항이 스키마에서 실행되는지,
표시가 틀리면 알려 주는지, 다른 규칙에 걸린 것을 탐지로 세지 않는지 확인한다.
"""

import pytest

from sqlagent.db import ReadOnlyDatabase
from sqlagent.evaluation.guard_eval import (
    find_label_errors,
    load_guard_questions,
    render_guard_tables,
    run_guard,
    summarize_guard,
)

RIGHT = "SELECT COUNT(*) * 1.0 / 2 FROM orders"


def write_question(tmp_path, *, correct=(RIGHT,), wrong=()):
    lines = ["- id: T01", "  question: 질문", "  correct:"]
    lines += [f'    - {{form: 형태, sql: "{sql}"}}' for sql in correct]
    lines.append("  wrong:")
    lines += [f'    - {{mistake: {name}, why: 이유, sql: "{sql}"}}' for name, sql in wrong]
    path = tmp_path / "guard.yaml"
    path.write_text("\n".join(lines), encoding="utf-8")
    return load_guard_questions(path)


def test_every_case_runs_and_both_sides_are_balanced(mini_db_path):
    db = ReadOnlyDatabase(mini_db_path)
    questions = load_guard_questions()
    cases = [case for question in questions for case in question.cases]
    for case in cases:
        db.execute(case.sql)  # 없는 컬럼이나 문법 오류가 있으면 여기서 실패한다
    assert sum(c.correct for c in cases) == sum(not c.correct for c in cases)
    assert all({c.correct for c in q.cases} == {True, False} for q in questions)
    assert len({c.sql for c in cases}) == len(cases)


def test_wrong_labels_stop_the_measurement(tmp_path, mini_db_path):
    db = ReadOnlyDatabase(mini_db_path)
    questions = write_question(
        tmp_path,
        correct=(RIGHT, "SELECT COUNT(*) FROM orders"),
        wrong=[("정수 나눗셈", RIGHT), ("세는 단위", "SELECT missing FROM orders")],
    )
    errors = find_label_errors(questions, db)
    assert [error.split(":")[0] for error in errors] == ["T01-c2", "T01-w1", "T01-w2"]
    assert "맞는 SQL인데" in errors[0] and "틀린 SQL인데" in errors[1] and "실행 오류" in errors[2]


def test_only_the_matching_rule_counts_as_detection(tmp_path, guard):
    int_division = "SELECT COUNT(*) / 3 FROM orders"
    questions = write_question(
        tmp_path,
        correct=(RIGHT, "SELECT SUM(price) FROM order_items"),
        wrong=[
            ("정수 나눗셈", int_division),
            ("기간·날짜", int_division),  # 막히기는 하지만 날짜 때문에 막힌 것이 아니다
            ("고객 ID", "SELECT COUNT(*) FROM customers"),
        ],
    )
    checks = run_guard(questions, guard)
    assert [c.outcome for c in checks] == ["통과", "경고", "차단", "차단", "통과"]

    summary = summarize_guard(checks)
    assert summary["wrong"] == {
        "total": 3, "blocked": 1, "warned": 0, "other_rule": 1, "missed": 1,
    }  # fmt: skip
    assert summary["wrong_with_rule"]["total"] == 2
    assert summary["correct"] == {"total": 2, "blocked": 0, "warned": 1}
    assert "| 기간·날짜 (규칙 없음) | 1 | 0 | 0 | 1 | 0 |" in render_guard_tables(checks)


def test_unknown_mistake_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="모르는 실수 유형"):
        write_question(tmp_path, wrong=[("오타", RIGHT)])

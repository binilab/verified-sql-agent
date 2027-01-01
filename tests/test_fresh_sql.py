import json

import pytest

from sqlagent.config import PROJECT_ROOT
from sqlagent.db import ReadOnlyDatabase
from sqlagent.evaluation.dataset import EvalCase, load_cases
from sqlagent.evaluation.fresh_sql import (
    FRESH_QUESTIONS_PATH,
    build_prompts,
    check_collected,
    collect,
    load_collected,
    parse_sql,
)

COUNT = "SELECT COUNT(*) FROM orders"
CASES = [
    EvalCase(id=f"Q{n}", category="count", question=f"질문 {n}", gold_sql=COUNT) for n in (1, 2)
]


@pytest.fixture()
def db(mini_db_path) -> ReadOnlyDatabase:
    return ReadOnlyDatabase(mini_db_path)


def test_collected_sql_is_judged_by_running_it(db, tmp_path):
    answers = {
        "맞는 모델": json.dumps({"sql": "SELECT COUNT(order_id) AS n FROM orders"}),
        "틀린 모델": json.dumps({"sql": "SELECT COUNT(*) FROM order_items"}),
        "없는 컬럼": json.dumps({"sql": "SELECT SUM(amount) FROM orders"}),
        "끊긴 답": '{"sql": "SELECT COUNT(*) FR',
    }
    rows = collect(
        CASES[:1],
        db,
        {"이름만": "스키마"},
        list(answers),
        tmp_path / "sql.jsonl",
        ask=lambda model, system, question: answers[model],
    )
    assert [row["result"] for row in rows] == ["정답", "오답", "실행 실패", "SQL 없음"]


def test_collecting_again_continues_where_it_stopped(db, tmp_path):
    out = tmp_path / "sql.jsonl"
    asked = []

    def ask(model, system, question):
        asked.append(question)
        return json.dumps({"sql": COUNT})

    collect(CASES[:1], db, {"이름만": "스키마"}, ["모델"], out, ask=ask)
    with out.open("a", encoding="utf-8") as file:
        file.write('{"id": "Q2", "mod')  # 적다가 멈춘 줄
    rows = collect(CASES, db, {"이름만": "스키마"}, ["모델"], out, ask=ask)

    assert asked == ["질문 1", "질문 2"]
    assert [row["id"] for row in rows] == ["Q1", "Q2"]
    assert [json.loads(line)["id"] for line in out.read_text().splitlines()] == ["Q1", "Q2"]


def test_names_only_prompt_has_no_hints(catalog, db):
    prompts = build_prompts(catalog, db.column_types())
    assert "지표 정의" in prompts["설명 포함"]
    assert "지표 정의" not in prompts["이름만"]
    assert "order_payments(order_id TEXT, payment_sequential INTEGER" in prompts["이름만"]


@pytest.mark.parametrize(
    ("content", "sql"),
    [
        ('{"sql": "SELECT 1"}', "SELECT 1"),
        ('```json\n{"sql": "SELECT\\\\n1"}\n```', "SELECT\n1"),
        ("", ""),
        ("SELECT 1", ""),
        ('["SELECT 1"]', ""),
        ('{"query": "SELECT 1"}', ""),
    ],
)
def test_sql_is_taken_out_of_the_answer(content, sql):
    assert parse_sql(content) == sql


def test_fresh_questions_run_on_the_schema(db):
    cases = load_cases(FRESH_QUESTIONS_PATH)
    assert len(cases) == 40
    for case in cases:
        db.execute(case.gold_sql)


def test_mistakes_count_only_when_their_own_rule_finds_them(guard):
    fanout = (
        "SELECT SUM(oi.price) FROM order_items oi JOIN order_payments p ON p.order_id = oi.order_id"
    )
    rows = [
        {"result": "정답", "sql": COUNT},
        {"result": "오답", "sql": fanout, "mistakes": ["중복 집계", "기간·날짜"]},
        # 상태 조건이 없다는 경고는 떴지만 정수 나눗셈을 잡은 것은 아니다.
        {
            "result": "오답",
            "sql": "SELECT SUM(price) FROM order_items",
            "mistakes": ["정수 나눗셈"],
        },
        {"result": "오답", "sql": COUNT, "mistakes": ["기간·날짜"]},
    ]
    assert check_collected(rows, guard) == {
        ("정답", "통과"): 1,
        ("오답", "차단"): 1,
        ("오답", "경고"): 1,
        ("오답", "통과"): 1,
        ("규칙이 있는 실수", "탐지"): 1,
        ("규칙이 있는 실수", "누락"): 1,
    }


def test_verdicts_on_sql_written_by_models(guard):
    """로컬 모델이 쓴 SQL에서 맞는 답은 막지 않고, 규칙이 있는 실수는 하나만 놓친다."""
    rows = load_collected(PROJECT_ROOT / "eval" / "fresh_sql.jsonl")
    assert all(bool(row.get("mistakes")) == (row["result"] == "오답") for row in rows)

    counts = check_collected(rows, guard)
    assert counts.total() == 160 + 20
    assert counts["정답", "차단"] == 0
    assert counts["규칙이 있는 실수", "누락"] == 1  # COUNT(*) FILTER로 나눈 F27

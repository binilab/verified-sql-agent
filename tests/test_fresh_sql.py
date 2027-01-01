import json

import pytest

from sqlagent.db import ReadOnlyDatabase
from sqlagent.evaluation.dataset import EvalCase, load_cases
from sqlagent.evaluation.fresh_sql import (
    FRESH_QUESTIONS_PATH,
    build_prompts,
    collect,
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

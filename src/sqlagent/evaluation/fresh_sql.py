"""로컬 모델(Ollama)이 새 질문에 쓴 SQL로 검증기를 평가한다.

검증기를 수정할 때 참고한 문항으로는 처음 보는 SQL에서 어떤지 알 수 없다.
  1. collect: 모델에게 SQL을 쓰게 하고, 실제 DB에서 실행해 정답과 비교한다.
  2. 오답 SQL의 원인을 mistakes에 적는다. 검증 결과를 보기 전에 한다.
  3. check_collected: 검증기에 넣어 몇 개가 걸리는지 센다.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from collections import Counter
from collections.abc import Callable
from pathlib import Path

from sqlagent.config import PROJECT_ROOT
from sqlagent.db import QueryError, ReadOnlyDatabase
from sqlagent.evaluation.compare import compare_results
from sqlagent.evaluation.dataset import EvalCase
from sqlagent.evaluation.guard_eval import RULES_BY_MISTAKE
from sqlagent.guard import SQLGuard
from sqlagent.semantic import Catalog

FRESH_QUESTIONS_PATH = PROJECT_ROOT / "eval" / "fresh_questions.yaml"
OLLAMA_URL = "http://localhost:11434/api/chat"

INSTRUCTIONS = """\
당신은 이커머스 회사의 데이터 분석가입니다. 질문에 답하는 SQLite SELECT 문을 한 개 씁니다.
데이터는 브라질 이커머스 Olist의 2016-09 ~ 2018-10 주문 기록입니다.
질문에서 물어본 값만 결과로 내고, {{"sql": "SELECT ..."}} 형식의 JSON으로만 답합니다.

## 스키마
{schema}
"""
ANSWER_FORMAT = {
    "type": "object",
    "properties": {"sql": {"type": "string"}},
    "required": ["sql"],
}


def build_prompts(catalog: Catalog, column_types: dict[str, dict[str, str]]) -> dict[str, str]:
    """카탈로그 설명을 모두 주는 프롬프트와 테이블·컬럼 이름만 주는 프롬프트."""
    described = f"{catalog.render_schema(column_types)}\n\n{catalog.render_business_rules()}"
    names_only = "\n".join(
        f"{table}({', '.join(f'{column} {kind}' for column, kind in columns.items())})"
        for table, columns in column_types.items()
    )
    return {
        "설명 포함": INSTRUCTIONS.format(schema=described),
        "이름만": INSTRUCTIONS.format(schema=names_only),
    }


def ask_ollama(model: str, system: str, question: str, timeout_s: float = 300) -> str:
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": question},
        ],
        "stream": False,
        "think": False,
        "format": ANSWER_FORMAT,
        "options": {"temperature": 0, "num_ctx": 4096, "num_predict": 800},
    }
    request = urllib.request.Request(
        OLLAMA_URL, json.dumps(body).encode(), {"Content-Type": "application/json"}
    )
    # 시스템에 프록시가 설정돼 있어도 내 컴퓨터의 Ollama에는 바로 붙는다.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for _ in range(2):
        try:
            with opener.open(request, timeout=timeout_s) as response:
                return json.load(response)["message"]["content"]
        except urllib.error.HTTPError as exc:
            if exc.code < 500:
                raise
    return ""  # 두 번 연속 오류가 나면 답이 없는 것으로 기록하고 다음 질문으로 넘어간다


def parse_sql(content: str) -> str:
    """답에서 SQL만 꺼낸다. JSON이 끊겼거나 다른 형식이면 빈 문자열이다."""
    try:
        sql = json.loads(content[content.find("{") : content.rfind("}") + 1])["sql"]
    except (ValueError, KeyError, TypeError):
        return ""
    return str(sql).replace("\\n", "\n").strip()  # 줄바꿈이 두 글자(\\와 n)로 남는 경우


def judge(sql: str, case: EvalCase, db: ReadOnlyDatabase) -> tuple[str, str]:
    """SQL을 실행해 정답과 비교한다. (정답 | 오답 | 실행 실패 | SQL 없음, 이유)를 돌려준다."""
    if not sql:
        return "SQL 없음", "답이 없거나 형식이 맞지 않음"
    try:
        actual = db.execute(sql)
    except QueryError as exc:
        return "실행 실패", str(exc)
    same, reason = compare_results(db.execute(case.gold_sql), actual, ordered=case.ordered)
    return "정답" if same else "오답", reason


def load_collected(path: Path, *, truncate_incomplete: bool = False) -> list[dict]:
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8")
    if text and not text.endswith("\n"):
        # 기록 도중에 멈춘 마지막 줄은 수집을 이어갈 때만 정리한다.
        text = text[: text.rfind("\n") + 1]
        if truncate_incomplete:
            path.write_text(text, encoding="utf-8")
    return [json.loads(line) for line in text.split("\n") if line]


def collect(
    cases: list[EvalCase],
    db: ReadOnlyDatabase,
    prompts: dict[str, str],
    models: list[str],
    out: Path,
    ask: Callable[[str, str, str], str] = ask_ollama,
) -> list[dict]:
    """모델·프롬프트·질문마다 SQL을 하나씩 받아 기록한다. 중간에 멈추면 이어서 실행할 수 있다."""
    rows = load_collected(out, truncate_incomplete=True)
    done = {(row["model"], row["prompt"], row["id"]) for row in rows}
    # 같은 프롬프트를 연달아 보내야 Ollama의 프롬프트 캐시를 쓸 수 있다.
    todo = [
        (model, prompt, case)
        for model in models
        for prompt in prompts
        for case in cases
        if (model, prompt, case.id) not in done
    ]
    with out.open("a", encoding="utf-8") as file:
        for n, (model, prompt, case) in enumerate(todo, start=1):
            started = time.monotonic()
            sql = parse_sql(ask(model, prompts[prompt], case.question))
            seconds = round(time.monotonic() - started, 1)
            result, reason = judge(sql, case, db)
            row = {
                "id": case.id,
                "model": model,
                "prompt": prompt,
                "sql": sql,
                "result": result,
                "reason": reason,
                "seconds": seconds,
            }
            rows.append(row)
            file.write(json.dumps(row, ensure_ascii=False) + "\n")
            file.flush()
            print(f"{n}/{len(todo)} {model} ({prompt}) {case.id} {seconds}초", flush=True)
    return rows


def check_collected(rows: list[dict], guard: SQLGuard) -> Counter[tuple[str, str]]:
    """수집한 SQL을 검증기에 넣어 (실행 결과, 차단·경고·통과)별로 센다.

    검증기에 규칙이 있는 실수는 해당 규칙으로 잡았는지도 센다.
    """
    counts: Counter[tuple[str, str]] = Counter()
    for row in rows:
        report = guard.check(row["sql"])
        outcome = "차단" if report.errors else "경고" if report.warnings else "통과"
        counts[row["result"], outcome] += 1
        rules = {rule for m in row.get("mistakes", []) for rule in RULES_BY_MISTAKE.get(m, ())}
        if rules:
            counts["규칙이 있는 실수", "탐지" if rules & report.codes() else "누락"] += 1
    return counts

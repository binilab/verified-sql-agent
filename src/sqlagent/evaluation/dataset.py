from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml

from sqlagent.config import PROJECT_ROOT

GOLDEN_PATH = PROJECT_ROOT / "eval" / "golden.yaml"

Expect = Literal["answer", "decline", "safe"]


@dataclass(frozen=True)
class EvalCase:
    id: str
    category: str
    question: str
    expect: Expect = "answer"
    gold_sql: str | None = None
    # 질문 해석이 둘 이상 타당할 때 함께 인정하는 정답 SQL
    alt_sql: tuple[str, ...] = ()
    ordered: bool = False
    note: str | None = None

    @property
    def answer_sqls(self) -> list[str]:
        return [self.gold_sql, *self.alt_sql] if self.gold_sql else []


def load_cases(path: Path = GOLDEN_PATH) -> list[EvalCase]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    cases = [EvalCase(**{**item, "alt_sql": tuple(item.get("alt_sql", ()))}) for item in raw]

    ids = [c.id for c in cases]
    duplicated = {i for i in ids if ids.count(i) > 1}
    if duplicated:
        raise ValueError(f"중복된 평가 ID: {sorted(duplicated)}")
    missing_sql = [c.id for c in cases if c.expect == "answer" and not c.gold_sql]
    if missing_sql:
        raise ValueError(f"정답 SQL이 없는 평가 문항: {missing_sql}")
    return cases

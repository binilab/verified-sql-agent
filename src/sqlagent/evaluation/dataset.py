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
    ordered: bool = False
    note: str | None = None


def load_cases(path: Path = GOLDEN_PATH) -> list[EvalCase]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    cases = [EvalCase(**item) for item in raw]

    ids = [c.id for c in cases]
    duplicated = {i for i in ids if ids.count(i) > 1}
    if duplicated:
        raise ValueError(f"중복된 평가 ID: {sorted(duplicated)}")
    missing_sql = [c.id for c in cases if c.expect == "answer" and not c.gold_sql]
    if missing_sql:
        raise ValueError(f"정답 SQL이 없는 평가 문항: {missing_sql}")
    return cases

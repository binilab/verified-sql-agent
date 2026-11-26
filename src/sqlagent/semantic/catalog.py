"""시맨틱 카탈로그 로더.

catalog.yaml 하나를 프롬프트 생성과 SQL 검증(중복 집계 탐지)이 함께 쓰도록
파이썬 객체로 읽어 온다.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

CATALOG_PATH = Path(__file__).with_name("catalog.yaml")


@dataclass(frozen=True)
class TableInfo:
    name: str
    description: str
    grain: tuple[str, ...]
    columns: dict[str, str]
    kind: str = "fact"  # fact(거래 기록) | dimension(속성 정보)


@dataclass(frozen=True)
class Metric:
    name: str
    definition: str
    sql: str | None = None


@dataclass(frozen=True)
class Catalog:
    tables: dict[str, TableInfo]
    relationships: list[tuple[str, str]]
    metrics: list[Metric]
    rules: list[str]

    @classmethod
    def load(cls, path: Path = CATALOG_PATH) -> Catalog:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        tables = {
            name: TableInfo(
                name=name,
                description=spec["description"],
                grain=tuple(spec["grain"]),
                columns=dict(spec["columns"]),
                kind=spec.get("kind", "fact"),
            )
            for name, spec in raw["tables"].items()
        }
        return cls(
            tables=tables,
            relationships=[tuple(pair) for pair in raw["relationships"]],
            metrics=[Metric(**m) for m in raw["metrics"]],
            rules=list(raw["rules"]),
        )

    def is_dimension(self, table: str) -> bool:
        info = self.tables.get(table.lower())
        return info is not None and info.kind == "dimension"

    def grain_of(self, table: str) -> tuple[str, ...] | None:
        info = self.tables.get(table.lower())
        return info.grain if info else None

    def render_schema(self, column_types: dict[str, dict[str, str]] | None = None) -> str:
        """LLM에게 보여 줄 스키마 설명을 만든다. column_types는 실제 DB에서 읽은 타입."""
        lines: list[str] = []
        for table in self.tables.values():
            lines.append(f"### {table.name} — {table.description}")
            lines.append(f"행 식별 기준(grain): {', '.join(table.grain)}")
            types = (column_types or {}).get(table.name, {})
            for column, desc in table.columns.items():
                col_type = f" {types[column]}" if column in types else ""
                lines.append(f"- {column}{col_type}: {desc}")
            lines.append("")

        lines.append("### 조인 관계")
        lines.extend(f"- {left} = {right}" for left, right in self.relationships)
        return "\n".join(lines)

    def render_business_rules(self) -> str:
        lines = ["### 지표 정의"]
        for metric in self.metrics:
            lines.append(f"- {metric.name}: {metric.definition}")
            if metric.sql:
                lines.append(f"  SQL: {metric.sql}")
        lines.append("")
        lines.append("### 집계 규칙")
        lines.extend(f"{i}. {rule}" for i, rule in enumerate(self.rules, start=1))
        return "\n".join(lines)

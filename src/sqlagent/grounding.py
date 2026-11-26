"""답변 수치 근거 검증.

답변 생성 단계의 LLM이 조회 결과에 없는 숫자를 만들어 내지 않았는지(환각) 검사한다.
답변 속 숫자를 모두 뽑아 결과 표의 값과 비교하고, 반올림·퍼센트·한국어 단위(만, 억)는 허용한다.
직접 찾을 수 없는 숫자는 '오류'가 아니라 '확인 필요'로 표시한다 (파생 계산일 수 있으므로).
"""

from __future__ import annotations

import re

from sqlagent.db import QueryResult

_NUMBER = re.compile(
    r"(?<![\w.])(?P<int>-?\d{1,3}(?:,\d{3})+|-?\d+)(?P<frac>\.\d+)?\s*(?P<unit>%|퍼센트|만|억)?"
)
_UNIT_SCALE = {"만": 1e4, "억": 1e8}
_RELATIVE_TOLERANCE = 0.005  # 0.5%: '약 1,360만'처럼 유효숫자 3~4자리로 반올림한 표현까지 허용


def find_ungrounded_numbers(answer: str, result: QueryResult, context: str = "") -> list[str]:
    """답변에서 조회 결과로 뒷받침되지 않는 숫자 표현 목록을 반환한다.

    context(질문·SQL)에 이미 나온 숫자(예: '2017년', '상위 5개')는 검사하지 않는다.
    """
    candidates = [float(v) for row in result.rows for v in row if _is_number(v)]
    candidates.append(float(result.row_count))
    context_numbers = {value for value, *_ in _extract(context)}

    ungrounded: list[str] = []
    for value, decimals, unit, raw in _extract(answer):
        if _is_trivial(value, decimals, unit) or value in context_numbers:
            continue
        if not any(_matches(value, decimals, unit, c) for c in candidates):
            ungrounded.append(raw)
    return list(dict.fromkeys(ungrounded))


def _extract(text: str):
    for match in _NUMBER.finditer(text):
        frac = match.group("frac") or ""
        unit = match.group("unit") or ""
        number = float(match.group("int").replace(",", "") + frac)
        decimals = len(frac) - 1 if frac else 0
        yield number, decimals, unit, match.group(0).strip()


def _is_trivial(value: float, decimals: int, unit: str) -> bool:
    if unit or decimals:
        return False
    if abs(value) <= 12:  # 순위, 월, 'N개' 같은 작은 정수
        return True
    return 1900 <= value <= 2100  # 연도


def _matches(value: float, decimals: int, unit: str, candidate: float) -> bool:
    scale = _UNIT_SCALE.get(unit, 1.0)
    shown = value * scale
    # 답변에 표시된 자릿수만큼의 반올림 오차는 허용한다 (예: 4.09 ↔ 4.0862).
    rounding = 0.5 * 10 ** (-decimals) * scale
    targets = [candidate]
    if unit in ("%", "퍼센트"):
        targets.append(candidate * 100)  # 결과가 0.136이고 답변이 13.6%인 경우
    return any(abs(shown - t) <= max(abs(t) * _RELATIVE_TOLERANCE, rounding) for t in targets)


def _is_number(value) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)

"""답변 수치 근거 검증.

답변 생성 단계의 LLM이 조회 결과에 없는 숫자를 만들어 내지 않았는지(환각) 검사한다.
답변 속 숫자를 모두 뽑아 결과 표의 값과 비교한다.
  - 금액·비율처럼 소수인 값: 반올림, 퍼센트 변환, 한국어 단위(만, 억)를 허용한다.
  - 건수·인원처럼 정수인 값: 정확히 일치해야 한다 (13,500건을 13,499건으로 쓰면 잡아낸다).
직접 찾을 수 없는 숫자는 '오류'가 아니라 '확인 필요'로 표시한다 (파생 계산일 수 있으므로).
"""

from __future__ import annotations

import re

from sqlagent.db import QueryResult

# 앞이 숫자·소수점·쉼표가 아닌 곳에서 시작하는 숫자. (한글 바로 뒤의 숫자 '약13,500'도 잡는다)
# 음수 부호는 앞이 숫자가 아닐 때만 인정한다 ('10-20'의 '-20'을 음수로 읽지 않기 위해).
_NUMBER = re.compile(
    r"(?<![\d.,])(?P<int>(?<!\d)-?\d{1,3}(?:,\d{3})+|(?<!\d)-?\d+)"
    r"(?P<frac>\.\d+)?\s*(?P<unit>%|퍼센트|만|억)?"
)
# 숫자 비교 전에 지우는 날짜·시각 표기
_DATE_LIKE = re.compile(
    r"\d{4}-\d{1,2}(?:-\d{1,2})?"  # 2017-11-24, 2018-08
    r"|\d{4}년\s*\d{1,2}월(?:\s*\d{1,2}일)?"  # 2017년 11월 24일
    r"|\d{1,2}월\s*\d{1,2}일"  # 11월 24일
    r"|\d{1,2}:\d{2}(?::\d{2})?"  # 10:30
)
_UNIT_SCALE = {"만": 1e4, "억": 1e8}
_RELATIVE_TOLERANCE = 0.005  # 0.5%: '약 1,360만'처럼 유효숫자 3~4자리로 반올림한 표현까지 허용


def find_ungrounded_numbers(answer: str, result: QueryResult, context: str = "") -> list[str]:
    """답변에서 조회 결과로 뒷받침되지 않는 숫자 표현 목록을 반환한다.

    context(질문·SQL)에 이미 나온 숫자(예: '2017년', '상위 5개')는 검사하지 않는다.
    """
    candidates = [v for row in result.rows for v in row if _is_number(v)]
    candidates.append(result.row_count)
    context_numbers = {(value, unit) for value, _, unit, _ in _extract(context)}

    ungrounded: list[str] = []
    for value, decimals, unit, raw in _extract(answer):
        if _is_trivial(value, decimals, unit) or (value, unit) in context_numbers:
            continue
        if not any(_matches(value, decimals, unit, c) for c in candidates):
            ungrounded.append(raw)
    return list(dict.fromkeys(ungrounded))


def _extract(text: str):
    text = _DATE_LIKE.sub(" ", text)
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
    if not unit and decimals == 0 and _is_integral(candidate):
        return shown == candidate  # 건수·인원 같은 정수는 정확히 일치해야 한다
    # 자릿수 반올림 오차는 허용하되 '1억' 같은 큰 단위의 과도한 오차는 제한한다.
    rounding = 0.5 * 10 ** (-decimals) * scale
    if unit in _UNIT_SCALE:
        rounding = min(rounding, abs(shown) * 0.05)
    targets = [candidate]
    if unit in ("%", "퍼센트"):
        targets.append(candidate * 100)  # 결과가 0.136이고 답변이 13.6%인 경우
    return any(abs(shown - t) <= max(abs(t) * _RELATIVE_TOLERANCE, rounding) for t in targets)


def _is_number(value) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _is_integral(value) -> bool:
    return isinstance(value, int) or (isinstance(value, float) and value.is_integer())

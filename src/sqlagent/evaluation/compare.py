"""정답 SQL과 예측 SQL의 '실행 결과'를 비교한다.

SQL 문자열이 달라도 결과가 같으면 정답으로 본다 (Execution Accuracy).
다음 차이는 허용한다.
  - 예측 결과에 컬럼이 더 있음 (예: 카테고리명 옆에 순위 컬럼 추가)
  - 컬럼 순서·이름이 다름
  - 소수점 반올림 차이, 비율(0.136)과 퍼센트(13.6) 표기 차이
행 순서는 ordered=True인 질문(상위 N, 월별 추이)에서만 비교한다.
"""

from __future__ import annotations

import itertools
import math

from sqlagent.db import QueryResult

# 예측값에 곱해서 정답과 비교해 볼 배율 (퍼센트 ↔ 비율)
_SCALES = (1.0, 0.01, 100.0)
_MAX_ASSIGNMENTS = 10_000


def compare_results(gold: QueryResult, pred: QueryResult, ordered: bool) -> tuple[bool, str]:
    if gold.row_count != pred.row_count:
        return False, f"행 수 불일치 (정답 {gold.row_count}행, 예측 {pred.row_count}행)"
    if gold.row_count == 0:
        return True, "둘 다 결과 없음"

    gold_cols = list(zip(*gold.rows, strict=True))
    pred_cols = list(zip(*pred.rows, strict=True))

    # 정답 컬럼마다, 값 집합이 같은 (예측 컬럼, 배율) 후보를 찾는다.
    candidates: list[list[tuple[int, float]]] = []
    for name, g_col in zip(gold.columns, gold_cols, strict=True):
        options = [
            (j, scale)
            for j, p_col in enumerate(pred_cols)
            for scale in _SCALES
            if _same_values(g_col, p_col, scale)
        ]
        if not options:
            return False, f"정답 컬럼 '{name}'과 값이 일치하는 예측 컬럼이 없음"
        candidates.append(options)

    # 후보 조합 중 행 단위로도 일치하는 것이 하나라도 있으면 정답이다.
    for assignment in itertools.islice(itertools.product(*candidates), _MAX_ASSIGNMENTS):
        columns = [j for j, _ in assignment]
        if len(set(columns)) != len(columns):
            continue
        projected = [tuple(_scale(row[j], s) for j, s in assignment) for row in pred.rows]
        if _rows_equal(gold.rows, projected, ordered):
            return True, "결과 일치"
    reason = "행 순서가 다름" if _rows_equal_any_order(gold, pred, candidates) else "행 조합이 다름"
    return False, reason


def _rows_equal_any_order(gold, pred, candidates) -> bool:
    for assignment in itertools.islice(itertools.product(*candidates), _MAX_ASSIGNMENTS):
        projected = [tuple(_scale(row[j], s) for j, s in assignment) for row in pred.rows]
        if _rows_equal(gold.rows, projected, ordered=False):
            return True
    return False


def _rows_equal(gold_rows, pred_rows, ordered: bool) -> bool:
    if not ordered:
        gold_rows = sorted(gold_rows, key=_row_key)
        pred_rows = sorted(pred_rows, key=_row_key)
    return all(
        all(_equal(a, b) for a, b in zip(g, p, strict=True))
        for g, p in zip(gold_rows, pred_rows, strict=True)
    )


def _same_values(gold_col, pred_col, scale: float) -> bool:
    if scale != 1.0 and not all(_is_number(v) or v is None for v in pred_col):
        return False
    scaled = [_scale(v, scale) for v in pred_col]
    return all(
        _equal(a, b)
        for a, b in zip(sorted(gold_col, key=_key), sorted(scaled, key=_key), strict=True)
    )


def _equal(a, b) -> bool:
    if a is None or b is None:
        return a is None and b is None
    if _is_number(a) and _is_number(b):
        return math.isclose(a, b, rel_tol=1e-3) or _is_rounded(a, b) or _is_rounded(b, a)
    return str(a) == str(b)


def _is_rounded(exact: float, shown: float) -> bool:
    """shown이 exact를 소수 k자리로 반올림한 값인지. (0으로 뭉개진 값은 인정하지 않는다)

    예) 0.006263 → 0.0063 은 허용, 0.003 → 0.0 은 불허 (정수 나눗셈 오답과 구분하기 위해)
    """
    for digits in range(5):
        rounded = round(exact, digits)
        if rounded != 0 and math.isclose(shown, rounded, rel_tol=1e-9, abs_tol=1e-12):
            return True
    return False


def _scale(value, scale: float):
    return value * scale if _is_number(value) and scale != 1.0 else value


def _key(value):
    if value is None:
        return (0, 0.0, "")
    if _is_number(value):
        return (1, round(float(value), 2), "")
    return (2, 0.0, str(value))


def _row_key(row):
    return tuple(_key(v) for v in row)


def _is_number(value) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)

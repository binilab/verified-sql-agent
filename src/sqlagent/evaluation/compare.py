"""정답 SQL과 예측 SQL의 '실행 결과'를 비교한다.

SQL 문자열이 달라도 결과가 같으면 정답으로 본다 (Execution Accuracy).
다음 차이는 허용한다.
  - 예측 결과에 컬럼이 더 있음 (예: 카테고리명 옆에 순위 컬럼 추가)
  - 컬럼 순서·이름이 다름
  - 소수 k자리 반올림 (k ≥ 1), 비율(0.136)과 퍼센트(13.6) 표기 차이
허용 규칙이 오답을 정답으로 만들지 않도록 다음은 엄격하게 본다.
  - 정수(건수·인원)는 정확히 같아야 한다
  - 정수로 잘린 값(정수 나눗셈 오답)이나 0으로 뭉개진 값은 반올림으로 인정하지 않는다
  - 비율↔퍼센트 변환은 실제로 0~1 / 0~100 범위의 소수 컬럼에만 적용한다
행 순서는 ordered=True인 질문(상위 N, 월별 추이)에서만 비교한다.
"""

from __future__ import annotations

import itertools
import math
from decimal import Decimal

from sqlagent.db import QueryResult

_MAX_ASSIGNMENTS = 10_000
_MAX_DECIMALS = 6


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
            for scale in _allowed_scales(g_col, p_col)
            if _same_values(g_col, p_col, scale)
        ]
        if not options:
            return False, f"정답 컬럼 '{name}'과 값이 일치하는 예측 컬럼이 없음"
        candidates.append(options)

    # 후보 조합 중 행 단위로도 일치하는 것이 하나라도 있으면 정답이다.
    same_rows_other_order = False
    for assignment in itertools.islice(itertools.product(*candidates), _MAX_ASSIGNMENTS):
        if len({j for j, _ in assignment}) != len(assignment):
            continue
        projected = [tuple(row[j] for j, _ in assignment) for row in pred.rows]
        scales = [s for _, s in assignment]
        if _rows_equal(gold.rows, projected, scales, ordered):
            return True, "결과 일치"
        if ordered and _rows_equal(gold.rows, projected, scales, ordered=False):
            same_rows_other_order = True
    return False, "행 순서가 다름" if same_rows_other_order else "행 조합이 다름"


# ---------------------------------------------------------------------------
# 값 비교
# ---------------------------------------------------------------------------
def _equal(gold, pred, scale: float = 1.0) -> bool:
    """scale: 예측값이 정답값의 몇 배로 표기되었는지 (퍼센트 표기면 100)."""
    if gold is None or pred is None:
        return gold is None and pred is None
    if not (_is_number(gold) and _is_number(pred)):
        return str(gold) == str(pred)

    expected = gold * scale
    if _is_integral(gold) and _is_integral(pred) and scale == 1.0:
        return gold == pred  # 건수·인원 등 정수는 정확히 일치해야 한다
    return math.isclose(expected, pred, rel_tol=1e-6, abs_tol=1e-9) or _is_rounded(expected, pred)


def _is_rounded(exact: float, shown: float) -> bool:
    """shown이 exact를 '자기 자릿수'로 반올림한 값인지.

    예) 0.006263 → 0.0063 허용 / 4.0862 → 4.09 허용 / 20.98 → 21.0 허용
        4.0862 → 4 불허 (정수 나눗셈 오답과 구분), 0.003 → 0.0 불허
    """
    if _is_integral(shown):
        # 21.0과 21은 float로 구분되지 않으므로, 정수 표기는 상대 오차 0.5% 이내일 때만 인정한다.
        return shown != 0 and round(exact) == shown and abs(exact - shown) <= 0.005 * abs(exact)
    decimals = _decimal_places(shown)
    if not 1 <= decimals <= _MAX_DECIMALS:
        return False
    rounded = round(exact, decimals)
    return rounded != 0 and math.isclose(shown, rounded, rel_tol=1e-9, abs_tol=1e-12)


def _allowed_scales(gold_col, pred_col) -> list[float]:
    scales = [1.0]
    gold_nums = [v for v in gold_col if _is_number(v)]
    pred_nums = [v for v in pred_col if _is_number(v)]
    if not gold_nums or not pred_nums or len(gold_nums) != len(pred_nums):
        return scales
    # 비율 ↔ 퍼센트 변환은 정수가 아닌 비율 컬럼에만 허용한다 (건수 1 ↔ 100 같은 오판 방지)
    if _is_ratio_column(gold_nums) and all(0 <= abs(v) <= 100 for v in pred_nums):
        scales.append(100.0)
    if (
        _is_ratio_column(pred_nums)
        and all(0 <= abs(v) <= 100 for v in gold_nums)
        and not all(_is_integral(v) for v in gold_nums)
    ):
        scales.append(0.01)
    return scales


def _is_ratio_column(values) -> bool:
    return all(abs(v) <= 1 for v in values) and not all(_is_integral(v) for v in values)


def _same_values(gold_col, pred_col, scale: float) -> bool:
    return _multiset_equal([(v,) for v in gold_col], [(v,) for v in pred_col], [scale])


# ---------------------------------------------------------------------------
# 행 비교
# ---------------------------------------------------------------------------
def _rows_equal(gold_rows, pred_rows, scales, ordered: bool) -> bool:
    if ordered:
        return all(_row_equal(g, p, scales) for g, p in zip(gold_rows, pred_rows, strict=True))
    return _multiset_equal(gold_rows, pred_rows, scales)


def _multiset_equal(gold_rows, pred_rows, scales) -> bool:
    # 정렬 후 위치 비교로 먼저 확인하고,
    # 허용 오차 때문에 정렬 순서가 엇갈린 경우에만 한 행씩 짝을 맞춰 본다.
    gold_sorted = sorted(gold_rows, key=_row_key)
    pred_sorted = sorted(pred_rows, key=lambda r: _row_key(r, scales))
    if all(_row_equal(g, p, scales) for g, p in zip(gold_sorted, pred_sorted, strict=True)):
        return True
    remaining = list(pred_rows)
    for g in gold_rows:
        match = next((i for i, p in enumerate(remaining) if _row_equal(g, p, scales)), None)
        if match is None:
            return False
        remaining.pop(match)
    return True


def _row_equal(gold_row, pred_row, scales) -> bool:
    return all(_equal(g, p, s) for g, p, s in zip(gold_row, pred_row, scales, strict=True))


def _row_key(row, scales=None):
    scales = scales or [1.0] * len(row)
    return tuple(_key(v, s) for v, s in zip(row, scales, strict=True))


def _key(value, scale: float = 1.0):
    if value is None:
        return (0, 0.0, "")
    if _is_number(value):
        return (1, float(value) / scale, "")
    return (2, 0.0, str(value))


def _is_number(value) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _is_integral(value) -> bool:
    return isinstance(value, int) or (isinstance(value, float) and value.is_integer())


def _decimal_places(value: float) -> int:
    exponent = Decimal(repr(value)).as_tuple().exponent
    return max(0, -exponent) if isinstance(exponent, int) else 0

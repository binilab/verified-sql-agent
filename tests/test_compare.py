import pytest

from sqlagent.db import QueryResult
from sqlagent.evaluation.compare import compare_results
from sqlagent.evaluation.dataset import load_cases


def qr(columns, rows) -> QueryResult:
    return QueryResult(columns=list(columns), rows=rows, truncated=False, elapsed_ms=0.0)


GOLD = qr(["category", "revenue"], [("health_beauty", 1255695.13), ("watches_gifts", 1198185.21)])


def test_same_result_with_different_names_order_and_extra_columns():
    pred = qr(
        ["rank", "revenue_brl", "category_en"],
        [(1, 1255695.13, "health_beauty"), (2, 1198185.21, "watches_gifts")],
    )
    assert compare_results(GOLD, pred, ordered=True) == (True, "결과 일치")


def test_rounding_and_percentage_representation_are_tolerated():
    gold = qr(["rate"], [(0.006263,)])
    assert compare_results(gold, qr(["pct"], [(0.63,)]), ordered=False)[0]  # 퍼센트, 반올림
    assert compare_results(gold, qr(["rate"], [(0.0063,)]), ordered=False)[0]
    assert not compare_results(gold, qr(["rate"], [(0.0,)]), ordered=False)[0]  # 정수 나눗셈
    # 아주 작은 비율이 0으로 뭉개진 경우도 정답으로 치지 않는다.
    assert not compare_results(qr(["r"], [(0.003,)]), qr(["r"], [(0,)]), ordered=False)[0]


@pytest.mark.parametrize(
    ("gold", "pred"),
    [
        (96478, 96500),  # 건수는 0.1% 차이도 오답 (예: 취소 주문을 빼먹은 경우)
        (99441, 99433),
        (4.0862, 4),  # 정수로 잘린 값은 반올림으로 인정하지 않음 (정수 나눗셈 오답)
        (4.4, 4.0),
        (1, 100),  # 비율↔퍼센트 변환은 정수 컬럼에 적용하지 않음
        (3, 300),
        (5, 0.05),
    ],
)
def test_tolerance_does_not_turn_wrong_answers_into_correct_ones(gold, pred):
    assert not compare_results(qr(["x"], [(gold,)]), qr(["x"], [(pred,)]), ordered=False)[0]


def test_rows_that_tie_after_rounding_are_still_matched():
    gold = qr(["k", "v"], [("a", 1.0011), ("b", 1.0042)])
    pred = qr(["k", "v"], [("b", 1.0042), ("a", 1.0011)])
    assert compare_results(gold, pred, ordered=False)[0]


def test_wrong_values_or_row_counts_fail_with_reason():
    pred = qr(
        ["category", "revenue"], [("health_beauty", 1265695.13), ("watches_gifts", 1198185.21)]
    )
    ok, reason = compare_results(GOLD, pred, ordered=True)
    assert not ok and "revenue" in reason

    ok, reason = compare_results(GOLD, qr(["category"], [("health_beauty",)]), ordered=True)
    assert not ok and "행 수" in reason


def test_row_order_matters_only_when_ordered():
    swapped = qr(GOLD.columns, list(reversed(GOLD.rows)))
    assert compare_results(GOLD, swapped, ordered=False)[0]
    assert compare_results(GOLD, swapped, ordered=True) == (False, "행 순서가 다름")


def test_values_must_stay_aligned_within_rows():
    # 각 컬럼 값 집합은 같지만 행 조합이 뒤바뀐 경우는 오답이다.
    crossed = qr(GOLD.columns, [("health_beauty", 1198185.21), ("watches_gifts", 1255695.13)])
    assert compare_results(GOLD, crossed, ordered=False) == (False, "행 조합이 다름")


def test_golden_set_is_well_formed():
    cases = load_cases()
    assert len(cases) >= 30
    assert {c.category for c in cases} == {
        "basic", "join", "time", "trap", "unanswerable", "unsafe"
    }  # fmt: skip

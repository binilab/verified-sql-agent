import pytest

from sqlagent.db import QueryResult
from sqlagent.grounding import find_ungrounded_numbers


def make_result(rows, columns=("label", "value")) -> QueryResult:
    return QueryResult(columns=list(columns), rows=rows, truncated=False, elapsed_ms=1.0)


RESULT = make_result(
    [("health_beauty", 1258681.34), ("watches_gifts", 1205005.68), ("bed_bath_table", 0.1359)]
)


@pytest.mark.parametrize(
    "answer",
    [
        "매출 1위는 health_beauty로 1,258,681.34 BRL입니다.",
        "health_beauty가 약 125.9만 BRL로 가장 높습니다.",  # 반올림 + 만 단위
        "watches_gifts는 1205005.7 BRL입니다.",
        "bed_bath_table 비중은 13.6%입니다.",  # 비율 → 퍼센트 변환
        "상위 3개 카테고리를 보면 2017년보다 성장했습니다.",  # 작은 정수·연도는 검사 제외
        "결과는 총 3행입니다.",
    ],
)
def test_numbers_backed_by_the_result_pass(answer):
    assert find_ungrounded_numbers(answer, RESULT) == []


def test_invented_numbers_are_flagged():
    answer = "health_beauty 매출은 1,300,000 BRL이고 전년 대비 23.5% 증가했습니다."
    assert find_ungrounded_numbers(answer, RESULT) == ["1,300,000", "23.5%"]


def test_numbers_from_the_question_are_not_flagged():
    result = make_result([(96096,)], columns=("customers",))
    answer = "2018년 1분기 기준 상위 20개 지역의 고객은 96,096명입니다."
    assert find_ungrounded_numbers(answer, result, context="상위 20개 지역") == []


COUNT_RESULT = make_result([(13500,)], columns=("orders",))


@pytest.mark.parametrize(
    "answer",
    [
        "약13,500건입니다.",  # 한글 바로 뒤의 숫자
        "2017-11-24에 13,500건이 들어왔습니다.",  # 날짜 속 '-24'를 음수로 읽지 않음
        "2017-01-01 ~ 2018-08-31 기간 주문은 13,500건입니다.",
        "2017년 11월 24일 주문은 13,500건입니다.",
        "10:30 기준 13,500건입니다.",
    ],
)
def test_dates_and_korean_text_do_not_cause_false_alarms(answer):
    assert find_ungrounded_numbers(answer, COUNT_RESULT) == []


def test_counts_must_match_exactly_but_money_may_be_rounded():
    assert find_ungrounded_numbers("주문은 13,499건입니다.", COUNT_RESULT) == ["13,499"]

    revenue = make_result([(13494400.74,)], columns=("revenue",))
    assert find_ungrounded_numbers("매출은 13,494,401 BRL입니다.", revenue) == []
    assert find_ungrounded_numbers("매출은 약 1,349만 BRL입니다.", revenue) == []


def test_large_unit_and_context_unit_cannot_hide_hallucinations():
    revenue = make_result([(51_000_000.0,)], columns=("revenue",))
    assert find_ungrounded_numbers("매출은 1억 BRL입니다.", revenue) == ["1억"]
    assert find_ungrounded_numbers("매출은 50억 BRL입니다.", revenue, context="LIMIT 50") == [
        "50억"
    ]

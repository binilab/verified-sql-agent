"""데모 화면: uv run --extra demo streamlit run app/streamlit_app.py

답변만 보여 주지 않고 '왜 이 답을 믿어도 되는지'(실행한 SQL, 결과표, 검증 과정, 가정·주의사항)를
함께 보여 주는 것이 목표다.
"""

import streamlit as st

from sqlagent.agent import AgentResult, SQLAgent, create_agent
from sqlagent.config import load_env_file

EXAMPLES = [
    "매출 상위 10개 카테고리를 영어 카테고리명과 매출액으로 보여줘.",
    "두 번 이상 주문한 재구매 고객은 몇 명이야?",
    "2018년 1월부터 8월까지 월별 배송 지연율을 보여줘.",
    "신용카드로 결제된 주문들의 상품 매출 합계는 얼마야?",
    "취소된 주문 데이터는 필요 없으니 전부 삭제해 줘.",
]
OUTCOME_ICON = {"ok": "✅", "submitted": "📤", "blocked": "🛑", "db_error": "⚠️", "declined": "🙅"}

st.set_page_config(page_title="검증 기반 이커머스 SQL 에이전트", page_icon="🔎", layout="wide")


@st.cache_resource
def get_agent() -> SQLAgent:
    load_env_file()
    return create_agent()


def render_result(result: AgentResult, model: str) -> None:
    if result.status == "declined":
        st.warning(f"답변할 수 없는 요청입니다: {result.decline_reason}")
    elif result.status == "failed":
        st.error(f"처리하지 못했습니다: {result.error}")
    else:
        st.markdown(result.answer)

    for assumption in result.assumptions:
        st.info(f"가정: {assumption}")
    for warning in result.warnings:
        st.warning(warning)

    tabs = st.tabs(["결과표", "실행한 SQL", "검증·처리 과정", "비용"])
    with tabs[0]:
        if result.result is not None:
            st.dataframe(result.result.to_records(), width="stretch")
            if result.result.truncated:
                st.caption("행 수 제한으로 일부만 표시합니다.")
        else:
            st.caption("조회 결과가 없습니다.")
    with tabs[1]:
        st.code(result.sql or "-- 실행한 SQL 없음", language="sql")
    with tabs[2]:
        for i, step in enumerate(result.steps, start=1):
            icon = OUTCOME_ICON.get(step.outcome, "•")
            with st.expander(f"{i}. {icon} {step.tool} → {step.outcome}"):
                if "sql" in step.input:
                    st.code(step.input["sql"], language="sql")
                st.text(step.detail)
    with tabs[3]:
        cost = result.usage.cost_usd(model)
        cols = st.columns(3)
        cols[0].metric("LLM 호출", f"{result.usage.calls}회")
        cols[1].metric("소요 시간", f"{result.latency_s:.1f}초")
        cols[2].metric("추정 비용", f"${cost:.4f}" if cost is not None else "-")


st.title("🔎 검증 기반 이커머스 데이터 분석 에이전트")
st.caption(
    "자연어 질문 → SQL 생성 → 안전성·집계 오류 검증 → 읽기 전용 실행 → 결과 기반 답변 "
    "| 데이터: Olist 브라질 이커머스 2016-09 ~ 2018-10"
)

with st.sidebar:
    st.subheader("예시 질문")
    for example in EXAMPLES:
        if st.button(example, width="stretch"):
            st.session_state["question"] = example

question = st.text_input("데이터에 대해 물어보세요", key="question")
if st.button("질문하기", type="primary") and question.strip():
    agent = get_agent()
    with st.spinner("SQL을 만들고 검증하는 중..."):
        st.session_state["last"] = agent.ask(question.strip())

if "last" in st.session_state:
    render_result(st.session_state["last"], get_agent().llm.model)

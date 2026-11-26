"""데모 화면 스모크 테스트. streamlit이 설치된 환경(uv sync --extra demo)에서만 실행된다."""

from pathlib import Path
from unittest import mock

import pytest

from fakes import ScriptedLLM, text, tool
from sqlagent.agent import SQLAgent
from sqlagent.db import ReadOnlyDatabase

AppTest = pytest.importorskip("streamlit.testing.v1").AppTest
APP_PATH = Path(__file__).parents[1] / "app" / "streamlit_app.py"


def test_app_shows_answer_sql_and_verification_steps(mini_db_path):
    revenue_sql = (
        "SELECT SUM(oi.price) AS revenue FROM order_items oi "
        "JOIN orders o ON o.order_id = oi.order_id "
        "WHERE o.order_status NOT IN ('canceled', 'unavailable')"
    )
    llm = ScriptedLLM(
        [
            [tool("run_sql", sql="DELETE FROM orders")],
            [tool("submit_sql", sql=revenue_sql, assumptions=["취소·불가 주문 제외"])],
            [text("전체 매출은 380 BRL입니다.")],
        ]
    )
    agent = SQLAgent(llm, ReadOnlyDatabase(mini_db_path))

    with mock.patch("sqlagent.agent.create_agent", return_value=agent):
        at = AppTest.from_file(str(APP_PATH), default_timeout=30).run()
        at.text_input(key="question").set_value("전체 매출은?").run()
        next(b for b in at.button if b.label == "질문하기").click().run()

    assert not at.exception
    assert at.markdown[0].value == "전체 매출은 380 BRL입니다."
    assert [t.label for t in at.tabs] == ["결과표", "실행한 SQL", "검증·처리 과정", "비용"]
    assert at.expander[0].label.endswith("run_sql → blocked")

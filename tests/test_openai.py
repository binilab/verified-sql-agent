"""실제 SDK의 요청 직렬화와 응답 변환을 네트워크 없이 검사한다."""

import json
from unittest.mock import patch

import httpx2 as httpx
import pytest

from sqlagent.agent import SQLAgent
from sqlagent.cli import main
from sqlagent.db import ReadOnlyDatabase
from sqlagent.llm import LLMError, OpenAILLM, create_llm
from sqlagent.prompts import TOOLS


@pytest.fixture
def llm(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    monkeypatch.delenv("SQLAGENT_MODEL", raising=False)
    return OpenAILLM()


def response(*output, status="completed"):
    return httpx.Response(
        200,
        json={
            "id": "resp_1",
            "object": "response",
            "model": "gpt-6-luna",
            "status": status,
            "output": list(output),
            "incomplete_details": {"reason": "max_output_tokens"}
            if status == "incomplete"
            else None,
            "usage": {
                "input_tokens": 1000,
                "output_tokens": 100,
                "total_tokens": 1100,
                "input_tokens_details": {"cached_tokens": 500, "cache_write_tokens": 100},
                "output_tokens_details": {"reasoning_tokens": 30},
            },
        },
    )


def call(cid, name, **args):
    return {
        "type": "function_call",
        "name": name,
        "call_id": cid,
        "id": "fc_" + cid,
        "arguments": json.dumps(args),
    }


def test_openai_tool_roundtrip_and_recovery(llm, mini_db_path):
    reasoning = {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "opaque"}
    turns = [
        response(
            reasoning,
            call("a", "run_sql", sql="DELETE FROM orders"),
            call("b", "run_sql", sql="SELECT COUNT(*) FROM orders"),
        ),
        response(call("c", "submit_sql", sql="SELECT COUNT(*) FROM orders", assumptions=[])),
        response(
            {
                "type": "message",
                "role": "assistant",
                "id": "msg_1",
                "content": [{"type": "output_text", "text": "4건입니다."}],
            }
        ),
    ]
    with patch.object(llm.client._client, "send", side_effect=attach_requests(turns)) as send:
        result = SQLAgent(llm, ReadOnlyDatabase(mini_db_path)).ask("주문 수")
    assert result.answer == "4건입니다.", result.error
    assert result.recovered
    assert result.usage.calls == 3
    assert result.usage.input_tokens == 1200
    assert result.usage.cost_usd(llm.model) == pytest.approx(3 * (40 + 50 + 5 + 12.5) / 1e6)
    first, second, last = [json.loads(c.args[0].content) for c in send.call_args_list]
    assert first["store"] is False and first["tools"][0]["parameters"] == TOOLS[0]["input_schema"]
    assert second["input"][1]["encrypted_content"] == "opaque"
    outputs = second["input"][-2:]
    assert [o["call_id"] for o in outputs] == ["a", "b"]
    assert all(o["type"] == "function_call_output" for o in outputs)
    assert "NOT_READ_ONLY" in outputs[0]["output"] and "4" in outputs[1]["output"]
    assert last["tools"] == [] and len(last["input"]) == 1


def attach_requests(turns):
    def send(request, **kwargs):
        reply = turns.pop(0)
        reply.request = request
        return reply

    return send


@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        (response(status="incomplete"), "max_tokens"),
        (
            response({"type": "message", "content": [{"type": "refusal", "refusal": "no"}]}),
            "refusal",
        ),
        (response({**call("a", "run_sql"), "arguments": "{"}), "failed"),
    ],
)
def test_unusable_response_keeps_usage(llm, reply, reason):
    with patch.object(llm.client._client, "send", side_effect=attach_requests([reply])):
        result = llm.create(system="s", messages=[])
    assert result.stop_reason == reason and result.usage.calls == 1 and not result.content


def test_auth_error_is_sanitized(llm):
    reply = httpx.Response(401, json={"error": {"message": "private test value"}})
    with (
        patch.object(llm.client._client, "send", side_effect=attach_requests([reply])),
        pytest.raises(LLMError) as error,
    ):
        llm.create(system="s", messages=[])
    assert "401" in str(error.value) and "private" not in str(error.value)


def test_provider_precedence(monkeypatch, llm):
    monkeypatch.setenv("SQLAGENT_PROVIDER", "openai")
    monkeypatch.setenv("SQLAGENT_MODEL", "env-model")
    assert create_llm().model == "env-model"
    assert create_llm("openai", "chosen").model == "chosen"
    with patch("sqlagent.llm.AnthropicLLM") as claude:
        create_llm("anthropic", "claude-test")
        claude.assert_called_once_with(model="claude-test")
        monkeypatch.delenv("SQLAGENT_PROVIDER")
        create_llm()
        claude.assert_called_with(model=None)


def test_eval_only_switch(monkeypatch, tmp_path):
    monkeypatch.setattr("sqlagent.cli.load_env_file", lambda: None)
    with pytest.raises(SystemExit) as exc:
        main(["ask", "주문 수", "--no-agg-guard"])
    assert exc.value.code == 2
    with (
        patch("sqlagent.agent.create_agent") as create,
        patch("sqlagent.evaluation.runner.run_eval", return_value={}),
    ):
        main(
            [
                "eval",
                "--provider",
                "openai",
                "--model",
                "chosen",
                "--no-agg-guard",
                "--out",
                str(tmp_path),
            ]
        )
        assert create.call_args.kwargs["agg_guard"] is False
        assert create.call_args.kwargs["provider"] == "openai"
        main(["eval"])
        assert create.call_args.kwargs["agg_guard"] is True


def test_missing_usage_is_not_free(llm, mini_db_path):
    reply = httpx.Response(401, json={"error": {"message": "private"}})
    with patch.object(llm.client._client, "send", side_effect=attach_requests([reply])):
        result = SQLAgent(llm, ReadOnlyDatabase(mini_db_path)).ask("주문 수")
    assert result.status == "failed" and result.usage.calls == result.usage.missing_usage == 1
    assert result.usage.cost_usd(llm.model) is None

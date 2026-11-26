"""API 키 없이 에이전트 흐름을 검증하기 위한 가짜 LLM."""

from __future__ import annotations

import itertools
from dataclasses import dataclass

from sqlagent.llm import LLMResponse, Usage

_ids = itertools.count(1)


@dataclass
class Block:
    type: str
    text: str | None = None
    id: str | None = None
    name: str | None = None
    input: dict | None = None


def tool(name: str, **inputs) -> Block:
    return Block(type="tool_use", id=f"toolu_{next(_ids)}", name=name, input=inputs)


def text(content: str) -> Block:
    return Block(type="text", text=content)


class ScriptedLLM:
    """미리 정해 둔 응답을 순서대로 돌려주고, 받은 요청을 기록한다."""

    model = "scripted"

    def __init__(self, turns: list[list[Block] | LLMResponse]):
        self.turns = list(turns)
        self.requests: list[dict] = []

    def create(self, *, system, messages, tools=None, max_tokens=16000) -> LLMResponse:
        self.requests.append({"system": system, "messages": list(messages), "tools": tools})
        if not self.turns:
            raise AssertionError("준비한 응답보다 LLM 호출이 많습니다.")
        turn = self.turns.pop(0)
        if isinstance(turn, LLMResponse):
            return turn
        stop = "tool_use" if any(b.type == "tool_use" for b in turn) else "end_turn"
        return LLMResponse(turn, stop, Usage(input_tokens=100, output_tokens=20, calls=1))

    def last_tool_results(self) -> list[dict]:
        """가장 최근 요청에서 에이전트가 LLM에게 돌려준 tool_result 목록."""
        return self.requests[-1]["messages"][-1]["content"]

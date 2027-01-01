"""LLM 호출 계층.

에이전트는 `LLMClient` 프로토콜에만 의존한다. 서비스는 Claude 또는 OpenAI API를 쓰고,
테스트에서는 미리 정한 응답을 돌려주는 가짜 LLM으로 바꿔 끼워 API 키 없이 검증한다.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, Protocol

DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_EFFORT = "high"

# 1M 토큰당 USD (input, output, cache_read, cache_write). 비용은 참고용 추정치다.
PRICING = {
    "gpt-6-luna": (0.10, 0.50, 0.01, 0.125),
    "claude-opus-5-5": (4.00, 20.00, 0.20, 5.00),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10, 2.50),
    "claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125),
}
# 안전 분류기가 응답을 거절하면 서버가 다른 모델로 자동 재시도하는 기능을 지원하는 모델
_FALLBACK_MODELS = {"claude-opus-5-5", "claude-sonnet-5-5"}


class LLMError(Exception):
    """API 호출 자체가 실패한 경우 (인증, 네트워크, 요청 오류 등)."""


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    calls: int = 0
    missing_usage: int = 0
    response_models: list[str] = field(default_factory=list)
    # 긴 문맥 및 12시간 캐시 쓰기 할증은 요청별로 계산한다.
    surcharge_usd: float = 0.0

    def add(self, other: Usage) -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.cache_read_tokens += other.cache_read_tokens
        self.cache_write_tokens += other.cache_write_tokens
        self.calls += other.calls
        self.missing_usage += other.missing_usage
        self.response_models.extend(other.response_models)
        self.surcharge_usd += other.surcharge_usd

    def cost_usd(self, model: str) -> float | None:
        price = PRICING.get(model)
        if price is None or self.missing_usage:
            return None
        tokens = (
            self.input_tokens,
            self.output_tokens,
            self.cache_read_tokens,
            self.cache_write_tokens,
        )
        return (
            sum(t * p for t, p in zip(tokens, price, strict=True)) / 1_000_000 + self.surcharge_usd
        )


@dataclass
class LLMResponse:
    content: list[Any]  # 다음 요청에 그대로 다시 넣어야 하는 content block 목록
    stop_reason: str
    usage: Usage = field(default_factory=Usage)


class LLMClient(Protocol):
    model: str

    def create(
        self,
        *,
        system: str,
        messages: list[dict],
        tools: list[dict] | None = None,
        max_tokens: int = 16000,
    ) -> LLMResponse: ...


class AnthropicLLM:
    """Claude Messages API 클라이언트."""

    provider = "anthropic"

    def __init__(self, model: str | None = None, effort: str | None = None):
        import anthropic

        self._anthropic = anthropic
        self.client = anthropic.Anthropic()
        self.model = model or os.getenv("SQLAGENT_MODEL", DEFAULT_MODEL)
        self.effort = effort or os.getenv("SQLAGENT_EFFORT", DEFAULT_EFFORT)

    def create(
        self,
        *,
        system: str,
        messages: list[dict],
        tools: list[dict] | None = None,
        max_tokens: int = 16000,
    ) -> LLMResponse:
        params: dict[str, Any] = {
            "model": self.model,
            "max_tokens": max_tokens,
            # 스키마·규칙이 담긴 긴 시스템 프롬프트는 매 호출 동일하므로 캐시해 비용을 줄인다.
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "messages": messages,
            "output_config": {"effort": self.effort},
        }
        if tools:
            params["tools"] = tools
        if self.model in _FALLBACK_MODELS:
            params["betas"] = ["server-side-fallback-2026-07-01"]
            params["fallbacks"] = "default"

        anthropic = self._anthropic
        try:
            response = self.client.beta.messages.create(**params)
        except anthropic.AuthenticationError as exc:
            raise LLMError("API 키가 없거나 잘못되었습니다 (ANTHROPIC_API_KEY 확인).") from exc
        except anthropic.RateLimitError as exc:
            raise LLMError("요청 한도를 초과했습니다. 잠시 후 다시 시도하세요.") from exc
        except anthropic.APIStatusError as exc:
            raise LLMError(f"API 오류 ({exc.status_code})") from exc
        except anthropic.APIConnectionError as exc:
            raise LLMError("API 서버에 연결할 수 없습니다.") from exc
        except TypeError as exc:
            # 인증 정보가 전혀 없으면 SDK가 요청 직전에 TypeError를 낸다.
            if "authentication" not in str(exc):
                raise
            raise LLMError("API 키가 설정되지 않았습니다 (.env의 ANTHROPIC_API_KEY 확인).") from exc

        u = response.usage
        return LLMResponse(
            content=list(response.content),
            stop_reason=response.stop_reason or "",
            usage=Usage(
                input_tokens=u.input_tokens,
                output_tokens=u.output_tokens,
                cache_read_tokens=u.cache_read_input_tokens or 0,
                cache_write_tokens=u.cache_creation_input_tokens or 0,
                calls=1,
                response_models=[response.model],
            ),
        )


def create_llm(provider: str | None = None, model: str | None = None) -> LLMClient:
    provider = provider or os.getenv("SQLAGENT_PROVIDER", "anthropic")
    if provider == "anthropic":
        return AnthropicLLM(model=model)
    if provider == "openai":
        return OpenAILLM(model=model)
    raise LLMError("SQLAGENT_PROVIDER는 anthropic 또는 openai여야 합니다.")


@dataclass
class _ResponseBlock:
    """에이전트용 도구·텍스트 필드와 다음 턴에 재전송할 Responses 원본."""

    type: str
    item: Any
    id: str = ""
    name: str = ""
    input: dict = field(default_factory=dict)
    text: str = ""


def _response_input(messages: list[dict]) -> list:
    items = []
    for message in messages:
        content = message["content"]
        if message["role"] == "assistant":
            items.extend(block.item for block in content)
        elif isinstance(content, str):
            items.append(message)
        else:
            for result in content:
                items.append(
                    {
                        "type": "function_call_output",
                        "call_id": result["tool_use_id"],
                        "output": result["content"],
                    }
                )
    return items


def _openai_usage(response) -> Usage:
    u = response.usage
    if u is None:
        return Usage(calls=1, missing_usage=1, response_models=[response.model])
    details = u.input_tokens_details
    read = details.cached_tokens or 0
    write = getattr(details, "cache_write_tokens", 0) or 0
    ttl = getattr(details, "cache_write_tokens_details", None)
    plain = u.input_tokens - read - write
    # https://developers.openai.com/api/docs/pricing (Standard, GPT-6 Luna)
    extra = (getattr(ttl, "ttl_12h_tokens", 0) or 0) * 0.125
    if u.input_tokens > 272_000:
        extra = 2 * extra + plain * 0.10 + read * 0.01 + write * 0.125 + u.output_tokens * 0.25
    return Usage(
        input_tokens=plain,
        output_tokens=u.output_tokens,
        cache_read_tokens=read,
        cache_write_tokens=write,
        calls=1,
        response_models=[response.model],
        surcharge_usd=extra / 1_000_000,
    )


class OpenAILLM:
    """대화 상태를 요청별로 전달해 병렬 평가 문항 사이의 맥락을 분리한다."""

    provider = "openai"

    def __init__(self, model: str | None = None, effort: str | None = None):
        import openai

        if not os.getenv("OPENAI_API_KEY"):
            raise LLMError("OPENAI_API_KEY가 설정되지 않았습니다.")
        self.client = openai.OpenAI(timeout=90, max_retries=0)
        self.model = model or os.getenv("SQLAGENT_MODEL", "gpt-6-luna")
        self.effort = effort or os.getenv("SQLAGENT_EFFORT", "medium")

    def create(
        self,
        *,
        system: str,
        messages: list[dict],
        tools: list[dict] | None = None,
        max_tokens: int = 16000,
    ) -> LLMResponse:
        import openai

        functions = [
            {
                "type": "function",
                "name": t["name"],
                "description": t["description"],
                "parameters": t["input_schema"],
                "strict": t["strict"],
            }
            for t in tools or []
        ]
        try:
            response = self.client.responses.create(
                model=self.model,
                instructions=system,
                input=_response_input(messages),
                tools=functions,
                reasoning={"effort": self.effort},
                store=False,
                include=["reasoning.encrypted_content"],
                max_output_tokens=max_tokens,
                service_tier="default",
            )
        except openai.APIStatusError as exc:
            message = {
                401: "OPENAI_API_KEY 인증 실패",
                403: "접근 권한 없음",
                404: "모델 또는 API 경로를 찾을 수 없음",
                429: "호출 한도 또는 잔액 확인",
            }.get(exc.status_code, "요청 실패")
            raise LLMError(f"OpenAI {exc.status_code} {message}") from None
        except openai.OpenAIError:
            raise LLMError("OpenAI API 연결 또는 응답 처리 실패") from None

        usage = _openai_usage(response)
        if response.status != "completed":
            reason = getattr(response.incomplete_details, "reason", None)
            return LLMResponse(
                [], "max_tokens" if reason == "max_output_tokens" else "failed", usage
            )

        blocks = []
        for item in response.output:
            if item.type == "function_call":
                try:
                    args = json.loads(item.arguments)
                except (ValueError, TypeError):
                    args = None
                if not isinstance(args, dict):
                    return LLMResponse([], "failed", usage)
                blocks.append(_ResponseBlock("tool_use", item, item.call_id, item.name, args))
            elif item.type == "message":
                if any(part.type == "refusal" for part in item.content):
                    return LLMResponse([], "refusal", usage)
                text = "".join(p.text for p in item.content if p.type == "output_text")
                blocks.append(_ResponseBlock("text", item, text=text))
            else:
                blocks.append(_ResponseBlock("context", item))
        stop = "tool_use" if any(b.type == "tool_use" for b in blocks) else "end_turn"
        return LLMResponse(blocks, stop, usage)

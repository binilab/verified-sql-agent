"""LLM 호출 계층.

에이전트는 `LLMClient` 프로토콜에만 의존한다. 실제 서비스는 Claude API를 쓰고,
테스트에서는 미리 정한 응답을 돌려주는 가짜 LLM으로 바꿔 끼워 API 키 없이 검증한다.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Protocol

DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_EFFORT = "high"

# 1M 토큰당 USD (input, output, cache_read, cache_write). 비용은 참고용 추정치다.
PRICING = {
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

    def add(self, other: Usage) -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.cache_read_tokens += other.cache_read_tokens
        self.cache_write_tokens += other.cache_write_tokens
        self.calls += other.calls

    def cost_usd(self, model: str) -> float | None:
        price = PRICING.get(model)
        if price is None:
            return None
        tokens = (
            self.input_tokens,
            self.output_tokens,
            self.cache_read_tokens,
            self.cache_write_tokens,
        )
        return sum(t * p for t, p in zip(tokens, price, strict=True)) / 1_000_000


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
            raise LLMError(f"API 오류 ({exc.status_code}): {exc.message}") from exc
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
            ),
        )

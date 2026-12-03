"""Model client wrapper. The agent depends on `LLMClient` only, so tests run with a scripted fake.

The OpenAI client reads the model name from OPENAI_MODEL (never hard-coded) and records tokens,
latency and, when prices are configured, cost for every call.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]
    raw_arguments: str = ""  # kept so a malformed JSON payload can be reported back to the model


@dataclass
class LLMResponse:
    content: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: float = 0.0
    cost_usd: float | None = None


class LLMClient(Protocol):
    model: str

    def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> LLMResponse: ...


def _parse_arguments(raw: str) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return {"__invalid_json__": raw}
    return value if isinstance(value, dict) else {"__invalid_json__": raw}


def _price(name: str) -> float | None:
    value = os.environ.get(name)
    return float(value) if value else None


class OpenAIClient:
    """Chat Completions with function tools.

    Env: OPENAI_API_KEY, OPENAI_MODEL (required); OPENAI_PRICE_INPUT_PER_1M and
    OPENAI_PRICE_OUTPUT_PER_1M (optional, USD) to compute cost.
    """

    def __init__(self, model: str | None = None, client: Any = None, temperature: float | None = 0.0):
        self.model = model or os.environ.get("OPENAI_MODEL", "")
        if not self.model:
            raise RuntimeError("OPENAI_MODEL is not set (e.g. export OPENAI_MODEL=<model name>)")
        if client is None:
            from openai import OpenAI  # imported lazily: tests and baselines do not need the SDK

            client = OpenAI()
        self._client = client
        self._temperature = temperature
        self._price_in = _price("OPENAI_PRICE_INPUT_PER_1M")
        self._price_out = _price("OPENAI_PRICE_OUTPUT_PER_1M")

    def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> LLMResponse:
        kwargs: dict[str, Any] = {"model": self.model, "messages": messages, "tools": tools}
        if self._temperature is not None:
            kwargs["temperature"] = self._temperature
        start = time.perf_counter()
        resp = self._client.chat.completions.create(**kwargs)
        latency_ms = (time.perf_counter() - start) * 1000
        msg = resp.choices[0].message
        calls = [ToolCall(c.id, c.function.name, _parse_arguments(c.function.arguments), c.function.arguments or "")
                 for c in (msg.tool_calls or [])]
        usage = resp.usage
        in_tok, out_tok = (usage.prompt_tokens, usage.completion_tokens) if usage else (0, 0)
        cost = None
        if self._price_in is not None and self._price_out is not None:
            cost = (in_tok * self._price_in + out_tok * self._price_out) / 1_000_000
        return LLMResponse(msg.content, calls, resp.model or self.model, in_tok, out_tok, latency_ms, cost)


class ScriptedLLM:
    """Test double: returns pre-written responses, or calls a function of the message history."""

    model = "scripted"

    def __init__(self, script):
        self._script = script
        self.calls: list[list[dict[str, Any]]] = []

    def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> LLMResponse:
        self.calls.append([dict(m) for m in messages])
        if callable(self._script):
            return self._script(messages)
        if not self._script:
            raise RuntimeError("script exhausted")
        return self._script.pop(0)

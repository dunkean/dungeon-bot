"""Small provider-agnostic chat client: Anthropic, OpenAI or a local OpenAI-compatible server.

Used by the GPU worker (live correction / in-game vs out-of-game routing, GM assistant)
and by the site (rules & lore agent). Keys come from the environment only.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Any

import httpx

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
OPENAI_URL = "https://api.openai.com/v1/chat/completions"

# Sensible defaults; override with LLM_FAST_MODEL / LLM_SMART_MODEL.
DEFAULT_MODELS = {
    "anthropic": {"fast": "claude-haiku-4-5-20251001", "smart": "claude-sonnet-4-6"},
    "openai": {"fast": "gpt-4.1-mini", "smart": "gpt-4.1"},
    "local": {"fast": "qwen3:4b", "smart": "qwen3:4b"},
}


class LLMError(RuntimeError):
    pass


@dataclass
class LLMConfig:
    provider: str = "disabled"  # anthropic | openai | local | disabled
    api_key: str = ""
    base_url: str = ""
    fast_model: str = ""
    smart_model: str = ""
    timeout: float = 30.0
    workspace_id: str = ""

    @classmethod
    def from_env(cls, prefix: str = "") -> LLMConfig:
        env = os.environ
        provider = env.get(prefix + "LLM_CLOUD_PROVIDER", "").strip().lower()
        if not provider:
            if env.get("ANTHROPIC_API_KEY"):
                provider = "anthropic"
            elif env.get("OPENAI_API_KEY"):
                provider = "openai"
            else:
                provider = "disabled"
        key = {"anthropic": env.get("ANTHROPIC_API_KEY", ""), "openai": env.get("OPENAI_API_KEY", "")}.get(provider, "")
        defaults = DEFAULT_MODELS.get(provider, {"fast": "", "smart": ""})
        return cls(
            provider=provider,
            api_key=key,
            workspace_id=env.get("ANTHROPIC_WORKSPACE_ID", ""),
            base_url=env.get(prefix + "LLM_CLOUD_BASE_URL", ""),
            fast_model=env.get("LLM_FAST_MODEL") or defaults["fast"],
            smart_model=env.get("LLM_SMART_MODEL") or defaults["smart"],
            timeout=float(env.get("LLM_CLOUD_TIMEOUT", "30")),
        )

    @property
    def enabled(self) -> bool:
        return self.provider in {"anthropic", "openai", "local"} and (self.provider == "local" or bool(self.api_key))


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class ChatResult:
    text: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    model: str = ""
    stop_reason: str = ""
    raw_content: Any = None  # provider-native assistant content, for multi-turn tool loops


def extract_json(text: str) -> Any:
    """Parse the first JSON object in a model reply (tolerates code fences / prose)."""
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    try:
        return json.loads(text)
    except ValueError:
        pass
    start = text.find("{")
    while start != -1:
        depth = 0
        in_string = escape = False
        for index in range(start, len(text)):
            char = text[index]
            if in_string:
                if escape:
                    escape = False
                elif char == "\\":
                    escape = True
                elif char == '"':
                    in_string = False
            elif char == '"':
                in_string = True
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(text[start:index + 1])
                    except ValueError:
                        break
        start = text.find("{", start + 1)
    raise LLMError("no_json_in_reply")


class LLMClient:
    def __init__(self, config: LLMConfig, http: httpx.AsyncClient | None = None):
        self.config = config
        self.http = http or httpx.AsyncClient(timeout=config.timeout)
        self.owns_http = http is None
        self.calls = 0
        self.failures = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.last_failure: str | None = None

    @property
    def enabled(self) -> bool:
        return self.config.enabled

    def model(self, tier: str) -> str:
        return self.config.smart_model if tier == "smart" else self.config.fast_model

    def stats(self) -> dict[str, Any]:
        return {"provider": self.config.provider, "fast_model": self.config.fast_model,
                "smart_model": self.config.smart_model, "calls": self.calls, "failures": self.failures,
                "input_tokens": self.input_tokens, "output_tokens": self.output_tokens,
                "last_failure": self.last_failure}

    async def close(self) -> None:
        if self.owns_http:
            await self.http.aclose()

    async def chat(self, *, system: str, messages: list[dict[str, Any]], tier: str = "fast",
                   max_tokens: int = 1024, temperature: float = 0.0, tools: list[dict[str, Any]] | None = None,
                   timeout: float | None = None, cache_system: bool = True) -> ChatResult:
        if not self.enabled:
            raise LLMError("llm_disabled")
        self.calls += 1
        try:
            if self.config.provider == "anthropic":
                result = await self._anthropic(system, messages, tier, max_tokens, temperature, tools, timeout, cache_system)
            else:
                result = await self._openai(system, messages, tier, max_tokens, temperature, tools, timeout)
            self.last_failure = None
            return result
        except httpx.HTTPStatusError as error:
            self.failures += 1
            self.last_failure = f"http_{error.response.status_code}"
            raise LLMError(self.last_failure) from error
        except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as error:
            self.failures += 1
            self.last_failure = type(error).__name__
            raise LLMError(self.last_failure) from error

    async def _anthropic(self, system, messages, tier, max_tokens, temperature, tools, timeout, cache_system):
        body: dict[str, Any] = {
            "model": self.model(tier), "max_tokens": max_tokens, "temperature": temperature,
            "system": [{"type": "text", "text": system,
                        **({"cache_control": {"type": "ephemeral"}} if cache_system and len(system) > 3000 else {})}],
            "messages": messages,
        }
        if tools:
            body["tools"] = [{"name": t["name"], "description": t["description"], "input_schema": t["parameters"]}
                             for t in tools]
        headers = {"x-api-key": self.config.api_key, "anthropic-version": "2023-06-01",
                   "content-type": "application/json"}
        if self.config.workspace_id:
            headers["anthropic-workspace-id"] = self.config.workspace_id
        response = await self.http.post(self.config.base_url or ANTHROPIC_URL, json=body, headers=headers,
                                        timeout=timeout or self.config.timeout)
        response.raise_for_status()
        data = response.json()
        usage = data.get("usage", {})
        self.input_tokens += usage.get("input_tokens", 0) + usage.get("cache_read_input_tokens", 0)
        self.output_tokens += usage.get("output_tokens", 0)
        text = "".join(block.get("text", "") for block in data["content"] if block["type"] == "text")
        calls = [ToolCall(block["id"], block["name"], block.get("input") or {})
                 for block in data["content"] if block["type"] == "tool_use"]
        return ChatResult(text, calls, data.get("model", ""), data.get("stop_reason", ""), data["content"])

    async def _openai(self, system, messages, tier, max_tokens, temperature, tools, timeout):
        url = self.config.base_url or (OPENAI_URL if self.config.provider == "openai" else "")
        if url and not url.endswith("/chat/completions"):
            url = url.rstrip("/") + "/chat/completions"
        converted: list[dict[str, Any]] = [{"role": "system", "content": system}]
        for message in messages:
            converted.extend(_to_openai(message))
        body: dict[str, Any] = {"model": self.model(tier), "max_tokens": max_tokens, "temperature": temperature,
                                "messages": converted}
        if tools:
            body["tools"] = [{"type": "function", "function": t} for t in tools]
        headers = {"Authorization": "Bearer " + self.config.api_key} if self.config.api_key else {}
        response = await self.http.post(url, json=body, headers=headers, timeout=timeout or self.config.timeout)
        response.raise_for_status()
        data = response.json()
        usage = data.get("usage") or {}
        self.input_tokens += usage.get("prompt_tokens", 0)
        self.output_tokens += usage.get("completion_tokens", 0)
        message = data["choices"][0]["message"]
        calls = [ToolCall(call["id"], call["function"]["name"], json.loads(call["function"]["arguments"] or "{}"))
                 for call in message.get("tool_calls") or []]
        return ChatResult(message.get("content") or "", calls, data.get("model", ""),
                          data["choices"][0].get("finish_reason", ""), message)

    @staticmethod
    def assistant_turn(result: ChatResult, provider: str) -> dict[str, Any]:
        if provider == "anthropic":
            return {"role": "assistant", "content": result.raw_content}
        return {"role": "assistant", "_openai": result.raw_content}

    @staticmethod
    def tool_results(results: list[tuple[ToolCall, str]], provider: str) -> list[dict[str, Any]]:
        if provider == "anthropic":
            return [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": call.id, "content": output}
                                                 for call, output in results]}]
        return [{"role": "tool", "tool_call_id": call.id, "content": output} for call, output in results]


def _to_openai(message: dict[str, Any]) -> list[dict[str, Any]]:
    if "_openai" in message:
        return [message["_openai"]]
    return [message]

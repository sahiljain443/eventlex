"""OpenAI-compatible Chat Completions provider (works with OpenAI, Azure OpenAI, Ollama, vLLM,
LiteLLM, LM Studio, and Gemini's OpenAI-compatible endpoint — zero extra SDK required).

Configuration:

- ``EVENTLEX_LLM_PROVIDER``   ``openai`` (or ``openai_compat`` / ``ollama``)
- ``EVENTLEX_LLM_MODEL``      e.g. ``gpt-4.1-mini``, ``qwen2.5:14b``, ``llama3.3``
- ``EVENTLEX_LLM_BASE_URL``   (or ``OPENAI_BASE_URL``) default ``https://api.openai.com/v1``
                              (``http://localhost:11434/v1`` when provider is ``ollama``)
- ``OPENAI_API_KEY``          (or ``EVENTLEX_LLM_API_KEY``) required for hosted endpoints;
                              optional for local loopback / Ollama servers.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any
from urllib.parse import urlparse

import httpx

from eventlex.llm.base import LLMConfigError, LLMProvider, ToolCallError, Usage, UsageSink

DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_OLLAMA_BASE_URL = "http://localhost:11434/v1"
_RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}


def _is_local_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in ("localhost", "127.0.0.1", "::1")


def openai_chat_body(
    *, model: str, system: str, user: str, tool: dict[str, Any], max_tokens: int
) -> dict[str, Any]:
    """Translate an eventlex (Anthropic-style) tool definition into an OpenAI Chat Completions
    request body that forces a call to ``tool['name']``."""
    return {
        "model": model,
        "max_tokens": max_tokens,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": tool["name"],
                    "description": tool.get("description") or "",
                    "parameters": tool.get("input_schema") or {"type": "object", "properties": {}},
                },
            }
        ],
        "tool_choice": {"type": "function", "function": {"name": tool["name"]}},
    }


def extract_openai_tool_input(response: dict[str, Any], tool_name: str) -> dict[str, Any]:
    """Extract and JSON-parse the named function call arguments from a Chat Completions response."""
    choices = response.get("choices") or []
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        msg = choice.get("message") or {}
        if not isinstance(msg, dict):
            continue
        for call in msg.get("tool_calls") or []:
            if not isinstance(call, dict):
                continue
            fn = call.get("function") or {}
            if isinstance(fn, dict) and fn.get("name") == tool_name:
                raw_args = fn.get("arguments")
                if isinstance(raw_args, dict):
                    return raw_args
                if isinstance(raw_args, str):
                    try:
                        parsed = json.loads(raw_args)
                    except ValueError as e:
                        raise ToolCallError(
                            f"tool_call {tool_name!r} returned invalid JSON arguments: {e}"
                        ) from e
                    if isinstance(parsed, dict):
                        return parsed
                    raise ToolCallError(
                        f"tool_call {tool_name!r} arguments must be a JSON object, got {type(parsed).__name__}"
                    )
    raise ToolCallError(f"model response contained no tool_call for {tool_name!r}")


def openai_usage_from_response(provider: str, model: str, response: dict[str, Any]) -> Usage:
    u = response.get("usage") or {}
    details = u.get("prompt_tokens_details") or {}
    return Usage(
        provider=provider,
        model=model,
        input_tokens=int(u.get("prompt_tokens") or 0),
        output_tokens=int(u.get("completion_tokens") or 0),
        cache_read_tokens=int(details.get("cached_tokens") or 0),
    )


class OpenAICompatibleProvider(LLMProvider):
    name = "openai"
    DEFAULT_MODEL = "gpt-4.1-mini"

    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        provider_name: str = "openai",
        sink: UsageSink | None = None,
        timeout_s: float = 300.0,
        max_retries: int = 2,
    ):
        self.name = provider_name
        super().__init__(model, sink=sink)
        resolved_url = (
            base_url
            or os.environ.get("EVENTLEX_LLM_BASE_URL")
            or os.environ.get("OPENAI_BASE_URL")
            or (DEFAULT_OLLAMA_BASE_URL if provider_name == "ollama" else DEFAULT_OPENAI_BASE_URL)
        ).rstrip("/")
        resolved_key = (
            api_key
            if api_key is not None
            else (os.environ.get("EVENTLEX_LLM_API_KEY") or os.environ.get("OPENAI_API_KEY") or "")
        ).strip()
        if not resolved_key and not _is_local_url(resolved_url) and provider_name != "ollama":
            raise LLMConfigError(
                f"{provider_name} provider requires OPENAI_API_KEY (or EVENTLEX_LLM_API_KEY) "
                f"for non-local endpoint {resolved_url!r}"
            )
        self.base_url = resolved_url
        self.api_key = resolved_key
        self.timeout_s = timeout_s
        self.max_retries = max(0, int(max_retries))

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        url = f"{self.base_url}/chat/completions"
        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                with httpx.Client(timeout=self.timeout_s) as client:
                    resp = client.post(url, headers=self._headers(), json=body)
                if resp.status_code in _RETRYABLE_STATUS and attempt < self.max_retries:
                    time.sleep(min(2.0**attempt, 8.0))
                    continue
                resp.raise_for_status()
                return resp.json()
            except httpx.HTTPError as e:
                last_exc = e
                if attempt < self.max_retries:
                    time.sleep(min(2.0**attempt, 8.0))
                    continue
                raise
        raise last_exc or RuntimeError("openai-compatible request failed")  # pragma: no cover

    def _call_tool(
        self, *, system: str, user: str, tool: dict[str, Any], max_tokens: int
    ) -> tuple[dict[str, Any], Usage]:
        body = openai_chat_body(model=self.model, system=system, user=user, tool=tool, max_tokens=max_tokens)
        data = self._post(body)
        return (
            extract_openai_tool_input(data, tool["name"]),
            openai_usage_from_response(self.name, self.model, data),
        )

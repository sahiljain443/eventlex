"""``LLMProvider`` — the contract between eventlex and a language model.

eventlex uses a model for exactly one thing: turning a redacted, deterministic profile into
structured proposals through a single FORCED tool call. The provider returns the tool's input
object; extraction and transport are provider-internal, so any model that can emit a JSON object
against a schema can be plugged in.

Providers are blocking (call through ``asyncio.to_thread``). Token usage is reported to a
:class:`UsageSink`; the default sink discards it.
"""

from __future__ import annotations

import contextvars
import os
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from eventlex.logging import get_logger

log = get_logger(__name__)


class LLMConfigError(RuntimeError):
    """The provider is not configured (missing model id, credentials, SDK...)."""


class ToolCallError(RuntimeError):
    """The model did not return the requested tool call."""


@dataclass
class Usage:
    provider: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    latency_ms: int | None = None
    operation: str | None = None
    context: dict[str, Any] = field(default_factory=dict)


_usage_context: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "eventlex_usage_context", default=None
)


def set_usage_context(**ctx: Any) -> None:
    """Attach context (run_id, asset_id, operation...) to every usage record emitted in this task."""
    _usage_context.set({k: v for k, v in ctx.items() if v is not None})


def usage_context() -> dict[str, Any]:
    return dict(_usage_context.get() or {})


class UsageSink(ABC):
    @abstractmethod
    def record(self, usage: Usage) -> None: ...

    async def flush(self) -> None:  # noqa: B027 — optional hook
        """Persist buffered records; awaited by the runner at the end of a job."""


class NullUsageSink(UsageSink):
    def record(self, usage: Usage) -> None:
        return None


class LoggingUsageSink(UsageSink):
    """Emit one structured log line per call; enough for most deployments."""

    def record(self, usage: Usage) -> None:
        log.info(
            "llm usage",
            extra={
                "provider": usage.provider,
                "model": usage.model,
                "input_tokens": usage.input_tokens,
                "output_tokens": usage.output_tokens,
                "cache_read_tokens": usage.cache_read_tokens,
                "cache_write_tokens": usage.cache_write_tokens,
                "latency_ms": usage.latency_ms,
                "operation": usage.operation,
                "usage_context": usage.context,
            },
        )


class PostgresUsageSink(UsageSink):
    """Buffer records and write them to ``ontology.llm_usage`` on flush."""

    def __init__(self) -> None:
        self._buffer: list[Usage] = []

    def record(self, usage: Usage) -> None:
        self._buffer.append(usage)

    async def flush(self) -> None:
        if not self._buffer:
            return
        import json

        from eventlex import db

        rows, self._buffer = self._buffer, []
        try:
            pool = await db.get_pool()
            async with pool.acquire() as conn:
                await conn.executemany(
                    """
                    INSERT INTO ontology.llm_usage
                        (provider, model, operation, input_tokens, output_tokens,
                         cache_read_tokens, cache_write_tokens, latency_ms, context)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9::jsonb)
                    """,
                    [
                        (
                            u.provider,
                            u.model,
                            u.operation,
                            u.input_tokens,
                            u.output_tokens,
                            u.cache_read_tokens,
                            u.cache_write_tokens,
                            u.latency_ms,
                            json.dumps(u.context, default=str),
                        )
                        for u in rows
                    ],
                )
        except Exception as e:  # noqa: BLE001 — usage capture never fails a job
            log.warning(
                "llm usage flush failed", extra={"rows": len(rows), "error": f"{type(e).__name__}: {e}"}
            )


class LLMProvider(ABC):
    name: str = ""

    def __init__(self, model: str, *, sink: UsageSink | None = None):
        if not model:
            raise LLMConfigError(f"{self.name or type(self).__name__}: a model id is required")
        self.model = model
        self.sink = sink or NullUsageSink()

    @abstractmethod
    def _call_tool(
        self, *, system: str, user: str, tool: dict[str, Any], max_tokens: int
    ) -> tuple[dict[str, Any], Usage]:
        """Perform the forced tool call. Return (tool_input, usage)."""

    def complete_tool(
        self,
        *,
        system: str,
        user: str,
        tool: dict[str, Any],
        max_tokens: int = 4096,
        operation: str | None = None,
    ) -> dict[str, Any]:
        """Force a call of ``tool`` (an Anthropic-style tool definition: name, description,
        input_schema) and return its input object."""
        started = time.monotonic()
        result, usage = self._call_tool(system=system, user=user, tool=tool, max_tokens=max_tokens)
        usage.latency_ms = int((time.monotonic() - started) * 1000)
        usage.operation = operation
        usage.context = usage_context()
        try:
            self.sink.record(usage)
        except Exception as e:  # noqa: BLE001
            log.warning("usage sink record failed", extra={"error": f"{type(e).__name__}: {e}"})
        return result


def anthropic_messages_body(
    *, system: str, user: str, tool: dict[str, Any], max_tokens: int
) -> dict[str, Any]:
    """The Messages-API request body shared by the Anthropic API and Bedrock providers."""
    return {
        "max_tokens": max_tokens,
        "system": system,
        "messages": [{"role": "user", "content": user}],
        "tools": [tool],
        "tool_choice": {"type": "tool", "name": tool["name"]},
    }


def extract_tool_input(response: dict[str, Any], tool_name: str) -> dict[str, Any]:
    """Pull the input of the named tool_use block out of a Messages-API response dict."""
    for block in response.get("content") or []:
        if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") == tool_name:
            inp = block.get("input")
            if isinstance(inp, dict):
                return inp
    raise ToolCallError(f"model response contained no tool_use block for {tool_name!r}")


def usage_from_response(provider: str, model: str, response: dict[str, Any]) -> Usage:
    u = response.get("usage") or {}
    return Usage(
        provider=provider,
        model=model,
        input_tokens=int(u.get("input_tokens") or 0),
        output_tokens=int(u.get("output_tokens") or 0),
        cache_read_tokens=int(u.get("cache_read_input_tokens") or 0),
        cache_write_tokens=int(u.get("cache_creation_input_tokens") or 0),
    )


def sink_from_env() -> UsageSink:
    kind = os.environ.get("EVENTLEX_LLM_USAGE_SINK", "null").strip().lower()
    if kind == "log":
        return LoggingUsageSink()
    if kind == "postgres":
        return PostgresUsageSink()
    return NullUsageSink()


def provider_from_env() -> LLMProvider:
    """Build the provider named by ``EVENTLEX_LLM_PROVIDER``
    (``anthropic`` | ``bedrock`` | ``openai`` | ``openai_compat`` | ``ollama`` | ``null``)."""
    kind = os.environ.get("EVENTLEX_LLM_PROVIDER", "null").strip().lower()
    model = os.environ.get("EVENTLEX_LLM_MODEL", "").strip()
    sink = sink_from_env()
    if kind == "anthropic":
        from eventlex.llm.anthropic_api import AnthropicProvider

        return AnthropicProvider(model or AnthropicProvider.DEFAULT_MODEL, sink=sink)
    if kind == "bedrock":
        from eventlex.llm.bedrock import BedrockProvider

        return BedrockProvider(model, sink=sink)
    if kind in ("openai", "openai_compat", "ollama"):
        from eventlex.llm.openai_compat import OpenAICompatibleProvider

        default_model = "llama3.1" if kind == "ollama" else OpenAICompatibleProvider.DEFAULT_MODEL
        return OpenAICompatibleProvider(
            model or default_model,
            provider_name="ollama" if kind == "ollama" else "openai",
            sink=sink,
        )
    if kind == "null":
        from eventlex.llm.null import NullProvider

        return NullProvider(sink=sink)
    raise LLMConfigError(f"unknown EVENTLEX_LLM_PROVIDER {kind!r}")


_provider: LLMProvider | None = None


def get_provider() -> LLMProvider:
    """Process-wide provider built once from the environment (so one usage sink is shared)."""
    global _provider
    if _provider is None:
        _provider = provider_from_env()
    return _provider


def set_provider(provider: LLMProvider | None) -> None:
    """Install a specific provider (tests, embedding eventlex in another application)."""
    global _provider
    _provider = provider

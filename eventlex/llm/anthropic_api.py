"""Anthropic API provider (``pip install eventlex[anthropic]``).

Configuration: ``ANTHROPIC_API_KEY`` (read by the SDK), ``EVENTLEX_LLM_MODEL`` (default below).
"""

from __future__ import annotations

from typing import Any

from eventlex.llm.base import (
    LLMConfigError,
    LLMProvider,
    Usage,
    UsageSink,
    anthropic_messages_body,
    extract_tool_input,
    usage_from_response,
)


class AnthropicProvider(LLMProvider):
    name = "anthropic"
    DEFAULT_MODEL = "claude-sonnet-4-6"

    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        *,
        sink: UsageSink | None = None,
        timeout_s: float = 300.0,
        max_retries: int = 2,
    ):
        super().__init__(model, sink=sink)
        try:
            import anthropic
        except ImportError as e:  # pragma: no cover
            raise LLMConfigError("install the anthropic extra: pip install 'eventlex[anthropic]'") from e
        self._client = anthropic.Anthropic(timeout=timeout_s, max_retries=max_retries)

    def _call_tool(
        self, *, system: str, user: str, tool: dict[str, Any], max_tokens: int
    ) -> tuple[dict[str, Any], Usage]:
        body = anthropic_messages_body(system=system, user=user, tool=tool, max_tokens=max_tokens)
        response = self._client.messages.create(model=self.model, **body)
        data = response.model_dump()
        return extract_tool_input(data, tool["name"]), usage_from_response(self.name, self.model, data)

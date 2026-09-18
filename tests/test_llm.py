"""LLM contract: forced tool call, extraction, usage capture, provider selection."""

from __future__ import annotations

import pytest

from eventlex import llm
from eventlex.llm import (
    LoggingUsageSink,
    ToolCallError,
    anthropic_messages_body,
    extract_tool_input,
    set_usage_context,
    usage_context,
)
from eventlex.llm.null import NullProvider, empty_input_for

TOOL = {
    "name": "emit",
    "description": "d",
    "input_schema": {
        "type": "object",
        "properties": {"items": {"type": "array"}, "notes": {"type": "string"}, "meta": {"type": "object"}},
        "required": ["items"],
    },
}


def test_body_forces_the_named_tool() -> None:
    body = anthropic_messages_body(system="s", user="u", tool=TOOL, max_tokens=12)
    assert body["tool_choice"] == {"type": "tool", "name": "emit"}
    assert body["messages"] == [{"role": "user", "content": "u"}]
    assert body["tools"] == [TOOL] and body["max_tokens"] == 12


def test_extract_tool_input_finds_the_named_block() -> None:
    resp = {
        "content": [
            {"type": "text", "text": "hi"},
            {"type": "tool_use", "name": "emit", "input": {"items": [1]}},
        ]
    }
    assert extract_tool_input(resp, "emit") == {"items": [1]}
    with pytest.raises(ToolCallError):
        extract_tool_input({"content": [{"type": "tool_use", "name": "other", "input": {}}]}, "emit")


def test_null_provider_returns_schema_shaped_empty_input_and_records_usage() -> None:
    class Sink(LoggingUsageSink):
        def __init__(self):
            self.seen = []

        def record(self, usage):
            self.seen.append(usage)

    sink = Sink()
    p = NullProvider(sink=sink)
    set_usage_context(action="test", run_id="r1")
    out = p.complete_tool(system="s", user="u", tool=TOOL, operation="propose")
    assert out == {"items": [], "notes": "", "meta": {}}
    assert empty_input_for(TOOL) == out
    assert sink.seen[0].operation == "propose" and sink.seen[0].context == {"action": "test", "run_id": "r1"}
    assert p.calls[0]["tool"] == "emit"


def test_null_provider_scripted_responses_fall_back_to_last() -> None:
    p = NullProvider(responses=[{"items": [1]}, {"items": [2]}])
    assert p.complete_tool(system="s", user="u", tool=TOOL) == {"items": [1]}
    assert p.complete_tool(system="s", user="u", tool=TOOL) == {"items": [2]}
    assert p.complete_tool(system="s", user="u", tool=TOOL) == {"items": [2]}


def test_provider_from_env_and_singleton(monkeypatch) -> None:
    monkeypatch.setenv("EVENTLEX_LLM_PROVIDER", "null")
    llm.set_provider(None)
    p1 = llm.get_provider()
    assert p1.name == "null" and llm.get_provider() is p1
    monkeypatch.setenv("EVENTLEX_LLM_PROVIDER", "nope")
    with pytest.raises(llm.LLMConfigError):
        llm.provider_from_env()
    llm.set_provider(None)


def test_usage_context_defaults_to_empty() -> None:
    set_usage_context()
    assert usage_context() == {}

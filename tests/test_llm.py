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


# ── OpenAI-compatible / Ollama provider ──────────────────────────────────────


def test_openai_chat_body_and_tool_extraction() -> None:
    from eventlex.llm.openai_compat import (
        extract_openai_tool_input,
        openai_chat_body,
        openai_usage_from_response,
    )

    body = openai_chat_body(model="gpt-4.1-mini", system="sys", user="usr", tool=TOOL, max_tokens=256)
    assert body["model"] == "gpt-4.1-mini"
    assert body["tool_choice"] == {"type": "function", "function": {"name": "emit"}}
    assert body["tools"][0]["function"]["parameters"] == TOOL["input_schema"]

    resp = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "emit", "arguments": '{"items": [1, 2]}'},
                        }
                    ],
                }
            }
        ],
        "usage": {
            "prompt_tokens": 120,
            "completion_tokens": 45,
            "prompt_tokens_details": {"cached_tokens": 30},
        },
    }
    assert extract_openai_tool_input(resp, "emit") == {"items": [1, 2]}
    usage = openai_usage_from_response("openai", "gpt-4.1-mini", resp)
    assert usage.input_tokens == 120 and usage.output_tokens == 45 and usage.cache_read_tokens == 30

    with pytest.raises(ToolCallError):
        extract_openai_tool_input({"choices": [{"message": {"content": "no tool"}}]}, "emit")
    with pytest.raises(ToolCallError):
        extract_openai_tool_input(
            {"choices": [{"message": {"tool_calls": [{"function": {"name": "emit", "arguments": "{bad"}}]}}]},
            "emit",
        )


def test_openai_provider_config_and_ollama_defaults(monkeypatch) -> None:
    from eventlex.llm.openai_compat import DEFAULT_OLLAMA_BASE_URL, OpenAICompatibleProvider

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("EVENTLEX_LLM_API_KEY", raising=False)
    monkeypatch.delenv("EVENTLEX_LLM_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)

    # Hosted OpenAI endpoint without a key must fail fast at config time.
    monkeypatch.setenv("EVENTLEX_LLM_PROVIDER", "openai")
    with pytest.raises(llm.LLMConfigError, match="OPENAI_API_KEY"):
        llm.provider_from_env()

    # Ollama runs locally without requiring an API key.
    monkeypatch.setenv("EVENTLEX_LLM_PROVIDER", "ollama")
    monkeypatch.setenv("EVENTLEX_LLM_MODEL", "qwen2.5:14b")
    p = llm.provider_from_env()
    assert isinstance(p, OpenAICompatibleProvider)
    assert p.name == "ollama" and p.model == "qwen2.5:14b" and p.base_url == DEFAULT_OLLAMA_BASE_URL

    # OpenAI-compatible provider executes complete_tool and records usage.
    seen = []

    class Sink(LoggingUsageSink):
        def record(self, u):
            seen.append(u)

    p2 = OpenAICompatibleProvider(
        "gpt-4.1-mini", api_key="test-key", base_url="http://localhost:8000/v1", sink=Sink()
    )
    monkeypatch.setattr(
        p2,
        "_post",
        lambda body: {
            "choices": [
                {
                    "message": {
                        "tool_calls": [
                            {"function": {"name": "emit", "arguments": '{"items": ["ok"]}'}},
                        ]
                    }
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        },
    )
    out = p2.complete_tool(system="s", user="u", tool=TOOL, operation="propose")
    assert out == {"items": ["ok"]}
    assert seen and seen[0].provider == "openai" and seen[0].input_tokens == 10

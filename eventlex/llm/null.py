"""Deterministic provider for tests and the no-cloud demo.

Returns scripted tool inputs in order (falling back to the last one), or an empty result shaped
for the requested tool: every array property in the tool's input schema becomes ``[]`` and every
string property ``""``. Nothing leaves the process.
"""

from __future__ import annotations

from typing import Any

from eventlex.llm.base import LLMProvider, Usage, UsageSink


def empty_input_for(tool: dict[str, Any]) -> dict[str, Any]:
    props = (tool.get("input_schema") or {}).get("properties") or {}
    out: dict[str, Any] = {}
    for name, spec in props.items():
        t = spec.get("type") if isinstance(spec, dict) else None
        if t == "array":
            out[name] = []
        elif t == "string" or (isinstance(t, list) and "string" in t):
            out[name] = ""
        elif t == "object":
            out[name] = {}
    return out


class NullProvider(LLMProvider):
    name = "null"

    def __init__(self, responses: list[dict[str, Any]] | None = None, *, sink: UsageSink | None = None):
        super().__init__("null", sink=sink)
        self.responses = list(responses or [])
        self.calls: list[dict[str, Any]] = []

    def _call_tool(
        self, *, system: str, user: str, tool: dict[str, Any], max_tokens: int
    ) -> tuple[dict[str, Any], Usage]:
        self.calls.append({"system": system, "user": user, "tool": tool["name"], "max_tokens": max_tokens})
        if self.responses:
            result = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        else:
            result = empty_input_for(tool)
        return dict(result), Usage(provider=self.name, model=self.model)

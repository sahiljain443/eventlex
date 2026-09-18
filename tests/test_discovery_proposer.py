"""Tests for eventlex.discovery.proposer — the LLM round trip via NullProvider.

The proposer is the only LLM touchpoint in the discovery pipeline: a forced
tool call whose input object IS the proposals object, no extraction step.
NullProvider stands in for a real provider so the round trip, the hard caps,
and the "a broken model degrades to zero proposals" contract are all testable
without a network call.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

from eventlex.discovery import prompts, proposer
from eventlex.llm.null import NullProvider


def _classes(keys):
    return [
        {"class_key": k, "category": "authentication", "description": "d", "analyst_terms": []} for k in keys
    ]


def _propose(
    provider,
    *,
    profile=None,
    discriminator_fields=None,
    field_only=False,
    classes=("authentication.logon_success",),
    events=(),
    fields=(),
):
    with patch(
        "eventlex.discovery.proposer.fetch",
        AsyncMock(side_effect=[_classes(classes), list(events), list(fields)]),
    ):
        return asyncio.run(
            proposer.propose(
                "splunk:idp",
                profile or {"families": []},
                discriminator_fields,
                field_only=field_only,
                provider=provider,
            )
        )


def test_round_trip_returns_the_providers_tool_input_directly():
    response = {
        "event_bindings": [
            {
                "discriminator_field": "eventType",
                "discriminator_value": "v",
                "class_key": "authentication.logon_success",
                "confidence": 0.9,
                "rationale": "r",
                "plain": {},
            }
        ],
        "field_bindings": [],
        "new_class_suggestions": [],
        "notes": "n",
    }
    provider = NullProvider(responses=[dict(response)])
    out = _propose(provider)
    assert out == response
    call = provider.calls[0]
    assert call["tool"] == "emit_ontology_proposals"
    assert call["max_tokens"] == 8192


def test_caps_are_applied_to_oversized_responses():
    response = {
        "event_bindings": [{"discriminator_value": str(i)} for i in range(50)],
        "field_bindings": [{"canonical_field": str(i)} for i in range(50)],
        "new_class_suggestions": [{"suggested_key": str(i)} for i in range(20)],
    }
    out = _propose(NullProvider(responses=[response]))
    assert len(out["event_bindings"]) == proposer.MAX_EVENT_PROPOSALS
    assert len(out["field_bindings"]) == proposer.MAX_FIELD_PROPOSALS
    assert len(out["new_class_suggestions"]) == proposer.MAX_CLASS_SUGGESTIONS
    assert out["notes"] == ""


def test_a_broken_provider_degrades_to_zero_proposals_not_a_crash():
    class Boom(NullProvider):
        def _call_tool(self, **kwargs):
            raise RuntimeError("model unavailable")

    out = _propose(Boom())
    assert out == {"event_bindings": [], "field_bindings": [], "new_class_suggestions": [], "notes": ""}


def test_defaults_to_provider_from_env_when_none_given():
    sentinel = NullProvider(
        responses=[{"event_bindings": [], "field_bindings": [], "new_class_suggestions": [], "notes": "ok"}]
    )
    with patch("eventlex.discovery.proposer.provider_from_env", return_value=sentinel):
        out = _propose(None)
    assert out["notes"] == "ok"
    assert sentinel.calls


def test_load_class_catalog_and_published_summary_shape_the_prompt():
    """The three fetches propose() issues (classes, published events, published
    fields) feed straight into build_user_prompt; a live class catalog with a
    published binding on the asset must show up verbatim in the user prompt."""
    provider = NullProvider(
        responses=[{"event_bindings": [], "field_bindings": [], "new_class_suggestions": [], "notes": ""}]
    )
    captured = {}
    real_build_user_prompt = prompts.build_user_prompt

    def _spy(profile, classes, published):
        captured["classes"] = classes
        captured["published"] = published
        return real_build_user_prompt(profile, classes, published)

    with patch.object(prompts, "build_user_prompt", side_effect=_spy):
        _propose(
            provider,
            classes=("authentication.logon_success", "authentication.logon_failure"),
            events=[
                {
                    "discriminator_field": "eventType",
                    "discriminator_value": "v",
                    "class_key": "authentication.logon_success",
                }
            ],
            fields=[{"canonical_field": "actor_email", "source_path": "actor.email"}],
        )
    assert {c["class_key"] for c in captured["classes"]} == {
        "authentication.logon_success",
        "authentication.logon_failure",
    }
    assert captured["published"]["event_bindings"][0]["discriminator_value"] == "v"
    assert captured["published"]["field_bindings"][0]["canonical_field"] == "actor_email"


# ── the prompt module the proposer calls (pure) ──────────────────────────────


def test_emit_tool_constrains_class_key_enum():
    tool = prompts.build_emit_tool(["a.b", "c.d"])
    enum = tool["input_schema"]["properties"]["event_bindings"]["items"]["properties"]["class_key"]["enum"]
    assert enum == ["a.b", "c.d"]


def test_field_only_removes_event_bindings():
    tool = prompts.build_emit_tool(["a.b"], ["eventType"], field_only=True)
    props = tool["input_schema"]["properties"]
    assert "event_bindings" not in props
    assert tool["input_schema"]["required"] == ["field_bindings", "new_class_suggestions"]
    # Default shape is unaffected.
    assert "event_bindings" in prompts.build_emit_tool(["a.b"], ["eventType"])["input_schema"]["properties"]


def test_prompt_contains_the_configurable_domain_hint():
    assert prompts.PROPOSER_DOMAIN_HINT in prompts.SYSTEM_PROMPT


def test_domain_hint_is_configurable(monkeypatch):
    monkeypatch.setattr(prompts, "PROPOSER_DOMAIN_HINT", "payment and payout semantics matter most here")
    assert "payment and payout semantics matter most here" in prompts.build_system_prompt()


def test_auto_publish_paragraph_is_policy_aware(monkeypatch):
    monkeypatch.setattr(prompts, "AUTO_PUBLISH_POLICY", "confidence_only")
    text = prompts.build_system_prompt()
    assert "WITHOUT HUMAN REVIEW" in text
    assert "take the lower one" in text

    monkeypatch.setattr(prompts, "AUTO_PUBLISH_POLICY", "none")
    text_none = prompts.build_system_prompt()
    assert "WITHOUT HUMAN REVIEW" not in text_none
    assert "reviewed by an analyst" in text_none

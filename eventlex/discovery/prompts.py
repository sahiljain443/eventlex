"""Proposer LLM contract — system prompt + forced structured-output tool.

One forced tool call, every field required-or-defaulted, returned directly by
:meth:`eventlex.llm.LLMProvider.complete_tool` as the tool's input object. The
``class_key`` enum is built per-call from the live ``ontology.event_classes``
catalog so the model structurally cannot invent a class — genuinely new
concepts go in ``new_class_suggestions``, which are always analyst-gated.
"""

from __future__ import annotations

import json
import os
from typing import Any

from eventlex.core import AUTO_PUBLISH_CONFIDENCE_FLOOR, AUTO_PUBLISH_POLICY, VALUE_FORMATS
from eventlex.core import CANONICAL_FIELDS as _CANONICAL_FIELDS
from eventlex.plain import PLAIN_SCHEMA, PLAIN_STYLE_GUIDE

# Canonical field roles the proposer may bind — the shared vocabulary
# (eventlex.core.CANONICAL_FIELDS), so a compiler's decomposition and the
# discovery proposer can never disagree on what a field role is called.
CANONICAL_FIELDS = list(_CANONICAL_FIELDS)

# Which behaviours a deployment cares about most is deployment-specific, not
# a fact eventlex can hardcode. Set EVENTLEX_PROPOSER_DOMAIN_HINT to steer the
# proposer toward the concepts your consumers actually hunt on.
PROPOSER_DOMAIN_HINT = os.environ.get(
    "EVENTLEX_PROPOSER_DOMAIN_HINT",
    "identity, authentication, session, privilege-change and configuration-change "
    "semantics are the highest-value mappings",
)


def _auto_publish_paragraph() -> str:
    """Policy-aware wording for the confidence-scoring rule.

    The proposer's confidence score is read by deterministic code
    (``eventlex.discovery.publisher.risk_tier``), not by a human first, so the
    model needs to know exactly what a high score does under the policy this
    deployment runs.
    """
    if AUTO_PUBLISH_POLICY == "none":
        return (
            "- CONFIDENCE IS A MEASUREMENT, NOT OPTIMISM: 0.9+ only when the discriminator "
            "value's meaning is unambiguous from its name and fields; 0.7-0.85 when "
            "plausible but inferred; below 0.7 when guessing. Never exceed 0.85 for a "
            "mapping whose sample values were redacted away. Every proposal is reviewed "
            "by an analyst before it changes what a consumer reads, so score honestly "
            "for their sake, not to trigger a threshold. When torn between two adjacent "
            "bands, take the lower one."
        )
    return (
        "- CONFIDENCE IS A MEASUREMENT, NOT OPTIMISM: 0.9+ only when the discriminator "
        "value's meaning is unambiguous from its name and fields; 0.7-0.85 when "
        "plausible but inferred; below 0.7 when guessing. Never exceed 0.85 for a "
        "mapping whose sample values were redacted away. Score honestly: under this "
        f"deployment's current auto-publish policy ({AUTO_PUBLISH_POLICY}), a binding "
        f"scored above {AUTO_PUBLISH_CONFIDENCE_FLOOR} that a live probe confirms MAY "
        "PUBLISH WITHOUT HUMAN REVIEW, so an inflated score is not an optimistic guess, "
        "it is an unreviewed change to what every consumer reads. When torn between two "
        "adjacent bands, take the lower one."
    )


def build_system_prompt() -> str:
    """Build the proposer's system prompt from the live policy and domain hint.

    A module-level ``SYSTEM_PROMPT`` is computed from this once at import; call
    this again (and reassign) after changing ``EVENTLEX_AUTO_PUBLISH_POLICY`` or
    ``EVENTLEX_PROPOSER_DOMAIN_HINT`` at runtime, e.g. in tests.
    """
    return (
        "You are eventlex's ontology mapping proposer. eventlex is a continuously "
        "verified ontology of what security telemetry means and where it lives: it "
        "records which raw event types and fields in each telemetry asset carry which "
        "canonical security concepts, so a consumer compiles against verified "
        "knowledge instead of guesses.\n"
        "\n"
        "You receive: (1) a redacted statistical profile of one telemetry asset — one "
        "or more RECORD FAMILIES (a scope can mix event shapes, e.g. real activity "
        "events alongside directory-inventory snapshots), each with its own "
        "discriminator field and event shapes, with per-field type/coverage (and "
        "example values only where redaction allows), (2) the current event-class "
        "catalog, and (3) the asset's already-published bindings. Inventory/snapshot "
        "families usually deserve new_class_suggestions (state records, not activity "
        "events) rather than forced fits into activity classes.\n"
        "\n"
        "Propose mappings via the emit_ontology_proposals tool. Rules:\n"
        "\n"
        "- GROUND EVERY CLAIM IN THE PROFILE. Only reference discriminator values and "
        "field paths that literally appear in it. A path you did not see is a "
        "hallucination and will be rejected by the validator.\n"
        "- Map each event shape to the single best event class from the catalog. If no "
        "class fits, put it in new_class_suggestions instead of forcing a bad fit.\n"
        "- Skip shapes already covered by a published binding unless the profile "
        "contradicts the published mapping (then note it in notes).\n"
        "- For field bindings, prefer identity/network/geo/status roles that a "
        "consumer actually filters on. Do not bind decorative or duplicated paths.\n"
        f"{_auto_publish_paragraph()}\n"
        "- analyst_terms: short phrases a SOC analyst would use for the concept.\n"
        f"- For this deployment, {PROPOSER_DOMAIN_HINT}.\n"
        "- Every proposal carries a `plain` block (see below); the `rationale` field "
        "stays technical and is shown only behind a Details fold.\n"
        "\n" + PLAIN_STYLE_GUIDE + "\n"
    )


SYSTEM_PROMPT = build_system_prompt()


def build_emit_tool(
    class_keys: list[str],
    discriminator_fields: list[str] | None = None,
    *,
    field_only: bool = False,
) -> dict[str, Any]:
    """The forced-output tool. `field_only` (no event-type discriminator was
    identified for the asset) removes event_bindings from the schema entirely
    so the model structurally cannot invent event shapes."""
    disc_schema: dict[str, Any] = {"type": "string"}
    if discriminator_fields:
        # Constrain to the profile's per-family discriminators so the model
        # structurally cannot bind an event shape to a field it never saw.
        disc_schema["enum"] = discriminator_fields
    tool = {
        "name": "emit_ontology_proposals",
        "description": "Emit grounded ontology mapping proposals for one telemetry asset.",
        "input_schema": {
            "type": "object",
            "properties": {
                "event_bindings": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "discriminator_field": disc_schema,
                            "discriminator_value": {"type": "string"},
                            "class_key": {"type": "string", "enum": class_keys},
                            "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                            "rationale": {"type": "string"},
                            "analyst_terms": {"type": "array", "items": {"type": "string"}},
                            "plain": PLAIN_SCHEMA,
                        },
                        "required": [
                            "discriminator_field",
                            "discriminator_value",
                            "class_key",
                            "confidence",
                            "rationale",
                            "plain",
                        ],
                    },
                },
                "field_bindings": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "canonical_field": {"type": "string", "enum": CANONICAL_FIELDS},
                            "source_path": {"type": "string"},
                            "value_format": {
                                "type": ["string", "null"],
                                "enum": [*VALUE_FORMATS, None],
                            },
                            "observed_type": {"type": ["string", "null"]},
                            "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                            "rationale": {"type": "string"},
                            "plain": PLAIN_SCHEMA,
                        },
                        "required": ["canonical_field", "source_path", "confidence", "rationale", "plain"],
                    },
                },
                "new_class_suggestions": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "suggested_key": {"type": "string"},
                            "category": {"type": "string"},
                            "description": {"type": "string"},
                            "matching_discriminator_values": {"type": "array", "items": {"type": "string"}},
                            "rationale": {"type": "string"},
                            "plain": PLAIN_SCHEMA,
                        },
                        "required": ["suggested_key", "category", "description", "rationale", "plain"],
                    },
                },
                "notes": {"type": "string"},
            },
            "required": ["event_bindings", "field_bindings", "new_class_suggestions"],
        },
    }
    if field_only:
        props = tool["input_schema"]["properties"]
        props.pop("event_bindings")
        tool["input_schema"]["required"] = ["field_bindings", "new_class_suggestions"]
        tool["description"] += (
            " No event-type discriminator was identified for this asset: propose "
            "field bindings only (and new_class_suggestions if a record family "
            "clearly deserves a concept)."
        )
    return tool


def build_user_prompt(
    profile: dict[str, Any],
    classes: list[dict[str, Any]],
    published: dict[str, Any],
) -> str:
    catalog = [
        {
            "class_key": c["class_key"],
            "category": c["category"],
            "description": c["description"],
            "analyst_terms": c.get("analyst_terms") or [],
        }
        for c in classes
    ]
    return (
        "## Event-class catalog\n"
        f"{json.dumps(catalog, indent=1)}\n\n"
        "## Already-published bindings on this asset\n"
        f"{json.dumps(published, indent=1)}\n\n"
        "## Redacted asset profile\n"
        f"{json.dumps(profile, indent=1)}\n\n"
        "Propose grounded mappings for the uncovered event shapes and fields."
    )

"""Proposer — one forced-tool LLM call over a redacted asset profile.

The only LLM touchpoint in the discovery pipeline. Inputs are already
redacted; outputs are only ever *proposals* that the deterministic validator
and publisher decision table dispose of. A dead or malformed model response
degrades to zero proposals, never to a crash of the profile run.
"""

from __future__ import annotations

import asyncio
from typing import Any

from eventlex.db import fetch
from eventlex.discovery import prompts
from eventlex.llm import LLMProvider, get_provider, set_usage_context
from eventlex.logging import get_logger

log = get_logger(__name__)

MAX_EVENT_PROPOSALS = 40
MAX_FIELD_PROPOSALS = 40
MAX_CLASS_SUGGESTIONS = 10


async def load_class_catalog() -> list[dict[str, Any]]:
    rows = await fetch(
        "SELECT class_key, category, description, analyst_terms "
        "FROM ontology.event_classes WHERE status = 'active' ORDER BY class_key"
    )
    return [dict(r) for r in rows]


async def load_published_summary(asset_id: str) -> dict[str, Any]:
    events = await fetch(
        "SELECT discriminator_field, discriminator_value, class_key "
        "FROM ontology.event_bindings WHERE asset_id = $1 AND status = 'published'",
        asset_id,
    )
    fields = await fetch(
        "SELECT canonical_field, source_path FROM ontology.field_bindings "
        "WHERE asset_id = $1 AND status = 'published'",
        asset_id,
    )
    return {
        "event_bindings": [dict(r) for r in events],
        "field_bindings": [dict(r) for r in fields],
    }


async def propose(
    asset_id: str,
    profile: dict[str, Any],
    discriminator_fields: list[str] | None = None,
    *,
    field_only: bool = False,
    provider: LLMProvider | None = None,
) -> dict[str, Any]:
    """Returns {event_bindings, field_bindings, new_class_suggestions, notes}
    with hard caps applied; empty lists on any model failure. `field_only` =
    the profiler found no event-type discriminator, so event shapes are off
    the table structurally (tool schema) rather than by instruction."""
    provider = provider or get_provider()
    classes = await load_class_catalog()
    published = await load_published_summary(asset_id)
    tool = prompts.build_emit_tool(
        [c["class_key"] for c in classes], discriminator_fields, field_only=field_only
    )
    user = prompts.build_user_prompt(profile, classes, published)

    set_usage_context(vertical="ontology", operation="mapping_proposal")
    try:
        out = await asyncio.to_thread(
            provider.complete_tool,
            system=prompts.SYSTEM_PROMPT,
            user=user,
            tool=tool,
            max_tokens=8192,  # plain-language blocks roughly double the per-proposal output
            operation="propose",
        )
    except Exception as e:  # noqa: BLE001 — degrade to zero proposals
        log.warning(
            "ontology proposer failed", extra={"asset_id": asset_id, "error": f"{type(e).__name__}: {e}"}
        )
        return {"event_bindings": [], "field_bindings": [], "new_class_suggestions": [], "notes": ""}

    return {
        "event_bindings": (out.get("event_bindings") or [])[:MAX_EVENT_PROPOSALS],
        "field_bindings": (out.get("field_bindings") or [])[:MAX_FIELD_PROPOSALS],
        "new_class_suggestions": (out.get("new_class_suggestions") or [])[:MAX_CLASS_SUGGESTIONS],
        "notes": out.get("notes") or "",
    }

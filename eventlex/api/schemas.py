"""Request-body models for the ontology API.

Identity fields (who did this) are never accepted from the client — every mutating route stamps
``by=`` / ``resolved_by=`` from the authenticated :class:`eventlex.api.auth.CurrentUser`, not from
the payload. Pydantic ignores unknown keys, so a client that still sends one is harmlessly
overridden rather than rejected.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel


class OntologyAssetUpdate(BaseModel):
    sensitivity: str | None = None
    identity_realm: str | None = None  # explicit null clears (when the key is sent)
    registry_status: str | None = None  # 'registered' | 'disabled'
    profile_priority: int | None = None  # explicit null clears (when the key is sent)
    notes: str | None = None  # analyst source notes; "" / null clears (when sent)


class OntologyBindingCreate(BaseModel):
    kind: str  # 'event' | 'field'
    rationale: str
    discriminator_field: str | None = None
    discriminator_value: str | None = None
    class_key: str | None = None
    canonical_field: str | None = None
    source_path: str | None = None
    value_format: str | None = None
    caveat: str | None = None  # field only: how the value must (not) be read


class OntologyBindingRetire(BaseModel):
    reason: str | None = None


class OntologyBindingEdit(BaseModel):
    value_format: str | None = None  # null clears when the key is sent
    class_key: str | None = None
    confidence: float | None = None


class OntologyIdentityLinkCreate(BaseModel):
    from_asset_id: str
    from_canonical_field: str
    to_asset_id: str
    to_canonical_field: str
    rationale: str
    confidence: float | None = None


class DiscoveryRunRequest(BaseModel):
    kind: str | None = None  # census | profile | profile_asset | reverify | feedback | knowledge_import
    asset_id: str | None = None
    extra: dict[str, Any] | None = None

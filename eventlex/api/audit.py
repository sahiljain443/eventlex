"""Append-only audit sink for human actions through the API.

Every mutating route calls :func:`audit` after its write succeeds, writing one row to
``ontology.audit_log`` (migration 0006: actor, actor_role, action, resource_type, resource_id,
outcome, before, after, source_ip, user_agent, request_id) and one structured log line. Reads are
not audited.

The DB insert runs outside the mutation's own transaction — by the time we get here the mutation
has already committed — so an audit-write failure must never fail or appear to undo a successful
request: failures are logged at WARNING and swallowed (fail-open). The log line is emitted first so
even a DB-side failure leaves an off-box record.
"""

from __future__ import annotations

import json
import os
from typing import Any

from fastapi import Request

from eventlex import db
from eventlex.api.auth import CurrentUser
from eventlex.logging import get_logger

log = get_logger(__name__)


def _client_ip(request: Request | None) -> str | None:
    """The direct peer address, unless ``EVENTLEX_TRUST_PROXY=true`` and the request carries
    ``X-Forwarded-For`` — in which case its first hop (the original client) is used instead. Never
    trust X-Forwarded-For behind an untrusted proxy: any client can set that header itself."""
    if request is None:
        return None
    if os.environ.get("EVENTLEX_TRUST_PROXY", "").strip().lower() == "true":
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            first_hop = forwarded.split(",")[0].strip()
            if first_hop:
                return first_hop
    client = request.client
    return client.host if client else None


async def audit(
    user: CurrentUser,
    action: str,
    resource_type: str,
    resource_id: str | None,
    *,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
    request: Request | None = None,
    outcome: str = "success",
) -> None:
    source_ip = _client_ip(request)
    user_agent = request.headers.get("user-agent") if request is not None else None
    request_id = request.headers.get("x-request-id") if request is not None else None

    log.info(
        "audit",
        extra={
            "action": action,
            "actor": user.email,
            "actor_role": user.role,
            "resource_type": resource_type,
            "resource_id": resource_id,
            "outcome": outcome,
            "before": before,
            "after": after,
            "source_ip": source_ip,
            "request_id": request_id,
        },
    )
    try:
        await db.execute(
            """
            INSERT INTO ontology.audit_log
                (actor, actor_role, action, resource_type, resource_id, outcome,
                 before, after, source_ip, user_agent, request_id)
            VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, $8::jsonb, $9, $10, $11)
            """,
            user.email,
            user.role,
            action,
            resource_type,
            resource_id,
            outcome,
            json.dumps(before) if before is not None else None,
            json.dumps(after) if after is not None else None,
            source_ip,
            user_agent,
            request_id,
        )
    except Exception as e:  # noqa: BLE001 — never fail the request over the audit row
        log.warning(
            "audit_log insert failed",
            extra={"action": action, "error": f"{type(e).__name__}: {e}"},
        )

"""Tests for eventlex.discovery.repairs — one-shot maintenance repairs.

Ported from the source pipeline's ontology-knowledge test suite:
  - retier_open_proposals re-evaluates OPEN binding proposals under the
    CURRENT policy via publisher.risk_tier (never re-implemented), reuses the
    recorded validation rather than re-probing, and keeps the provenance a
    proposal was created under.
  - reopen_hollow_approvals finds approvals that approved nothing (blocked by
    a DIFFERENT published mapping of the same fact) and reopens exactly those
    into the conflict lane.
  - _ts coerces ISO strings to datetime for asyncpg's timestamptz parameters.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from eventlex.core import AUTO_PUBLISH_CONFIDENCE_FLOOR
from eventlex.discovery import repairs

FLOOR = AUTO_PUBLISH_CONFIDENCE_FLOOR
_repo = Path(__file__).resolve().parents[1]


# ── retier_open_proposals ────────────────────────────────────────────────────


def _retier_rows(rows):
    """Drive repairs.retier_open_proposals against a stubbed DB, forced onto the
    confidence_only policy so eligibility depends only on confidence and the
    evidence gates — the point of a re-tier is exactly that a policy change
    (not new evidence) is what moves a proposal."""
    with (
        patch.object(repairs, "fetch", AsyncMock(return_value=rows)),
        patch.object(
            repairs.publisher, "_asset_published_state", AsyncMock(return_value=(set(), set(), False))
        ),
        patch.object(repairs.publisher, "AUTO_PUBLISH_POLICY", "confidence_only"),
    ):
        return asyncio.run(repairs.retier_open_proposals({"dry_run": True}))


def _prop(ptype="new_event_binding", conf=FLOOR + 0.1, passed=True, conflicts=False, run="knowledge_import"):
    payload = (
        {
            "discriminator_field": "op",
            "discriminator_value": "v",
            "class_key": "financial.bank_account_change",
            "confidence": conf,
        }
        if ptype == "new_event_binding"
        else {"canonical_field": "actor_user", "source_path": "user_guid", "confidence": conf}
    )
    return {
        "proposal_id": f"p-{ptype}-{conf}",
        "proposal_type": ptype,
        "asset_id": "splunk:demo",
        "payload": payload,
        "validation_result": {"passed": passed, "conflicts": conflicts},
        "review_lane": "mapping",
        "run_type": run,
    }


def test_retier_selects_only_what_the_current_policy_would_publish():
    out = _retier_rows(
        [
            _prop(conf=FLOOR + 0.1),  # above floor → publish
            _prop(conf=FLOOR + 0.01),  # above floor → publish
            _prop(conf=FLOOR),  # exactly the floor → stays gated
            _prop(conf=FLOOR - 0.1),  # below → stays gated
            _prop(conf=0.999, passed=False),  # unverified → stays gated
            _prop(conf=0.999, conflicts=True),  # contested → stays gated
        ]
    )
    assert out["examined"] == 6
    assert out["eligible"] == 2
    assert out["dry_run"] is True
    assert out["published"] == 0, "a dry run must not write"


def test_retier_publishes_identity_field_bindings_under_confidence_only_policy():
    """The consequential case under the looser policy: an identity/actor field
    rides on confidence like any other binding once structural gates are off."""
    out = _retier_rows([_prop(ptype="new_field_binding", conf=FLOOR + 0.1)])
    assert out["eligible"] == 1


def test_retier_never_touches_non_binding_proposal_types():
    """A policy change must not silently resolve concepts, edits or flags."""
    src = (_repo / "eventlex" / "discovery" / "repairs.py").read_text()
    body = src[src.index("async def retier_open_proposals") :]
    sql = body[body.index('"""', body.index('"""') + 3) :]
    assert "cp.proposal_type IN ('new_event_binding', 'new_field_binding')" in sql
    assert "cp.status IN" in sql, "must restrict to open proposals"
    # and the tier itself is never re-implemented here
    assert "publisher.risk_tier(" in body
    assert "AUTO_PUBLISH_CONFIDENCE_FLOOR" not in body, "one definition of the policy only"
    assert repairs.retier_open_proposals is not None


def test_retier_reuses_recorded_validation_rather_than_re_probing():
    """A policy change is not new evidence: a proposal whose probe was
    inconclusive must stay gated, not get promoted by a looser policy."""
    out = _retier_rows([_prop(conf=0.999, passed=False)])
    assert out["eligible"] == 0


def test_retier_keeps_the_provenance_the_proposal_was_created_under():
    src = (_repo / "eventlex" / "discovery" / "repairs.py").read_text()
    body = src[src.index("async def retier_open_proposals") :]
    assert 'KNOWLEDGE_PROVENANCE if r["run_type"] == "knowledge_import"' in body
    assert '"discovery_llm"' in body, "a model guess must not be relabelled as cited"


class _Ctx:
    def __init__(self, value=None):
        self._value = value

    async def __aenter__(self):
        return self._value

    async def __aexit__(self, *a):
        return False


class _RetierConn:
    """Scripted connection for the write path: one release insert, one binding
    publish, one UPDATE of the proposal row."""

    def __init__(self, *, release_id=501, binding_id="b-1"):
        self.release_id = release_id
        self.binding_id = binding_id
        self.executed: list[tuple[str, tuple]] = []

    async def fetchval(self, query, *args):
        if "INSERT INTO ontology.releases" in query:
            return self.release_id
        if "INSERT INTO ontology.event_bindings" in query:
            return self.binding_id
        return None

    async def execute(self, query, *args):
        self.executed.append((query, args))
        return "UPDATE 1"

    def transaction(self):
        return _Ctx()


class _RetierPool:
    def __init__(self, conn):
        self._conn = conn

    def acquire(self):
        return _Ctx(self._conn)


def test_retier_publishes_for_real_when_not_a_dry_run():
    rows = [_prop(conf=FLOOR + 0.1)]
    conn = _RetierConn()
    with (
        patch.object(repairs, "fetch", AsyncMock(return_value=rows)),
        patch.object(
            repairs.publisher, "_asset_published_state", AsyncMock(return_value=(set(), set(), False))
        ),
        patch.object(repairs.publisher, "AUTO_PUBLISH_POLICY", "confidence_only"),
        patch.object(repairs, "get_pool", AsyncMock(return_value=_RetierPool(conn))),
    ):
        out = asyncio.run(repairs.retier_open_proposals({"dry_run": False}))
    assert out["published"] == 1
    assert out["release_id"] == 501
    update = next((q, a) for q, a in conn.executed if "SET status = 'auto_published'" in q)
    assert update[1][0] == rows[0]["proposal_id"] and update[1][2] == "b-1"


# ── reopen_hollow_approvals ───────────────────────────────────────────────────


def _hollow(pid, ptype, payload, lane="conflict"):
    return {
        "proposal_id": pid,
        "proposal_type": ptype,
        "asset_id": "splunk:okta",
        "payload": payload,
        "review_lane": lane,
        "resolved_at": "2026-01-10T22:12:40Z",
        "resolved_by": "analyst@example.com",
    }


def _run_reopen(rows, existing, **event):
    executed: list[tuple[str, tuple]] = []

    async def fake_execute(q, *a):
        executed.append((q, a))

    with (
        patch.object(repairs, "fetch", AsyncMock(return_value=rows)),
        patch.object(repairs, "fetchrow", AsyncMock(side_effect=existing)),
        patch.object(repairs, "execute", side_effect=fake_execute),
    ):
        out = asyncio.run(
            repairs.reopen_hollow_approvals({"resolved_since": "2026-01-01T00:00:00Z", **event})
        )
    return out, executed


_ROWS = [
    _hollow(
        "p-conflict",
        "new_event_binding",
        {
            "discriminator_field": "eventType",
            "discriminator_value": "app.oauth2.as.authorize",
            "class_key": "authentication.authorize_request",
        },
    ),
    _hollow(
        "p-landed",
        "new_field_binding",
        {"canonical_field": "target", "source_path": "target[].displayName"},
        lane="mapping",
    ),
    _hollow(
        "p-orphan",
        "new_field_binding",
        {"canonical_field": "actor_email", "source_path": "data.details.body.email"},
    ),
]
_EXISTING = [
    {"binding_id": "b-1", "mapping": "authentication.token_grant"},  # differs → hollow
    {"binding_id": "b-2", "mapping": "target[].displayName"},  # same → it landed
    None,  # nothing published → unknown
]


def test_reopen_dry_run_classifies_and_writes_nothing():
    out, executed = _run_reopen(_ROWS, _EXISTING)
    assert out["dry_run"] is True and out["examined"] == 3
    assert [r["proposal_id"] for r in out["reopened"]] == ["p-conflict"]
    assert out["reopened"][0]["published"] == "authentication.token_grant"
    assert out["reopened"][0]["proposed"] == "authentication.authorize_request"
    assert {r["proposal_id"]: r["left_because"] for r in out["left"]} == {
        "p-landed": "published as proposed",
        "p-orphan": "no published mapping of this fact",
    }
    assert executed == []


def test_reopen_for_real_reopens_only_the_hollow_row_into_the_conflict_lane():
    out, executed = _run_reopen(_ROWS, _EXISTING, dry_run=False)
    assert [r["proposal_id"] for r in out["reopened"]] == ["p-conflict"]
    assert len(executed) == 1
    q, args = executed[0]
    assert "status = 'pending_review'" in q and "review_lane = 'conflict'" in q
    assert "'hollow_approval'" in q and "WHERE proposal_id = $1 AND status = 'approved'" in q
    assert args[0] == "p-conflict" and args[3] == "b-1"


def test_reopen_selection_is_narrow():
    src = (_repo / "eventlex" / "discovery" / "repairs.py").read_text()
    body = src[src.index("async def reopen_hollow_approvals") :]
    sql = body[body.index('"""', body.index('"""') + 3) :]
    assert "status = 'approved' AND target_id IS NULL" in sql
    assert "proposal_type IN ('new_event_binding', 'new_field_binding')" in sql
    assert "resolved_at >= $1::timestamptz" in sql


def test_reopen_requires_a_window():
    with pytest.raises(ValueError):
        asyncio.run(repairs.reopen_hollow_approvals({}))


# ── _ts coercion ──────────────────────────────────────────────────────────────


def test_repair_actions_coerce_iso_timestamps_for_asyncpg():
    assert repairs._ts(None) is None
    z = repairs._ts("2026-01-10T00:00:00Z")
    assert isinstance(z, datetime) and z.tzinfo is not None
    assert z == datetime(2026, 1, 10, tzinfo=UTC)
    naive = repairs._ts("2026-01-10T00:00:00")
    assert naive.tzinfo is not None, "naive input is read as UTC, not dropped"
    with patch.object(repairs, "fetch", AsyncMock(return_value=[])) as m_fetch:
        asyncio.run(repairs.reopen_hollow_approvals({"resolved_since": "2026-01-10T00:00:00Z"}))
    assert isinstance(m_fetch.await_args.args[1], datetime)
    with patch.object(repairs, "fetch", AsyncMock(return_value=[])) as m_fetch:
        asyncio.run(repairs.inspect_proposals({"resolved_since": "2026-01-10T00:00:00Z"}))
    assert isinstance(m_fetch.await_args.args[2], datetime)


# ── backfill_auto_published_targets ──────────────────────────────────────────


def test_backfill_relinks_auto_published_rows_by_natural_key():
    rows = [
        {
            "proposal_id": "p1",
            "proposal_type": "new_event_binding",
            "asset_id": "splunk:idp",
            "payload": {"discriminator_field": "eventType", "discriminator_value": "v"},
        },
        {
            "proposal_id": "p2",
            "proposal_type": "new_field_binding",
            "asset_id": "splunk:idp",
            "payload": {"canonical_field": "actor_user"},
        },
    ]
    executed = []

    async def fake_execute(q, *a):
        executed.append((q, a))

    with (
        patch.object(repairs, "fetch", AsyncMock(return_value=rows)),
        patch.object(repairs, "fetchval", AsyncMock(side_effect=["b-event", None])),
        patch.object(repairs, "execute", side_effect=fake_execute),
    ):
        out = asyncio.run(repairs.backfill_auto_published_targets({}))
    assert out == {"examined": 2, "linked": 1, "unmatched": 1}
    assert executed == [
        (
            "UPDATE ontology.change_proposals SET target_table = $2, target_id = $3 WHERE proposal_id = $1",
            ("p1", "event_bindings", "b-event"),
        )
    ]

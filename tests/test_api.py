"""Tests for the eventlex REST API (eventlex.api.*).

Covers job health, /ontology/status, /ontology/graph, verdict 409 semantics, the RBAC floor on
every route, the auth-mode contract (apikey and none's loopback-only refusal), the open /health
probe, UUID path validation, error sanitisation, and the on-demand discovery job registry.

``eventlex.db`` functions are monkeypatched directly (see tests/test_lifecycle.py's FakeConn/pool
pattern for the lower-level primitives this API sits on top of) — nothing here touches a real
database.
"""

from __future__ import annotations

import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from eventlex import db
from eventlex.api import routes_proposals
from eventlex.api.app import create_app

ADMIN_KEY, ANALYST_KEY, VIEWER_KEY = "admin-key", "analyst-key", "viewer-key"
API_KEYS = (
    f"{ADMIN_KEY}:admin:admin@example.com,"
    f"{ANALYST_KEY}:analyst:analyst@example.com,"
    f"{VIEWER_KEY}:viewer:viewer@example.com"
)


def _bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("EVENTLEX_AUTH_MODE", "apikey")
    monkeypatch.setenv("EVENTLEX_API_KEYS", API_KEYS)
    return TestClient(create_app(), raise_server_exceptions=False)


# ────────────── ontology automation status ───────────────────────────────────


def test_ontology_job_health_states():
    now = datetime(2026, 9, 4, 12, 0, tzinfo=UTC)
    latest = {
        "census": {
            "status": "complete",
            "started_at": now - timedelta(days=3),
            "finished_at": now - timedelta(days=3),
            "assets_touched": 276,
            "proposals_created": 0,
            "error": None,
            "triggered_by": "scheduled",
        },
        "profile": {
            "status": "complete",
            "started_at": now - timedelta(hours=40),
            "finished_at": now - timedelta(hours=40),
            "assets_touched": 1,
            "proposals_created": 9,
            "error": None,
            "triggered_by": "scheduled",
        },
        "reverify": {
            "status": "running",
            "started_at": now - timedelta(hours=1),
            "finished_at": None,
            "assets_touched": 0,
            "proposals_created": 0,
            "error": None,
            "triggered_by": "scheduled",
        },
    }
    rows = {r["run_type"]: r for r in routes_proposals.ontology_job_health(latest, now)}
    assert rows["census"]["state"] == "ok"  # weekly job, 3 days old
    assert rows["profile"]["state"] == "overdue"  # nightly job, 40h old
    assert rows["reverify"]["state"] == "running"
    assert rows["feedback"]["state"] == "never"
    # a 'running' row older than 6h is a crash, not a run
    latest["reverify"]["started_at"] = now - timedelta(hours=9)
    assert {r["run_type"]: r for r in routes_proposals.ontology_job_health(latest, now)}["reverify"][
        "state"
    ] == "failed"
    assert all(r["schedule"] and r["label"] for r in rows.values())


def test_ontology_status_endpoint_shapes_rows(client):
    now = datetime.now(UTC)
    fake_rows = [
        {
            "run_type": "census",
            "status": "complete",
            "started_at": now,
            "finished_at": now,
            "assets_touched": 276,
            "proposals_created": 0,
            "error": None,
            "triggered_by": "scheduled",
        }
    ]
    with patch.object(db, "fetch", AsyncMock(return_value=fake_rows)):
        resp = client.get("/ontology/status", headers=_bearer(VIEWER_KEY))
    assert resp.status_code == 200
    jobs = {j["run_type"]: j for j in resp.json()["jobs"]}
    assert jobs["census"]["state"] == "ok" and jobs["census"]["assets_touched"] == 276
    assert jobs["profile"]["state"] == "never"


# ────────────── ontology landing-page graph ──────────────────────────────────


def test_ontology_graph_endpoint_published_only_one_payload(client):
    captured: list[str] = []

    async def fake_fetch(sql, *args):
        captured.append(sql)
        if "FROM ontology.telemetry_assets a" in sql and "open_proposals" in sql:
            assert args and "pending_review" in args[0]
            return [
                {
                    "asset_id": "splunk:auth0",
                    "source": "splunk",
                    "scope": "auth0",
                    "registry_status": "registered",
                    "identity_realm": "external",
                    "sensitivity": "high",
                    "selector": "index=auth0",
                    "profile_priority": 1,
                    "open_proposals": 2,
                }
            ]
        if "FROM ontology.event_classes" in sql:
            return [
                {
                    "class_key": "authentication.credential_leak",
                    "category": "authentication",
                    "risk_tier": "high",
                    "description": "leaked credential",
                    "seeded": False,
                    "external_refs": json.dumps({"crosswalks": {"vendor_x": "credential_leak"}}),
                }
            ]
        if "FROM ontology.event_bindings b" in sql:
            return [
                {
                    "asset_id": "splunk:auth0",
                    "class_key": "authentication.credential_leak",
                    "discriminator_field": "data.type",
                    "discriminator_value": "pwd_leak",
                    "confidence": 0.9,
                    "provenance": "imported_knowledge",
                    "caveat": None,
                }
            ]
        if "FROM ontology.field_bindings b" in sql:
            return [
                {
                    "asset_id": "splunk:auth0",
                    "class_key": None,
                    "canonical_field": "src_ip",
                    "source_path": "data.ip",
                    "value_format": "ip_address",
                    "coverage_ratio": 0.99,
                    "confidence": 0.95,
                    "provenance": "imported_knowledge",
                    "caveat": "lb address",
                }
            ]
        if "FROM ontology.identity_key_bindings" in sql:
            return [
                {
                    "link_id": uuid.UUID(int=7),
                    "from_asset_id": "splunk:hr_export",
                    "from_canonical_field": "actor_user",
                    "to_asset_id": "splunk:auth0",
                    "to_canonical_field": "actor_user",
                    "provenance": "analyst_confirmed",
                    "confidence": 0.95,
                }
            ]
        if "knowledge_gaps" in sql:
            return [
                {"asset_id": "splunk:hr_export", "concept": "data_access.pii_view", "reason": "athena only"}
            ]
        raise AssertionError(f"unexpected query: {sql[:80]}")

    with (
        patch.object(db, "fetch", side_effect=fake_fetch),
        patch.object(db, "fetchval", AsyncMock(return_value=463)),
    ):
        resp = client.get("/ontology/graph", headers=_bearer(VIEWER_KEY))

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["release_id"] == 463
    assert body["assets"][0]["open_proposals"] == 2
    assert body["assets"][0]["selector"] == "index=auth0"
    assert "required_prefix" not in body["assets"][0]
    assert body["event_bindings"][0]["discriminator_value"] == "pwd_leak"
    assert body["field_bindings"][0]["caveat"] == "lb address"
    assert body["identity_links"][0]["link_id"] == str(uuid.UUID(int=7))
    assert body["gaps"][0]["concept"] == "data_access.pii_view"
    assert "actor_user" in body["canonical_fields"]
    assert "actor_user" in body["identity_fields"]
    assert body["classes"][0]["crosswalks"] == {"vendor_x": "credential_leak"}

    # published-only everywhere, and discovered-only assets excluded unless published on
    binding_sql = [
        q for q in captured if "FROM ontology.event_bindings b" in q or "FROM ontology.field_bindings b" in q
    ]
    assert binding_sql and all("status = 'published'" in q for q in binding_sql)
    asset_sql = next(q for q in captured if "open_proposals" in q)
    assert "registry_status <> 'discovered'" in asset_sql


# ────────────── ontology verdicts: outcomes that are not a plain apply ───────


def _verdict_result(**over):
    base = {"verdict": "approve", "applied": [], "closed": [], "skipped": [], "release_id": None}
    base.update(over)
    return base


def test_ontology_approve_blocked_by_published_conflict_is_409_with_the_sentence(client):
    """A different published mapping of the same fact blocks the approve. The analyst gets the
    shared layer's sentence (what stands in the way and what to do), not 'not applied: <key>'.
    Nothing is audited: nothing changed."""
    msg = (
        'Already mapped: splunk:auth0 data.type="f" is published as a; this proposal says b. '
        "Retire the published mapping on the asset page first, then approve."
    )
    res = _verdict_result(
        skipped=[
            {
                "proposal_id": "p1",
                "type": "new_event_binding",
                "reason": "conflicts_with_published",
                "message": msg,
            }
        ]
    )
    with (
        patch.object(routes_proposals, "resolve_proposals", AsyncMock(return_value=res)),
        patch.object(routes_proposals, "audit", new_callable=AsyncMock) as m_audit,
    ):
        resp = client.post(f"/ontology/proposals/{uuid.uuid4()}/approve", headers=_bearer(ANALYST_KEY))
    assert resp.status_code == 409
    assert resp.json()["detail"] == msg
    m_audit.assert_not_awaited()


def test_ontology_approve_that_closes_a_moot_proposal_is_200_and_audited(client):
    """The binding was already retired: the proposal closes (superseded) and the caller gets 200
    with the closed entry — it is a state change, so it is audited."""
    res = _verdict_result(
        closed=[
            {
                "proposal_id": "p1",
                "type": "new_event_binding",
                "reason": "target_retired",
                "target_status": "deprecated",
                "message": "closed (superseded) without changes.",
            }
        ]
    )
    with (
        patch.object(routes_proposals, "resolve_proposals", AsyncMock(return_value=res)),
        patch.object(routes_proposals, "audit", new_callable=AsyncMock) as m_audit,
    ):
        resp = client.post(f"/ontology/proposals/{uuid.uuid4()}/approve", headers=_bearer(ANALYST_KEY))
    assert resp.status_code == 200
    assert resp.json()["closed"][0]["reason"] == "target_retired"
    m_audit.assert_awaited_once()


def test_ontology_verdict_misuse_still_maps_to_its_fixed_sentence(client):
    res = _verdict_result(skipped=[{"proposal_id": "p1", "reason": "use keep/retire"}])
    with (
        patch.object(routes_proposals, "resolve_proposals", AsyncMock(return_value=res)),
        patch.object(routes_proposals, "audit", new_callable=AsyncMock),
    ):
        resp = client.post(f"/ontology/proposals/{uuid.uuid4()}/approve", headers=_bearer(ANALYST_KEY))
    assert resp.status_code == 409
    assert "keep or retire" in resp.json()["detail"]


# ────────────── RBAC floor: every route requires at least viewer ─────────────


def test_unauthenticated_read_is_401(client):
    resp = client.get("/ontology/assets")
    assert resp.status_code == 401


def test_invalid_api_key_is_401(client):
    resp = client.get("/ontology/assets", headers=_bearer("not-a-real-key"))
    assert resp.status_code == 401


def test_viewer_posting_a_verdict_is_403(client):
    resp = client.post(f"/ontology/proposals/{uuid.uuid4()}/approve", headers=_bearer(VIEWER_KEY))
    assert resp.status_code == 403


def test_health_is_open_even_without_a_key(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


# ────────────── auth mode 'none' loopback-only refusal ───────────────────────


def test_none_mode_refuses_to_start_on_a_non_loopback_bind(monkeypatch):
    monkeypatch.setenv("EVENTLEX_AUTH_MODE", "none")
    monkeypatch.setenv("EVENTLEX_API_BIND", "0.0.0.0")  # noqa: S104 — the exact value under test
    with pytest.raises(RuntimeError, match="loopback"):
        create_app()


def test_none_mode_starts_on_the_default_loopback_bind(monkeypatch):
    monkeypatch.setenv("EVENTLEX_AUTH_MODE", "none")
    monkeypatch.delenv("EVENTLEX_API_BIND", raising=False)
    app = create_app()
    with patch.object(db, "fetch", AsyncMock(return_value=[])):
        resp = TestClient(app, raise_server_exceptions=False).get("/ontology/assets")
    assert resp.status_code == 200  # no Authorization header needed; every request is local-admin


# ────────────── on-demand discovery job registry ─────────────────────────────


def test_discovery_run_returns_202_and_the_job_is_recorded(client):
    import eventlex.discovery.runner as runner_mod

    fake_result = {"assets_touched": 3}
    with patch.object(runner_mod, "run_action", AsyncMock(return_value=fake_result)):
        resp = client.post("/ontology/discovery/run", json={"kind": "census"}, headers=_bearer(ADMIN_KEY))
        assert resp.status_code == 202
        body = resp.json()
        assert body["action"] == "census"
        assert body["status"] == "running"
        job_id = body["job_id"]

        poll = client.get(f"/ontology/discovery/jobs/{job_id}", headers=_bearer(VIEWER_KEY))
        for _ in range(50):
            if poll.json().get("status") != "running":
                break
            time.sleep(0.02)
            poll = client.get(f"/ontology/discovery/jobs/{job_id}", headers=_bearer(VIEWER_KEY))

    assert poll.status_code == 200
    assert poll.json()["status"] == "complete"
    assert poll.json()["result"] == fake_result


def test_discovery_run_rejects_an_unknown_kind(client):
    resp = client.post(
        "/ontology/discovery/run", json={"kind": "not_a_real_action"}, headers=_bearer(ADMIN_KEY)
    )
    assert resp.status_code == 400


def test_discovery_job_status_404s_for_an_unknown_job(client):
    resp = client.get(f"/ontology/discovery/jobs/{uuid.uuid4()}", headers=_bearer(VIEWER_KEY))
    assert resp.status_code == 404


# ────────────── API hardening: invalid UUIDs and sanitised 500s ──────────────


def test_retire_and_edit_binding_reject_invalid_uuid_with_422(client):
    r1 = client.post("/ontology/bindings/event_bindings/not-a-uuid/retire", headers=_bearer(ADMIN_KEY))
    assert r1.status_code == 422
    r2 = client.patch(
        "/ontology/bindings/field_bindings/not-a-uuid",
        json={"confidence": 0.9},
        headers=_bearer(ADMIN_KEY),
    )
    assert r2.status_code == 422


def test_unhandled_server_error_does_not_leak_exception_details(client):
    with patch.object(db, "fetch", AsyncMock(side_effect=RuntimeError("secret-db-dsn"))):
        resp = client.get("/ontology/assets", headers=_bearer(VIEWER_KEY))
    assert resp.status_code == 500
    assert resp.json() == {"detail": "internal server error"}
    assert "secret-db-dsn" not in resp.text

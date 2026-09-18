"""Tests for eventlex.core.lifecycle — the trusted-state primitives shared by the analyst verdict
API and the discovery publisher.

Contract under test:
  - keep / retire are the ONLY verdicts for drift / outcome flags; approve / reject on a flag is
    refused (the trust-inversion guard), and keep / retire on anything else is refused.
  - keep records the judgment and resets the drift streak WITHOUT touching confidence or
    provenance and WITHOUT minting a release.
  - retire deprecates the binding and does mint a release.
  - analyst releases are per review session (reused within the window).
  - value_format is normalized onto the fixed vocabulary, raw kept in evidence.
  - a verdict whose binding write matches no row never stamps the proposal with the verdict's own
    status: it closes under an honest status, stays open when a different published mapping
    blocks it, or confirms an existing duplicate instead.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, patch

import pytest

from eventlex.core import (
    CONFLICTS_WITH_PUBLISHED,
    ReleaseHandle,
    add_identity_link,
    add_manual_binding,
    edit_binding,
    publish_field_binding,
    resolve_proposals,
    retire_binding,
    revoke_identity_link,
)


class _Ctx:
    def __init__(self, value=None):
        self._value = value

    async def __aenter__(self):
        return self._value

    async def __aexit__(self, *args):
        return False


class FakeConn:
    """Scripted asyncpg connection: proposals by id, records every statement."""

    def __init__(self, proposals: dict[str, dict], existing_session_release=None):
        self.proposals = proposals
        self.existing_session_release = existing_session_release
        self.fetchvals: list[tuple[str, tuple]] = []
        self.executed: list[tuple[str, tuple]] = []

    async def fetchrow(self, query, *args):
        p = self.proposals.get(args[0])
        if p is None or p["status"] not in list(args[1]):
            return None
        return p

    async def fetchval(self, query, *args):
        self.fetchvals.append((query, args))
        if "SELECT release_id FROM ontology.releases" in query:
            return self.existing_session_release
        if "INSERT INTO ontology.releases" in query:
            return 501
        if "RETURNING 1" in query or "RETURNING binding_id" in query:
            return 1
        return None

    async def execute(self, query, *args):
        self.executed.append((query, args))
        return "UPDATE 1"

    def transaction(self):
        return _Ctx()


class FakePool:
    def __init__(self, conn):
        self._conn = conn

    def acquire(self):
        return _Ctx(self._conn)


def _proposal(ptype, status="pending_review", target=True, payload=None):
    return {
        "proposal_id": "p1",
        "proposal_type": ptype,
        "status": status,
        "asset_id": "splunk:idp",
        "target_table": "field_bindings" if target else None,
        "target_id": "b-1" if target else None,
        "payload": json.dumps(
            payload
            or {
                "canonical_field": "geo_country",
                "source_path": "data.geo",
                "measured_coverage": 0.1,
                "expected_coverage": 0.9,
                "weekday": "Sat",
            }
        ),
    }


def _run(conn, verdict):
    with patch("eventlex.db.get_pool", AsyncMock(return_value=FakePool(conn))):
        return asyncio.run(resolve_proposals(["p1"], verdict, "analyst@example.com"))


# ── verdict routing ──────────────────────────────────────────────────────────


def test_approve_on_drift_flag_is_refused():
    conn = FakeConn({"p1": _proposal("reverify_drift")})
    out = _run(conn, "approve")
    assert out["applied"] == []
    assert out["skipped"] == [{"proposal_id": "p1", "reason": "use keep/retire"}]
    # Nothing touched: no binding update, no proposal status change, no release.
    assert not any("confidence = GREATEST" in q for q, _ in conn.fetchvals)
    assert not any("SET status" in q for q, _ in conn.executed)
    assert not any("INSERT INTO ontology.releases" in q for q, _ in conn.fetchvals)


def test_reject_on_outcome_flag_is_refused():
    conn = FakeConn({"p1": _proposal("outcome_low")})
    out = _run(conn, "reject")
    assert out["skipped"][0]["reason"] == "use keep/retire"
    assert not any("status = 'deprecated'" in q for q, _ in conn.fetchvals)


def test_keep_on_mapping_proposal_is_refused():
    conn = FakeConn({"p1": _proposal("new_event_binding", target=False)})
    out = _run(conn, "keep")
    assert out["skipped"] == [{"proposal_id": "p1", "reason": "not a flag"}]


def test_keep_resets_streak_without_raising_trust():
    conn = FakeConn({"p1": _proposal("reverify_drift")})
    out = _run(conn, "keep")
    assert out["applied"] == [{"proposal_id": "p1", "type": "reverify_drift"}]
    keep_updates = [q for q, _ in conn.fetchvals if "drift_streak = 0" in q]
    assert keep_updates, "keep must reset the drift streak"
    assert all("confidence" not in q and "provenance" not in q for q in keep_updates)
    assert any("'reviews'" in q for q in keep_updates), "keep records the judgment in evidence"
    # Proposal closes as 'kept'; no release is minted for a keep.
    status_updates = [args for q, args in conn.executed if "SET status = $2" in q]
    assert status_updates and status_updates[0][1] == "kept"
    assert out["release_id"] is None
    assert not any("INSERT INTO ontology.releases" in q for q, _ in conn.fetchvals)
    # Consumer pins that were built on this binding get the best-effort drift-mark clear.
    assert any("ontology.consumer_pins" in q and "drift_detected_at = NULL" in q for q, _ in conn.executed)


def test_retire_deprecates_and_mints_release():
    conn = FakeConn({"p1": _proposal("reverify_drift")})
    out = _run(conn, "retire")
    assert out["applied"] == [{"proposal_id": "p1", "type": "reverify_drift"}]
    assert any("status = 'deprecated'" in q for q, _ in conn.fetchvals)
    status_updates = [args for q, args in conn.executed if "SET status = $2" in q]
    assert status_updates[0][1] == "retired"
    assert out["release_id"] == 501


def test_approve_confirms_ordinary_update_proposal():
    conn = FakeConn({"p1": _proposal("update_event_binding")})
    out = _run(conn, "approve")
    assert out["applied"]
    assert any("confidence = GREATEST" in q for q, _ in conn.fetchvals)


def test_invalid_verdict_rejected():
    with pytest.raises(ValueError):
        asyncio.run(resolve_proposals(["p1"], "bless", "x"))


# ── release-per-session ──────────────────────────────────────────────────────


def test_session_release_is_reused_within_window():
    conn = FakeConn({"p1": _proposal("reverify_drift")}, existing_session_release=77)
    out = _run(conn, "retire")
    assert out["release_id"] == 77
    assert not any("INSERT INTO ontology.releases" in q for q, _ in conn.fetchvals)


def test_non_session_release_handle_always_inserts():
    conn = FakeConn({}, existing_session_release=77)
    handle = ReleaseHandle(conn, "discovery auto-publish: x", "system:ontology_discovery")
    rid = asyncio.run(handle.get())
    assert rid == 501
    assert not any("SELECT release_id FROM ontology.releases" in q for q, _ in conn.fetchvals)
    # Second call reuses the same id without another insert.
    assert asyncio.run(handle.get()) == 501
    assert sum(1 for q, _ in conn.fetchvals if "INSERT INTO ontology.releases" in q) == 1


# ── value_format normalization on publish ────────────────────────────────────


def test_publish_field_binding_normalizes_format_and_keeps_raw():
    conn = FakeConn({})
    release = ReleaseHandle(conn, "t", "sys")
    asyncio.run(
        publish_field_binding(
            conn,
            release,
            asset_id="datadog:idp",
            class_key=None,
            canonical_field="geo_country",
            source_path="a.b",
            value_format="iso-3166-alpha2",
            observed_type="string",
            coverage_ratio=0.4,
            confidence=0.9,
            provenance="discovery_llm",
            evidence={"origin": "t"},
            proposed_by="sys",
        )
    )
    insert = next(a for q, a in conn.fetchvals if "INSERT INTO ontology.field_bindings" in q)
    assert insert[4] == "iso3166_alpha2"  # normalized value_format
    assert json.loads(insert[9])["value_format_raw"] == "iso-3166-alpha2"
    # baseline_coverage is written from coverage_ratio at publish ($7 used twice).
    q = next(q for q, _ in conn.fetchvals if "INSERT INTO ontology.field_bindings" in q)
    assert "baseline_coverage" in q and "$7, $7" in q


# ── admin primitives ──────────────────────────────────────────────────────────


class _AdminConn(FakeConn):
    """FakeConn that also answers the edit_binding SELECT and records executes."""

    def __init__(self, row=None, **kw):
        super().__init__({}, **kw)
        self.row = row

    async def fetchrow(self, query, *args):
        return self.row


def test_retire_binding_deprecates_and_supersedes_open_proposals():
    conn = _AdminConn()
    release = ReleaseHandle(conn, "analyst review session (a@example.com)", "a@example.com", session=True)
    ok = asyncio.run(retire_binding(conn, release, "field_bindings", "b-1", "a@example.com", "field gone"))
    assert ok
    assert any("status = 'deprecated'" in q for q, _ in conn.fetchvals)
    sup = [q for q, _ in conn.executed if "SET status = 'superseded'" in q]
    assert sup and "auto_published" in sup[0]  # open + auto-published proposals close
    assert any("'retired'" in q for q, _ in conn.executed)  # evidence records who/why


def test_edit_binding_value_format_normalizes_and_mints_release():
    conn = _AdminConn(row={"value_format": "country_name", "class_key": None, "confidence": 0.9})
    release = ReleaseHandle(conn, "s", "a@example.com", session=True)
    out = asyncio.run(
        edit_binding(conn, release, "field_bindings", "b-1", "a@example.com", value_format="iso-3166-alpha2")
    )
    assert out["changed"] == [{"field": "value_format", "from": "country_name", "to": "iso3166_alpha2"}]
    upd = [q for q, _ in conn.executed if q.startswith("UPDATE ontology.field_bindings SET")]
    assert upd and "published_in_release" in upd[0] and "'edits'" in upd[0]
    assert release.release_id == 501  # a format change is a release


def test_edit_binding_confidence_only_does_not_mint_release():
    conn = _AdminConn(row={"value_format": None, "class_key": "x.y", "confidence": 0.7})
    release = ReleaseHandle(conn, "s", "a@example.com", session=True)
    out = asyncio.run(edit_binding(conn, release, "event_bindings", "b-1", "a@example.com", confidence=0.6))
    assert out["changed"][0]["field"] == "confidence"
    assert release.release_id is None
    assert not any("INSERT INTO ontology.releases" in q for q, _ in conn.fetchvals)


def test_edit_binding_rejects_unknown_format_and_missing_row():
    conn = _AdminConn(row={"value_format": None, "class_key": None, "confidence": None})
    release = ReleaseHandle(conn, "s", "a@example.com")
    with pytest.raises(ValueError, match="unknown value_format"):
        asyncio.run(
            edit_binding(conn, release, "field_bindings", "b-1", "a@example.com", value_format="weird")
        )
    assert (
        asyncio.run(
            edit_binding(
                _AdminConn(row=None), release, "field_bindings", "b-1", "a@example.com", confidence=0.5
            )
        )
        is None
    )


def test_add_manual_binding_publishes_with_analyst_trust():
    conn = _AdminConn()
    release = ReleaseHandle(conn, "s", "a@example.com")
    bid = asyncio.run(
        add_manual_binding(
            conn,
            release,
            asset_id="splunk:idp",
            kind="field",
            by="a@example.com",
            rationale="verified live",
            canonical_field="geo_country",
            source_path="data.location_info.country_code",
            value_format="iso3166_alpha2",
        )
    )
    assert bid == "1"
    ins = next(a for q, a in conn.fetchvals if "INSERT INTO ontology.field_bindings" in q)
    assert ins[8] == "analyst" and ins[7] == 0.95  # provenance, confidence
    assert json.loads(ins[9])["origin"] == "manual"
    with pytest.raises(ValueError, match="canonical_field"):
        asyncio.run(
            add_manual_binding(
                conn,
                release,
                asset_id="a",
                kind="field",
                by="x",
                rationale="r",
                canonical_field="bogus",
                source_path="p",
            )
        )
    with pytest.raises(ValueError, match="needs discriminator_field"):
        asyncio.run(add_manual_binding(conn, release, asset_id="a", kind="event", by="x", rationale="r"))


# ── analyst knowledge: binding caveats + cross-asset identity joins ──────────


class _LinkConn(_AdminConn):
    async def fetchval(self, query, *args):
        self.fetchvals.append((query, args))
        if "RETURNING link_id" in query:
            return "7d0c1f2e-89ab-4cde-8f01-2a3b4c5d6e7f"
        return await super().fetchval(query, *args)


def test_add_manual_binding_records_caveat_in_evidence():
    conn = _AdminConn()
    release = ReleaseHandle(conn, "s", "a@example.com")
    asyncio.run(
        add_manual_binding(
            conn,
            release,
            asset_id="splunk:hr_portal",
            kind="field",
            by="a@example.com",
            rationale="verified",
            canonical_field="src_ip",
            source_path="c_ip",
            value_format="ip_address",
            caveat="  load-balancer address, not the client  ",
        )
    )
    ins = next(a for q, a in conn.fetchvals if "INSERT INTO ontology.field_bindings" in q)
    ev = json.loads(ins[9])
    assert ev["caveat"] == "load-balancer address, not the client" and ev["rationale"] == "verified"
    # No caveat → no key (a binding without one is read at face value).
    conn2 = _AdminConn()
    asyncio.run(
        add_manual_binding(
            conn2,
            ReleaseHandle(conn2, "s", "a@example.com"),
            asset_id="a",
            kind="field",
            by="a@example.com",
            rationale="r",
            canonical_field="actor_user",
            source_path="cs_username",
            caveat="   ",
        )
    )
    ins2 = next(a for q, a in conn2.fetchvals if "INSERT INTO ontology.field_bindings" in q)
    assert "caveat" not in json.loads(ins2[9])


def test_add_identity_link_publishes_analyst_confirmed_once():
    conn = _LinkConn()
    lid = asyncio.run(
        add_identity_link(
            conn,
            from_asset_id="splunk:hr_portal",
            from_canonical_field="actor_user",
            to_asset_id="splunk:idp",
            to_canonical_field="actor_user",
            by="a@example.com",
            rationale="email join",
        )
    )
    assert lid == "7d0c1f2e-89ab-4cde-8f01-2a3b4c5d6e7f"
    q, args = next((q, a) for q, a in conn.fetchvals if "INSERT INTO ontology.identity_key_bindings" in q)
    assert "'analyst_confirmed'" in q and "'published'" in q
    assert "WHERE NOT EXISTS" in q and "($3, $4, $1, $2)" in q  # either direction counts as existing
    assert args[4] == 0.95 and json.loads(args[5]) == {
        "origin": "manual",
        "by": "a@example.com",
        "rationale": "email join",
    }
    # Existing pair → the INSERT ... WHERE NOT EXISTS returns nothing → None.
    assert (
        asyncio.run(
            add_identity_link(
                _AdminConn(),
                from_asset_id="a",
                from_canonical_field="actor_user",
                to_asset_id="b",
                to_canonical_field="actor_user",
                by="x",
                rationale="r",
            )
        )
        is None
    )
    with pytest.raises(ValueError, match="vocabulary"):
        asyncio.run(
            add_identity_link(
                conn,
                from_asset_id="a",
                from_canonical_field="bogus",
                to_asset_id="b",
                to_canonical_field="actor_user",
                by="x",
                rationale="r",
            )
        )
    with pytest.raises(ValueError, match="different"):
        asyncio.run(
            add_identity_link(
                conn,
                from_asset_id="a",
                from_canonical_field="actor_user",
                to_asset_id="a",
                to_canonical_field="actor_user",
                by="x",
                rationale="r",
            )
        )
    with pytest.raises(ValueError, match="rationale"):
        asyncio.run(
            add_identity_link(
                conn,
                from_asset_id="a",
                from_canonical_field="actor_user",
                to_asset_id="b",
                to_canonical_field="actor_user",
                by="x",
                rationale="  ",
            )
        )
    with pytest.raises(ValueError, match="confidence"):
        asyncio.run(
            add_identity_link(
                conn,
                from_asset_id="a",
                from_canonical_field="actor_user",
                to_asset_id="b",
                to_canonical_field="actor_user",
                by="x",
                rationale="r",
                confidence=1.5,
            )
        )


def test_revoke_identity_link_marks_revoked_with_reason():
    conn = _LinkConn()
    assert asyncio.run(revoke_identity_link(conn, "l-1", "a@example.com", "wrong pair"))
    q, args = next((q, a) for q, a in conn.fetchvals if "UPDATE ontology.identity_key_bindings" in q)
    assert "status = 'revoked'" in q and "status <> 'revoked'" in q
    assert json.loads(args[1])["revoked"] == {"by": "a@example.com", "reason": "wrong pair"}
    assert not asyncio.run(revoke_identity_link(_AdminConn(), "l-1", "a@example.com", None))


# ── verdicts that find nothing to act on ─────────────────────────────────────
#
# A verdict whose binding write matches no row must not still stamp the proposal with the
# verdict's own status (an "approved" that approved nothing, surfacing as a false conflict to the
# analyst). Instead: a moot proposal closes under an honest status; a proposal blocked by a
# DIFFERENT published mapping of the same fact stays open with the conflict spelled out; a
# duplicate of published truth confirms that truth instead.


class WorldConn(FakeConn):
    """FakeConn whose binding writes can miss (hit=False) and whose lookups answer from
    `binding_status` / `existing` — the world as it is now."""

    def __init__(self, proposals, *, hit=True, binding_status=None, existing=None):
        super().__init__(proposals)
        self.hit = hit
        self.binding_status = binding_status
        self.existing = existing

    async def fetchval(self, query, *args):
        if "SELECT status FROM ontology." in query:
            self.fetchvals.append((query, args))
            return self.binding_status
        if "RETURNING 1" in query or "RETURNING binding_id" in query:
            self.fetchvals.append((query, args))
            if "confidence = GREATEST" in query and args and args[0] == "b-existing":
                return 1  # confirming the EXISTING published binding lands
            return 1 if self.hit else None
        return await super().fetchval(query, *args)

    async def fetchrow(self, query, *args):
        if "FROM ontology.event_bindings" in query or "FROM ontology.field_bindings" in query:
            return self.existing
        return await super().fetchrow(query, *args)


def _status_updates(conn):
    return [args for q, args in conn.executed if "SET status = $2" in q]


def test_approve_on_auto_published_row_whose_binding_was_retired_closes_superseded():
    p = _proposal("new_event_binding", status="auto_published")
    conn = WorldConn({"p1": p}, hit=False, binding_status="deprecated")
    out = _run(conn, "approve")
    assert out["applied"] == []
    assert out["skipped"] == []
    (entry,) = out["closed"]
    assert entry["reason"] == "target_retired"
    assert entry["target_status"] == "deprecated"
    assert "already deprecated" in entry["message"] and "superseded" in entry["message"]
    assert _status_updates(conn)[0][1] == "superseded", "never stamp approved on a no-op"


def test_approve_on_row_whose_binding_vanished_closes_superseded():
    conn = WorldConn({"p1": _proposal("update_field_binding")}, hit=False, binding_status=None)
    out = _run(conn, "approve")
    assert out["closed"][0]["reason"] == "target_missing"
    assert _status_updates(conn)[0][1] == "superseded"


def test_reject_on_already_retired_binding_closes_as_rejected():
    """Reject agrees with the world: the mapping is gone, the proposal closes rejected."""
    p = _proposal("new_field_binding", status="auto_published")
    conn = WorldConn({"p1": p}, hit=False, binding_status="deprecated")
    out = _run(conn, "reject")
    assert out["closed"][0]["reason"] == "target_retired"
    assert _status_updates(conn)[0][1] == "rejected"


def test_retire_on_flag_whose_binding_is_already_retired_closes_retired():
    conn = WorldConn({"p1": _proposal("reverify_drift")}, hit=False, binding_status="deprecated")
    out = _run(conn, "retire")
    assert out["closed"][0]["reason"] == "target_retired"
    assert _status_updates(conn)[0][1] == "retired"


def test_keep_on_flag_whose_binding_is_already_retired_closes_superseded():
    conn = WorldConn({"p1": _proposal("outcome_low")}, hit=False, binding_status="deprecated")
    out = _run(conn, "keep")
    assert out["closed"][0]["reason"] == "target_retired"
    assert _status_updates(conn)[0][1] == "superseded"
    assert not any("drift_detected_at = NULL" in q for q, _ in conn.executed)


def _new_event_proposal(class_key="authentication.logon_failure"):
    return _proposal(
        "new_event_binding",
        target=False,
        payload={
            "discriminator_field": "data.type",
            "discriminator_value": "f",
            "class_key": class_key,
        },
    )


def test_approve_new_binding_blocked_by_different_published_mapping_stays_open():
    conn = WorldConn(
        {"p1": _new_event_proposal()},
        hit=False,
        existing={"binding_id": "b-existing", "class_key": "authentication.logon_success"},
    )
    out = _run(conn, "approve")
    assert out["applied"] == [] and out["closed"] == []
    (entry,) = out["skipped"]
    assert entry["reason"] == CONFLICTS_WITH_PUBLISHED
    assert entry["existing"] == "authentication.logon_success"
    assert entry["proposed"] == "authentication.logon_failure"
    assert 'splunk:idp data.type="f"' in entry["message"]
    assert "Retire the published mapping" in entry["message"]
    # The proposal is left for the analyst: no status change at all.
    assert _status_updates(conn) == []


def test_approve_new_binding_that_duplicates_published_truth_confirms_it():
    conn = WorldConn(
        {"p1": _new_event_proposal()},
        hit=False,
        existing={"binding_id": "b-existing", "class_key": "authentication.logon_failure"},
    )
    out = _run(conn, "approve")
    (entry,) = out["applied"]
    assert entry["reason"] == "duplicate_confirmed"
    assert entry["existing_binding_id"] == "b-existing"
    assert entry["confirmed"] is True
    confirm = [a for q, a in conn.fetchvals if "confidence = GREATEST" in q]
    assert confirm and confirm[0][0] == "b-existing", "the analyst's approval lands on the published row"
    # Closed as approved AND linked to the binding it confirmed.
    link = [a for q, a in conn.executed if "SET status = $2" in q and "target_id = $5" in q]
    assert link and link[0][1] == "approved" and link[0][4] == "b-existing"


def test_approve_new_field_binding_conflict_compares_source_path():
    p = _proposal(
        "new_field_binding",
        target=False,
        payload={
            "class_key": "authentication.logon_failure",
            "canonical_field": "geo_country",
            "source_path": "data.geo",
        },
    )
    conn = WorldConn(
        {"p1": p}, hit=False, existing={"binding_id": "b-existing", "source_path": "data.geo_ip.country"}
    )
    out = _run(conn, "approve")
    assert out["skipped"][0]["reason"] == CONFLICTS_WITH_PUBLISHED
    assert "geo_country (authentication.logon_failure)" in out["skipped"][0]["message"]
    assert _status_updates(conn) == []


def test_approve_new_binding_miss_without_published_match_stays_open():
    conn = WorldConn({"p1": _new_event_proposal()}, hit=False, existing=None)
    out = _run(conn, "approve")
    assert out["skipped"][0]["reason"] == "not applied"
    assert _status_updates(conn) == []


def test_approve_existing_event_class_closes_superseded():
    p = _proposal("new_event_class", target=False, payload={"class_key": "financial.payout_change"})
    conn = WorldConn({"p1": p}, hit=False)
    out = _run(conn, "approve")
    assert out["closed"][0]["reason"] == "class_exists"
    assert "financial.payout_change" in out["closed"][0]["message"]
    assert _status_updates(conn)[0][1] == "superseded"


def test_result_always_carries_closed_bucket():
    conn = FakeConn({"p1": _proposal("update_event_binding")})
    out = _run(conn, "approve")
    assert out["closed"] == []
    assert out["applied"] == [{"proposal_id": "p1", "type": "update_event_binding"}]

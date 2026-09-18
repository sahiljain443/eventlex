"""Tests for eventlex.plain — plain-language explanations for review-queue
items, both the deterministic drift/outcome blocks and the cited-import
(knowledge) blocks, plus the backfill helpers."""

from __future__ import annotations

from eventlex import plain

_JARGON = ("discriminator", "binding", "envelope", "shape", "family", "canonical", "coverage ratio")


def _no_jargon(block):
    text = " ".join(block.values()).lower()
    return not any(j in text for j in _JARGON)


def test_plain_style_guide_no_jargon_before_the_rule():
    assert "discriminator" not in plain.PLAIN_STYLE_GUIDE.split("Do NOT use the words")[0]


def test_deterministic_plain_blocks_have_no_jargon_and_validate():
    f = plain.drift_field_plain(
        canonical_field="actor_email",
        source_path="actor.email",
        measured=0.23,
        expected=0.98,
        basis="same_weekday:3",
        weekday="Sat",
        denominator=150,
        streak=2,
        consumers_pinned=2,
    )
    assert plain.is_plain(f) and _no_jargon(f)
    assert "23%" in f["found"] and "98%" in f["found"] and "last 3 Saturdays" in f["found"]
    assert "2 approved consumer versions" in f["hunting_reason"]
    e = plain.drift_event_plain(
        discriminator_value="user.account.lock",
        class_key="account_change.account_lock",
        window_h=168,
        streak=2,
        consumers_pinned=0,
    )
    assert plain.is_plain(e) and _no_jargon(e) and "7 days" in e["found"]
    assert "No approved consumer" in e["hunting_reason"]
    o = plain.outcome_plain(consumers_using=1, total_runs=40, window_days=14)
    assert plain.is_plain(o) and _no_jargon(o) and "40 times" in o["found"]
    c = plain.caveat_plain("Auth0 'sertft' is a token exchange", "authentication.token_grant")
    assert plain.is_plain(c)
    # basis fallbacks
    assert (
        "when the mapping was published"
        in plain.drift_field_plain(
            canonical_field="x",
            source_path="x",
            measured=0.0,
            expected=0.5,
            basis="baseline",
            weekday="Mon",
            denominator=30,
            streak=2,
            consumers_pinned=None,
        )["found"]
    )


def test_backfill_helpers_chunk_describe_merge():
    rows = [
        {
            "proposal_id": f"p{i}",
            "proposal_type": "new_event_class",
            "asset_id": "splunk:x",
            "status": "pending_review",
            "payload": {"class_key": "k", "matching_discriminator_values": ["a", "b"]},
            "rationale": "long technical text",
            "validation_result": {},
        }
        for i in range(5)
    ]
    assert [len(c) for c in plain.chunk(rows, 2)] == [2, 2, 1]
    d = plain.describe_for_backfill(rows[0])
    assert d["proposal_id"] == "p0" and d["raw_event_types_it_would_cover"] == 2
    assert "technical_rationale" in d and "payload" not in d
    auto = plain.describe_for_backfill({**rows[0], "status": "auto_published"})
    assert "already live" in auto["note"]
    good = {
        "found": "f",
        "why": "w",
        "hunting_value": "no",
        "hunting_reason": "r",
        "suggested": "reject",
        "suggested_reason": "s",
        "extra": "dropped",
    }
    merged = plain.merge_llm_plain(
        rows,
        [
            {"proposal_id": "p0", "plain": good},
            {"proposal_id": "p9", "plain": good},  # not requested
            {"proposal_id": "p1", "plain": {"found": "x"}},  # malformed
            "garbage",
        ],
    )
    assert set(merged) == {"p0"} and "extra" not in merged["p0"]


def test_normalize_plain_rejects_useless_new_categories_only():
    block = {
        "found": "f",
        "why": "w",
        "hunting_value": "no",
        "hunting_reason": "r",
        "suggested": "review",
        "suggested_reason": "confirm the placeholder",
    }
    fixed = plain.normalize_plain(block, "new_event_class")
    assert fixed["suggested"] == "reject" and fixed["suggested_reason"].startswith("Not useful for hunting")
    # mappings keep the model's verdict; so do categories with hunting value
    assert plain.normalize_plain(block, "new_field_binding")["suggested"] == "review"
    assert (
        plain.normalize_plain({**block, "hunting_value": "maybe"}, "new_event_class")["suggested"] == "review"
    )
    # applied on the way in from the LLM (merge)
    rows = [{"proposal_id": "p0", "proposal_type": "new_event_class"}]
    merged = plain.merge_llm_plain(rows, [{"proposal_id": "p0", "plain": block}])
    assert merged["p0"]["suggested"] == "reject"


# ── plain language for cited (knowledge) imports ────────────────────────────


def test_zero_match_plain_says_so_and_asks_for_review():
    b = plain.knowledge_plain(
        kind="event",
        subject="v",
        class_key="c",
        title="t",
        citation="cite",
        live_count=0,
        coverage=None,
        caveat=None,
        risk_tier="high",
    )
    assert plain.is_plain(b)
    assert b["suggested"] == "review"
    assert "NO matching events" in b["why"]


def test_critical_risk_plain_states_hunting_value():
    b = plain.knowledge_plain(
        kind="event",
        subject="v",
        class_key="financial.payout_transfer",
        title="t",
        citation="cite",
        live_count=3,
        coverage=None,
        caveat=None,
        risk_tier="critical",
    )
    assert b["hunting_value"] == "yes"
    assert "critical" in b["hunting_reason"]
    assert b["suggested"] == "approve"


def test_caveat_forces_review_even_when_live():
    b = plain.knowledge_plain(
        kind="field",
        subject="c_ip",
        class_key="x",
        title="t",
        citation="cite",
        live_count=None,
        coverage=0.99,
        caveat="load-balancer address",
        risk_tier=None,
    )
    assert b["suggested"] == "review"
    assert "load-balancer" in b["why"]


def test_rare_plain_language_recommends_approval_not_review():
    # A value can be genuinely rare rather than absent: zero matches in a
    # short recent window but real matches over a longer one. Treating that
    # zero as absence would push high-value, low-frequency detections toward
    # rejection.
    b = plain.knowledge_plain(
        kind="event",
        subject="user.account.privilege.grant",
        class_key="authorization.permission_change",
        title="t",
        citation="cite",
        live_count=0,
        coverage=None,
        caveat=None,
        risk_tier="high",
        rare_count=2,
        rare_window_h=168,
    )
    assert plain.is_plain(b)
    assert b["suggested"] == "approve"
    assert "7 days" in b["suggested_reason"]
    assert "RARE but real" in b["why"]
    assert b["hunting_value"] == "yes"


def test_genuinely_absent_still_asks_for_review_and_names_the_window():
    b = plain.knowledge_plain(
        kind="event",
        subject="v",
        class_key="c",
        title="t",
        citation="cite",
        live_count=0,
        coverage=None,
        caveat=None,
        risk_tier="high",
        rare_count=None,
        rare_window_h=168,
        wide_probe_ran=True,
    )
    assert b["suggested"] == "review"
    assert "NO matching events in 7 days" in b["why"]


def test_high_risk_absence_is_framed_as_possibly_healthy():
    # For an anti-forensics-style detection (e.g. audit-log tampering),
    # matching nothing over a week is the healthy state, not a broken
    # mapping. The explanation must not tell an analyst to doubt the mapping
    # when the honest reading is "nobody did this".
    b = plain.knowledge_plain(
        kind="event",
        subject="DeleteTrail",
        class_key="cloud.audit_tamper",
        title="t",
        citation="cite",
        live_count=0,
        coverage=None,
        caveat=None,
        risk_tier="critical",
        rare_count=None,
        rare_window_h=168,
    )
    assert plain.is_plain(b)
    assert "healthy state" in b["why"]
    assert b["hunting_value"] == "yes"
    assert "BEFORE it fires" in b["suggested_reason"]


def test_low_risk_absence_still_points_at_the_value_name():
    b = plain.knowledge_plain(
        kind="event",
        subject="whatever",
        class_key="application.config_change",
        title="t",
        citation="cite",
        live_count=0,
        coverage=None,
        caveat=None,
        risk_tier="medium",
        rare_count=None,
        rare_window_h=168,
        wide_probe_ran=True,
    )
    assert "not in our pipeline at all" in b["why"]
    assert "spelled the way our feed" in b["suggested_reason"]


def test_inconclusive_plain_asks_for_a_re_run_not_a_verdict():
    b = plain.knowledge_plain(
        kind="event",
        subject="StopLogging",
        class_key="cloud.audit_tamper",
        title="t",
        citation="cite",
        live_count=0,
        coverage=None,
        caveat=None,
        risk_tier="critical",
        rare_count=None,
        rare_window_h=168,
        wide_probe_ran=False,
    )
    assert plain.is_plain(b)
    assert "did not" in b["why"] and "do not yet know" in b["why"]
    assert b["suggested"] == "review"
    assert "Re-run the import" in b["suggested_reason"]

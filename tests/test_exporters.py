"""Tests for eventlex.exporters (pySigma processing pipeline & MITRE ATT&CK Navigator layer)."""

from __future__ import annotations

import json

import pytest
import yaml

from eventlex import cli, exporters


def test_extract_attack_techniques_handles_techniques_and_subtechniques() -> None:
    urls = [
        "https://attack.mitre.org/techniques/T1098/005/",
        "https://attack.mitre.org/techniques/T1110/",
        "https://developer.okta.com/docs/reference/api/system-log/",
    ]
    assert exporters.extract_attack_techniques(urls) == ["T1098.005", "T1110"]


def test_sigma_pipeline_export_from_catalog_is_valid_yaml() -> None:
    snap = exporters.load_catalog_snapshot()
    rendered = exporters.render_sigma_pipeline_yaml(snap, "splunk:idp_okta")
    assert "splunk:idp_okta" in rendered
    assert "# Verified event-type discriminators:" in rendered
    parsed = yaml.safe_load(rendered)
    assert parsed["priority"] == 20
    assert parsed["transformations"]
    mapping = parsed["transformations"][0]["mapping"]
    assert mapping["actor_user"] == "actor.alternateId"
    assert mapping["User"] == "actor.alternateId"
    assert mapping["src_ip"] == "client.ipAddress"


def test_sigma_pipeline_rejects_unknown_asset() -> None:
    snap = exporters.load_catalog_snapshot()
    with pytest.raises(ValueError, match="unknown asset"):
        exporters.export_sigma_pipeline(snap, "splunk:does_not_exist")


def test_attack_navigator_layer_from_catalog_and_drift_states() -> None:
    snap = exporters.load_catalog_snapshot()
    layer = exporters.export_attack_navigator_layer(snap)
    assert layer["domain"] == "enterprise-attack"
    assert layer["versions"]["layer"] == "4.5"
    assert len(layer["techniques"]) >= 10
    by_id = {t["techniqueID"]: t for t in layer["techniques"]}
    assert "T1098.005" in by_id
    assert "unmeasured" in layer["description"]

    # Simulate live published vs drifted vs unbound states.
    synthetic = {
        "mode": "database",
        "release_id": 12,
        "assets": [{"asset_id": "splunk:idp", "source": "splunk", "scope": "idp"}],
        "classes": [
            {
                "class_key": "authentication.logon_success",
                "category": "authentication",
                "risk_tier": "low",
                "description": "ok",
                "citations": ["https://attack.mitre.org/techniques/T1078/"],
            },
            {
                "class_key": "account_change.mfa_factor_change",
                "category": "account_change",
                "risk_tier": "high",
                "description": "mfa",
                "citations": ["https://attack.mitre.org/techniques/T1098/005/"],
            },
            {
                "class_key": "cloud.logging_disabled",
                "category": "cloud",
                "risk_tier": "critical",
                "description": "stop",
                "citations": ["https://attack.mitre.org/techniques/T1562/008/"],
            },
        ],
        "event_bindings": [
            {
                "asset_id": "splunk:idp",
                "class_key": "authentication.logon_success",
                "discriminator_field": "eventType",
                "discriminator_value": "user.session.start",
                "status": "published",
                "drift_streak": 0,
            },
            {
                "asset_id": "splunk:idp",
                "class_key": "account_change.mfa_factor_change",
                "discriminator_field": "eventType",
                "discriminator_value": "user.mfa.factor.update",
                "status": "published",
                "drift_streak": 2,
            },
        ],
        "field_bindings": [],
        "gaps": [],
    }
    live_layer = exporters.export_attack_navigator_layer(synthetic)
    live_by_id = {t["techniqueID"]: t for t in live_layer["techniques"]}
    assert live_by_id["T1078"]["score"] == 100 and live_by_id["T1078"]["color"] == "#2ca02c"
    assert live_by_id["T1098.005"]["score"] == 40 and live_by_id["T1098.005"]["color"] == "#f28e2b"
    assert live_by_id["T1562.008"]["score"] == 10 and live_by_id["T1562.008"]["color"] == "#d62728"


def test_cli_export_commands_from_catalog(capsys, tmp_path) -> None:
    out_yaml = tmp_path / "okta.yaml"
    assert (
        cli.main(
            [
                "export",
                "sigma-pipeline",
                "--from-catalog",
                "--asset",
                "splunk:idp_okta",
                "-o",
                str(out_yaml),
            ]
        )
        == 0
    )
    assert "actor.alternateId" in out_yaml.read_text(encoding="utf-8")

    capsys.readouterr()
    assert cli.main(["export", "attack-readiness", "--from-catalog"]) == 0
    layer = json.loads(capsys.readouterr().out)
    assert layer["domain"] == "enterprise-attack" and layer["techniques"]

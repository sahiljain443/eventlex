"""Tests for eventlex.mcp.server — JSON-RPC 2.0 MCP stdio server and all 6 read-only tools."""

from __future__ import annotations

import io
import json

from eventlex.mcp.server import TOOLS, EventlexMCPServer, serve_stdio


async def test_mcp_initialize_list_and_notifications() -> None:
    srv = EventlexMCPServer(from_catalog=True)
    init = await srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init is not None
    assert init["result"]["serverInfo"]["name"] == "eventlex"
    assert "tools" in init["result"]["capabilities"]

    assert (
        await srv.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
        is None
    )

    listed = await srv.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    assert listed is not None
    names = {t["name"] for t in listed["result"]["tools"]}
    assert names == {t["name"] for t in TOOLS}
    assert {
        "get_ontology_context",
        "check_query",
        "find_event_class",
        "list_assets",
        "list_telemetry_gaps",
        "select_best_source",
    } <= names


async def test_mcp_tools_end_to_end_in_catalog_mode() -> None:
    srv = EventlexMCPServer(from_catalog=True)

    assets = await srv.call_tool("list_assets", {})
    assert any(a["asset_id"] == "splunk:idp_okta" for a in assets["assets"])

    ctx = await srv.call_tool("get_ontology_context", {"asset_ids": ["splunk:idp_okta"]})
    assert ctx["found"] is True
    assert "user.session.start" in ctx["disambiguation_block"]
    assert "actor.alternateId" in ctx["disambiguation_block"]

    check = await srv.call_tool(
        "check_query",
        {
            "source": "splunk",
            "scope": "idp_okta",
            "query_fragment": 'eventType="user.session.start" OR eventType="user.does_not_exist"',
            "candidate_sql": "SELECT e.actor_user FROM events e WHERE e.geo_country = 'RU'",
        },
    )
    assert check["ontology_available"] is True
    assert any("ontology_unknown_event_type" in n for n in check["advisory_notes"])
    assert any("ontology_value_format_mismatch" in n for n in check["advisory_notes"])

    found = await srv.call_tool("find_event_class", {"query": "MFA"})
    assert found["matches"]
    assert any("mfa" in m["class_key"] for m in found["matches"])

    gaps = await srv.call_tool("list_telemetry_gaps", {})
    assert gaps["stated_gaps"] and gaps["unbound_high_risk_classes"]

    sel = await srv.call_tool(
        "select_best_source", {"scope": "idp_okta", "intent": "MFA factor change from new country"}
    )
    assert sel["chosen"] == "splunk"


async def test_mcp_stdio_roundtrip_handles_valid_and_invalid_json() -> None:
    requests = "\n".join(
        [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}),
            "{not-json",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "list_assets", "arguments": {}},
                }
            ),
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "unknown/method"}),
        ]
    )
    stdin = io.StringIO(requests + "\n")
    stdout = io.StringIO()
    rc = await serve_stdio(from_catalog=True, stdin=stdin, stdout=stdout)
    assert rc == 0
    lines = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    assert len(lines) == 4
    assert lines[0] == {"jsonrpc": "2.0", "id": 1, "result": {}}
    assert lines[1]["error"]["code"] == -32700
    assert lines[2]["result"]["isError"] is False
    assert "splunk:idp_okta" in lines[2]["result"]["content"][0]["text"]
    assert lines[3]["error"]["code"] == -32601

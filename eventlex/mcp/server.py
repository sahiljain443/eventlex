"""Read-only MCP (Model Context Protocol) JSON-RPC 2.0 stdio server for eventlex.

Run from the CLI::

    eventlex mcp serve                  # live Postgres ontology (uses DATABASE_URL)
    eventlex mcp serve --from-catalog   # zero-DB offline mode using the packaged catalog & corpus

Protocol: newline-delimited JSON-RPC 2.0 over stdin/stdout (MCP ``2024-11-05`` / ``2025-03-26``).
All diagnostic logs go strictly to stderr so stdout stays a clean protocol stream.
"""

from __future__ import annotations

import asyncio
import json
import sys
from typing import Any, TextIO

from eventlex import __version__, db, exporters, resolver
from eventlex.logging import get_logger

log = get_logger(__name__)

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "eventlex", "version": __version__}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "get_ontology_context",
        "description": (
            "Return verified telemetry knowledge for one or more assets (e.g. ['splunk:idp_okta']), "
            "including a ready-to-use disambiguation block, event-type discriminator values, "
            "canonical-to-raw field paths, value formats, and analyst caveats."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "asset_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "description": "Asset IDs in 'source:scope' form (e.g. ['splunk:idp_okta']).",
                }
            },
            "required": ["asset_ids"],
        },
    },
    {
        "name": "check_query",
        "description": (
            "Run soft advisory checks on a generated SIEM filter fragment and/or SQL query against "
            "verified ontology knowledge — catches unknown event-type values and value-format "
            "mismatches (e.g. ISO country code 'RU' compared against full country names)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "Source adapter key (e.g. 'splunk', 'datadog')."},
                "scope": {"type": "string", "description": "Asset scope name (e.g. 'idp_okta')."},
                "query_fragment": {
                    "type": "string",
                    "description": "Adapter-dialect filter fragment (e.g. 'eventType=\"user.session.start\"').",
                },
                "candidate_sql": {
                    "type": "string",
                    "description": "Optional SQL over canonical columns (e.g. \"WHERE e.geo_country = 'RU'\").",
                },
            },
            "required": ["source", "scope"],
        },
    },
    {
        "name": "find_event_class",
        "description": (
            "Search the security event-class catalog by natural-language intent, analyst term, "
            "category, class key, or MITRE ATT&CK technique ID (e.g. 'MFA', 'T1098', 'logon'), "
            "and list which telemetry assets observe each matching behaviour."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search term, intent, or ATT&CK ID."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
            },
            "required": ["query"],
        },
    },
    {
        "name": "list_assets",
        "description": (
            "List registered telemetry assets with their source, scope, selector, identity realm, "
            "and published event/field binding counts."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "Optional source filter (e.g. 'splunk')."},
            },
        },
    },
    {
        "name": "list_telemetry_gaps",
        "description": (
            "List known coverage gaps and high/critical event classes that currently have no "
            "bound telemetry source."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "asset_id": {"type": "string", "description": "Optional asset_id filter for stated gaps."},
            },
        },
    },
    {
        "name": "select_best_source",
        "description": (
            "Recommend the best telemetry source for a scope given a detection/hunting intent, "
            "based on verified class and field coverage."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope": {
                    "type": "string",
                    "description": "Scope carried by one or more sources (e.g. 'idp_okta').",
                },
                "intent": {"type": "string", "description": "Plain-English detection or hunting goal."},
                "sources": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional candidate sources to compare.",
                },
            },
            "required": ["scope", "intent"],
        },
    },
]


def _ctx_from_snapshot(snapshot: dict[str, Any], asset_ids: list[str]) -> dict[str, Any] | None:
    wanted = set(asset_ids)
    assets_out: dict[str, dict[str, Any]] = {}
    for a in snapshot.get("assets") or []:
        aid = a["asset_id"]
        if aid not in wanted:
            continue
        assets_out[aid] = {
            "identity_realm": a.get("identity_realm"),
            "last_verified_at": a.get("last_verified_at"),
            "analyst_notes": a.get("analyst_notes"),
            "event_bindings": [
                {
                    "binding_id": f"catalog-eb-{i}",
                    **b,
                    "crosswalks": {},
                }
                for i, b in enumerate(snapshot.get("event_bindings") or [])
                if b["asset_id"] == aid
            ],
            "field_bindings": [
                {
                    "binding_id": f"catalog-fb-{i}",
                    **b,
                }
                for i, b in enumerate(snapshot.get("field_bindings") or [])
                if b["asset_id"] == aid
            ],
        }
    if not assets_out:
        return None
    return {"release_id": snapshot.get("release_id"), "assets": assets_out, "identity_links": []}


class EventlexMCPServer:
    """In-process MCP JSON-RPC 2.0 request dispatcher (easily unit-tested without stdio)."""

    def __init__(self, *, from_catalog: bool = False) -> None:
        self.from_catalog = from_catalog
        self._catalog_snapshot: dict[str, Any] | None = None

    async def _snapshot(self) -> dict[str, Any]:
        if self.from_catalog:
            if self._catalog_snapshot is None:
                self._catalog_snapshot = exporters.load_catalog_snapshot()
            return self._catalog_snapshot
        return await exporters.load_db_snapshot()

    async def _context(self, asset_ids: list[str]) -> dict[str, Any] | None:
        if self.from_catalog:
            return _ctx_from_snapshot(await self._snapshot(), asset_ids)
        return await resolver.ontology_context(asset_ids)

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        args = arguments if isinstance(arguments, dict) else {}

        if name == "get_ontology_context":
            asset_ids = [str(a) for a in (args.get("asset_ids") or []) if str(a).strip()]
            if not asset_ids:
                raise ValueError("asset_ids must be a non-empty list of 'source:scope' strings")
            ctx = await self._context(asset_ids)
            if not ctx:
                return {
                    "found": False,
                    "asset_ids": asset_ids,
                    "disambiguation_block": "",
                    "message": "No ontology knowledge found for the requested asset_ids.",
                }
            return {
                "found": True,
                "release_id": ctx.get("release_id"),
                "disambiguation_block": resolver.disambiguation_block(ctx),
                "assets": ctx.get("assets"),
                "identity_links": ctx.get("identity_links") or [],
            }

        if name == "check_query":
            source = str(args.get("source") or "").strip()
            scope = str(args.get("scope") or "").strip()
            if not source or not scope:
                raise ValueError("source and scope are required")
            asset_id = f"{source}:{scope}"
            ctx = await self._context([asset_id])
            artifact: dict[str, Any] = {
                "scope_predicates": {source: {scope: str(args.get("query_fragment") or "")}},
                "candidate_sql": str(args.get("candidate_sql") or ""),
                "required_raw_paths": {},
            }
            notes = resolver.advisory_field_check(artifact, ctx)
            used = resolver.bindings_used(artifact, ctx)
            return {
                "asset_id": asset_id,
                "ontology_available": ctx is not None,
                "advisory_notes": notes,
                "bindings_used": [u["fact"] for u in used],
            }

        if name == "find_event_class":
            q = str(args.get("query") or "").strip().lower()
            if not q:
                raise ValueError("query is required")
            limit = max(1, min(int(args.get("limit") or 10), 50))
            snap = await self._snapshot()
            bindings_by_class: dict[str, list[dict[str, Any]]] = {}
            for b in snap.get("event_bindings") or []:
                bindings_by_class.setdefault(b["class_key"], []).append(b)
            scored: list[tuple[int, dict[str, Any]]] = []
            tokens = [t for t in q.replace(".", " ").replace("_", " ").split() if t]
            for c in snap.get("classes") or []:
                techniques = exporters.extract_attack_techniques(c.get("citations"))
                haystack = " ".join(
                    [
                        c["class_key"],
                        c["category"],
                        c.get("description") or "",
                        " ".join(c.get("analyst_terms") or []),
                        " ".join(techniques),
                    ]
                ).lower()
                score = 0
                if q in haystack:
                    score += 5
                score += sum(1 for tok in tokens if tok in haystack)
                if score > 0:
                    eb = bindings_by_class.get(c["class_key"], [])
                    scored.append(
                        (
                            score,
                            {
                                "class_key": c["class_key"],
                                "category": c["category"],
                                "risk_tier": c.get("risk_tier"),
                                "description": c.get("description"),
                                "analyst_terms": c.get("analyst_terms") or [],
                                "attack_techniques": techniques,
                                "bound_assets": sorted({b["asset_id"] for b in eb}),
                                "sample_discriminators": [
                                    f"{b['asset_id']}: {b['discriminator_field']}={b['discriminator_value']}"
                                    for b in eb[:6]
                                ],
                            },
                        )
                    )
            scored.sort(key=lambda item: (-item[0], item[1]["class_key"]))
            return {"query": args["query"], "matches": [item[1] for item in scored[:limit]]}

        if name == "list_assets":
            source_filter = str(args.get("source") or "").strip() or None
            snap = await self._snapshot()
            ev_counts: dict[str, int] = {}
            fb_counts: dict[str, int] = {}
            for b in snap.get("event_bindings") or []:
                ev_counts[b["asset_id"]] = ev_counts.get(b["asset_id"], 0) + 1
            for b in snap.get("field_bindings") or []:
                fb_counts[b["asset_id"]] = fb_counts.get(b["asset_id"], 0) + 1
            assets = [
                {
                    **a,
                    "event_bindings": ev_counts.get(a["asset_id"], 0),
                    "field_bindings": fb_counts.get(a["asset_id"], 0),
                }
                for a in snap.get("assets") or []
                if source_filter is None or a["source"] == source_filter
            ]
            return {"mode": snap.get("mode"), "release_id": snap.get("release_id"), "assets": assets}

        if name == "list_telemetry_gaps":
            asset_filter = str(args.get("asset_id") or "").strip() or None
            snap = await self._snapshot()
            bound_classes = {b["class_key"] for b in snap.get("event_bindings") or []}
            stated_gaps = [
                g for g in snap.get("gaps") or [] if asset_filter is None or g.get("asset_id") == asset_filter
            ]
            unbound_high = [
                {
                    "class_key": c["class_key"],
                    "category": c["category"],
                    "risk_tier": c.get("risk_tier"),
                    "attack_techniques": exporters.extract_attack_techniques(c.get("citations")),
                    "description": c.get("description"),
                }
                for c in snap.get("classes") or []
                if c["class_key"] not in bound_classes and c.get("risk_tier") in ("critical", "high")
            ]
            return {
                "stated_gaps": stated_gaps,
                "unbound_high_risk_classes": unbound_high,
            }

        if name == "select_best_source":
            scope = str(args.get("scope") or "").strip()
            intent = str(args.get("intent") or "").strip()
            if not scope or not intent:
                raise ValueError("scope and intent are required")
            sources = [str(s) for s in (args.get("sources") or []) if str(s).strip()] or None
            if self.from_catalog:
                snap = await self._snapshot()
                needs = resolver.leg_needs({"intent": intent}, snap.get("classes") or [])
                matching_assets = [
                    a["asset_id"]
                    for a in snap.get("assets") or []
                    if a["scope"] == scope and (sources is None or a["source"] in sources)
                ]
                return {
                    "scope": scope,
                    "needs": {"classes": sorted(needs["classes"]), "fields": sorted(needs["fields"])},
                    "matching_assets": matching_assets,
                    "chosen": matching_assets[0].split(":", 1)[0] if len(matching_assets) == 1 else None,
                    "note": "Catalog mode — connect Postgres for live freshness and multi-source selection.",
                }
            catalog = await resolver.load_class_catalog()
            needs = resolver.leg_needs({"intent": intent}, catalog)
            pick = await resolver.select_leg_source_by_needs(scope, needs, sources=sources)
            return {
                "scope": scope,
                "needs": {"classes": sorted(needs["classes"]), "fields": sorted(needs["fields"])},
                "selection": pick,
            }

        raise KeyError(f"unknown tool {name!r}")

    async def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        """Handle one JSON-RPC 2.0 message; returns a response dict or None for notifications."""
        req_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}

        # Notifications carry no id and expect no reply.
        if req_id is None and isinstance(method, str) and method.startswith("notifications/"):
            return None

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": SERVER_INFO,
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

        if method == "tools/call":
            tool_name = params.get("name")
            tool_args = params.get("arguments") or {}
            try:
                payload = await self.call_tool(str(tool_name), tool_args)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(payload, indent=2, default=str)}],
                        "isError": False,
                    },
                }
            except KeyError as e:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": str(e)},
                }
            except Exception as e:  # noqa: BLE001 — return tool error payload cleanly over MCP
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"error: {type(e).__name__}: {e}"}],
                        "isError": True,
                    },
                }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"method not found: {method!r}"},
        }


async def serve_stdio(
    *,
    from_catalog: bool = False,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> int:
    """Run the MCP JSON-RPC 2.0 server over stdio until EOF."""
    inp = stdin or sys.stdin
    out = stdout or sys.stdout
    server = EventlexMCPServer(from_catalog=from_catalog)
    try:
        while True:
            line = await asyncio.to_thread(inp.readline)
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError as e:
                resp: dict[str, Any] | None = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"parse error: {e}"},
                }
            else:
                if not isinstance(msg, dict):
                    resp = {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32600, "message": "invalid request"},
                    }
                else:
                    resp = await server.handle_message(msg)
            if resp is not None:
                out.write(json.dumps(resp, default=str) + "\n")
                out.flush()
    finally:
        await db.close_pool()
    return 0

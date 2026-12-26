"""``eventlex`` command-line interface.

    eventlex db upgrade [--sql]            apply migrations (DATABASE_URL)
    eventlex db current | downgrade REV
    eventlex bootstrap                     seed realms + class catalog, sync scope registry, import mappings
    eventlex discovery <action> [--json]   census | profile | reverify | feedback | knowledge_import | ...
    eventlex proposals list [--lane L] [--asset A] [--limit N]
    eventlex proposals resolve --verdict approve|reject|keep|retire --by EMAIL ID [ID ...]
    eventlex repairs <action> [--json]     retier_open_proposals | inspect_proposals | reopen_hollow_approvals
    eventlex api serve [--host] [--port]   run the REST API (pip install eventlex[api])
    eventlex mcp serve [--from-catalog]    run the read-only MCP stdio server for AI assistants
    eventlex export sigma-pipeline --asset ASSET [--from-catalog] [-o FILE]
    eventlex export attack-readiness [--from-catalog] [-o FILE]
    eventlex demo load [--rows N]          synthetic events for the Postgres JSON adapter

Every discovery/repairs action accepts ``--json '{...}'`` as its event payload.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

MIGRATIONS_INI = Path(__file__).resolve().parent.parent / "migrations" / "alembic.ini"
_PACKAGED_MIGRATIONS_INI = Path(__file__).resolve().parent / "_migrations" / "alembic.ini"


def _find_migrations_ini() -> str:
    explicit = os.environ.get("EVENTLEX_ALEMBIC_INI")
    if explicit:
        return explicit
    for candidate in (MIGRATIONS_INI, _PACKAGED_MIGRATIONS_INI, Path.cwd() / "migrations" / "alembic.ini"):
        if candidate.is_file():
            return str(candidate)
    return str(MIGRATIONS_INI)


def _alembic(*args: str) -> int:
    try:
        from alembic.config import main as alembic_main
    except ImportError:
        print("alembic is not installed: pip install 'eventlex[migrations]'", file=sys.stderr)
        return 2
    ini = _find_migrations_ini()
    alembic_main(argv=["-c", ini, *args])
    return 0


def _print(result: object) -> None:
    from eventlex.discovery.runner import dumps

    print(dumps(result, indent=2))


async def _run_with_pool_cleanup(coro):
    from eventlex import db

    try:
        return await coro
    finally:
        await db.close_pool()


def _run_action(name: str, payload: str | None) -> int:
    from eventlex.discovery.runner import run_action
    from eventlex.sources import configure_from_env

    configure_from_env()
    event = json.loads(payload) if payload else {}
    _print(asyncio.run(_run_with_pool_cleanup(run_action(name, event))))
    return 0


async def _list_proposals(lane: str | None, asset_id: str | None, limit: int) -> list[dict[str, object]]:
    from eventlex import db

    clauses = ["status IN ('pending_validation', 'validated', 'pending_review')"]
    args: list[object] = []
    if lane:
        args.append(lane)
        clauses.append(f"review_lane = ${len(args)}")
    if asset_id:
        args.append(asset_id)
        clauses.append(f"asset_id = ${len(args)}")
    args.append(limit)
    rows = await db.fetch(
        f"""
        SELECT proposal_id, review_lane, proposal_type, asset_id, confidence, status, rationale
          FROM ontology.change_proposals
         WHERE {" AND ".join(clauses)}
      ORDER BY created_at DESC
         LIMIT ${len(args)}
        """,  # noqa: S608 — fixed filter clauses with bound parameters
        *args,
    )
    return [dict(r) for r in rows]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="eventlex", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    db = sub.add_parser("db", help="schema migrations").add_subparsers(dest="db_cmd", required=True)
    up = db.add_parser("upgrade")
    up.add_argument("revision", nargs="?", default="head")
    up.add_argument("--sql", action="store_true", help="print DDL instead of applying it")
    down = db.add_parser("downgrade")
    down.add_argument("revision")
    db.add_parser("current")

    sub.add_parser("bootstrap", help="seed realms and classes, sync the scope registry, import mappings")

    disc = sub.add_parser("discovery", help="run a discovery action")
    disc.add_argument(
        "action",
        choices=[
            "census",
            "profile",
            "plan_profile",
            "profile_asset",
            "finish_run",
            "reverify",
            "feedback",
            "knowledge_import",
            "backfill_plain_language",
            "sync_registry",
        ],
    )
    disc.add_argument("--json", dest="payload", help="event payload as JSON")

    prop = sub.add_parser("proposals", help="analyst verdicts").add_subparsers(dest="prop_cmd", required=True)
    plist = prop.add_parser("list", help="list open proposals awaiting review")
    plist.add_argument("--lane", help="filter by review lane (mapping, drift, conflict, concept, ...)")
    plist.add_argument("--asset", dest="asset_id", help="filter by asset_id (e.g. postgres_json:idp_okta)")
    plist.add_argument("--limit", type=int, default=50, help="maximum rows to return (default 50)")
    res = prop.add_parser("resolve")
    res.add_argument("--verdict", required=True, choices=["approve", "reject", "keep", "retire"])
    res.add_argument("--by", required=True, help="who is deciding (email)")
    res.add_argument("ids", nargs="+")

    rep = sub.add_parser("repairs", help="idempotent maintenance actions")
    rep.add_argument(
        "action",
        choices=[
            "backfill_auto_published_targets",
            "retier_open_proposals",
            "inspect_proposals",
            "reopen_hollow_approvals",
        ],
    )
    rep.add_argument("--json", dest="payload")

    api = sub.add_parser("api", help="REST API").add_subparsers(dest="api_cmd", required=True)
    serve = api.add_parser("serve")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8080)

    mcp_p = sub.add_parser("mcp", help="Model Context Protocol server for AI assistants").add_subparsers(
        dest="mcp_cmd", required=True
    )
    mcp_serve = mcp_p.add_parser("serve", help="serve read-only ontology tools over JSON-RPC 2.0 stdio")
    mcp_serve.add_argument(
        "--from-catalog",
        action="store_true",
        help="serve offline from the packaged event-class catalog and knowledge corpus (no Postgres)",
    )

    exp = sub.add_parser("export", help="export verified knowledge to security standards").add_subparsers(
        dest="export_cmd", required=True
    )
    sig = exp.add_parser("sigma-pipeline", help="emit a pySigma YAML processing pipeline for one asset")
    sig.add_argument("--asset", required=True, help="asset_id to export (e.g. splunk:idp_okta)")
    sig.add_argument("--from-catalog", action="store_true", help="read from packaged catalog (no Postgres)")
    sig.add_argument("--no-aliases", action="store_true", help="emit canonical field names only")
    sig.add_argument("-o", "--output", type=Path, help="write to file instead of stdout")

    att = exp.add_parser("attack-readiness", help="emit a MITRE ATT&CK Navigator telemetry-readiness layer")
    att.add_argument("--from-catalog", action="store_true", help="read from packaged catalog (no Postgres)")
    att.add_argument("--name", default="eventlex — Telemetry Readiness", help="Navigator layer name")
    att.add_argument("-o", "--output", type=Path, help="write to file instead of stdout")

    demo = sub.add_parser("demo", help="synthetic data for the no-cloud demo").add_subparsers(
        dest="demo_cmd", required=True
    )
    load = demo.add_parser("load")
    load.add_argument("--rows", type=int, default=3000)

    args = parser.parse_args(argv)

    if args.cmd == "db":
        if args.db_cmd == "upgrade":
            return _alembic("upgrade", args.revision, *(["--sql"] if args.sql else []))
        if args.db_cmd == "downgrade":
            return _alembic("downgrade", args.revision)
        return _alembic("current")
    if args.cmd == "bootstrap":
        return _run_action("bootstrap", None)
    if args.cmd == "discovery":
        return _run_action(args.action, args.payload)
    if args.cmd == "proposals":
        if args.prop_cmd == "list":
            _print(asyncio.run(_run_with_pool_cleanup(_list_proposals(args.lane, args.asset_id, args.limit))))
            return 0
        return _run_action(
            "resolve_proposals",
            json.dumps({"proposal_ids": args.ids, "verdict": args.verdict, "resolved_by": args.by}),
        )
    if args.cmd == "repairs":
        return _run_action(args.action, args.payload)
    if args.cmd == "api":
        try:
            import uvicorn
        except ImportError:
            print("uvicorn is not installed: pip install 'eventlex[api]'", file=sys.stderr)
            return 2
        from eventlex.api.auth import assert_safe_to_start

        os.environ["EVENTLEX_API_BIND"] = args.host
        assert_safe_to_start(args.host)
        uvicorn.run("eventlex.api.app:create_app", factory=True, host=args.host, port=args.port)
        return 0
    if args.cmd == "mcp":
        from eventlex.mcp.server import serve_stdio

        return asyncio.run(serve_stdio(from_catalog=args.from_catalog))
    if args.cmd == "export":
        from eventlex import exporters

        async def _run_export() -> str:
            snap = await exporters.load_snapshot(from_catalog=args.from_catalog)
            if args.export_cmd == "sigma-pipeline":
                return exporters.render_sigma_pipeline_yaml(
                    snap, args.asset, include_sigma_aliases=not args.no_aliases
                )
            layer = exporters.export_attack_navigator_layer(snap, name=args.name)
            return json.dumps(layer, indent=2) + "\n"

        rendered = asyncio.run(_run_with_pool_cleanup(_run_export()))
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(rendered, encoding="utf-8")
            print(f"wrote {args.output} ({len(rendered)} bytes)", file=sys.stderr)
        else:
            print(rendered, end="")
        return 0
    if args.cmd == "demo":
        from eventlex.demo import load_demo_data

        _print(asyncio.run(_run_with_pool_cleanup(load_demo_data(rows=args.rows))))
        return 0
    parser.print_help()
    return 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())

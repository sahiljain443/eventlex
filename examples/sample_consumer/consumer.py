"""Sample consumer — a tiny request → query generator that uses eventlex the way a real consumer
should. Run it against the demo database after ``eventlex bootstrap`` and a knowledge import or a
few approvals have published some bindings:

    DATABASE_URL=postgresql://... EVENTLEX_SOURCES=postgres_json \\
      python examples/sample_consumer/consumer.py "MFA factor changes from a new country" postgres_json:idp_okta

It walks the four steps every consumer performs:

1. ``ontology_context`` + ``disambiguation_block`` — verified knowledge for the assets in play,
   rendered as the prompt text a model would read (printed here; there is no model in this example).
2. A deterministic "generator" builds a scope predicate and a SQL sketch from the bindings — the part
   your model or rule engine does for real.
3. ``advisory_field_check`` — soft notes about values the ontology has never seen or literals whose
   shape cannot match the asset's value format.
4. ``bindings_used`` + ``pin_consumer`` — snapshot what the artifact leaned on and pin it to the
   release; ``drift_for_consumer`` shows whether re-verification has since flagged any of it.
"""

from __future__ import annotations

import asyncio
import hashlib
import sys

from eventlex import db, resolver
from eventlex.sources import Asset, adapter_for, configure_from_env


def generate(ctx: dict, asset_id: str, needs: dict) -> dict:
    """Deterministic stand-in for a model: filter on the discriminator values bound to the needed
    classes, select the canonical columns the request needs."""
    asset = ctx["assets"][asset_id]
    source, _, scope = asset_id.partition(":")
    wanted_classes = set(needs["classes"]) or {b["class_key"] for b in asset["event_bindings"]}
    values_by_field: dict[str, list[str]] = {}
    for b in asset["event_bindings"]:
        if b["class_key"] in wanted_classes:
            values_by_field.setdefault(b["discriminator_field"], []).append(b["discriminator_value"])
    adapter = adapter_for(Asset(asset_id, source, scope))
    parts = []
    for field, values in values_by_field.items():
        exprs = [adapter.shape_expr(field, v) for v in values]
        disj = adapter.or_expr(*exprs)
        if disj:
            parts.append(disj)
    fragment = adapter.and_expr(*parts)
    columns = sorted(set(needs["fields"]) | {"actor_user", "src_ip"})
    where = (
        " AND ".join(f"e.activity IN ({', '.join(repr(v) for v in vs)})" for vs in values_by_field.values())
        or "TRUE"
    )
    sql = f"SELECT e.event_time, {', '.join('e.' + c for c in columns)} FROM events e WHERE {where}"  # noqa: S608 — illustrative sketch
    paths = [b["source_path"] for b in asset["field_bindings"] if b["canonical_field"] in columns]
    return {
        "scope_predicates": {source: {scope: fragment}},
        "candidate_sql": sql,
        "required_raw_paths": {scope: paths},
    }


async def main(request: str, asset_id: str) -> None:
    configure_from_env()
    try:
        ctx = await resolver.ontology_context([asset_id])
        asset = (ctx or {}).get("assets", {}).get(asset_id)
        if not ctx or not asset or (not asset["event_bindings"] and not asset["field_bindings"]):
            print(
                f"the ontology has no published bindings for {asset_id} yet — "
                "run `eventlex discovery knowledge_import` and approve proposals first"
            )
            return
        catalog = await resolver.load_class_catalog()
        needs = resolver.leg_needs({"intent": request}, catalog)
        print("=== 1. what the request needs ===")
        print({"classes": sorted(needs["classes"]), "fields": sorted(needs["fields"])})

        print("\n=== 1b. the knowledge block a model would read ===")
        print(resolver.disambiguation_block(ctx))

        artifact = generate(ctx, asset_id, needs)
        print("=== 2. generated artifact ===")
        for k, v in artifact.items():
            print(f"{k}: {v}")

        print("\n=== 3. advisory notes ===")
        for note in resolver.advisory_field_check(artifact, ctx) or ["(none)"]:
            print("-", note)

        used = resolver.bindings_used(artifact, ctx)
        consumer_id = hashlib.sha1(request.encode()).hexdigest()[:12]  # noqa: S324 — an id, not security
        pin = await resolver.pin_consumer("sample_consumer", consumer_id, "1", ctx, used)
        print("\n=== 4. pin ===")
        print(pin)
        print("bindings used:", [u["fact"] for u in used])
        print("drift flags:", await resolver.drift_for_consumer("sample_consumer", consumer_id) or "(none)")
    finally:
        await db.close_pool()


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(2)
    asyncio.run(main(sys.argv[1], sys.argv[2]))

"""Runner dispatch and CLI parsing."""

from __future__ import annotations

import json

import pytest

from eventlex import cli, llm
from eventlex.discovery import runner


async def test_run_action_dispatches_flushes_and_wraps(monkeypatch) -> None:
    flushed = []

    class Sink(llm.NullUsageSink):
        async def flush(self):
            flushed.append(True)

    from eventlex.llm.null import NullProvider

    llm.set_provider(NullProvider(sink=Sink()))

    async def fake(event):
        return {"ok": True, "trigger": event["triggered_by"]}

    monkeypatch.setitem(runner.ACTIONS, "fake", fake)
    out = await runner.run_action("fake", {})
    assert out == {"ok": True, "trigger": "on_demand"} and flushed == [True]
    with pytest.raises(KeyError):
        await runner.run_action("nope", {})
    llm.set_provider(None)


async def test_profile_job_runs_plan_assets_finish(monkeypatch) -> None:
    calls = []

    class FakeProfiler:
        async def plan_profile(self, event):
            return {"run_id": "r", "targets": [{"asset_id": "a"}, {"asset_id": "b"}]}

        async def profile_asset(self, event):
            calls.append(event["asset_id"])
            if event["asset_id"] == "b":
                raise RuntimeError("boom")
            return {"asset_id": event["asset_id"], "ok": True}

        async def finish_run(self, event):
            return {"finished": len(event["results"])}

    import eventlex.discovery as disc

    monkeypatch.setattr(disc, "profiler", FakeProfiler(), raising=False)
    out = await runner.profile_job({})
    assert sorted(calls) == ["a", "b"]
    assert out["finish"] == {"finished": 2}
    assert any("error" in r for r in out["results"])


def test_dumps_handles_uuid_and_decimal() -> None:
    from decimal import Decimal
    from uuid import UUID

    s = runner.dumps({"u": UUID("a1b2c3d4-e5f6-4a1b-9c2d-3e4f5a6b7c8d"), "d": Decimal("1.5"), "t": (1, 2)})
    assert json.loads(s) == {"u": "a1b2c3d4-e5f6-4a1b-9c2d-3e4f5a6b7c8d", "d": "1.5", "t": [1, 2]}


def test_cli_routes_to_actions(monkeypatch) -> None:
    seen = []
    monkeypatch.setattr(cli, "_run_action", lambda name, payload: seen.append((name, payload)) or 0)
    assert cli.main(["discovery", "census", "--json", '{"x": 1}']) == 0
    assert (
        cli.main(["proposals", "resolve", "--verdict", "approve", "--by", "a@example.com", "p1", "p2"]) == 0
    )
    assert cli.main(["bootstrap"]) == 0
    assert seen[0] == ("census", '{"x": 1}')
    assert json.loads(seen[1][1]) == {
        "proposal_ids": ["p1", "p2"],
        "verdict": "approve",
        "resolved_by": "a@example.com",
    }
    assert seen[2] == ("bootstrap", None)

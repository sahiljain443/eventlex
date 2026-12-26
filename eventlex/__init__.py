"""eventlex — a continuously verified ontology of what your telemetry means and where it lives.

The package is organised as:

- ``eventlex.core``       vocabulary (canonical fields, value formats, realms) and the trusted-state
                          lifecycle (releases, publish/confirm/deprecate, analyst verdicts)
- ``eventlex.sources``    the ``SourceAdapter`` protocol and adapters (Splunk, Datadog, Postgres JSON)
- ``eventlex.llm``        the ``LLMProvider`` protocol and providers (Bedrock, Anthropic API, Null)
- ``eventlex.discovery``  census → profile → propose → validate → publish → re-verify loop
- ``eventlex.resolver``   what a consuming application reads: disambiguation context, advisory checks,
                          source selection, release pins and drift
- ``eventlex.api``        FastAPI service exposing the review docket and admin surface
"""

from __future__ import annotations

import importlib
from typing import Any

__version__ = "0.1.0.dev0"

_SUBMODULES = ("core", "db", "discovery", "exporters", "llm", "mcp", "normalize", "resolver", "sources")


def __getattr__(name: str) -> Any:
    if name in _SUBMODULES:
        return importlib.import_module(f"eventlex.{name}")
    raise AttributeError(f"module 'eventlex' has no attribute {name!r}")


__all__ = ["__version__", *_SUBMODULES]

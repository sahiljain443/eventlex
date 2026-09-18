# Contributing to eventlex

Thanks for helping. eventlex is a small, opinionated codebase; the conventions below keep it that way.

## Ground rules

- **Nothing organisation-specific in the tree.** No internal hostnames, account ids, ticket ids, chat
  channels, people's names, or product names from any company — yours or ours. `scripts/scrub_check.sh`
  runs in CI with the generic patterns in `scripts/scrub_denylist.txt`; install the local hooks
  (`scripts/install-hooks.sh`) and point `SCRUB_DENYLIST` at your own private list so your internal
  names never reach a commit either.
- **Deterministic code builds queries; a model only reads profiles.** Never let text from a model
  or from sampled data reach a source query without passing the adapter's safety gates.
- **Probes that cannot answer say so.** `None` / `{}` means *inconclusive*, never *absent*. Auto-publish
  is only ever driven by a probe that actually ran.
- **Fail open in the resolver, fail closed in the logger.** A consumer must never break because the
  ontology was unreachable; a `raw` event must never reach a log line.

## Development setup

```bash
python3.12 -m venv .venv && .venv/bin/pip install -e '.[dev]'
export DATABASE_URL=postgresql://postgres@127.0.0.1:5432/eventlex   # any Postgres 14+ with pgcrypto
eventlex db upgrade && eventlex db upgrade                            # second run must be a no-op
.venv/bin/pytest -q
.venv/bin/ruff check . && .venv/bin/ruff format --check .
scripts/scrub_check.sh
cd ui && npm ci && npm run build
```

## Adding a source adapter

Subclass `eventlex.sources.base.BaseAdapter`, implement the abstract methods, and add a
`from_env()` classmethod. Register it in `configure_from_env()` and document its environment
variables in `docs/guide/03-connecting-sources.md`. Golden-string tests for every expression the
adapter produces are required (see `tests/test_sources_*.py`).

## Adding a language-model provider

Subclass `eventlex.llm.base.LLMProvider` and implement `_call_tool`. The contract is one forced
tool call returning the tool's input object; anything that can emit a JSON object against a schema
can be plugged in.

## Pull requests

- One topic per PR; tests for behaviour changes; update the relevant guide page.
- Commit messages describe the behaviour, not the history.
- CI must be green: lint, tests (with the Postgres service), UI build, scrub check, secret scan.
- The formatter version is pinned in `pyproject.toml` (`ruff==…`) so local and CI formatting agree; run
  `pip install -e '.[dev]'` again after pulling a version bump.

## Licensing

By contributing you agree that your contributions are licensed under the MIT License in `LICENSE`.

# Developer conveniences. Everything here is also documented in CONTRIBUTING.md.
PY ?= .venv/bin/python
DATABASE_URL ?= postgresql://postgres@127.0.0.1:5432/eventlex
export DATABASE_URL

.PHONY: venv lint format test scrub scrub-report db-upgrade bootstrap demo api ui-build hooks all

venv:            ## create the virtualenv and install with dev extras
	python3.12 -m venv .venv && .venv/bin/pip install -e '.[dev]'

lint:            ## ruff check + format check
	$(PY) -m ruff check . && $(PY) -m ruff format --check .

format:          ## apply ruff formatting
	$(PY) -m ruff format .

test:            ## unit tests (DB-backed tests skip unless DATABASE_URL has the schema)
	$(PY) -m pytest -q

scrub:           ## denylist scrub of the working tree (set SCRUB_DENYLIST for your private list)
	scripts/scrub_check.sh

scrub-report:    ## full pre-push evidence: tree, history, gitleaks -> docs/release/scrub-report.md
	scripts/scrub_report.sh

db-upgrade:      ## apply migrations (idempotent)
	.venv/bin/eventlex db upgrade

bootstrap:       ## seed realms + class catalog, sync scope registry, import mappings
	.venv/bin/eventlex bootstrap

demo:            ## load synthetic demo events into demo.events and register the demo assets
	.venv/bin/eventlex demo load

api:             ## run the API on loopback with no auth (development only)
	EVENTLEX_AUTH_MODE=none .venv/bin/eventlex api serve

ui-build:        ## build the React UI
	cd ui && npm ci && npm run build

hooks:           ## install local scrub/secret-scan git hooks
	scripts/install-hooks.sh

all: lint test scrub

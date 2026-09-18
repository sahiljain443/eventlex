# Sample consumer

A 100-line stand-in for the application you will build on eventlex: it asks the resolver what it
knows about an asset, prints the knowledge block a model would read, generates a query
deterministically from the published bindings, runs the advisory checks, pins itself to the release,
and shows whether re-verification has flagged drift on anything it used.

```bash
export DATABASE_URL=postgresql://postgres@127.0.0.1:5432/eventlex
export EVENTLEX_SOURCES=postgres_json
python examples/sample_consumer/consumer.py "MFA factor changes from a new country" postgres_json:idp_okta
```

Replace `generate()` with your model call or rule compiler; keep the other four steps.

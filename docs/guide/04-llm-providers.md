# 4. Choosing a language-model provider

eventlex uses a model for exactly one thing: turning a **redacted statistical profile** of an asset
into structured mapping proposals through a single forced tool call. Everything else — queries,
validation, publication, drift — is deterministic. You can run the whole loop without a model.

| provider | `EVENTLEX_LLM_PROVIDER` | what leaves your network |
|---|---|---|
| Null (default) | `null` | nothing; proposals are empty; knowledge import, validation and re-verification still work |
| Anthropic API | `anthropic` | the redacted profile, the class catalog, the asset's published bindings |
| Amazon Bedrock | `bedrock` | same, to your AWS account's Bedrock endpoint |
| OpenAI / OpenAI-compatible | `openai` / `openai_compat` | same, to `EVENTLEX_LLM_BASE_URL` (OpenAI, Azure OpenAI, vLLM, LiteLLM, Gemini OpenAI endpoint) |
| Ollama (local) | `ollama` | nothing leaves your machine (`http://localhost:11434/v1` by default, no API key required) |

```bash
# Anthropic API
export EVENTLEX_LLM_PROVIDER=anthropic
export ANTHROPIC_API_KEY=...
export EVENTLEX_LLM_MODEL=claude-sonnet-4-6          # default

# Amazon Bedrock (model id or inference-profile ARN that accepts the Anthropic Messages body)
export EVENTLEX_LLM_PROVIDER=bedrock
export EVENTLEX_LLM_MODEL=arn:aws:bedrock:...:application-inference-profile/...
export AWS_REGION=us-east-1

# OpenAI (or any OpenAI-compatible gateway: Azure OpenAI, vLLM, LiteLLM, Gemini)
export EVENTLEX_LLM_PROVIDER=openai
export OPENAI_API_KEY=...
export EVENTLEX_LLM_MODEL=gpt-4.1-mini               # default
# export EVENTLEX_LLM_BASE_URL=https://your-gateway/v1

# Local Ollama (air-gapped / zero cloud calls)
export EVENTLEX_LLM_PROVIDER=ollama
export EVENTLEX_LLM_MODEL=qwen2.5:14b
```

## What the model sees

`eventlex.redactor.compact_profile` decides. For every asset: field paths, inferred types, coverage
per record family, discriminator values (these *are* the event-type names). Sample **values** appear
only for low-cardinality, enum-shaped fields on assets whose sensitivity is `low` or `medium`, and
never for fields whose names look like identifiers, addresses, secrets or free text. Full events
never leave the process.

## Cost and budget

One call per profiled asset per profile run (default up to 8 assets per run, 3 concurrent), plus one
per batch of proposals lacking plain-language text (`backfill_plain_language`). Set
`EVENTLEX_LLM_USAGE_SINK=log` to log token counts, or `postgres` to record them in
`ontology.llm_usage`.

## Prompt hint

The proposer is told which semantics matter most in your domain through
`EVENTLEX_PROPOSER_DOMAIN_HINT` (default: identity, authentication, session, privilege-change and
configuration-change semantics). Change it when you use eventlex outside security (see chapter 13).

## Writing a provider

Subclass `eventlex.llm.base.LLMProvider` and implement `_call_tool(system, user, tool, max_tokens)
-> (tool_input, Usage)`. Any API that can return a JSON object conforming to a schema works; the
built-in providers share the Anthropic Messages body via `anthropic_messages_body`.

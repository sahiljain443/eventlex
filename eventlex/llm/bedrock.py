"""Amazon Bedrock provider for Anthropic models (``pip install eventlex[bedrock]``).

Configuration: ``EVENTLEX_LLM_MODEL`` = a Bedrock model id or inference-profile ARN that accepts the
Anthropic Messages API body; ``AWS_REGION`` / standard AWS credentials for boto3.
"""

from __future__ import annotations

import json
import os
from typing import Any

from eventlex.llm.base import (
    LLMConfigError,
    LLMProvider,
    Usage,
    UsageSink,
    anthropic_messages_body,
    extract_tool_input,
    usage_from_response,
)


class BedrockProvider(LLMProvider):
    name = "bedrock"

    def __init__(
        self,
        model: str,
        *,
        sink: UsageSink | None = None,
        region: str | None = None,
        read_timeout_s: float = 600.0,
    ):
        if not model:
            raise LLMConfigError("Bedrock needs EVENTLEX_LLM_MODEL (model id or inference-profile ARN)")
        super().__init__(model, sink=sink)
        try:
            import boto3
            from botocore.config import Config
        except ImportError as e:  # pragma: no cover
            raise LLMConfigError("install the bedrock extra: pip install 'eventlex[bedrock]'") from e
        self._client = boto3.client(
            "bedrock-runtime",
            region_name=region or os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION"),
            config=Config(
                connect_timeout=10,
                read_timeout=read_timeout_s,
                retries={"max_attempts": 3, "mode": "adaptive"},
            ),
        )

    def _call_tool(
        self, *, system: str, user: str, tool: dict[str, Any], max_tokens: int
    ) -> tuple[dict[str, Any], Usage]:
        body = {
            "anthropic_version": "bedrock-2023-05-31",
            **anthropic_messages_body(system=system, user=user, tool=tool, max_tokens=max_tokens),
        }
        resp = self._client.invoke_model(
            modelId=self.model,
            body=json.dumps(body),
            contentType="application/json",
            accept="application/json",
        )
        data = json.loads(resp["body"].read())
        return extract_tool_input(data, tool["name"]), usage_from_response(self.name, self.model, data)

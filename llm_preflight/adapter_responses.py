"""OpenAI Responses requests and non-streaming replies."""

from __future__ import annotations

import json
import time
from typing import Any

from .adapter_base import (
    MAX_RESPONSE_BYTES,
    TOOL_CALL_ERROR,
    _stream_object,
    observed_model,
)
from .adapter_chat import (
    OpenAICompatibleClient,
    _billing_detail_writes,
    _xai_output_tokens,
)
from .request_options import (
    _GPT_6_PREFIXES,
    _provider_options,
    reply_limit,
    validate_native_request_options,
)


def _responses_writes(input_details: dict[str, Any], x_details: Any) -> dict[str, Any]:
    """The write count of a Responses reply, from one of its two places."""
    written = input_details.get("cache_write_tokens")
    if written is None:
        written = _billing_detail_writes(x_details)
    if written is None and "cache_write_tokens" not in input_details:
        return {}
    return {"cache_write_input_tokens": written}


_RESPONSES_TOOL_ITEMS = {
    "function_call",
    "custom_tool_call",
    "computer_call",
    "local_shell_call",
    "apply_patch_call",
    "mcp_approval_request",
}


def _is_client_tool_item(item: Any) -> bool:
    """True for an output item the client, not the provider, must execute."""
    if not isinstance(item, dict):
        return False
    kind = item.get("type")
    if not isinstance(kind, str):
        return False
    if kind == "shell_call":
        environment = item.get("environment")
        hosted = isinstance(environment, dict) and str(
            environment.get("type")
        ).startswith("container")
        return not hosted
    if kind == "tool_search_call":
        return item.get("execution") == "client"
    return kind in _RESPONSES_TOOL_ITEMS


def _reject_responses_tool_call(payload: dict[str, Any]) -> None:
    output_items = payload.get("output", [])
    if isinstance(output_items, list) and any(
        _is_client_tool_item(item) for item in output_items
    ):
        raise ValueError(TOOL_CALL_ERROR)


class OpenAIResponsesClient(OpenAICompatibleClient):
    """OpenAI's Responses endpoint."""

    def endpoint(self) -> str:
        return self._route("/responses")

    def body(self, prompt: str, options: dict[str, Any]) -> dict[str, Any]:
        validate_native_request_options(self.model, options)
        body: dict[str, Any] = {
            "model": self.model["model"],
            "input": prompt,
            "store": False,
        }
        if options.get("system_prompt"):
            body["instructions"] = options["system_prompt"]
        limit = reply_limit(options)
        body["max_output_tokens"] = limit
        body.update(_provider_options(options, "openai"))
        return body

    def _read_reply(self, response: Any) -> dict[str, Any]:
        """Read the one JSON object the Responses API answers with."""
        body = response.read(MAX_RESPONSE_BYTES + 1)
        if len(body) > MAX_RESPONSE_BYTES:
            raise ValueError("provider response exceeded the 8 MiB safety limit")
        payload = _stream_object(json.loads(body))
        status = payload.get("status")
        requires_status = self.model.get("provider") == "openai" and self.model[
            "model"
        ].startswith(_GPT_6_PREFIXES)
        if payload.get("error") or (
            status != "completed" and (status is not None or requires_status)
        ):
            raise ValueError("Responses API did not finish a complete text response")
        usage = _stream_object(payload.get("usage"))
        input_details = _stream_object(usage.get("input_tokens_details"))
        _reject_responses_tool_call(payload)
        text = payload.get("output_text")
        if text is not None and not isinstance(text, str):
            raise TypeError("Responses API returned malformed output text")
        text = text or ""
        if not text:
            output_items = payload.get("output", [])
            if not isinstance(output_items, list):
                raise TypeError("Responses API returned malformed output items")
            for output in output_items:
                output = _stream_object(output)
                content_items = output.get("content", [])
                if not isinstance(content_items, list):
                    raise TypeError("Responses API returned malformed content")
                for content in content_items:
                    content = _stream_object(content)
                    if content.get("type") in {"output_text", "text"}:
                        chunk = content.get("text")
                        if not isinstance(chunk, str):
                            raise TypeError("Responses API returned malformed text")
                        text += chunk
        counts = {
            "input_tokens": usage.get("input_tokens"),
            "cached_input_tokens": input_details.get("cached_tokens"),
            "output_tokens": usage.get("output_tokens"),
        }
        if self.model.get("provider") == "xai":
            details = _stream_object(usage.get("output_tokens_details"))
            counts["output_tokens"] = _xai_output_tokens(
                counts["input_tokens"],
                counts["output_tokens"],
                usage.get("total_tokens"),
                details.get("reasoning_tokens"),
            )
        counts.update(_responses_writes(input_details, usage.get("x_details")))
        return {"text": text, "usage": counts, "model": payload.get("model")}

    def _reply_result(
        self,
        reply: dict[str, Any],
        attempt_started: float,
        request_options: dict[str, Any],
    ) -> dict[str, Any]:
        finished = time.perf_counter()
        text = reply["text"]
        return {
            "ok": bool(text),
            "latency_seconds": finished - attempt_started,
            "ttft_seconds": None,
            "output_tokens_per_second": None,
            **self._usage_fields(reply["usage"], request_options),
            "response_chars": len(text),
            "response": text,
            "observed_model": observed_model([reply["model"]]),
            "error": None if text else "Responses API returned no text output",
            "failure_category": None if text else "provider_error",
        }

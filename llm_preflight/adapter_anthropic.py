"""Anthropic Messages requests, cache accounting and stream events."""

from __future__ import annotations

from typing import Any

from .adapter_base import TOOL_CALL_ERROR, ProviderClient, TokenUsage, reported_model
from .pricing import valid_token_count
from .request_options import (
    provider_options_for,
    reply_limit,
    supports_temperature,
    validate_native_request_options,
)


def requested_inference_geo(
    model: dict[str, Any], options: dict[str, Any]
) -> str | None:
    """The non-global `inference_geo` an Anthropic request asks for."""
    if model.get("provider") != "anthropic":
        return None
    geo = provider_options_for(options, "anthropic").get("inference_geo")
    return geo if geo is not None and geo != "global" else None


def one_hour_cache_writes(usage: dict[str, Any]) -> bool:
    detail = usage.get("cache_creation")
    if not isinstance(detail, dict):
        return False
    hourly = detail.get("ephemeral_1h_input_tokens")
    return isinstance(hourly, (int, float)) and hourly > 0


class AnthropicClient(ProviderClient):
    requires_complete_stream = True
    # `message_delta` carries the final output count, `message_stop` ends the stream.
    completion_evidence = frozenset({"message_delta", "message_stop"})
    complete_stop_reasons = frozenset({"end_turn", "stop_sequence"})
    requires_stop_reason = True

    def stop_reasons(self, event: dict[str, Any]) -> set[str]:
        if event.get("type") != "message_delta":
            return set()
        reason = (event.get("delta") or {}).get("stop_reason")
        return set() if reason is None else {str(reason)}

    def event_evidence(self, event: dict[str, Any]) -> set[str]:
        return {str(event.get("type"))} & self.completion_evidence

    def _geo_fields(
        self, usage: dict[str, Any], request_options: dict[str, Any]
    ) -> dict[str, str]:
        geo = usage.get("inference_geo") or requested_inference_geo(
            self.model, request_options
        )
        if geo is None or geo in {"global", "not_available"}:
            return {}
        return {"inference_geo": geo}

    def endpoint(self) -> str:
        return self._route("/messages")

    def headers(self, api_key: str | None) -> dict[str, str]:
        return {
            "x-api-key": api_key or "",
            "anthropic-version": self.model.get("api_version", "2023-06-01"),
        }

    def body(self, prompt: str, options: dict[str, Any]) -> dict[str, Any]:
        validate_native_request_options(self.model, options)
        body: dict[str, Any] = {
            "model": self.model["model"],
            "messages": [{"role": "user", "content": prompt}],
            "stream": True,
            "max_tokens": reply_limit(options),
        }
        if "temperature" in options and supports_temperature(self.model):
            body["temperature"] = options["temperature"]
        if options.get("system_prompt"):
            body["system"] = options["system_prompt"]
        body.update(provider_options_for(options, "anthropic"))
        return body

    def parse_event(self, event: dict[str, Any]) -> tuple[str | None, TokenUsage]:
        if event.get("type") == "error":
            raise ValueError("Anthropic returned a provider error event")
        block = event.get("content_block")
        if (
            event.get("type") == "content_block_start"
            and isinstance(block, dict)
            and block.get("type") == "tool_use"
        ) or (
            event.get("type") == "message_delta"
            and (event.get("delta") or {}).get("stop_reason") == "tool_use"
        ):
            raise ValueError(TOOL_CALL_ERROR)
        usage = event.get("usage") or (event.get("message") or {}).get("usage") or {}
        # Anthropic's input count excludes both cache reads and writes; our
        # normalized count includes them for partition costing and price bands.
        uncached = usage.get("input_tokens")
        cached = usage.get("cache_read_input_tokens", 0)
        written = usage.get("cache_creation_input_tokens", 0)
        parts = (uncached, cached, written)
        total_input = None
        if (
            valid_token_count(uncached)
            and valid_token_count(cached)
            and valid_token_count(written)
        ):
            total_input = int(uncached) + int(cached) + int(written)
        elif uncached is not None:
            # Pass an invalid count on: `None` would leave an earlier event's
            # count standing, and the request would be priced on it.
            total_input = next(
                (p for p in parts if p is not None and not valid_token_count(p)), None
            )
        normalized = {
            "input_tokens": total_input,
            "cached_input_tokens": usage.get("cache_read_input_tokens"),
            "output_tokens": usage.get("output_tokens"),
        }
        if "cache_creation_input_tokens" in usage:
            normalized["cache_write_input_tokens"] = usage[
                "cache_creation_input_tokens"
            ]
        geo = reported_model(usage.get("inference_geo"))
        if geo:
            # Kept with this event's counts; a later event may omit it. Models
            # without the option report `not_available`, the standard route,
            # which must win over a requested option.
            normalized["inference_geo"] = geo
        if one_hour_cache_writes(usage):
            # A later event repeats cumulative counts without this detail, so
            # keep the signal in its own key for the cost estimate.
            normalized["cache_write_1h"] = True
        delta = event.get("delta") or {}
        return delta.get("text"), normalized

    def event_model(self, event: dict[str, Any]) -> Any:
        """Only `message_start` names the model, inside its message."""
        message = event.get("message")
        return message.get("model") if isinstance(message, dict) else None

"""Cohere v2 Chat requests and billed-token events."""

from __future__ import annotations

from typing import Any

from .adapter_base import TokenUsage, _stream_object
from .adapter_native import NativeTextClient


class CohereClient(NativeTextClient):
    """Cohere v2 Chat SSE, normalized using billed rather than injected tokens."""

    def endpoint(self) -> str:
        return self._route("/chat")

    def parse_event(self, event: dict[str, Any]) -> tuple[str | None, TokenUsage]:
        if (
            not isinstance(event, dict)
            or event.get("error")
            or event.get("type") == "error"
        ):
            raise ValueError("Cohere returned an error event")
        delta = event.get("delta") or {}
        if not isinstance(delta, dict):
            raise TypeError("Cohere returned a malformed delta")
        if event.get("type") == "content-delta":
            message = _stream_object(delta.get("message"))
            content = _stream_object(message.get("content"))
            return content.get("text"), {}
        if event.get("type") == "message-end":
            if delta.get("finish_reason") != "COMPLETE":
                raise ValueError("Cohere did not finish a complete text response")
            raw = _stream_object(delta.get("usage"))
            billed = _stream_object(raw.get("billed_units"))
            return None, {
                "input_tokens": billed.get("input_tokens"),
                "output_tokens": billed.get("output_tokens"),
            }
        return None, {}

    def terminal_event(self, event: dict[str, Any]) -> bool:
        return event.get("type") == "message-end"

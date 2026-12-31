"""Native chat requests with OpenAI-compatible streaming."""

from __future__ import annotations

from typing import Any

from .adapter_base import TokenUsage
from .adapter_chat import OpenAICompatibleClient
from .request_options import _NO_STREAM_OPTIONS


class NativeTextClient(OpenAICompatibleClient):
    """Reviewed native Chat Completions routes with explicit completion evidence."""

    requires_complete_stream = True

    def body(self, prompt: str, options: dict[str, Any]) -> dict[str, Any]:
        body = super().body(prompt, options)
        if self.model.get("provider") == "minimax":
            body.setdefault("reasoning_split", True)
        if self.model.get("provider") in _NO_STREAM_OPTIONS:
            body.pop("stream_options", None)
        return body

    def parse_event(self, event: dict[str, Any]) -> tuple[str | None, TokenUsage]:
        if (
            not isinstance(event, dict)
            or event.get("error")
            or event.get("type") == "error"
        ):
            raise ValueError("native provider returned an error event")
        choices = event.get("choices", [])
        if not isinstance(choices, list) or any(
            not isinstance(c, dict) for c in choices
        ):
            raise ValueError("native provider returned malformed choices")
        if any(c.get("finish_reason") not in {None, "stop"} for c in choices):
            raise ValueError("native provider did not finish a complete text response")
        if any(not isinstance(c.get("delta", {}), dict) for c in choices):
            raise ValueError("native provider returned a malformed text delta")
        if event.get("usage") is not None and not isinstance(event["usage"], dict):
            raise ValueError("native provider returned malformed usage")
        text, usage = super().parse_event(event)
        if self.model.get("provider") == "mistral" and isinstance(text, list):
            final_text = []
            for chunk in text:
                if not isinstance(chunk, dict):
                    raise TypeError("Mistral content chunk must be an object")
                kind = chunk.get("type", "text")
                if kind == "thinking":
                    continue
                if kind != "text" or not isinstance(chunk.get("text"), str):
                    raise ValueError(
                        "Mistral returned an unsupported text content chunk"
                    )
                final_text.append(chunk["text"])
            text = "".join(final_text)
        if (
            self.model.get("provider") == "mistral"
            and usage.get("cached_input_tokens") is None
        ):
            raw = event.get("usage") or {}
            usage["cached_input_tokens"] = (raw.get("prompt_token_details") or {}).get(
                "cached_tokens", raw.get("num_cached_tokens")
            )
        return text, usage

    def terminal_event(self, event: dict[str, Any]) -> bool:
        return any(c.get("finish_reason") == "stop" for c in event.get("choices", []))

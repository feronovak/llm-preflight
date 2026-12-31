"""Gemini requests, tool detection and streamed candidate usage."""

from __future__ import annotations

from typing import Any

from .adapter_base import TOOL_CALL_ERROR, ProviderClient, TokenUsage
from .images import input_image_parts
from .pricing import valid_token_count
from .request_options import (
    GEMINI_4_MODELS,
    provider_options_for,
    reply_limit,
    supports_temperature,
    validate_native_request_options,
)

_GEMINI_TOOL_FINISH = {
    "MALFORMED_FUNCTION_CALL",
    "UNEXPECTED_TOOL_CALL",
    "TOO_MANY_TOOL_CALLS",
}


def _gemini_has_tool_call(candidates: Any) -> bool:
    for candidate in candidates if isinstance(candidates, list) else []:
        if not isinstance(candidate, dict):
            continue
        if candidate.get("finishReason") in _GEMINI_TOOL_FINISH:
            return True
        content = candidate.get("content")
        parts = content.get("parts") if isinstance(content, dict) else None
        if any(isinstance(p, dict) and p.get("functionCall") for p in parts or []):
            return True
    return False


class GeminiClient(ProviderClient):
    requires_complete_stream = True
    stop_reason_field = "finishReason"
    complete_stop_reasons = frozenset({"STOP"})

    def stop_reasons(self, event: dict[str, Any]) -> set[str]:
        return {
            str(candidate["finishReason"])
            for candidate in event.get("candidates") or []
            if isinstance(candidate, dict) and candidate.get("finishReason") is not None
        }

    def terminal_event(self, event: dict[str, Any]) -> bool:
        candidates = event.get("candidates") or []
        return bool(candidates and candidates[0].get("finishReason"))

    def endpoint(self) -> str:
        model = self.model["model"]
        return self._route(f"/models/{model}:streamGenerateContent?alt=sse")

    def headers(self, api_key: str | None) -> dict[str, str]:
        return {"x-goog-api-key": api_key or ""}

    def body(self, prompt: str, options: dict[str, Any]) -> dict[str, Any]:
        parts: list[dict[str, Any]] = [{"text": prompt}]
        parts.extend(
            {
                "inlineData": {
                    "mimeType": image["mime_type"],
                    "data": image["data"],
                }
            }
            for image in input_image_parts(options)
        )
        body: dict[str, Any] = {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {},
        }
        generation = body["generationConfig"]
        if "temperature" in options and supports_temperature(self.model):
            generation["temperature"] = options["temperature"]
        limit = reply_limit(options)
        generation["maxOutputTokens"] = limit
        validate_native_request_options(self.model, options)
        if options.get("system_prompt"):
            body["systemInstruction"] = {"parts": [{"text": options["system_prompt"]}]}
        provider_options = provider_options_for(options, "gemini")
        provider_generation = provider_options.pop("generationConfig", {})
        generation.update(provider_generation)
        if self.model["model"] in GEMINI_4_MODELS:
            for parameter in ("temperature", "topP", "topK"):
                generation.pop(parameter, None)
        body.update(provider_options)
        return body

    def parse_event(self, event: dict[str, Any]) -> tuple[str | None, TokenUsage]:
        usage = event.get("usageMetadata") or {}
        output_tokens = usage.get("candidatesTokenCount")
        thoughts = usage.get("thoughtsTokenCount", 0)
        if valid_token_count(output_tokens):
            # An omitted optional reasoning count means no reported reasoning.
            # Explicit malformed components remain invalid evidence, without coercion.
            output_tokens = (
                int(output_tokens) + int(thoughts)
                if valid_token_count(thoughts)
                else thoughts
            )
        normalized = {
            "input_tokens": usage.get("promptTokenCount"),
            "output_tokens": output_tokens,
        }
        if usage.get("cachedContentTokenCount") is not None:
            normalized["cached_input_tokens"] = usage["cachedContentTokenCount"]
        candidates = event.get("candidates") or []
        if _gemini_has_tool_call(candidates):
            raise ValueError(TOOL_CALL_ERROR)
        parts = (
            ((candidates[0].get("content") or {}).get("parts") or [])
            if candidates
            else []
        )
        text = (
            "".join(part.get("text", "") for part in parts if not part.get("thought"))
            or None
        )
        return text, normalized

    def event_model(self, event: dict[str, Any]) -> Any:
        """Each chunk names the serving model version."""
        return event.get("modelVersion")

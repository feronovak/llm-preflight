"""OpenAI-compatible Chat Completions requests and streaming events."""

from __future__ import annotations

from typing import Any

from .adapter_base import TOOL_CALL_ERROR, ProviderClient, TokenUsage
from .images import input_image_parts
from .pricing import valid_token_count
from .request_options import (
    provider_options_for,
    reply_limit,
    supports_temperature,
    validate_native_request_options,
)


def _reported_writes(details: Any) -> Any:
    """The written tokens one usage detail object states, or None."""
    if not isinstance(details, dict):
        return None
    for field in ("cache_write_tokens", "cache_creation_input_tokens"):
        if details.get(field) is not None:
            return details[field]
    return None


def billing_detail_writes(x_details: Any) -> Any:
    """The written tokens in Alibaba's `x_details`, or None.

    An invalid count is passed on, so the cost stays unknown.
    """
    counts = [
        _reported_writes(item.get("prompt_tokens_details"))
        for item in (x_details if isinstance(x_details, list) else [])
        if isinstance(item, dict)
    ]
    counts = [count for count in counts if count is not None]
    invalid = [count for count in counts if not valid_token_count(count)]
    return invalid[0] if invalid else sum(counts) if counts else None


def xai_output_tokens(
    input_tokens: Any, output_tokens: Any, total: Any, reasoning: Any
) -> Any:
    """xAI's billed output, decided by its total; None when the counts disagree.

    xAI documents no rule for whether the output count holds the reasoning.
    """
    if total is None and reasoning in (None, 0):
        return output_tokens
    if not all(map(valid_token_count, (input_tokens, output_tokens, total))):
        return None
    if total == input_tokens + output_tokens:
        return output_tokens
    if (
        valid_token_count(reasoning)
        and total == input_tokens + output_tokens + reasoning
    ):
        return int(output_tokens + reasoning)
    return None


class OpenAICompatibleClient(ProviderClient):
    stop_reason_field = "finish_reason"
    complete_stop_reasons = frozenset({"stop"})
    requires_complete_stream = True

    def terminal_event(self, event: dict[str, Any]) -> bool:
        return bool(self.stop_reasons(event))

    def stop_reasons(self, event: dict[str, Any]) -> set[str]:
        return {
            str(choice["finish_reason"])
            for choice in event.get("choices") or []
            if isinstance(choice, dict)
            and choice.get("finish_reason") not in (None, "")
        }

    def endpoint(self) -> str:
        return self._route("/chat/completions")

    def headers(self, api_key: str | None) -> dict[str, str]:
        return {"Authorization": f"Bearer {api_key}"} if api_key else {}

    def body(self, prompt: str, options: dict[str, Any]) -> dict[str, Any]:
        validate_native_request_options(self.model, options)
        messages = []
        if options.get("system_prompt"):
            messages.append({"role": "system", "content": options["system_prompt"]})
        content: str | list[dict[str, Any]] = prompt
        image_parts = input_image_parts(options)
        if image_parts:
            content = [
                {"type": "text", "text": prompt},
                *[
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:{image['mime_type']};base64,{image['data']}"
                        },
                    }
                    for image in image_parts
                ],
            ]
        messages.append({"role": "user", "content": content})
        body: dict[str, Any] = {
            "model": self.model["model"],
            "messages": messages,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if "temperature" in options and supports_temperature(self.model):
            body["temperature"] = options["temperature"]
        limit = reply_limit(options)
        parameter = self.model.get("max_tokens_parameter", "max_tokens")
        body[parameter] = limit
        body.update(
            provider_options_for(
                options, self.model.get("provider", "openai_compatible")
            )
        )
        return body

    def parse_event(self, event: dict[str, Any]) -> tuple[str | None, TokenUsage]:
        usage = event.get("usage") or {}
        normalized = {
            "input_tokens": usage.get("prompt_tokens"),
            "cached_input_tokens": (usage.get("prompt_tokens_details") or {}).get(
                "cached_tokens"
            ),
            "output_tokens": usage.get("completion_tokens"),
        }
        if (
            self.model.get("provider") == "deepseek"
            and normalized["cached_input_tokens"] is None
        ):
            normalized["cached_input_tokens"] = usage.get("prompt_cache_hit_tokens")
        details = usage.get("prompt_tokens_details") or {}
        # Alibaba names the field differently; Qwen4 sends both, same value.
        written = _reported_writes(details)
        if written is not None:
            normalized["cache_write_input_tokens"] = written
        if self.model.get("provider") == "xai" and usage:
            billed = xai_output_tokens(
                normalized["input_tokens"],
                normalized["output_tokens"],
                usage.get("total_tokens"),
                (usage.get("completion_tokens_details") or {}).get("reasoning_tokens"),
            )
            # A later chunk's None is dropped when usage is merged.
            normalized["output_unknown"] = (
                billed is None and normalized["output_tokens"] is not None
            )
            normalized["output_tokens"] = billed
        choices = event.get("choices") or []
        if _chat_has_tool_call(choices):
            raise ValueError(TOOL_CALL_ERROR)
        text = (choices[0].get("delta") or {}).get("content") if choices else None
        return text, normalized


_CHAT_TOOL_FINISH = {"tool_calls", "function_call"}


def _chat_has_tool_call(choices: Any) -> bool:
    for choice in choices if isinstance(choices, list) else []:
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta")
        if isinstance(delta, dict) and (
            delta.get("tool_calls") or delta.get("function_call")
        ):
            return True
        if choice.get("finish_reason") in _CHAT_TOOL_FINISH:
            return True
    return False

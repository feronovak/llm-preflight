"""Shared request lifecycle, stream boundaries and usage normalization."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from abc import abstractmethod
from collections.abc import Iterable
from typing import Any

from .pricing import valid_token_count
from .request_options import (
    _adds_default_tier,
    _cache_write_settings,
    _dearer_write_family,
    longer_cache_settings,
    may_bill_hosted_fee,
    unpriced_tier_settings,
)
from .security import require_http_url
from .transport import HTTPTransport, StoppedEarly

TokenUsage = dict[str, Any]
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MIN_GENERATION_WINDOW_SECONDS = 0.1


MAX_OBSERVED_MODEL_CHARS = 256


def reported_model(value: Any) -> str | None:
    """The model string a response names, or None when it names none usable.

    A non-string, empty, oversized or non-printable value is not evidence of
    which model answered, so it is dropped rather than repaired.
    """
    if (
        isinstance(value, str)
        and 0 < len(value) <= MAX_OBSERVED_MODEL_CHARS
        and value.isprintable()
    ):
        return value
    return None


def observed_model(values: Iterable[Any]) -> str | list[str] | None:
    """One reported model, the sorted distinct set when they disagree, or None.

    Values may themselves be lists, as a sample's `observed_model` is when its
    events disagreed. Absent or unusable values are skipped, never inferred.
    """
    distinct: set[str] = set()
    for value in values:
        for item in value if isinstance(value, list) else [value]:
            model = reported_model(item)
            if model is not None:
                distinct.add(model)
    if not distinct:
        return None
    return distinct.pop() if len(distinct) == 1 else sorted(distinct)


class ProviderClient(HTTPTransport):
    """Provider adapter contract.

    New providers only need to define endpoint/auth, request translation, and
    streamed event translation. The runner and metrics remain provider-neutral.
    """

    def _route(self, path: str) -> str:
        """`path` under the model's `base_url`."""
        base: str = self.model["base_url"]
        return base.rstrip("/") + path

    @abstractmethod
    def endpoint(self) -> str:
        pass

    @abstractmethod
    def headers(self, api_key: str | None) -> dict[str, str]:
        pass

    @abstractmethod
    def body(self, prompt: str, options: dict[str, Any]) -> dict[str, Any]:
        pass

    @abstractmethod
    def parse_event(self, event: dict[str, Any]) -> tuple[str | None, TokenUsage]:
        """Return a text delta and any input/output token usage."""

    requires_complete_stream = False
    completion_evidence: frozenset[str] = frozenset({"terminal"})

    def terminal_event(self, event: dict[str, Any]) -> bool:
        return False

    def event_evidence(self, event: dict[str, Any]) -> set[str]:
        """The parts of `completion_evidence` this event carries."""
        return {"terminal"} if self.terminal_event(event) else set()

    # The stream field naming why a reply ended, and the values that mean it is
    # complete. None leaves the reason unchecked.
    stop_reason_field = "stop_reason"
    complete_stop_reasons: frozenset[str] | None = None
    requires_stop_reason = False

    def stop_reasons(self, event: dict[str, Any]) -> set[str]:
        """The reasons this event gives for the reply ending."""
        return set()

    def _check_stop_reasons(self, reasons: set[str]) -> None:
        if self.complete_stop_reasons is None:
            return
        rejected = sorted(reasons - self.complete_stop_reasons)
        if rejected:
            raise StoppedEarly(self.stop_reason_field, rejected[0])
        if self.requires_stop_reason and not reasons:
            raise StoppedEarly(self.stop_reason_field, "missing")

    def event_model(self, event: dict[str, Any]) -> Any:
        """The model an event says answered; OpenAI-compatible chunks name it."""
        return event.get("model")

    def _geo_fields(
        self, usage: dict[str, Any], request_options: dict[str, Any]
    ) -> dict[str, str]:
        return {}

    def _usage_fields(
        self, usage: dict[str, Any], request_options: dict[str, Any]
    ) -> dict[str, Any]:
        """The billed token counts of one response, as a sample records them."""
        return {
            "input_tokens": usage.get("input_tokens"),
            "cached_input_tokens": usage.get("cached_input_tokens"),
            **(
                {"cache_write_input_tokens": usage["cache_write_input_tokens"]}
                if "cache_write_input_tokens" in usage
                else {}
            ),
            **({"cache_write_1h": True} if usage.get("cache_write_1h") else {}),
            **self._geo_fields(usage, request_options),
            **(
                {"unpriced_tier": True}
                if unpriced_tier_settings(self.model, request_options)
                else {}
            ),
            **(
                {"unpriced_hosted_tool": True}
                if may_bill_hosted_fee(self.model, request_options)
                else {}
            ),
            **(
                {"unpriced_cache_lifetime": True}
                if usage.get("cache_write_input_tokens") != 0
                and longer_cache_settings(self.model, request_options)
                else {}
            ),
            **(
                {"unreported_cache_write": True}
                if usage.get("cache_write_input_tokens") is None
                and _dearer_write_family(self.model) == "qwen"
                and _cache_write_settings(self.model, request_options, "qwen")
                else {}
            ),
            **(
                {"possible_cache_write": True}
                if usage.get("cache_write_input_tokens") is None
                and _dearer_write_family(self.model) == "openai"
                and _cache_write_settings(self.model, request_options, "openai")
                else {}
            ),
            "output_tokens": usage.get("output_tokens"),
        }

    def _request(
        self, prompt: str, request_options: dict[str, Any], api_key: str | None
    ) -> urllib.request.Request:
        endpoint = self.endpoint()
        require_http_url(endpoint)
        body = self.body(prompt, request_options)
        if _adds_default_tier(self.model, request_options):
            body["service_tier"] = "default"
        return urllib.request.Request(
            endpoint,
            data=json.dumps(body).encode(),
            headers={
                "Content-Type": "application/json",
                **self.headers(api_key),
                **self.model.get("headers", {}),
            },
            method="POST",
        )

    def _read_reply(self, response: Any) -> dict[str, Any]:
        """Read a server-sent event stream to its end."""
        first_token_at: float | None = None
        content: list[str] = []
        usage: dict[str, Any] = {}
        models: list[Any] = []
        evidence: set[str] = set()
        stop_reasons: set[str] = set()
        response_bytes = 0
        while raw_line := response.readline(MAX_RESPONSE_BYTES - response_bytes + 1):
            response_bytes += len(raw_line)
            if response_bytes > MAX_RESPONSE_BYTES:
                raise ValueError("provider response exceeded the 8 MiB safety limit")
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            event = json.loads(payload)
            if not isinstance(event, dict):
                raise TypeError("provider stream event must be an object")
            text, event_usage = self.parse_event(event)
            evidence |= self.event_evidence(event)
            stop_reasons |= self.stop_reasons(event)
            models.append(self.event_model(event))
            usage.update(
                {key: value for key, value in event_usage.items() if value is not None}
            )
            if text is not None and not isinstance(text, str):
                raise ValueError("provider text delta must be a string")
            if text:
                if first_token_at is None:
                    first_token_at = time.perf_counter()
                content.append(text)
        if usage.pop("output_unknown", False):
            usage["output_tokens"] = None
        if self.requires_complete_stream and not self.completion_evidence <= evidence:
            raise ValueError("provider stream ended before a complete response")
        try:
            self._check_stop_reasons(stop_reasons)
        except StoppedEarly as exc:
            exc.usage = usage
            raise
        return {
            "first_token_at": first_token_at,
            "content": content,
            "usage": usage,
            "models": models,
        }

    def _reply_result(
        self,
        reply: dict[str, Any],
        attempt_started: float,
        request_options: dict[str, Any],
    ) -> dict[str, Any]:
        """The sample of a complete reply, without its attempt counts."""
        finished = time.perf_counter()
        first_token_at, content = reply["first_token_at"], reply["content"]
        output_tokens = reply["usage"].get("output_tokens")
        generation_seconds = finished - first_token_at if first_token_at else None
        # Some providers buffer the whole body server-side and burst it in one
        # or a few chunks at the end. The post-TTFT window is then transport
        # time, not generation speed, and would inflate throughput by orders
        # of magnitude. Report a rate only when the stream was observably
        # incremental.
        throughput = (
            output_tokens / generation_seconds
            if valid_token_count(output_tokens)
            and generation_seconds is not None
            and generation_seconds >= MIN_GENERATION_WINDOW_SECONDS
            and len(content) > 1
            else None
        )
        return {
            "ok": True,
            "latency_seconds": finished - attempt_started,
            "ttft_seconds": first_token_at - attempt_started
            if first_token_at
            else None,
            "output_tokens_per_second": throughput,
            **self._usage_fields(reply["usage"], request_options),
            "response_chars": sum(map(len, content)),
            "response": "".join(content),
            "observed_model": observed_model(reply["models"]),
            "error": None,
            "failure_category": None,
        }


TOOL_CALL_ERROR = (
    "provider returned a tool call; preflight checks text responses "
    "and does not execute tools"
)


def _stream_object(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise TypeError("provider stream contained a malformed object")
    return value

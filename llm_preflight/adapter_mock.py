"""Local synthetic requests and replies."""

from __future__ import annotations

from typing import Any

from .adapter_base import ProviderClient, TokenUsage
from .images import input_image_parts


class MockClient(ProviderClient):
    def endpoint(self) -> str:
        url: str = self.model["base_url"]
        return url

    def headers(self, api_key: str | None) -> dict[str, str]:
        return {}

    def body(self, prompt: str, options: dict[str, Any]) -> dict[str, Any]:
        return {"prompt": prompt, **options}

    def parse_event(self, event: dict[str, Any]) -> tuple[str | None, TokenUsage]:
        return event.get("text"), event.get("usage", {})

    def run(self, prompt: str, request_options: dict[str, Any]) -> dict[str, Any]:
        input_image_parts(request_options)
        response = str(
            self.model.get("response", request_options.get("response", "ok"))
        )
        input_tokens = max(1, len(prompt.split()))
        output_tokens = max(1, len(response.split()))
        return {
            "ok": True,
            "latency_seconds": float(self.model.get("latency_seconds", 0.001)),
            "ttft_seconds": float(self.model.get("ttft_seconds", 0.001)),
            "output_tokens_per_second": output_tokens
            / float(self.model.get("latency_seconds", 0.001)),
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "response_chars": len(response),
            "response": response,
            # The mock is not a provider; it reports no model.
            "observed_model": None,
            "error": None,
        }

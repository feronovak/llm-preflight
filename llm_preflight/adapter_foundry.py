"""Microsoft Foundry deployment requests and content filtering."""

from __future__ import annotations

from typing import Any

from .adapter_base import TokenUsage
from .adapter_native import NativeTextClient


class FoundryClient(NativeTextClient):
    """Microsoft Foundry's keyed v1 route: the request names the deployment."""

    def body(self, prompt: str, options: dict[str, Any]) -> dict[str, Any]:
        body = super().body(prompt, options)
        body["model"] = self.model.get("deployment") or self.model["model"]
        return body

    def parse_event(self, event: dict[str, Any]) -> tuple[str | None, TokenUsage]:
        choices = event.get("choices") if isinstance(event, dict) else None
        if isinstance(choices, list) and any(
            isinstance(c, dict) and c.get("finish_reason") == "content_filter"
            for c in choices
        ):
            raise ValueError(
                "Foundry content filter stopped the response (finish_reason "
                "content_filter)"
            )
        return super().parse_event(event)

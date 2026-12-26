"""Which models the generic text smoke adapter refuses."""

from __future__ import annotations

from typing import Any

_TEXT_SMOKE_TYPES = {"text-ready", "text-candidate", "text-chat", "unknown"}


class IncompatibleCatalogTypeError(ValueError):
    """A model is not eligible for the generic text smoke adapter."""


def incompatible_text_smoke_reason(model: dict[str, Any]) -> str | None:
    provider = str(model.get("provider") or "")
    name = str(model.get("model") or "").casefold()
    catalog_type = model.get("catalog_type")
    if provider == "typesafe" or "jev-" in name or catalog_type == "decision":
        return "incompatible_catalog_type"
    if catalog_type and catalog_type not in _TEXT_SMOKE_TYPES:
        return "incompatible_catalog_type"
    return None


def text_smoke_warnings(models: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Plan warnings for the models a live run would refuse."""
    return [
        {
            "provider": str(model.get("provider") or "openai_compatible"),
            "model": str(model.get("model")),
            "message": "not a text model; a live run refuses it",
        }
        for model in models
        if incompatible_text_smoke_reason(model)
    ]


def assert_text_smoke_models(models: list[dict[str, Any]]) -> None:
    blocked = [
        f"{model.get('provider', 'openai_compatible')}:{model.get('model')}"
        for model in models
        if incompatible_text_smoke_reason(model)
    ]
    if not blocked:
        return
    raise IncompatibleCatalogTypeError(
        "typed-decision and other non-text catalogue types are incompatible "
        "with the text smoke adapter: " + ", ".join(blocked)
    )

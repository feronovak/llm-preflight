"""Check a configuration without a generation request."""

from __future__ import annotations

import os
from datetime import date
from typing import Any

from . import clock
from . import plan as planning
from .catalog import resolve_models
from .client import validate_native_request_options
from .eligibility import incompatible_text_smoke_reason
from .model_data import active_label
from .pricing import owner_price_warnings, pricing_coverage_report
from .providers import bedrock_region, model_route_error, with_provider_defaults
from .retirements import (
    UNSETTLED_STATUSES,
    cleared_retirement,
    output_fields,
    retirement_report,
)


def native_request_error(
    config: dict[str, Any], models: list[dict[str, Any]], model: dict[str, Any]
) -> str | None:
    """The first request check that refuses a planned request, if any."""
    if message := model_route_error(model):
        return message
    try:
        for _, options in planning.budget_work(config, models):
            validate_native_request_options(model, options)
    except ValueError as exc:
        return str(exc)
    return None


def _credential_source(key_env: str, environment: dict[str, Any] | None) -> str:
    """Where the key variable's value comes from."""
    if not os.environ.get(key_env):
        return "missing"
    if environment and key_env in environment.get("before", set()):
        return "shell"
    if environment and key_env in environment.get("loaded", set()):
        return "env_file"
    return "shell"


def _model_check(
    config: dict[str, Any],
    models: list[dict[str, Any]],
    model: dict[str, Any],
    environment: dict[str, Any] | None,
) -> dict[str, Any]:
    """Whether this model's request, key, route and type let it run."""
    resolved = with_provider_defaults(model)
    failed = {"ok": False, "model": model["model"]}
    if message := native_request_error(config, models, model):
        return {**failed, "message": message}
    key_env = resolved.get("api_key_env")
    source = _credential_source(key_env, environment) if key_env else None
    if source == "missing":
        return {
            **failed,
            "message": f"environment variable {key_env} is not set",
            "credential_source": source,
        }
    if "base_url" not in resolved:
        return {**failed, "message": "base_url is required"}
    if incompatible_text_smoke_reason(model):
        return {
            **failed,
            "message": (
                "typed-decision and other non-text catalogue types are "
                "not eligible for the text smoke adapter"
            ),
        }
    return {
        "ok": True,
        "model": model["model"],
        "message": "configuration looks runnable",
        **({"credential_source": source} if source is not None else {}),
    }


def _warning(model: str, message: str, severity: str = "warning") -> dict[str, Any]:
    return {"ok": True, "severity": severity, "model": model, "message": message}


def _retirement_checks(
    models: list[dict[str, Any]], retirement: dict[str, Any], today: date
) -> list[dict[str, Any]]:
    """The retirement checks; adds the output fields to each report entry."""
    checks = []
    # One verdict per model, in order.
    for model, entry in zip(models, retirement["models"], strict=False):
        entry.update(
            output_fields(
                entry["provider"],
                entry["model"],
                entry,
                today,
                bedrock_region(model.get("base_url")),
            )
        )
        name = f"{entry['provider']}:{entry['model']}"
        if message := cleared_retirement(name, entry):
            checks.append(_warning(entry["model"], message))
    for entry in retirement["models"]:
        if entry["status"] == "retired":
            checks.append(
                {
                    "ok": False,
                    "model": entry["model"],
                    "message": f"{entry['reason']}; {entry['next_step']}",
                }
            )
        elif entry["status"] in UNSETTLED_STATUSES:
            message = f"{entry['reason']}; {entry['next_step']}"
            checks.append(_warning(entry["model"], message))
    return checks


def doctor_report(
    config: dict[str, Any],
    environment: dict[str, Any] | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    today = today or clock.today_utc()
    try:
        models = resolve_models(config, today=today)
    except ValueError as exc:
        return {
            "ok": False,
            "models": 0,
            "checks": [{"ok": False, "message": str(exc)}],
        }
    pricing_coverage = pricing_coverage_report(
        models,
        today,
        require_current_pricing=bool(config.get("require_current_pricing")),
    )
    checks = [_model_check(config, models, model, environment) for model in models]
    checks += [
        _warning(warning["model"], warning["message"], warning["severity"])
        for warning in (
            *pricing_coverage["warnings"],
            *owner_price_warnings(config.get("models", []), models),
        )
    ]
    retirement = retirement_report(models, today)
    checks += _retirement_checks(models, retirement, today)
    report = {
        "ok": all(check["ok"] for check in checks),
        "models": len(models),
        "checks": checks,
        "pricing_coverage": pricing_coverage,
        "retirement": retirement,
        "models_data": active_label(),
    }
    if environment is not None:
        report["environment"] = {
            "source": environment["source"],
            "path": environment["path"],
            "status": environment.get("status", "not_checked"),
        }
    return report

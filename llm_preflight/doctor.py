"""Check a configuration without a generation request."""

from __future__ import annotations

import os
from datetime import date
from typing import Any

from . import clock
from . import plan as planning
from .catalog import resolve_models
from .client import PROVIDER_DEFAULTS, validate_native_request_options
from .eligibility import incompatible_text_smoke_reason
from .model_data import active_label
from .pricing import owner_price_warnings, pricing_coverage_report
from .providers import bedrock_region, model_route_error
from .retirements import cleared_retirement, output_fields, retirement_report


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


def doctor_report(
    config: dict[str, Any],
    environment: dict[str, Any] | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    checks = []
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
    for model in models:
        provider = model.get("provider", "openai_compatible")
        resolved = {**PROVIDER_DEFAULTS.get(provider, {}), **model}
        if message := native_request_error(config, models, model):
            checks.append({"ok": False, "model": model["model"], "message": message})
            continue
        key_env = resolved.get("api_key_env")
        credential_source = None
        if key_env:
            if not os.environ.get(key_env):
                credential_source = "missing"
            elif environment and key_env in environment.get("before", set()):
                credential_source = "shell"
            elif environment and key_env in environment.get("loaded", set()):
                credential_source = "env_file"
            else:
                credential_source = "shell"
        if key_env and credential_source == "missing":
            checks.append(
                {
                    "ok": False,
                    "model": model["model"],
                    "message": f"environment variable {key_env} is not set",
                    "credential_source": credential_source,
                }
            )
        elif "base_url" not in resolved:
            checks.append(
                {
                    "ok": False,
                    "model": model["model"],
                    "message": "base_url is required",
                }
            )
        elif incompatible_text_smoke_reason(model):
            checks.append(
                {
                    "ok": False,
                    "model": model["model"],
                    "message": (
                        "typed-decision and other non-text catalogue types are "
                        "not eligible for the text smoke adapter"
                    ),
                }
            )
        else:
            checks.append(
                {
                    "ok": True,
                    "model": model["model"],
                    "message": "configuration looks runnable",
                    **(
                        {"credential_source": credential_source}
                        if credential_source is not None
                        else {}
                    ),
                }
            )
    for warning in pricing_coverage["warnings"]:
        checks.append(
            {
                "ok": True,
                "severity": warning["severity"],
                "model": warning["model"],
                "message": warning["message"],
            }
        )
    for warning in owner_price_warnings(config.get("models", []), models):
        checks.append(
            {
                "ok": True,
                "severity": warning["severity"],
                "model": warning["model"],
                "message": warning["message"],
            }
        )
    retirement = retirement_report(models, today)
    # One verdict per model, in order.
    for model, entry in zip(models, retirement["models"]):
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
            checks.append(
                {
                    "ok": True,
                    "severity": "warning",
                    "model": entry["model"],
                    "message": message,
                }
            )
    for entry in retirement["models"]:
        if entry["status"] == "retired":
            checks.append(
                {
                    "ok": False,
                    "model": entry["model"],
                    "message": f"{entry['reason']}; {entry['next_step']}",
                }
            )
        elif entry["status"] in {"retiring", "stale", "alias_unmapped"}:
            checks.append(
                {
                    "ok": True,
                    "severity": "warning",
                    "model": entry["model"],
                    "message": f"{entry['reason']}; {entry['next_step']}",
                }
            )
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

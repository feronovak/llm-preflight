"""Bounded local approval receipts that never authorize provider work."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import clock
from . import plan as planning
from .private_files import write_private_text
from .redaction import without_credentials
from .retirements import without_models_data

if TYPE_CHECKING:
    from .shapes import Plan

V1_KIND = "llm-preflight-approval-receipt"


def create_approval_receipt(
    plan: Plan, *, note: str, expires_at: str, now: datetime | None = None
) -> dict[str, Any]:
    """Record a human-reviewed plan without granting execution authority."""
    if not isinstance(note, str) or not note.strip():
        raise ValueError("approval note must be a non-empty string")
    current = now or clock.now_utc()
    expiry = parse_timestamp(expires_at, "approval expiry")
    if expiry <= current:
        raise ValueError("approval expiry must be in the future")
    return {
        "schema_version": 1,
        "kind": V1_KIND,
        "created_at": current.isoformat(),
        "expires_at": expiry.isoformat(),
        "note": note.strip(),
        "plan_sha256": plan_sha256(plan),
        "bounds": _bounds(plan),
        "recorded_human_approval": True,
        "authorizes_paid_run": False,
    }


def verify_approval_receipt(
    receipt: Any, plan: Plan, *, now: datetime | None = None
) -> dict[str, Any]:
    """Check receipt integrity against the current plan and wall-clock expiry."""
    if (
        not isinstance(receipt, dict)
        or receipt.get("schema_version") != 1
        or receipt.get("kind") != V1_KIND
    ):
        return _verification("invalid", "receipt schema is not supported")
    try:
        expiry = parse_timestamp(receipt.get("expires_at"), "receipt expiry")
    except ValueError:
        return _verification("invalid", "receipt expiry is invalid")
    current = now or clock.now_utc()
    if expiry <= current:
        return _verification("expired", "receipt has expired")
    if receipt.get("plan_sha256") != plan_sha256(plan):
        return _verification(
            "mismatch", "receipt does not match the current no-spend plan"
        )
    if receipt.get("bounds") != _bounds(plan):
        return _verification("mismatch", "receipt bounds differ from the plan's")
    return _verification(
        "recorded", "receipt matches the current no-spend plan and has not expired"
    )


def _bounds(plan: Plan) -> dict[str, Any]:
    """The request and cost limits a receipt records and checks."""
    return {
        "possible_requests": plan.get("possible_requests"),
        "maximum_estimated_cost_usd": plan.get("maximum_estimated_cost_usd"),
    }


def write_approval_receipt(
    path: Path,
    receipt: dict[str, Any],
    *,
    replace: bool,
    replace_flag: str = "--replace-approval-receipt",
) -> None:
    """Write one local receipt atomically with owner-only permissions."""
    if path.exists() and not replace:
        raise ValueError(f"approval receipt already exists: {path}; use {replace_flag}")
    _write_json_atomic(path, receipt, label="approval receipt")


def load_approval_receipt(path: Path) -> dict[str, Any]:
    """Read a local receipt without interpreting it as execution authority."""
    if path.is_symlink():
        raise ValueError("approval receipt path must not be a symbolic link")
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(  # noqa: TRY004 - public receipt-validation error
            "approval receipt must be a JSON object"
        )
    return payload


def _verification(state: str, reason: str) -> dict[str, Any]:
    return {
        "ok": state == "recorded",
        "state": state,
        "reason": reason,
        "authorizes_paid_run": False,
    }


def parse_timestamp(value: Any, label: str) -> datetime:
    """A timezone-qualified ISO-8601 timestamp in UTC; `label` names it when not."""
    if not isinstance(value, str) or not value:
        raise ValueError(f"{label} must be an ISO-8601 timestamp")
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{label} must be an ISO-8601 timestamp") from exc
    if timestamp.tzinfo is None:
        raise ValueError(f"{label} must include a timezone")
    try:
        return timestamp.astimezone(timezone.utc)
    except OverflowError as exc:
        raise ValueError(f"{label} is outside the supported date range") from exc


def _fingerprint(value: Any) -> str:
    encoded = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(encoded.encode()).hexdigest()


def plan_sha256(plan: Plan) -> str:
    """The plan hash a receipt records and checks."""
    return _fingerprint(_hashed_plan(without_credentials(plan)))


def _without(value: Mapping[str, Any], *names: str) -> dict[str, Any]:
    return {key: item for key, item in value.items() if key not in names}


def _hashed_plan(plan: Plan) -> dict[str, Any]:
    """A copy of the plan without what a date-only data refresh changes.

    Only the fields named here are removed, so a new plan field is bound by
    default. Prices, tiers, sources, retirement dates, replacements, statuses,
    requests, costs, caps and tests all stay. `unknown_cost_reason` is left out
    so that receipts written before it existed still match.
    """
    hashed = _without(plan, "pricing_coverage", "unknown_cost_reason")
    if "models" in hashed:
        hashed["models"] = [_hashed_model(model) for model in hashed["models"]]
    if "pricing_warnings" in hashed:
        hashed["pricing_warnings"] = [
            _without(warning, "as_of")
            for warning in hashed["pricing_warnings"]
            if warning.get("code") == "owner_price_ignored"
        ]
    if "retirements" in hashed:
        retirements = _without(hashed["retirements"], "decision", "summary", "snapshot")
        retirements["models"] = [
            _hashed_verdict(verdict) for verdict in retirements.get("models", [])
        ]
        if "next_commands" in retirements:
            retirements["next_commands"] = [
                without_models_data(command) for command in retirements["next_commands"]
            ]
        hashed["retirements"] = retirements
    if "budget_limits" in hashed:
        limits = hashed["budget_limits"]
        hashed["budget_limits"] = {
            **limits,
            "violations": [
                v
                for v in limits.get("violations", [])
                if v != planning.COVERAGE_REFUSAL
            ],
        }
    return hashed


def _hashed_model(model: dict[str, Any]) -> dict[str, Any]:
    metadata = model.get("pricing_metadata")
    if not isinstance(metadata, dict):
        return model
    # `prompt_sizes` says how the price was read; the tiers it brings are hashed.
    hashed = _without(metadata, "as_of", "refreshed_at", "prompt_sizes")
    return {**model, "pricing_metadata": hashed}


def _hashed_verdict(verdict: dict[str, Any]) -> dict[str, Any]:
    """One retirement verdict as hashed: no review date, text, `matched_id` or
    models data path in `next_command`."""
    hashed = _without(verdict, "as_of", "reason", "next_step", "decision", "matched_id")
    if hashed.get("status") == "stale":
        hashed["status"] = "active"
    if "next_command" in hashed:
        hashed["next_command"] = without_models_data(hashed["next_command"])
    return hashed


def _write_json_atomic(path: Path, payload: dict[str, Any], *, label: str) -> None:
    write_private_text(path, json.dumps(payload, indent=2) + "\n", label=label)

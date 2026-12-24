"""Bounded local approval receipts that never authorize provider work."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from . import plan as planning
from .private_files import require_fcntl, write_private_text
from .redaction import without_credentials

V1_KIND = "llm-preflight-approval-receipt"
STANDING_KIND = "llm-preflight-standing-approval"
LEDGER_KIND = "llm-preflight-canary-ledger"
PERIOD = "calendar-month-utc"
MAX_VALIDITY_MONTHS = 12


def create_approval_receipt(
    plan: dict[str, Any], *, note: str, expires_at: str, now: datetime | None = None
) -> dict[str, Any]:
    """Record a human-reviewed plan without granting execution authority."""
    if not isinstance(note, str) or not note.strip():
        raise ValueError("approval note must be a non-empty string")
    current = now or datetime.now(timezone.utc)
    expiry = _timestamp(expires_at, "approval expiry")
    if expiry <= current:
        raise ValueError("approval expiry must be in the future")
    return {
        "schema_version": 1,
        "kind": V1_KIND,
        "created_at": current.isoformat(),
        "expires_at": expiry.isoformat(),
        "note": note.strip(),
        "plan_sha256": _plan_sha256(plan),
        "bounds": {
            "possible_requests": plan.get("possible_requests"),
            "maximum_estimated_cost_usd": plan.get("maximum_estimated_cost_usd"),
        },
        "recorded_human_approval": True,
        "authorizes_paid_run": False,
    }


def verify_approval_receipt(
    receipt: Any, plan: dict[str, Any], *, now: datetime | None = None
) -> dict[str, Any]:
    """Check receipt integrity against the current plan and wall-clock expiry."""
    if (
        not isinstance(receipt, dict)
        or receipt.get("schema_version") != 1
        or receipt.get("kind") != V1_KIND
    ):
        return _verification("invalid", "receipt schema is not supported")
    try:
        expiry = _timestamp(receipt.get("expires_at"), "receipt expiry")
    except ValueError:
        return _verification("invalid", "receipt expiry is invalid")
    current = now or datetime.now(timezone.utc)
    if expiry <= current:
        return _verification("expired", "receipt has expired")
    if receipt.get("plan_sha256") != _plan_sha256(plan):
        return _verification(
            "mismatch", "receipt does not match the current no-spend plan"
        )
    return _verification(
        "recorded", "receipt matches the current no-spend plan and has not expired"
    )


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


def write_json_artifact(
    path: Path,
    payload: dict[str, Any],
    *,
    label: str,
    replace: bool,
    replace_flag: str = "--replace",
) -> None:
    """Write one local JSON artifact atomically with owner-only permissions."""
    if path.exists() and not replace:
        raise ValueError(f"{label} already exists: {path}; use {replace_flag}")
    _write_json_atomic(path, payload, label=label)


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


def _timestamp(value: Any, label: str) -> datetime:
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


def _plan_sha256(plan: dict[str, Any]) -> str:
    """The plan hash a receipt records and checks."""
    return _fingerprint(_hashed_plan(without_credentials(plan)))


def _without(value: dict[str, Any], *names: str) -> dict[str, Any]:
    return {key: item for key, item in value.items() if key not in names}


def _hashed_plan(plan: dict[str, Any]) -> dict[str, Any]:
    """A copy of the plan without what a date-only data refresh changes.

    Only the fields named here are removed, so a new plan field is bound by
    default. Prices, tiers, sources, retirement dates, replacements, statuses,
    requests, costs, caps and tests all stay.
    """
    hashed = _without(plan, "pricing_coverage", "smoke_eligibility")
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
    return {**model, "pricing_metadata": _without(metadata, "as_of", "refreshed_at")}


def _hashed_verdict(verdict: dict[str, Any]) -> dict[str, Any]:
    """One retirement verdict as hashed: no review date, text or `matched_id`."""
    hashed = _without(verdict, "as_of", "reason", "next_step", "decision", "matched_id")
    if hashed.get("status") == "stale":
        hashed["status"] = "active"
    return hashed


def _write_json_atomic(path: Path, payload: dict[str, Any], *, label: str) -> None:
    write_private_text(path, json.dumps(payload, indent=2) + "\n", label=label)


def _money(value: Any, label: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(f"{label} must be a number")  # noqa: TRY004
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        raise ValueError(f"{label} must be a number") from None
    if not amount.is_finite() or amount < 0:
        raise ValueError(f"{label} must be a finite number of at least 0")
    return amount


def _count(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{label} must be a whole number of at least 1")
    return value


def _add_months(moment: datetime, months: int) -> datetime:
    index = moment.year * 12 + moment.month - 1 + months
    year, month = divmod(index, 12)
    month += 1
    day = moment.day
    while True:
        try:
            return moment.replace(year=year, month=month, day=day)
        except ValueError:
            day -= 1


def period_max_runs(
    per_run_requests: Any,
    per_run_cost_usd: Any,
    period_max_requests: Any,
    period_ceiling_usd: Any,
) -> int:
    """Whole runs a period fits, each counted at its retry-expanded worst case."""
    requests = _count(per_run_requests, "possible requests per run")
    limit = _count(period_max_requests, "period max requests")
    if per_run_cost_usd is None:
        raise ValueError(
            "the plan has no maximum estimated cost, so no run can be bounded"
        )
    cost = _money(per_run_cost_usd, "maximum estimated cost per run")
    ceiling = _money(period_ceiling_usd, "period ceiling")
    if ceiling <= 0:
        raise ValueError("period ceiling must be greater than 0")
    runs = limit // requests
    if cost > 0:
        try:
            runs = min(runs, int(ceiling // cost))
        except InvalidOperation:
            raise ValueError(
                "period ceiling is too large for the per-run cost"
            ) from None
    if runs < 1:
        raise ValueError(
            "the period bounds do not fit one run at its worst case; raise the "
            "period ceiling or the period request limit"
        )
    return runs


def create_standing_approval(
    plan: dict[str, Any],
    fingerprints: dict[str, Any],
    *,
    period_ceiling_usd: Any,
    period_max_requests: Any,
    note: str,
    expires_at: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Record a human-reviewed monthly spend bound; it never authorizes a run."""
    if not isinstance(note, str) or not note.strip():
        raise ValueError("approval note must be a non-empty string")
    current = now or datetime.now(timezone.utc)
    expiry = _timestamp(expires_at, "approval expiry")
    if expiry <= current:
        raise ValueError("approval expiry must be in the future")
    if expiry > _add_months(current, MAX_VALIDITY_MONTHS):
        raise ValueError(
            f"approval expiry must be at most {MAX_VALIDITY_MONTHS} months away"
        )
    runs = period_max_runs(
        plan.get("possible_requests"),
        plan.get("maximum_estimated_cost_usd"),
        period_max_requests,
        period_ceiling_usd,
    )
    return {
        "schema_version": 1,
        "kind": STANDING_KIND,
        "plan_sha256": _plan_sha256(plan),
        "contract_sha256": fingerprints["contract_sha256"],
        "routes_sha256": fingerprints["routes_sha256"],
        "selection_sha256": fingerprints["selection_sha256"],
        "bounds": {
            "possible_requests_per_run": plan["possible_requests"],
            "maximum_estimated_cost_usd_per_run": plan["maximum_estimated_cost_usd"],
            "period": PERIOD,
            "period_max_requests": period_max_requests,
            "period_ceiling_usd": period_ceiling_usd,
            "period_max_runs": runs,
        },
        "created_at": current.isoformat(),
        "expires_at": expiry.isoformat(),
        "note": note.strip(),
        "recorded_human_approval": True,
        "authorizes_paid_run": False,
    }


def verify_standing_approval(
    receipt: Any,
    plan: dict[str, Any],
    fingerprints: dict[str, Any],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Check a standing approval against the current plan, fingerprints and clock."""
    if (
        not isinstance(receipt, dict)
        or receipt.get("schema_version") != 1
        or receipt.get("kind") != STANDING_KIND
        or not isinstance(receipt.get("bounds"), dict)
    ):
        return _verification("invalid", "standing approval schema is not supported")
    bounds = receipt["bounds"]
    current = now or datetime.now(timezone.utc)
    try:
        expiry = _timestamp(receipt.get("expires_at"), "approval expiry")
        created = _timestamp(receipt.get("created_at"), "approval creation")
        if created > current:
            raise ValueError("approval is dated in the future")
        if expiry > _add_months(created, MAX_VALIDITY_MONTHS):
            raise ValueError("approval is valid for more than 12 months")
        if bounds.get("period") != PERIOD or bounds.get("period_max_runs") != (
            period_max_runs(
                bounds.get("possible_requests_per_run"),
                bounds.get("maximum_estimated_cost_usd_per_run"),
                bounds.get("period_max_requests"),
                bounds.get("period_ceiling_usd"),
            )
        ):
            raise ValueError("approval bounds are inconsistent")
    except ValueError:
        return _verification("invalid", "standing approval is malformed")
    if expiry <= current:
        return _verification("expired", "standing approval has expired")
    expected = {
        "plan_sha256": _plan_sha256(plan),
        "contract_sha256": fingerprints["contract_sha256"],
        "routes_sha256": fingerprints["routes_sha256"],
        "selection_sha256": fingerprints["selection_sha256"],
    }
    changed = [key for key, value in expected.items() if receipt.get(key) != value]
    if bounds.get("possible_requests_per_run") != plan.get("possible_requests"):
        changed.append("possible_requests_per_run")
    if bounds.get("maximum_estimated_cost_usd_per_run") != plan.get(
        "maximum_estimated_cost_usd"
    ):
        changed.append("maximum_estimated_cost_usd_per_run")
    if changed:
        return _verification(
            "mismatch",
            "standing approval no longer matches the current run: "
            + ", ".join(changed),
        )
    return _verification(
        "recorded", "standing approval matches the current run and has not expired"
    )


def standing_approval_plan_date(receipt: dict[str, Any]) -> date:
    """The UTC day the approval's plan is built for, at creation and every check.

    The plan carries date-driven statuses (price staleness, retirement dates).
    Building it for this day each time keeps a snapshot going stale from voiding
    the approval, while a price, model, request or test change still does.
    """
    return _timestamp(receipt.get("created_at"), "approval creation").date()


def standing_approval_sha256(receipt: dict[str, Any]) -> str:
    """The digest a ledger binds to; any edit to the approval changes it."""
    return _fingerprint(receipt)


def start_ledger(approval_sha256: str) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "kind": LEDGER_KIND,
        "approval_sha256": approval_sha256,
        "months": {},
    }


def reserve_run(
    ledger: dict[str, Any],
    receipt: dict[str, Any],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return the ledger with one worst-case run counted, or refuse.

    Pure: the caller writes the result before any provider request is sent.
    """
    bounds = receipt["bounds"]
    if ledger.get("approval_sha256") != standing_approval_sha256(receipt):
        raise ValueError("ledger belongs to a different approval")
    month = (
        (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m")
    )
    entry = _ledger_entry(ledger.get("months", {}).get(month))
    cost = entry["cost"] + _money(
        bounds["maximum_estimated_cost_usd_per_run"], "per-run cost"
    )
    requests = entry["requests"] + bounds["possible_requests_per_run"]
    runs = entry["runs"] + 1
    if (
        runs > bounds["period_max_runs"]
        or requests > bounds["period_max_requests"]
        or cost > _money(bounds["period_ceiling_usd"], "period ceiling")
    ):
        raise ValueError(f"the {month} spend bound is used up; no run is allowed")
    months = {
        **ledger["months"],
        month: {
            "runs": runs,
            "requests": requests,
            "max_estimated_cost_usd": str(cost),
        },
    }
    return {**ledger, "months": months}


def _ledger_entry(entry: Any) -> dict[str, Any]:
    if entry is None:
        return {"runs": 0, "requests": 0, "cost": Decimal(0)}
    if not isinstance(entry, dict):
        raise ValueError("ledger entry is malformed")  # noqa: TRY004
    for key in ("runs", "requests"):
        count = entry.get(key)
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise ValueError("ledger entry is malformed")
    return {
        "runs": entry["runs"],
        "requests": entry["requests"],
        "cost": _money(entry.get("max_estimated_cost_usd"), "ledger cost"),
    }


def reserve_and_write(
    path: Path,
    receipt: dict[str, Any],
    *,
    start: bool,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Count one run in the ledger file, written before the run's first request.

    A missing ledger fails closed; only `start` creates one, and never over an
    existing file.
    """
    sha = standing_approval_sha256(receipt)
    with _ledger_lock(path):
        if start:
            if path.exists():
                raise ValueError(
                    f"ledger already exists: {path}; refusing to restart it"
                )
            ledger = start_ledger(sha)
        else:
            ledger = _load_ledger(path)
        updated = reserve_run(ledger, receipt, now=now)
        _write_json_atomic(path, updated, label="ledger")
    return updated


@contextmanager
def _ledger_lock(path: Path) -> Iterator[None]:
    """Hold an exclusive lock so two runs cannot both take the last slot."""
    fcntl = require_fcntl()

    if path.is_symlink():
        raise ValueError("ledger path must not be a symbolic link")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = path.with_name(f".{path.name}.lock")
    if lock_path.is_symlink():
        raise ValueError("ledger lock path must not be a symbolic link")
    descriptor = os.open(lock_path, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def _load_ledger(path: Path) -> dict[str, Any]:
    if path.is_symlink():
        raise ValueError("ledger path must not be a symbolic link")
    if not path.exists():
        raise ValueError(
            f"ledger not found: {path}; it is started only with --start-ledger"
        )
    ledger = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(ledger, dict)
        or ledger.get("schema_version") != 1
        or ledger.get("kind") != LEDGER_KIND
        or not isinstance(ledger.get("months"), dict)
    ):
        raise ValueError("ledger is not a supported canary ledger")
    return ledger

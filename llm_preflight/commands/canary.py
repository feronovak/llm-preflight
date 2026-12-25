"""`canary`: contract runs under a standing spend approval."""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .. import canary, reporting, runner
from .. import plan as planning
from .. import retirements as retirement_data
from ..approval import (
    create_standing_approval,
    reserve_and_write,
    standing_approval_plan_date,
    verify_standing_approval,
    write_approval_receipt,
    write_json_artifact,
)
from ..attestation import DEFAULT_SELECTION, current_fingerprints
from ..config import (
    canonical_test_selector,
    load_prepared_config,
    require_prompt_selection,
    selected_profiles,
)
from ..contracts import (
    check_contract,
    contract_fixtures_declared,
    selection_fingerprint,
)
from ..redaction import redact_secrets
from . import common


def canary_main(argv: list[str]) -> None:
    parser = common.Parser(
        prog=f"{common.display_command()} canary",
        description="Scheduled contract runs under a standing spend approval",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    approve = commands.add_parser(
        "approve",
        help="record a standing monthly spend approval; sends no request",
    )
    approve.add_argument("config", type=Path, help="the frozen benchmark config")
    approve.add_argument("--approval", type=Path, required=True, help="approval file")
    approve.add_argument(
        "--period-ceiling-usd", type=float, required=True, help="USD per UTC month"
    )
    approve.add_argument(
        "--period-max-requests", type=int, required=True, help="requests per UTC month"
    )
    approve.add_argument("--note", required=True, help="human review note")
    approve.add_argument(
        "--expires-at",
        required=True,
        help="timezone-qualified ISO-8601 expiry, at most 12 months away",
    )
    approve.add_argument("--tests", help="test profiles the scheduled run selects")
    approve.add_argument(
        "--replace", action="store_true", help="replace an existing approval file"
    )
    run = commands.add_parser(
        "run",
        help="run the frozen config and compare its shape with the baseline",
    )
    run.add_argument("config", type=Path, help="the frozen benchmark config")
    run.add_argument("--baseline", type=Path, required=True, help="accepted baseline")
    run.add_argument("--approval", type=Path, help="standing approval (paid routes)")
    run.add_argument("--ledger", type=Path, help="monthly ledger (paid routes)")
    run.add_argument(
        "--start-ledger",
        action="store_true",
        help="create the ledger for this approval; never over an existing file",
    )
    run.add_argument("--tests", help="test profiles to run, as approved")
    run.add_argument("--env-file", type=Path, help="env file with provider keys")
    run.add_argument("--no-env-file", action="store_true", help="load no env file")
    run.add_argument("--output-dir", type=Path, help="result directory")
    run.add_argument(
        "--fingerprint-out", type=Path, help="write this run's fingerprint here"
    )
    run.add_argument("--replace", action="store_true", help="replace the fingerprint")
    run.add_argument("--format", choices=_CANARY_FORMATS, default="text")
    run.add_argument("--ci", action="store_true", help="exit 1 on drift, 3 if unclear")
    accept = commands.add_parser(
        "accept", help="write a fingerprint as the accepted baseline; no request"
    )
    accept.add_argument("fingerprint", type=Path, help="fingerprint from canary run")
    accept.add_argument("--baseline", type=Path, required=True, help="baseline file")
    accept.add_argument(
        "--replace", action="store_true", help="replace an existing baseline"
    )
    compare = commands.add_parser(
        "compare", help="compare two fingerprints offline; exit 0, 1 or 3"
    )
    compare.add_argument("baseline", type=Path)
    compare.add_argument("current", type=Path)
    compare.add_argument("--format", choices=_CANARY_FORMATS, default="text")
    args = parser.parse_args(argv)
    {
        "approve": _canary_approve,
        "run": _canary_run,
        "accept": _canary_accept,
        "compare": _canary_compare,
    }[args.command](args)


_CANARY_FORMATS = ("text", "json", "markdown")


def _canary_fingerprints(
    path: Path, tests_arg: str | None
) -> tuple[dict[str, Any], str | None]:
    """The run's fingerprints and the canonical test selector they were built for."""
    tests = canonical_test_selector(tests_arg) if tests_arg else None
    fingerprints = current_fingerprints(path, {"tests": tests})
    selection = {
        **DEFAULT_SELECTION,
        "tests": tests,
        "repetitions": fingerprints["repetitions"],
    }
    fingerprints["selection_sha256"] = selection_fingerprint(selection)
    return fingerprints, tests


def _canary_approve(args: argparse.Namespace) -> None:
    fingerprints, _tests = _canary_fingerprints(args.config, args.tests)
    config = load_prepared_config(args.config)
    require_prompt_selection(config, args.tests or config.get("profiles"))
    now = datetime.now(timezone.utc)
    plan = planning.dry_run_plan(config, args.tests, today=now.date())
    print(redact_secrets(reporting.format_dry_run_plan(plan)), end="")
    if plan["budget_limits"]["violations"]:
        raise ValueError(plan["budget_limits"]["violations"][0])
    receipt = create_standing_approval(
        plan,
        fingerprints,
        period_ceiling_usd=args.period_ceiling_usd,
        period_max_requests=args.period_max_requests,
        note=args.note,
        expires_at=args.expires_at,
        now=now,
    )
    write_approval_receipt(
        args.approval, receipt, replace=args.replace, replace_flag="--replace"
    )
    bounds = receipt["bounds"]
    print(
        f"Wrote standing approval {args.approval}: up to "
        f"{bounds['period_max_runs']} run(s) per UTC month, each "
        f"{bounds['possible_requests_per_run']} request(s) and up to "
        f"${bounds['maximum_estimated_cost_usd_per_run']} at worst, until "
        f"{receipt['expires_at']}. No request was sent."
    )


def _canary_load(path: Path, label: str) -> dict[str, Any]:
    if path.is_symlink():
        raise ValueError(f"{label} path must not be a symbolic link")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON object")  # noqa: TRY004
    return value


def _canary_emit(report: dict[str, Any], args: argparse.Namespace, ci: bool) -> None:
    print(redact_secrets(canary.format_report(report, args.format)), end="")
    if ci and canary.EXIT_CODES[report["verdict"]]:
        raise SystemExit(canary.EXIT_CODES[report["verdict"]])


def _canary_refusal(
    config: dict[str, Any],
    args: argparse.Namespace,
    fingerprints: dict[str, Any],
    approval: dict[str, Any] | None,
) -> str | None:
    """Why a paid run may not start, before any request or ledger slot."""
    if approval is None:
        return "no standing approval was given for a paid route"
    plan = planning.dry_run_plan(
        config, args.tests, today=standing_approval_plan_date(approval)
    )
    verification = verify_standing_approval(approval, plan, fingerprints)
    if not verification["ok"]:
        return f"standing approval {verification['state']}: {verification['reason']}"
    if args.ledger is None:
        return "no ledger was given for a paid route"
    return None


class _LedgerRefused(Exception):
    """The ledger allows no further run this month."""


def _canary_run(args: argparse.Namespace) -> None:
    args.output_dir = args.output_dir or Path("results")
    if args.no_env_file and args.env_file:
        raise ValueError("--no-env-file cannot be combined with --env-file")
    fingerprints, tests = _canary_fingerprints(args.config, args.tests)
    contract = canary.contract_of(fingerprints, fingerprints["selection_sha256"])
    baseline = _canary_baseline(args)
    config = load_prepared_config(args.config)
    approval = _canary_load_optional(args.approval)
    paid = any(model.get("provider") != "mock" for model in config["models"])
    if args.fingerprint_out and args.fingerprint_out.exists() and not args.replace:
        raise ValueError(
            f"fingerprint already exists: {args.fingerprint_out}; use --replace"
        )
    if args.fingerprint_out:
        common.require_writable_file(
            args.fingerprint_out, "--fingerprint-out", replaced=True
        )
    if "prompt" not in config and not selected_profiles(config, tests):
        raise ValueError("select a custom prompt before running the benchmark")
    planning.check_budget(planning.config_with_profiles(config, tests))
    reason = _canary_refusal(config, args, fingerprints, approval) if paid else None
    different = canary.incomparable(baseline, contract) if baseline else []
    if reason is None and different:
        reason = "incomparable contract: " + ", ".join(different)
    if reason is None and paid:
        common.load_config_env_file(args.config, args, config)
    if reason is not None:
        _canary_emit(canary.blocked_report(reason), args, args.ci)
        return
    # After the refusals, so they stay inconclusive, and before a monthly run.
    if contract_fixtures_declared(config) and not check_contract(config)["ok"]:
        raise ValueError(
            "validation fixtures failed; run --contract-check to inspect the contract"
        )
    config["_source_config_path"] = str(args.config.resolve())
    observer = canary.Observer(config["models"])
    selection = {
        "prompt": None,
        "tests": tests,
        "environment": None,
        "migration_check": False,
        "smoke": False,
    }

    def reserve_run() -> None:
        # Only a run that holds the folder lock may use one of the month's runs.
        if paid and approval is not None:
            try:
                reserve_and_write(args.ledger, approval, start=args.start_ledger)
            except ValueError as exc:
                raise _LedgerRefused(f"ledger: {exc}") from exc

    try:
        result, _path = runner.paid_run(
            config,
            args.output_dir,
            profile_selector=tests,
            selection=selection,
            observe_sample=observer,
            before_requests=reserve_run,
        )
    except _LedgerRefused as refused:
        _canary_emit(canary.blocked_report(str(refused)), args, args.ci)
        return
    except runner.RunStopped as stopped:
        common.end_stopped(stopped)
    except runner.SaveFailed as failed:
        common.end_unsaved(failed)
    fingerprint = canary.build_fingerprint(result, observer, contract)
    if args.fingerprint_out:
        write_json_artifact(
            args.fingerprint_out,
            fingerprint,
            label="fingerprint",
            replace=args.replace,
        )
    today = planning.dry_run_plan(config, args.tests, today=retirement_data.today_utc())
    status = {key: today[key] for key in ("pricing_coverage", "retirements")}
    report = (
        canary.compare(baseline, fingerprint)
        if baseline
        else canary.blocked_report(
            "no baseline yet; review the fingerprint, then run `canary accept`"
        )
    )
    report = canary.with_status(report, status)
    _canary_emit(report, args, args.ci)


def _canary_baseline(args: argparse.Namespace) -> dict[str, Any] | None:
    """The accepted baseline, or None for a seeding run that writes a fingerprint."""
    if not args.baseline.exists():
        if not args.fingerprint_out:
            raise ValueError(
                f"baseline not found: {args.baseline}; a seeding run needs "
                "--fingerprint-out"
            )
        return None
    baseline = canary.validate_fingerprint(
        _canary_load(args.baseline, "baseline"), "baseline"
    )
    canary.tolerance_of(baseline)
    return baseline


def _canary_load_optional(path: Path | None) -> dict[str, Any] | None:
    return _canary_load(path, "standing approval") if path else None


def _canary_accept(args: argparse.Namespace) -> None:
    fingerprint = canary.validate_fingerprint(
        _canary_load(args.fingerprint, "fingerprint"), "fingerprint"
    )
    write_json_artifact(
        args.baseline,
        canary.accepted_baseline(fingerprint),
        label="baseline",
        replace=args.replace,
    )
    print(f"Wrote baseline {args.baseline}. No request was sent.")


def _canary_compare(args: argparse.Namespace) -> None:
    report = canary.compare(
        _canary_load(args.baseline, "baseline"),
        _canary_load(args.current, "current fingerprint"),
    )
    _canary_emit(report, args, True)

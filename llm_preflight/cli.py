from __future__ import annotations

import argparse
import importlib
import json
import os
import shlex
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NamedTuple

from . import (
    __version__,
    canary,
    constants,
    doctor,
    env,
    model_data,
    redaction,
    reporting,
    runner,
)
from . import catalog as model_catalog
from . import compare as comparison
from . import plan as planning
from . import retirements as retirement_data
from .approval import (
    create_approval_receipt,
    create_standing_approval,
    load_approval_receipt,
    reserve_and_write,
    standing_approval_plan_date,
    verify_approval_receipt,
    verify_standing_approval,
    write_approval_receipt,
    write_json_artifact,
)
from .attestation import (
    DEFAULT_MAX_AGE_DAYS,
    DEFAULT_SELECTION,
    attest_result,
    current_fingerprints,
    default_record_path,
    gate,
    load_record,
    verify_record,
)
from .change_plan import git_change_plan, unreadable_note
from .client import PROVIDER_DEFAULTS
from .commands import catalog as catalog_commands
from .commands import common
from .contracts import (
    check_contract,
    contract_fixtures_declared,
    selection_fingerprint,
)
from .features import (
    apply_environment,
    apply_migration_check,
    apply_model_aliases,
    apply_provider_presets,
    apply_smoke_mode,
    filter_changed_models,
    load_json,
    matrix_report,
)
from .migrate import models_data_flag
from .pricing import (
    annotate_coverage,
    pricing_check_passes,
    pricing_coverage_report,
)
from .redaction import (
    mask_base_urls,
    redact_secrets,
)
from .retirements import (
    ci_decision,
)
from .runner import (
    benchmark_run_lock,
    canonical_test_selector,
    load_config,
    require_prompt_selection,
    select_custom_prompt,
    selected_profiles,
    validate_config_shape,
    validate_config_validations,
    validate_prompt_type,
)
from .source_audit import scan_source


def format_progress_event(event: dict[str, Any], color: bool = False) -> str:
    if event["type"] == "model_start":
        return (
            f"{common.style('Model', '1;36', color)} "
            f"{event['model_index']}/{event['model_total']}: "
            f"{event['provider']} — {event['model']} "
            f"({event['request_total']} requests)"
        )
    if event["type"] == "request_complete":
        if event["status"] != "ok":
            status_text = "API FAIL"
            if event.get("error"):
                status_text += f" ({event['error']})"
            status_color = "31"
        elif event.get("valid_output") is False:
            status_text = "API OK / TEST FAIL"
            if event.get("evaluation_error"):
                status_text += f" ({event['evaluation_error']})"
            status_color = "33"
        elif event.get("valid_output") is True:
            status_text = "API OK / TEST OK"
            status_color = "32"
        else:
            status_text = "API OK"
            status_color = "32"
        status = common.style(status_text, status_color, color)
        input_tokens = event.get("input_tokens")
        output_tokens = event.get("output_tokens")
        tokens = (
            f"{input_tokens}/{output_tokens}"
            if input_tokens is not None and output_tokens is not None
            else "n/a"
        )
        cost = event.get("estimated_cost_usd")
        return (
            f"  Request {event['request_index']}/{event['request_total']} "
            f"[{event['phase']}]: {status} | tokens in/out {tokens} | "
            f"cost {'n/a' if cost is None else f'${cost:.6f}'}"
            + (
                f" | preview {event['response_preview']}"
                if event.get("response_preview")
                else ""
            )
        )
    if event["type"] == "model_complete":
        cost = event.get("estimated_cost_usd")
        invalid_outputs = int(event.get("invalid_outputs", 0))
        done_color = "1;32" if event["failed"] == 0 and invalid_outputs == 0 else "1;33"
        done = common.style("Done:", done_color, color)
        return (
            f"  {done} {event['successful']}/{event['requests']} API ok, "
            f"{event['failed']} request errors, {invalid_outputs} invalid outputs | "
            f"tokens in/out "
            f"{event['input_tokens']}/{event['output_tokens']} | "
            f"cost {'n/a' if cost is None else f'${cost:.6f}'}"
        )
    raise ValueError(f"unknown progress event {event['type']!r}")


def _models_from_cli(value: str) -> list[dict[str, Any]]:
    models = []
    for item in value.split(","):
        item = item.strip()
        if not item:
            continue
        provider, separator, model = item.partition(":")
        if not separator and not provider.startswith(("gpt-", "o1", "o3", "o4")):
            raise ValueError(
                "unprefixed model names must be OpenAI model IDs; use provider:model"
            )
        models.append(
            {"provider": provider, "model": model}
            if separator
            else {"provider": "openai", "model": provider}
        )
    if not models:
        raise ValueError("--models must name at least one model")
    return models


def _check_quick_providers(models: list[dict[str, Any]]) -> None:
    known = sorted({*PROVIDER_DEFAULTS, "openai_compatible"})
    for model in models:
        if model["provider"] not in known:
            raise ValueError(
                f"unsupported provider {model['provider']!r}; choose {', '.join(known)}"
            )


def _retirement_exit(decision: str, ci: bool) -> None:
    if ci and decision in reporting.RETIREMENT_EXIT:
        raise SystemExit(reporting.RETIREMENT_EXIT[decision])


def _checked_retirement_exit(
    decision: str, verdicts: list[dict[str, Any]], args: argparse.Namespace
) -> None:
    """The `--ci` exit of `--doctor` and `--dry-run`, saying why a stale row passed."""
    exits_on = ci_decision(decision, verdicts, args.require_fresh_data)
    if args.ci and exits_on != decision:
        print(f"Warning: {reporting.STALE_WARNING}.", file=sys.stderr)
    _retirement_exit(exits_on, args.ci)


def _format_doctor(report: dict[str, Any]) -> str:
    lines = [
        "Doctor: " + ("ok" if report["ok"] else "failed"),
        f"Models: {report['models']}",
    ]
    for check in report["checks"]:
        if not check["ok"]:
            status = "fail"
        elif check.get("severity") == "warning":
            status = "warning"
        else:
            status = "ok"
        model = f"{check.get('model')}: " if check.get("model") else ""
        lines.append(f"- {status}: {model}{check['message']}")
    if "retirement" in report:
        lines.extend(
            reporting.next_block(
                report["retirement"],
                [
                    {"model": e["model"], "retirement": e}
                    for e in report["retirement"]["models"]
                    if e["status"] in {"retired", "retiring"}
                ],
            )
        )
        reporting.append_expiry_notice(
            lines,
            report["retirement"].get("snapshot", {}),
            report["retirement"]["models"],
        )
    return "\n".join(lines) + "\n"


def _prompt_selection_flag(names: list[str]) -> str:
    """The flag that lets a plan price a config with only `prompts`. `--tests`
    splits at commas, so it leaves out a name that holds one."""
    listed = [name for name in names if "," not in name]
    if len(names) == 1 or not listed:
        return f"--prompt {shlex.quote(names[0])}"
    return f"--tests {shlex.quote(','.join(listed))}"


def _change_plan_commands(
    config: dict[str, Any], config_path: Path, environment: str | None = None
) -> list[str]:
    command = f"{common.display_command()} {shlex.quote(str(config_path))}"
    suffix = f" --env {shlex.quote(environment)}" if environment else ""
    suffix += models_data_flag()
    commands = [f"{command} --doctor{suffix} --json"]
    if contract_fixtures_declared(config):
        commands.append(f"{command} --contract-check{suffix} --json")
    names = [prompt["name"] for prompt in config.get("prompts", [])]
    if "prompt" not in config and not config.get("profiles") and names:
        suffix = f" {_prompt_selection_flag(names)}{suffix}"
    commands.append(f"{command} --dry-run{suffix} --json")
    return commands


def _format_diff(diff: dict[str, Any]) -> str:
    lines = [
        *(f"Warning: {warning}" for warning in diff.get("warnings", [])),
        "| Model | Status | Latency p95 Δ | Success Δ | Cost Δ | Regressions |",
        "|---|---|---:|---:|---:|---|",
    ]
    for row in diff["models"]:
        latency = row.get("latency_p95_delta_seconds")
        success = row.get("success_rate_delta")
        cost = row.get("cost_delta_usd")
        lines.append(
            f"| {row['name']} | {row['status']} | "
            f"{'n/a' if latency is None else f'{latency:.3f}s'} | "
            f"{'n/a' if success is None else f'{success:+.0%}'} | "
            f"{'n/a' if cost is None else f'${cost:+.6f}'} | "
            f"{', '.join(row['regressions']) or 'none'} |"
        )
    return "\n".join(lines) + "\n"


def _migrate_pointer(retirements: dict[str, Any], config_path: Path | None) -> str:
    """A text-only pointer to `migrate` where the report names a replacement to preview."""
    if config_path is None or not retirements.get("next_commands"):
        return ""
    name = (
        "migrate.json"
        if config_path.name != "migrate.json"
        else "migrate-candidate.json"
    )
    target = shlex.quote(str(config_path.with_name(name)))
    return (
        "Next: preview the provider-named replacements without a provider call: "
        f"{common.display_command()} migrate {shlex.quote(str(config_path))} "
        f"--output {target}{models_data_flag()}\n"
    )


def _load_quick_env_file(args: argparse.Namespace) -> None:
    if args.no_env_file:
        return
    env_file = args.env_file or Path.cwd() / ".env.production"
    env.load_env_file(env_file)


def _live_run_reads_id_as_text(model: dict[str, Any]) -> bool:
    """Whether a live run on this route needs the model ID to be text.

    OpenAI reads it to build the request. Foundry reads it to look up a bundled
    price, which an entry with both of its own prices skips.
    """
    if model.get("provider") == "foundry":
        prices = ("input_cost_per_million", "output_cost_per_million")
        return any(model.get(key) is None for key in prices)
    return model.get("provider") == "openai"


def _canary_main(argv: list[str]) -> None:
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
    config = planning._migrate_config(args.config)
    require_prompt_selection(config, args.tests or config.get("profiles"))
    now = datetime.now(timezone.utc)
    try:
        plan = planning.dry_run_plan(config, args.tests, today=now.date())
    except (TypeError, AttributeError):
        raise ValueError("config has a value of the wrong type") from None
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


def _canary_run(args: argparse.Namespace) -> None:
    args.output_dir = args.output_dir or Path("results")
    if args.no_env_file and args.env_file:
        raise ValueError("--no-env-file cannot be combined with --env-file")
    fingerprints, tests = _canary_fingerprints(args.config, args.tests)
    contract = canary.contract_of(fingerprints, fingerprints["selection_sha256"])
    baseline = _canary_baseline(args)
    config = planning._migrate_config(args.config)
    approval = _canary_load_optional(args.approval)
    paid = any(model.get("provider") != "mock" for model in config["models"])
    if args.fingerprint_out and args.fingerprint_out.exists() and not args.replace:
        raise ValueError(
            f"fingerprint already exists: {args.fingerprint_out}; use --replace"
        )
    if "prompt" not in config and not selected_profiles(config, tests):
        raise ValueError("select a custom prompt before running the benchmark")
    planning.check_budget(planning._budget_config(config, tests))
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
    observer = canary.Observer()
    selection = {
        "prompt": None,
        "tests": tests,
        "environment": None,
        "migration_check": False,
        "smoke": False,
    }
    with benchmark_run_lock(args.output_dir):
        # Only a run that holds the folder lock may use one of the month's runs.
        if paid and approval is not None:
            try:
                reserve_and_write(args.ledger, approval, start=args.start_ledger)
            except ValueError as exc:
                blocked = canary.blocked_report(f"ledger: {exc}")
                _canary_emit(blocked, args, args.ci)
                return
        result = runner.redact_result(
            runner.run_benchmark(
                config, tests, selection=selection, observe_sample=observer
            )
        )
    runner.save_result(result, args.output_dir)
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


def _max_age_days(value: str) -> int:
    days = int(value)
    if not 1 <= days <= 3650:
        raise argparse.ArgumentTypeError("must be a whole number of days, 1 to 3650")
    return days


def _attest_main(argv: list[str]) -> None:
    parser = common.Parser(
        prog=f"{common.display_command()} attest",
        description=(
            "Write a portable in-toto record of a saved result; it proves the "
            "check ran and never upgrades its decision"
        ),
    )
    parser.add_argument("result", type=Path, help="saved schema-version-1 result JSON")
    parser.add_argument(
        "--config",
        type=Path,
        help="benchmark config the result ran (default: its recorded source_config_path)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="record path (default: RESULT with the .preflight.json suffix)",
    )
    parser.add_argument(
        "--force", action="store_true", help="replace an existing record"
    )
    parser.add_argument("--json", action="store_true", help="print path and record")
    args = parser.parse_args(argv)
    output = args.output or default_record_path(args.result)
    if output.exists() and not args.force:
        raise ValueError(f"{output} already exists; refusing to overwrite it")
    record, local_reason = attest_result(
        args.result,
        config_path=args.config,
        environ=os.environ,
        today=retirement_data.today_utc(),
    )
    common.write_json(output, record, force=args.force)
    if args.json:
        print(
            json.dumps(
                {"path": str(output), "record": record, "origin_reason": local_reason},
                indent=2,
            )
        )
        return
    origin = (
        f"local — {local_reason}; the gate does not accept it"
        if local_reason
        else f"GitHub Actions {record['predicate']['url']}"
    )
    print(f"Saved preflight record to {output}")
    print(f"Result: {record['predicate']['result']} · origin: {origin}")


def _verify_exit_code(report: dict[str, Any]) -> int:
    if not report["integrity"]["ok"]:
        return 1
    return 0 if report["freshness"]["state"] == "fresh" else 3


def _verify_main(argv: list[str]) -> None:
    parser = common.Parser(
        prog=f"{common.display_command()} verify",
        description=(
            "Report a preflight record's integrity and freshness separately; "
            "signatures are not checked here (use gh attestation verify)"
        ),
    )
    parser.add_argument("record", type=Path, help="record written by attest")
    parser.add_argument(
        "--max-age-days",
        type=_max_age_days,
        default=DEFAULT_MAX_AGE_DAYS,
        help="days a record stays fresh after its run",
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    report = verify_record(
        load_record(args.record),
        args.record,
        retirement_data.today_utc(),
        args.max_age_days,
    )
    exit_code = _verify_exit_code(report)
    print(
        json.dumps(report, indent=2)
        if args.json
        else f"{reporting.format_verify(report)}Exit {exit_code}.\n",
        end="\n" if args.json else "",
    )
    if exit_code:
        raise SystemExit(exit_code)


def _gate_main(argv: list[str]) -> None:
    parser = common.Parser(
        prog=f"{common.display_command()} gate",
        description=(
            "Decide offline whether this tree has a fresh passing preflight: "
            "exit 0 pass, 1 blocked, 3 cannot decide"
        ),
    )
    parser.add_argument(
        "config",
        type=Path,
        nargs="?",
        default=Path("benchmark.json"),
        help="benchmark JSON configuration (default: benchmark.json)",
    )
    parser.add_argument(
        "--records",
        type=Path,
        nargs="+",
        required=True,
        metavar="PATH",
        help="record files or directories searched for *.preflight.json",
    )
    parser.add_argument(
        "--max-age-days",
        type=_max_age_days,
        default=DEFAULT_MAX_AGE_DAYS,
        help="days a record stays fresh after its run",
    )
    parser.add_argument(
        "--repository",
        metavar="OWNER/NAME",
        help=(
            "repository whose records count (default: GITHUB_REPOSITORY in CI); "
            "without either, or when they differ, the gate cannot decide"
        ),
    )
    selection = parser.add_argument_group(
        "selection",
        "the run flags CI passes; a record counts only if it ran the same ones "
        "(default: a default run)",
    )
    selection.add_argument(
        "--env", dest="environment_name", help="named config environment"
    )
    selection.add_argument(
        "--smoke", action="store_true", help="one repetition per prompt"
    )
    selection.add_argument("--prompt", dest="prompt_name", help="custom prompt")
    selection.add_argument("--tests", help="comma-separated built-in or custom tests")
    selection.add_argument("--profiles", help="compatibility alias for --tests")
    selection.add_argument(
        "--migration-check", action="store_true", help="the quick migration check"
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.profiles is not None:
        common.removal_notice("--profiles", "--tests")
    if args.profiles and args.tests:
        parser.error("--profiles cannot be combined with --tests")
    tests = args.tests or args.profiles
    if args.migration_check and (tests or args.prompt_name):
        parser.error("--migration-check cannot be combined with --tests or --prompt")
    if tests and args.prompt_name:
        parser.error("--tests cannot be combined with --prompt")
    report = gate(
        args.config,
        args.records,
        retirement_data.today_utc(),
        args.max_age_days,
        selection={
            "prompt": args.prompt_name,
            "tests": canonical_test_selector(tests) if tests else None,
            "environment": args.environment_name,
            "migrationCheck": args.migration_check,
            "smoke": args.smoke,
        },
        repository=args.repository,
        environ=os.environ,
    )
    print(
        json.dumps(report, indent=2) if args.json else reporting.format_gate(report),
        end="\n" if args.json else "",
    )
    if exit_code := reporting.GATE_EXIT_CODES[report["decision"]]:
        raise SystemExit(exit_code)


_SUBCOMMANDS_EPILOG = """subcommands (run `<subcommand> --help` for its options):
  init            write a starter benchmark config
  catalog         watch provider catalogs, prepare and test candidate plans
  models          approve or remove permanent approved models
  migrate         plan a model migration
  report          render a saved result
  attest          write a portable in-toto record of a saved result
  verify          verify a saved result or attestation
  gate            decide whether a change may ship
  canary          approve, run and compare canary checks
  draft-contract  draft a response contract from application code
  retirement-pr   prepare a model-retirement pull request
  pricing-refresh refresh catalog prices
  mcp             run the local MCP server (--workspace DIR)
"""


def _may_exit_before_parsing(arg: str) -> bool:
    """An argument the benchmark parser may read as `--help`, `-h` or `--version`."""
    if arg == "-h":
        return True
    return (
        len(arg) > 2
        and arg.startswith("--")
        and any(flag.startswith(arg) for flag in ("--help", "--version"))
    )


def _starts_mcp_server(argv: list[str]) -> bool:
    """Whether `mcp` is this subcommand and not a config path.

    `--workspace` is rejected by the benchmark parser, so `mcp` starts the
    server only then; a flag that exits 0 before that rejection, abbreviations
    included, keeps winning.
    """
    rest = argv[2:]
    if len(argv) < 2 or argv[1] != "mcp" or any(map(_may_exit_before_parsing, rest)):
        return False
    return any(arg == "--workspace" or arg.startswith("--workspace=") for arg in rest)


def _changed_since_models(parser: argparse.ArgumentParser, previous: Any) -> list:
    """Return the models of a prior catalog: a list or ``{"models": [...]}``."""
    models = previous.get("models") if isinstance(previous, dict) else previous
    if not isinstance(models, list) or not all(
        isinstance(model, dict)
        and isinstance(model.get("model"), str)
        and isinstance(model.get("provider", ""), str)
        for model in models
    ):
        parser.error(
            "--changed-since expects a catalog JSON: a list of models "
            'or {"models": [...]}, each with a "model" name'
        )
    return models


_ERRORS = (OSError, ValueError, RecursionError)
# A record or approval is untrusted input, so these commands also turn a wrong
# type into an error; elsewhere a `TypeError` is our bug and keeps its traceback.
_RECORD_ERRORS = (*_ERRORS, TypeError)


class _Command(NamedTuple):
    """A subcommand: the function it runs and how its failures end."""

    target: str  # "module:function", loaded only when the command runs
    cancelled: str = common.NO_ARTIFACTS
    hint: str | None = None  # how to answer a prompt without a terminal
    errors: tuple[type[Exception], ...] = _ERRORS
    replacement: str | None = None  # set on an alias that 3.0.0 removes


_ATTEST = _Command(
    "llm_preflight.cli:_attest_main", "Cancelled.", errors=_RECORD_ERRORS
)

# Keyed by the words that select the command; its function gets `sys.argv[2:]`.
_COMMANDS: dict[tuple[str, ...], _Command] = {
    ("attest",): _ATTEST,
    ("verify",): _ATTEST._replace(target="llm_preflight.cli:_verify_main"),
    ("gate",): _ATTEST._replace(target="llm_preflight.cli:_gate_main"),
    ("report",): _ATTEST._replace(target="llm_preflight.commands.report:_report_main"),
    ("canary",): _ATTEST._replace(
        target="llm_preflight.cli:_canary_main",
        cancelled="Cancelled. Requests already sent may be billed.",
    ),
    ("pricing-refresh",): _Command(
        "llm_preflight.commands.pricing_refresh:_pricing_refresh_main",
        "Pricing refresh cancelled; no files changed.",
    ),
    ("init",): _Command(
        "llm_preflight.commands.init:_init_main",
        "Setup cancelled; no artifacts saved.",
        "pass --provider, --model and --api-key-env to "
        "init --template provider without --interactive",
    ),
    ("catalog", "init"): _Command(
        "llm_preflight.commands.catalog:_catalog_main",
        "Catalog setup cancelled; no files changed.",
        "pass --providers LIST (or all), adding --replace for an existing workspace",
    ),
    ("catalog",): _Command(
        "llm_preflight.commands.catalog:_catalog_main", hint=common.IN_A_TERMINAL
    ),
    ("models",): _Command(
        "llm_preflight.commands.catalog:_models_main", hint=common.IN_A_TERMINAL
    ),
    ("migrate",): _Command("llm_preflight.commands.migrate:_migrate_main"),
    ("draft-contract",): _Command(
        "llm_preflight.commands.draft_contract:_draft_contract_main"
    ),
    ("retirement-pr",): _Command(
        "llm_preflight.commands.retirement_pr:_retirement_pr_main"
    ),
    ("watch-new",): _Command(
        "llm_preflight.commands.catalog:_watch_new_alias",
        hint=common.IN_A_TERMINAL,
        replacement="catalog refresh",
    ),
    ("approve-model",): _Command(
        "llm_preflight.commands.catalog:_approve_model_main",
        replacement="models approve",
    ),
}


def _run_command(name: str, command: _Command, argv: list[str]) -> None:
    """Run a subcommand; every one reports its errors and interrupts here."""
    if command.replacement:
        common.removal_notice(name, f"{common.display_command()} {command.replacement}")
    try:
        module, _, function = command.target.partition(":")
        getattr(importlib.import_module(module), function)(argv)
    except (KeyboardInterrupt, EOFError) as exc:
        if command.hint is not None:
            common.prompt_unanswered(exc, command.cancelled, command.hint)
        print(command.cancelled, file=sys.stderr)
        raise SystemExit(130) from None
    except command.errors as exc:
        print(
            f"{common.display_command()}: error: {redact_secrets(str(exc))}",
            file=sys.stderr,
        )
        raise SystemExit(2) from None


def main() -> None:
    if _starts_mcp_server(sys.argv):
        from llm_preflight import mcp

        mcp.main(sys.argv[2:], prog=f"{common.display_command()} mcp")
        return
    if sys.argv[1:2] == ["mcp"] and {"-h", "--help"} & set(sys.argv[2:]):
        from llm_preflight import mcp

        mcp.main(["--help"], prog=f"{common.display_command()} mcp")
    for words in (tuple(sys.argv[1:3]), tuple(sys.argv[1:2])):
        if command := _COMMANDS.get(words):
            _run_command(words[0], command, sys.argv[2:])
            return
    parser = common.Parser(
        description=(
            "Local, cross-provider preflight for a model change: validate output, "
            "latency, usage, and estimated cost before production."
        ),
        epilog=_SUBCOMMANDS_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    parser.add_argument(
        "config", type=Path, nargs="?", help="benchmark JSON configuration"
    )
    parser.add_argument("--output-dir", type=Path, default=Path("results"))
    parser.add_argument(
        "--no-save",
        action="store_true",
        help="print results without writing result artifacts",
    )
    parser.add_argument("--json", action="store_true", help="print full JSON result")
    parser.add_argument(
        "--env", dest="environment_name", help="apply a named config environment"
    )
    parser.add_argument(
        "--smoke",
        action="store_true",
        help="run a reduced live benchmark: one repetition, no warmups; preview with --dry-run first",
    )
    parser.add_argument(
        "--migration-check",
        action="store_true",
        help="run the fast three-case response-contract preflight",
    )
    parser.add_argument(
        "--doctor",
        action="store_true",
        help="validate config, keys, and model resolution",
    )
    parser.add_argument(
        "--pricing-check",
        action="store_true",
        help="check pricing freshness and unknown prices without benchmarking",
    )
    parser.add_argument(
        "--baseline",
        type=Path,
        help="compare this run with a previous result; --json embeds baseline_diff",
    )
    parser.add_argument(
        "--ci",
        action="store_true",
        help=(
            "non-zero exit for baseline regressions and, with --audit-source, "
            "--doctor or --dry-run, for retirement verdicts (1 retired, 3 retiring)"
        ),
    )
    common.add_require_fresh_argument(
        parser, "with --pricing-check, or --ci on an audit, doctor or dry run"
    )
    parser.add_argument(
        "--matrix", action="store_true", help="print model-by-profile quality matrix"
    )
    parser.add_argument("--quick", help="run an ad hoc prompt without a config file")
    parser.add_argument(
        "--init",
        nargs="?",
        const=Path("benchmark.json"),
        type=Path,
        help="create a no-key mock benchmark configuration",
    )
    parser.add_argument(
        "--models",
        help="comma-separated provider:model list for --quick; unprefixed IDs are OpenAI only",
    )
    parser.add_argument("--diff", nargs=2, type=Path, metavar=("BASELINE", "CURRENT"))
    parser.add_argument(
        "--replay",
        type=Path,
        help="re-run the saved source config and load its adjacent environment file",
    )
    parser.add_argument(
        "--trust-result-routes",
        action="store_true",
        help="with --replay, send keys to any route the result names; "
        "treat the file as trusted input, like a config",
    )
    parser.add_argument(
        "--changed-since",
        type=Path,
        help="run only models not present in a catalog JSON",
    )
    parser.add_argument(
        "--catalog",
        action="store_true",
        help="discover and print selected models without benchmarking them",
    )
    parser.add_argument(
        "--audit-source",
        type=Path,
        help="statically audit literal model IDs in a repository without provider requests",
    )
    parser.add_argument(
        "--to",
        metavar="MODEL",
        help="with --audit-source, judge every call of MODEL's provider against MODEL",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="with --audit-source, print every model and location instead of the first ones",
    )
    parser.add_argument(
        "--fail-on-call-sites",
        action="store_true",
        help="with --audit-source --ci, exit 1 when a call still breaks after the swap",
    )
    parser.add_argument(
        "--change-plan",
        nargs="?",
        const="HEAD",
        metavar="REF",
        help="inspect local Git changes since REF (default HEAD) and recommend no-spend checks",
    )
    parser.add_argument(
        "--contract-check",
        action="store_true",
        help="run response fixtures and canonical tool-schema checks without provider requests",
    )
    parser.add_argument(
        "--tests",
        dest="tests",
        help="alias for --profiles; comma-separated built-in/custom tests; agent-smoke is the recommended suite",
    )
    parser.add_argument(
        "--profiles",
        help="compatibility alias for --tests",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="safe preview: print resolved models, tests, request count, and cost without generation",
    )
    parser.add_argument(
        "--approval-receipt",
        type=Path,
        help="write an expiring, non-authorizing local receipt for this dry-run plan",
    )
    parser.add_argument(
        "--approval-note",
        help="human review note required when writing an approval receipt",
    )
    parser.add_argument(
        "--approval-expires-at",
        help="timezone-qualified ISO-8601 expiry required when writing an approval receipt",
    )
    parser.add_argument(
        "--replace-approval-receipt",
        action="store_true",
        help="replace an existing receipt only with --approval-receipt",
    )
    parser.add_argument(
        "--verify-approval-receipt",
        type=Path,
        help="verify one local receipt against this dry-run plan; never authorizes a run",
    )
    parser.add_argument(
        "--no-env-file",
        action="store_true",
        help="do not load .env.production next to the config",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        help="load environment variables from this file instead of .env.production",
    )
    parser.add_argument(
        "--stop-on",
        choices=constants.STOP_ON_MODES,
        help="stop after the first model with this failure type",
    )
    parser.add_argument(
        "--fail-fast",
        action="store_true",
        help="compatibility alias for --stop-on any-fail",
    )
    parser.add_argument(
        "--prompt",
        dest="prompt_name",
        help="run one named custom prompt from the config",
    )
    parser.add_argument(
        "--interactive",
        action="store_true",
        help="guided paid-run selector with a separate cost confirmation",
    )
    parser.add_argument(
        "--approve-to",
        type=Path,
        help="after an interactive saved run, offer passing models for approval here",
    )
    common.add_models_data_argument(parser)
    args = parser.parse_args()
    for old, given, use in (
        ("--init", args.init is not None, f"{common.display_command()} init"),
        ("--fail-fast", args.fail_fast, "--stop-on any-fail"),
        ("--profiles", args.profiles is not None, "--tests"),
    ):
        if given:
            common.removal_notice(old, use)
    # --init and --diff read no model facts, so a broken overlay cannot stop them.
    reads_models = args.init is None and not args.diff
    overlay = (
        common.load_models_data(parser, args.models_data) if reads_models else None
    )
    with model_data.applied(overlay):
        _run_main(parser, args)


_LIMIT_KEYS = ("max_requests", "max_estimated_cost_usd", "require_current_pricing")


def _quick_limits(path: Path) -> dict[str, Any]:
    """The spend limits of a config given with `--quick`, and those its
    environments set. Nothing else in the config applies to a quick run."""

    def limits(settings: Any) -> Any:
        if not isinstance(settings, dict):
            return settings  # `apply_environment` refuses it
        return {key: settings[key] for key in _LIMIT_KEYS if key in settings}

    config = load_config(path)
    environments = config.get("environments", {})
    if isinstance(environments, dict):
        environments = {name: limits(value) for name, value in environments.items()}
    return {**limits(config), "environments": environments}


def _require_fresh_has_effect(args: argparse.Namespace) -> bool:
    """Whether the mode that will run reads `--require-fresh-data`.

    The order follows `_run_main`: the first mode that matches is the one.
    """
    if args.init is not None or args.diff:
        return False
    if args.audit_source:
        return bool(args.ci)
    if args.contract_check or args.change_plan:
        return False
    if args.doctor:
        return bool(args.ci)
    if args.pricing_check:
        return True
    return bool(args.ci and args.dry_run and not args.catalog)


def _run_main(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    path: Path | None = None
    environment: dict[str, Any] | None = None
    deferred_env_path: Path | None = None
    try:
        if args.require_fresh_data and not _require_fresh_has_effect(args):
            parser.error(
                "--require-fresh-data needs --pricing-check, or --ci with "
                "--audit-source, --doctor or --dry-run"
            )
        if args.to is not None and not args.audit_source:
            parser.error("--to requires --audit-source")
        if args.all and not args.audit_source:
            parser.error("--all requires --audit-source")
        if args.fail_on_call_sites and not (args.audit_source and args.ci):
            parser.error("--fail-on-call-sites requires --audit-source and --ci")
        if args.trust_result_routes and not args.replay:
            parser.error("--trust-result-routes requires --replay")
        if args.init is not None:
            if args.audit_source:
                parser.error("--init cannot be combined with --audit-source")
            if args.config is not None:
                parser.error("--init cannot be combined with a benchmark configuration")
            from .commands import init as init_command

            common.write_json(args.init, init_command._starter_config())
            command = common.display_command()
            print(f"Created {args.init}")
            print(f"Run the no-key demo: {command} {args.init} --no-save")
            print(f"Explore interactively: {command} {args.init} --interactive")
            return
        if args.no_env_file and args.env_file:
            parser.error("--no-env-file cannot be combined with --env-file")
        if args.change_plan and (args.quick or args.replay):
            parser.error(
                "--change-plan requires a benchmark configuration, not --quick or --replay"
            )
        if args.approval_receipt and args.verify_approval_receipt:
            parser.error(
                "--approval-receipt cannot be combined with --verify-approval-receipt"
            )
        if args.approval_receipt and not args.dry_run:
            parser.error("--approval-receipt requires --dry-run")
        if args.verify_approval_receipt and not args.dry_run:
            parser.error("--verify-approval-receipt requires --dry-run")
        if args.approval_receipt and (
            not args.approval_note or not args.approval_expires_at
        ):
            parser.error(
                "--approval-receipt requires --approval-note and --approval-expires-at"
            )
        if (
            args.approval_note or args.approval_expires_at
        ) and not args.approval_receipt:
            parser.error(
                "--approval-note and --approval-expires-at require --approval-receipt"
            )
        if args.replace_approval_receipt and not args.approval_receipt:
            parser.error("--replace-approval-receipt requires --approval-receipt")
        baseline_result = (
            comparison.load_saved_result(args.baseline, "--baseline")
            if args.baseline
            else None
        )
        if args.diff:
            diff = comparison.compare_results(
                comparison.load_saved_result(args.diff[0], "--diff BASELINE"),
                comparison.load_saved_result(args.diff[1], "--diff CURRENT"),
            )
            print(json.dumps(diff, indent=2) if args.json else _format_diff(diff))
            if args.ci and not diff["ok"]:
                raise SystemExit(1)
            return
        if args.audit_source:
            audit, calls = scan_source(
                args.audit_source, today=retirement_data.today_utc(), to=args.to
            )
            print(
                json.dumps(audit, indent=2)
                if args.json
                else reporting.format_audit_source(
                    audit,
                    show_all=args.all,
                    ci=args.ci,
                    require_fresh=args.require_fresh_data,
                    fail_on_call_sites=args.fail_on_call_sites,
                    calls=calls,
                ),
                end="\n" if args.json else "",
            )
            exits_on = reporting.audit_exits_on(audit, args.require_fresh_data)
            if args.ci and args.json and exits_on != audit["decision"]:
                breaks = audit["call_summary"]["still_breaks"]
                outranked = args.fail_on_call_sites and breaks
                warning = reporting.STALE_NOTE if outranked else reporting.STALE_WARNING
                print(f"Warning: {warning}.", file=sys.stderr)
            code = reporting.audit_exit_code(
                audit, args.fail_on_call_sites, args.require_fresh_data
            )
            if args.ci and code:
                raise SystemExit(code)
            return
        if args.migration_check and args.quick:
            parser.error("--migration-check requires a benchmark configuration")
        if args.quick:
            if not args.models:
                parser.error("--quick requires --models")
            if not args.interactive:
                _load_quick_env_file(args)
            quick_models = _models_from_cli(args.models)
            if args.dry_run:
                _check_quick_providers(quick_models)
            config = {
                **(_quick_limits(args.config) if args.config else {}),
                "name": "quick",
                "prompt": args.quick,
                "models": quick_models,
                "repetitions": 1,
                "warmups": 0,
            }
        elif args.replay:
            replay_result = comparison.load_saved_result(
                args.replay, "--replay", replay=True
            )
            source_config_path = replay_result.get("source_config_path")
            load_source = (
                comparison.load_source_config
                if args.trust_result_routes
                else comparison.load_replay_source
            )
            try:
                validate_config_shape(replay_result.get("source_config", {}))
                source = load_source(source_config_path)
                config = comparison.replay_config(
                    replay_result,
                    source,
                    trust_routes=args.trust_result_routes,
                )
            except ValueError as exc:
                parser.error(str(exc))
            if config.get("request", {}).get("input_images"):
                if not source_config_path or (
                    not args.trust_result_routes
                    and comparison.is_network_path(source_config_path)
                ):
                    parser.error(
                        "--replay with input_images requires the recorded source config path"
                    )
                config["_config_dir"] = str(Path(source_config_path).parent.resolve())
            # An env file can redirect traffic, so a result alone never picks one.
            replay_env_path = None
            if source is not None:
                replay_env_path = Path(str(source_config_path))
            elif args.trust_result_routes or args.env_file:
                replay_env_path = Path(source_config_path or args.replay)
            deferred_env_path = replay_env_path
        else:
            if args.config is None:
                if args.change_plan and Path(args.change_plan).is_file():
                    parser.error(
                        f"--change-plan takes an optional REF, so it read "
                        f"{args.change_plan} as the REF; put the config first "
                        "or write --change-plan=REF"
                    )
                if args.change_plan:
                    parser.error(
                        "--change-plan needs a benchmark config: "
                        "llm-preflight CONFIG --change-plan [REF]"
                    )
                parser.error(
                    "config is required unless --quick, --diff, or --replay is used"
                )
            if args.interactive or not (args.contract_check or args.change_plan):
                deferred_env_path = args.config
            config = load_config(args.config)
            config["_source_config_path"] = str(args.config.resolve())
        config = apply_environment(config, args.environment_name)
        config = apply_model_aliases(config)
        config = apply_provider_presets(config)
        validate_config_validations(config)
        # After the `--env` overlay, which may name its own `env_file`. Interactive
        # runs wait for the selection unless discovery or the doctor needs keys.
        if deferred_env_path is not None and (
            not args.interactive or config.get("discovery") or args.doctor
        ):
            environment = common.load_config_env_file(deferred_env_path, args, config)
            deferred_env_path = None
        if args.change_plan:
            change_plan = git_change_plan(Path.cwd(), args.change_plan)
            change_payload = {
                "change_plan": change_plan,
                "recommended_commands": _change_plan_commands(
                    config, args.config, args.environment_name
                ),
            }
            if args.json:
                print(json.dumps(change_payload, indent=2))
            else:
                print(
                    f"Changed files: {len(change_plan['changed_files'])}; "
                    f"preflight signals: {len(change_plan['triggers'])}."
                )
                if change_plan["plan_incomplete"]:
                    print(unreadable_note(change_plan["files_unreadable"]))
                    for unreadable_path in change_plan["unreadable_files"]:
                        print(f"    {redaction.printable(unreadable_path)}")
                for command in change_payload["recommended_commands"]:
                    print(command)
            return
        if args.profiles and args.tests:
            parser.error("--profiles cannot be combined with --tests")
        if args.migration_check and (args.profiles or args.tests or args.prompt_name):
            parser.error(
                "--migration-check cannot be combined with --profiles, --tests, or --prompt"
            )
        if args.profiles and args.prompt_name:
            parser.error("--profiles cannot be combined with --prompt")
        if args.tests and args.prompt_name:
            parser.error("--tests cannot be combined with --prompt")
        if args.contract_check and (
            args.profiles or args.tests or args.migration_check
        ):
            parser.error(
                "--contract-check cannot be combined with --profiles, --tests, or --migration-check"
            )
        if args.interactive and (
            args.catalog
            or args.profiles
            or args.tests
            or args.prompt_name
            or args.migration_check
        ):
            parser.error(
                "--interactive cannot be combined with --catalog, --profiles, "
                "--tests, --prompt, or --migration-check"
            )
        if args.approve_to and not args.interactive:
            parser.error("--approve-to requires --interactive")
        if args.approve_to and args.no_save:
            parser.error("--approve-to cannot be combined with --no-save")
        if args.smoke:
            config = apply_smoke_mode(config)
            config.setdefault("save_responses", "failures")
        if args.migration_check:
            config = apply_migration_check(config)
            config.setdefault("save_responses", "failures")
        if args.stop_on:
            config["stop_on"] = args.stop_on
        if args.fail_fast:
            config["stop_on"] = "any-fail"
        if args.prompt_name and args.contract_check:
            config = select_custom_prompt(config, args.prompt_name)
        if args.contract_check:
            if not contract_fixtures_declared(config):
                raise ValueError(
                    "--contract-check requires validation_fixtures (top level or inside a custom prompt) or tools in the configuration"
                )
            report_data = check_contract(config)
            print(
                json.dumps(report_data, indent=2)
                if args.json
                else common.format_contract_check(report_data)
            )
            if not report_data["ok"]:
                raise SystemExit(1)
            return
        if args.doctor:
            planning.require_text_model_ids(config.get("models", []))
            if not args.prompt_name and not args.interactive:
                validate_prompt_type(config)
            report_data = doctor.doctor_report(
                config, environment, today=retirement_data.today_utc()
            )
            print(
                json.dumps(report_data, indent=2)
                if args.json
                else _format_doctor(report_data)
                + redact_secrets(
                    _migrate_pointer(report_data.get("retirement", {}), args.config)
                ),
            )
            if not report_data["ok"]:
                raise SystemExit(1)
            _checked_retirement_exit(
                report_data["retirement"]["decision"],
                report_data["retirement"]["models"],
                args,
            )
            return
        if args.pricing_check:
            report_data = annotate_coverage(
                pricing_coverage_report(
                    model_catalog.resolve_models(config),
                    require_current_pricing=bool(config.get("require_current_pricing")),
                ),
                retirement_data.today_utc(),
            )
            print(json.dumps(report_data, indent=2))
            strict = args.require_fresh_data or bool(
                config.get("require_current_pricing")
            )
            if not pricing_check_passes(report_data, strict):
                raise SystemExit(1)
            if stale := report_data["summary"]["stale"]:
                print(
                    f"Warning: {reporting.counted(stale, 'stale price')}; "
                    "add --require-fresh-data to exit 1.",
                    file=sys.stderr,
                )
            return
        owner_models = list(config.get("models", []))
        if args.changed_since:
            previous_models = _changed_since_models(
                parser, load_json(args.changed_since)
            )
            config["models"] = filter_changed_models(
                model_catalog.resolve_models(config), previous_models
            )
            config["discovery"] = []
        if args.catalog:
            print(
                json.dumps(
                    mask_base_urls(
                        catalog_commands.catalog_output(
                            model_catalog.resolve_models(config)
                        )
                    ),
                    indent=2,
                )
            )
            return
        profile_selector = (
            "quick-migration-check"
            if args.migration_check
            else args.tests or args.profiles
        )
        if args.prompt_name:
            config = select_custom_prompt(config, args.prompt_name)
        if args.interactive:
            selection = common.interactive_selection(
                config,
                input_fn=lambda prompt: common.interactive_input(
                    prompt, json_output=args.json
                ),
                output_fn=lambda message: print(
                    message, file=sys.stderr if args.json else sys.stdout
                ),
                color=sys.stdout.isatty() and not args.json,
                clear_fn=common.clear_screen
                if sys.stdout.isatty() and not args.json
                else None,
                prepare_only=args.dry_run,
                workflow=True,
                owner_models=owner_models,
            )
            if selection is None:
                return
            config, profile_selector = selection
            if config.pop("_interactive_action", None) == "preview":
                args.dry_run = True
            if not args.dry_run and any(
                model.get("provider") != "mock" for model in config["models"]
            ):
                if deferred_env_path is not None:
                    environment = common.load_config_env_file(
                        deferred_env_path, args, config
                    )
                elif args.quick:
                    _load_quick_env_file(args)
        validate_prompt_type(config)
        # Other live routes send a number as it is, so they keep running.
        planning.require_text_model_ids(
            [m for m in config.get("models", []) if _live_run_reads_id_as_text(m)]
        )
        if args.dry_run:
            require_prompt_selection(config, profile_selector or config.get("profiles"))
            plan = planning.dry_run_plan(
                config,
                profile_selector,
                today=retirement_data.today_utc(),
                owner_models=owner_models,
            )
            payload: dict[str, Any] = planning.dry_run_output(plan)
            verification = None
            if args.approval_receipt and (
                args.interactive or not plan["budget_limits"]["violations"]
            ):
                receipt = create_approval_receipt(
                    plan,
                    note=args.approval_note,
                    expires_at=args.approval_expires_at,
                )
                write_approval_receipt(
                    args.approval_receipt,
                    receipt,
                    replace=args.replace_approval_receipt,
                )
                payload = {
                    "plan": planning.dry_run_output(plan),
                    "approval_receipt": {
                        "path": str(args.approval_receipt),
                        "receipt": receipt,
                    },
                }
            if args.verify_approval_receipt:
                verification = verify_approval_receipt(
                    load_approval_receipt(args.verify_approval_receipt), plan
                )
                payload = {
                    "plan": planning.dry_run_output(plan),
                    "approval_verification": verification,
                }
            print(
                json.dumps(redact_secrets(payload), indent=2)
                if args.json
                else redact_secrets(
                    # the interactive session already printed this plan
                    ("" if args.interactive else reporting.format_dry_run_plan(plan))
                    + _migrate_pointer(plan["retirements"], args.config)
                ),
                end="" if not args.json else "\n",
            )
            if verification is not None and not args.json:
                print(
                    f"Approval receipt: {verification['state']} "
                    f"({verification['reason']})"
                )
            if verification is not None and not verification["ok"]:
                raise SystemExit(1)
            if not args.interactive:
                common.raise_limit_breach(plan)
            _checked_retirement_exit(
                plan["retirements"]["decision"],
                planning._output_retirements(plan, retirement_data.today_utc()),
                args,
            )
            return
        planning.check_budget(planning._budget_config(config, profile_selector))
        use_color = sys.stdout.isatty()
        with common.result_dir_lock(args.output_dir, enabled=not args.no_save):
            result = runner.run_benchmark(
                config,
                profile_selector=profile_selector,
                selection={
                    "prompt": args.prompt_name,
                    "tests": canonical_test_selector(profile_selector)
                    if profile_selector and not args.migration_check
                    else None,
                    "environment": args.environment_name,
                    "migration_check": bool(args.migration_check),
                    "smoke": bool(args.smoke),
                },
                progress=(
                    (
                        lambda event: print(
                            redact_secrets(
                                format_progress_event(
                                    event, color=use_color and not args.json
                                )
                            ),
                            file=sys.stderr if args.json else sys.stdout,
                            flush=True,
                        )
                    )
                    if args.interactive
                    else None
                ),
            )
        result = runner.redact_result(result)
        if not args.no_save:
            path = runner.save_result(result, args.output_dir)
    except (KeyboardInterrupt, EOFError) as exc:
        if args.interactive:
            common.prompt_unanswered(
                exc,
                "Benchmark cancelled; saved exports were kept.",
                f"{common.IN_A_TERMINAL} (saved exports were kept)",
            )
        print(common.NO_ARTIFACTS, file=sys.stderr)
        raise SystemExit(130) from None
    except _ERRORS as exc:
        parser.error(str(redact_secrets(str(exc))))
    baseline_diff: dict[str, Any] | None = None
    ci_failed = False
    if baseline_result is not None:
        baseline_diff = comparison.compare_results(baseline_result, result)
        ci_failed = args.ci and not baseline_diff["ok"]
        if args.json:
            result["baseline_diff"] = baseline_diff
    print(
        json.dumps(result, indent=2)
        if args.json
        else matrix_report(result)
        if args.matrix
        else reporting.console_report(result, color=sys.stdout.isatty())
    )
    if baseline_diff is not None and not args.json:
        print(_format_diff(baseline_diff))
    if path is not None:
        print(f"Saved raw result to {path}", file=sys.stderr)
        if args.interactive:
            print(f"Saved report to {path.with_suffix('.md')}", file=sys.stderr)
            print(
                f"Saved decision summary to {path.with_suffix('.summary.md')}",
                file=sys.stderr,
            )
            print(
                f"Offline HTML: {common.display_command()} report {shlex.quote(str(path))} "
                f"--output {shlex.quote(str(path.with_suffix('.html')))}",
                file=sys.stderr,
            )
    if ci_failed:
        raise SystemExit(1)
    if exit_code := common.result_exit_code(result):
        raise SystemExit(exit_code)
    if args.approve_to and path is not None:
        try:
            catalog_commands.interactive_promote_models(
                result, path, args.approve_to, input_fn=common.interactive_input
            )
        except (KeyboardInterrupt, EOFError) as exc:
            saved = f"the result was saved to {path}"
            common.prompt_unanswered(
                exc,
                f"Approval cancelled; {saved}.",
                f"{common.IN_A_TERMINAL}, or use models approve PROVIDER:MODEL --from "
                f"RESULT ({saved})",
            )
        except _ERRORS as exc:
            print(
                f"{common.display_command()}: error: {redact_secrets(str(exc))}; "
                f"the result was saved to {path}",
                file=sys.stderr,
            )
            raise SystemExit(2) from None


if __name__ == "__main__":
    main()

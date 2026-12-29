"""The main command: run a benchmark, or preview, check or compare one.

`cli` parses and checks the arguments and reports errors and interrupts.
"""

from __future__ import annotations

import argparse
import json
import shlex
import sys
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, cast

from .. import catalog as model_catalog
from .. import clock, constants, doctor, env, redaction, reporting, runner
from .. import compare as comparison
from .. import plan as planning
from ..approval import (
    create_approval_receipt,
    load_approval_receipt,
    verify_approval_receipt,
    write_approval_receipt,
)
from ..change_plan import git_change_plan, unreadable_note
from ..config import (
    LIMIT_KEYS,
    apply_migration_check,
    apply_smoke_mode,
    canonical_test_selector,
    check_environment,
    load_config,
    load_run_config,
    prepare_config,
    require_prompt_selection,
    resolve_config,
    select_custom_prompt,
    validate_config_shape,
)
from ..contracts import (
    check_contract,
    contract_fixtures_declared,
)
from ..decision import selection_flags
from ..pricing import (
    annotate_coverage,
    pricing_check_passes,
    pricing_coverage_report,
)
from ..redaction import (
    mask_base_urls,
    redact_secrets,
)
from ..retirements import (
    ci_decision,
    held_note,
    models_data_flag,
    oldest_row_age,
)
from . import common

if TYPE_CHECKING:
    from ..shapes import Plan, Result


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


def _retirement_exit(decision: str, ci: bool) -> None:
    if ci and decision in constants.EXIT_CODES:
        raise SystemExit(constants.EXIT_CODES[decision])


def _checked_retirement_exit(
    decision: str,
    verdicts: list[dict[str, Any]],
    args: argparse.Namespace,
    today: date,
) -> None:
    """The `--ci` exit of `--doctor` and `--dry-run`, saying why a stale row passed."""
    exits_on = ci_decision(decision, verdicts, args.require_fresh_data, today)
    if args.ci and exits_on == "pass" != decision:
        print(f"Warning: {reporting.STALE_WARNING}.", file=sys.stderr)
    if args.ci and (held := held_note(verdicts, today)):
        line = f"Exit {constants.EXIT_CODES[exits_on]} (--ci): {held}."
        print(redact_secrets(line), file=sys.stderr)
    _retirement_exit(exits_on, args.ci)


def _format_doctor(report: dict[str, Any], today: date) -> str:
    lines = [
        f"Doctor: {'ok' if report['ok'] else 'failed'}. " + oldest_row_age(today),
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
            today,
        )
    return "\n".join(lines) + "\n"


def _prompt_selection_flag(names: list[str]) -> str:
    """The flag that lets a plan price a config with only `prompts`. `--tests`
    splits at commas, so it leaves out a name that holds one."""
    listed = [name for name in names if "," not in name]
    if len(names) == 1 or not listed:
        return " ".join(selection_flags({"prompt": names[0]}))
    return " ".join(selection_flags({"tests": ",".join(listed)}))


def _change_plan_commands(
    config: dict[str, Any], config_path: Path, environment: str | None = None
) -> list[str]:
    shown = redaction.redact_except_locales(str(config_path))
    command = f"{common.display_command()} {shlex.quote(shown)}"
    flags = selection_flags({"environment": environment})
    suffix = "".join(f" {flag}" for flag in flags) + models_data_flag()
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


def _quick_limits(path: Path, environment: str | None) -> dict[str, Any]:
    """The spend limits of a config given with `--quick`, and those its
    environments set. Nothing else in the config applies to a quick run."""

    def limits(settings: Any) -> Any:
        if not isinstance(settings, dict):
            return settings  # `apply_environment` refuses it
        return {key: settings[key] for key in LIMIT_KEYS if key in settings}

    config = load_config(path)
    environments = config.get("environments", {})
    if isinstance(environments, dict):
        if environment and environment in environments:
            # Before the trim below, which would drop a misspelt limit.
            check_environment(environments, environment)
        environments = {name: limits(value) for name, value in environments.items()}
    return {**limits(config), "environments": environments}


def _catalog_output(models: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return catalog entries safe for terminal/CI output."""
    shown: list[dict[str, Any]] = redact_secrets(
        [
            {key: value for key, value in model.items() if key != "headers"}
            for model in models
        ]
    )
    return shown


class Outcome(NamedTuple):
    """A finished benchmark, still to be printed."""

    result: Result
    path: Path | None


class Loaded(NamedTuple):
    """What the arguments name as the run, before the `--env` overlay."""

    config: dict[str, Any]
    # The env file to read once the overlay has been applied.
    env_path: Path | None = None
    # `--replay` only: the saved result, its source config and the saved limits.
    replayed: Result | None = None
    source: dict[str, Any] | None = None
    saved_limits: dict[str, Any] | None = None


def _load_quick(parser: argparse.ArgumentParser, args: argparse.Namespace) -> Loaded:
    if not args.models:
        parser.error("--quick requires --models")
    _load_quick_env_file(args)
    return Loaded(
        {
            **(
                _quick_limits(args.config, args.environment_name) if args.config else {}
            ),
            "name": "quick",
            "prompt": args.quick,
            "models": _models_from_cli(args.models),
            "repetitions": 1,
            "warmups": 0,
        }
    )


def _load_replay(parser: argparse.ArgumentParser, args: argparse.Namespace) -> Loaded:
    replayed = comparison.load_saved_result(args.replay, "--replay", replay=True)
    source_config_path = replayed.get("source_config_path")
    load_source = (
        comparison.load_source_config
        if args.trust_result_routes
        else comparison.load_replay_source
    )
    try:
        validate_config_shape(replayed.get("source_config", {}))
        source = load_source(source_config_path)
        config = comparison.replay_config(
            replayed,
            source,
            trust_routes=args.trust_result_routes,
        )
    except ValueError as exc:
        parser.error(str(exc))
    # Before the `--env` overlay, which may raise them.
    saved_limits = {key: config[key] for key in LIMIT_KEYS if key in config}
    # Only the recorded source config path says where the images are.
    config.pop("_config_dir", None)
    # An env file can redirect traffic, so a result alone never picks one.
    env_path = None
    if source is not None:
        env_path = Path(str(source_config_path))
    elif args.trust_result_routes or args.env_file:
        env_path = Path(source_config_path or args.replay)
    return Loaded(config, env_path, replayed, source, saved_limits)


def _names_images(config: dict[str, Any]) -> bool:
    prompts = config.get("prompts", [])
    requests = [config.get("request"), *(prompt.get("request") for prompt in prompts)]
    return any(request and request.get("input_images") for request in requests)


def _set_replay_image_folder(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    loaded: Loaded,
    resolved: dict[str, Any],
) -> None:
    """Point a replay with images at the folder of its recorded source config.

    `resolved` has `--env` applied, so another environment's images do not count.
    """
    if loaded.replayed is None or not _names_images(resolved):
        return
    path = loaded.replayed.get("source_config_path")
    if not path or (not args.trust_result_routes and comparison.is_network_path(path)):
        parser.error(
            "--replay with input_images requires the recorded source config path"
        )
    loaded.config["_config_dir"] = str(Path(path).parent.resolve())


def _load_file(parser: argparse.ArgumentParser, args: argparse.Namespace) -> Loaded:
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
        parser.error("config is required unless --quick, --diff, or --replay is used")
    env_path = None if args.contract_check or args.change_plan else args.config
    return Loaded(load_run_config(args.config), env_path)


def _load(parser: argparse.ArgumentParser, args: argparse.Namespace) -> Loaded:
    if args.quick:
        return _load_quick(parser, args)
    if args.replay:
        return _load_replay(parser, args)
    return _load_file(parser, args)


def _apply_environment(
    parser: argparse.ArgumentParser, args: argparse.Namespace, loaded: Loaded
) -> dict[str, Any]:
    """The loaded config with `--env` applied, and a replay held to its limits."""
    if loaded.replayed is not None:
        # First: a masked schema also fails validation, with an error that hides why.
        resolved = resolve_config(loaded.config, args.environment_name)
        comparison.refuse_masked_text(resolved, loaded.replayed)
        _set_replay_image_folder(parser, args, loaded, resolved)
    config = prepare_config(loaded.config, args.environment_name)
    if loaded.replayed is None:
        return config
    recorded = loaded.replayed.get("selection")
    ran = recorded.get("environment") if isinstance(recorded, dict) else None
    try:
        comparison.apply_current_limits(
            config,
            loaded.saved_limits or {},
            loaded.source,
            args.environment_name or ran,
        )
        if not args.trust_result_routes:
            comparison.check_replay_keys(config, loaded.source)
    except ValueError as exc:
        parser.error(str(exc))
    return config


def _diff(args: argparse.Namespace) -> None:
    diff, exit_code = comparison.judge_comparison(
        comparison.load_saved_result(args.diff[0], "--diff BASELINE"),
        comparison.load_saved_result(args.diff[1], "--diff CURRENT"),
    )
    print(json.dumps(diff, indent=2) if args.json else _format_diff(diff))
    if args.ci and exit_code:
        raise SystemExit(exit_code)


def _show_change_plan(args: argparse.Namespace, config: dict[str, Any]) -> None:
    change_plan = git_change_plan(Path.cwd(), args.change_plan)
    change_payload = {
        "change_plan": change_plan,
        "recommended_commands": _change_plan_commands(
            config, args.config, args.environment_name
        ),
    }
    if args.json:
        print(json.dumps(change_payload, indent=2))
        return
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


# Checked in this order, once the config is loaded and before any mode runs.
_EXCLUSIONS: tuple[common.Exclusion, ...] = (
    *common.SELECTION_EXCLUSIONS,
    (
        lambda args: args.contract_check and (args.tests or args.migration_check),
        "--contract-check cannot be combined with --tests or --migration-check",
    ),
)


def _restore_saved_tests(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    replayed: Result | None,
) -> None:
    """Select the tests of a replayed `--tests` run, as if the flag was given again.

    A non-empty selection flag given with `--replay` wins.
    """
    if replayed is None or args.migration_check or args.tests or args.prompt_name:
        return
    # In the order they ran; `selection.tests` is sorted.
    names = replayed.get("settings", {}).get("profiles")
    recorded = replayed.get("selection")
    # A result saved without a selection cannot say where its tests came from.
    used = recorded.get("tests") if isinstance(recorded, dict) else names
    if not used:
        return
    if not (
        isinstance(names, list)
        and names
        and all(isinstance(name, str) and name for name in names)
    ):
        parser.error(
            "the result does not name the tests it ran; add --tests NAME,... "
            "to --replay"
        )
    args.tests = ",".join(names)


def _reshape(args: argparse.Namespace, config: dict[str, Any]) -> dict[str, Any]:
    """The config as the flags that change what runs leave it."""
    if args.smoke:
        config = apply_smoke_mode(config)
        config.setdefault("save_responses", "failures")
    if args.migration_check:
        config = apply_migration_check(config)
        config.setdefault("save_responses", "failures")
    if args.stop_on:
        config["stop_on"] = args.stop_on
    if args.prompt_name and args.contract_check:
        config = select_custom_prompt(config, args.prompt_name)
    return config


# A mode takes the arguments, the config and what was read from the env file.
# One that checks or plans uses one date for all it prints and exits on.


def _contract_check(
    args: argparse.Namespace,
    config: dict[str, Any],
    environment: dict[str, Any] | None,
) -> None:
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


def _doctor(
    args: argparse.Namespace,
    config: dict[str, Any],
    environment: dict[str, Any] | None,
) -> None:
    today = clock.today_utc()
    report_data = doctor.doctor_report(config, environment, today=today)
    print(
        json.dumps(report_data, indent=2)
        if args.json
        else _format_doctor(report_data, today)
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
        today,
    )


def _pricing_check(
    args: argparse.Namespace,
    config: dict[str, Any],
    environment: dict[str, Any] | None,
) -> None:
    today = clock.today_utc()
    report_data = annotate_coverage(
        pricing_coverage_report(
            model_catalog.resolve_models(config, today=today),
            today,
            require_current_pricing=bool(config.get("require_current_pricing")),
        ),
        today,
    )
    print(json.dumps(report_data, indent=2))
    strict = args.require_fresh_data or bool(config.get("require_current_pricing"))
    if not pricing_check_passes(report_data, strict):
        raise SystemExit(1)
    if stale := report_data["summary"]["stale"]:
        print(
            f"Warning: {reporting.counted(stale, 'stale price')}; "
            "add --require-fresh-data to exit 1.",
            file=sys.stderr,
        )


def _catalog(
    args: argparse.Namespace,
    config: dict[str, Any],
    environment: dict[str, Any] | None,
) -> None:
    models = model_catalog.resolve_models(config, today=clock.today_utc())
    print(json.dumps(mask_base_urls(_catalog_output(models)), indent=2))


def _selected(
    args: argparse.Namespace, config: dict[str, Any]
) -> tuple[dict[str, Any], str | None]:
    """The config narrowed to `--prompt`, and the tests or profile to run."""
    profile_selector = "quick-migration-check" if args.migration_check else args.tests
    if args.prompt_name:
        config = select_custom_prompt(config, args.prompt_name)
    return config, profile_selector


def _with_receipt(
    args: argparse.Namespace, plan: Plan, today: date
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """The dry-run JSON, with an approval receipt written or verified."""
    payload = cast("dict[str, Any]", planning.dry_run_output(plan, today))
    verification = None
    if args.approval_receipt and not plan["budget_limits"]["violations"]:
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
            "plan": planning.dry_run_output(plan, today),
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
            "plan": planning.dry_run_output(plan, today),
            "approval_verification": verification,
        }
    return payload, verification


def _dry_run(
    args: argparse.Namespace,
    config: dict[str, Any],
    environment: dict[str, Any] | None,
) -> None:
    today = clock.today_utc()
    owner_models = list(config.get("models", []))
    config, profile_selector = _selected(args, config)
    require_prompt_selection(config, profile_selector or config.get("profiles"))
    plan = planning.dry_run_plan(
        config,
        profile_selector,
        today=today,
        owner_models=owner_models,
    )
    payload, verification = _with_receipt(args, plan, today)
    print(
        json.dumps(redact_secrets(payload), indent=2)
        if args.json
        else redact_secrets(
            reporting.format_dry_run_plan(plan, today)
            + _migrate_pointer(plan["retirements"], args.config)
        ),
        end="" if not args.json else "\n",
    )
    if verification is not None and not args.json:
        print(f"Approval receipt: {verification['state']} ({verification['reason']})")
    if verification is not None and not verification["ok"]:
        raise SystemExit(1)
    common.raise_limit_breach(plan)
    _checked_retirement_exit(
        plan["retirements"]["decision"],
        planning.output_retirements(plan, today),
        args,
        today,
    )


def _paid_run(
    args: argparse.Namespace,
    config: dict[str, Any],
    environment: dict[str, Any] | None,
) -> Outcome:
    config, profile_selector = _selected(args, config)
    try:
        result, path = runner.paid_run(
            config,
            args.output_dir,
            save=not args.no_save,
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
        )
    except runner.RunStopped as stopped:
        common.end_stopped(stopped)
    except runner.SaveFailed as failed:
        common.end_unsaved(failed)
    return Outcome(result, path)


_Mode = Callable[
    [argparse.Namespace, dict[str, Any], dict[str, Any] | None], Outcome | None
]

# By the flag that asks for it; the first one given wins, and none is a paid run.
_MODES: dict[str, _Mode] = {
    "contract_check": _contract_check,
    "doctor": _doctor,
    "pricing_check": _pricing_check,
    "catalog": _catalog,
    "dry_run": _dry_run,
}


def execute(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> Outcome | None:
    """Do what the arguments ask; return a live run's result for `report`."""
    if args.diff:
        _diff(args)
        return None
    if args.migration_check and args.quick:
        parser.error("--migration-check requires a benchmark configuration")
    loaded = _load(parser, args)
    config = _apply_environment(parser, args, loaded)
    # After the `--env` overlay, which may name its own `env_file`.
    environment = (
        common.load_config_env_file(loaded.env_path, args, config)
        if loaded.env_path is not None
        else None
    )
    if args.change_plan:
        _show_change_plan(args, config)
        return None
    common.refuse_exclusions(parser, args, _EXCLUSIONS)
    config = _reshape(args, config)
    mode = next((run for flag, run in _MODES.items() if getattr(args, flag)), _paid_run)
    # Only these run tests. After the exclusions, which judge only typed flags.
    if mode in (_dry_run, _paid_run):
        _restore_saved_tests(parser, args, loaded.replayed)
    return mode(args, config, environment)


def report(
    args: argparse.Namespace,
    outcome: Outcome,
    baseline_result: Result | None,
) -> None:
    """Print a finished run, and exit with its verdict."""
    result, path = outcome
    baseline_diff: dict[str, Any] | None = None
    ci_failed = False
    if baseline_result is not None:
        baseline_diff, exit_code = comparison.judge_comparison(baseline_result, result)
        # An inconclusive run (3) keeps its own exit code and line below.
        ci_failed = args.ci and exit_code == 1
        if args.json:
            result["baseline_diff"] = baseline_diff
    print(
        json.dumps(result, indent=2)
        if args.json
        else reporting.console_report(
            result, color=sys.stdout.isatty(), baseline_failed=ci_failed
        )
    )
    if baseline_diff is not None and not args.json:
        print(_format_diff(baseline_diff))
    if path is not None:
        print(f"Saved raw result to {path}", file=sys.stderr)
    if ci_failed:
        raise SystemExit(1)
    if exit_code := common.result_exit_code(result):
        raise SystemExit(exit_code)

"""The main command: run a benchmark, or preview, check or compare one.

`cli` parses and checks the arguments and reports errors and interrupts.
"""

from __future__ import annotations

import argparse
import json
import shlex
import signal
import sys
from pathlib import Path
from typing import Any, NamedTuple, NoReturn

from .. import catalog as model_catalog
from .. import compare as comparison
from .. import doctor, env, redaction, reporting, runner
from .. import plan as planning
from .. import retirements as retirement_data
from ..approval import (
    create_approval_receipt,
    load_approval_receipt,
    verify_approval_receipt,
    write_approval_receipt,
)
from ..catalog_watch import filter_changed_models
from ..change_plan import git_change_plan, unreadable_note
from ..client import PROVIDER_DEFAULTS
from ..config import (
    apply_migration_check,
    apply_smoke_mode,
    canonical_test_selector,
    load_config,
    load_json,
    prepare_config,
    require_prompt_selection,
    select_custom_prompt,
    validate_config_shape,
)
from ..contracts import (
    check_contract,
    contract_fixtures_declared,
)
from ..migrate import models_data_flag
from ..pricing import (
    annotate_coverage,
    pricing_check_passes,
    pricing_coverage_report,
)
from ..redaction import (
    mask_base_urls,
    redact_secrets,
)
from ..reporting import matrix_report
from ..retirements import (
    ci_decision,
)
from . import catalog as catalog_commands
from . import common
from . import init as init_command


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


class Outcome(NamedTuple):
    """A finished benchmark, still to be printed."""

    result: dict[str, Any]
    path: Path | None


def execute(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> Outcome | None:
    """Do what the arguments ask; return a live run's result for `report`."""
    path: Path | None = None
    environment: dict[str, Any] | None = None
    deferred_env_path: Path | None = None
    if args.init is not None:
        common.write_json(args.init, init_command.starter_config())
        command = common.display_command()
        print(f"Created {args.init}")
        print(f"Run the no-key demo: {command} {args.init} --no-save")
        print(f"Explore interactively: {command} {args.init} --interactive")
        return None
    if args.diff:
        diff = comparison.compare_results(
            comparison.load_saved_result(args.diff[0], "--diff BASELINE"),
            comparison.load_saved_result(args.diff[1], "--diff CURRENT"),
        )
        print(json.dumps(diff, indent=2) if args.json else _format_diff(diff))
        if args.ci and not diff["ok"]:
            raise SystemExit(1)
        return None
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
    config = prepare_config(config, args.environment_name)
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
        return None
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
    if args.contract_check and (args.profiles or args.tests or args.migration_check):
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
        # A contract check never runs `profiles`, so they must not change what it reads.
        config = select_custom_prompt({**config, "profiles": []}, args.prompt_name)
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
        return None
    if args.doctor:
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
        return None
    if args.pricing_check:
        report_data = annotate_coverage(
            pricing_coverage_report(
                model_catalog.resolve_models(config),
                require_current_pricing=bool(config.get("require_current_pricing")),
            ),
            retirement_data.today_utc(),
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
        return None
    owner_models = list(config.get("models", []))
    if args.changed_since:
        previous_models = _changed_since_models(parser, load_json(args.changed_since))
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
        return None
    profile_selector = (
        "quick-migration-check" if args.migration_check else args.tests or args.profiles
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
            return None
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
                f"Approval receipt: {verification['state']} ({verification['reason']})"
            )
        if verification is not None and not verification["ok"]:
            raise SystemExit(1)
        if not args.interactive:
            common.raise_limit_breach(plan)
        _checked_retirement_exit(
            plan["retirements"]["decision"],
            planning.output_retirements(plan, retirement_data.today_utc()),
            args,
        )
        return None
    use_color = sys.stdout.isatty()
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
    except runner.RunStopped as stopped:
        _end_stopped(stopped)
    except runner.SaveFailed as failed:
        _end_unsaved(failed)
    return Outcome(result, path)


def _end_stopped(stopped: runner.RunStopped) -> NoReturn:
    """Say where a stopped run's result is, and exit 130 or 143."""
    cancelled = stopped.result.get("cancelled")
    finished = (
        f"{cancelled['finished']} of {cancelled['planned']} requests finished, "
        f"{cancelled['unanswered']} unanswered"
        if cancelled
        else "every request had finished"
    )
    if stopped.path is None:
        print(json.dumps(stopped.result, indent=2))
        where = "No result file was written; the result is printed to stdout."
    elif cancelled:
        where = f"Saved the partial result to {stopped.path}"
    else:
        where = f"Saved the result to {stopped.path}"
    name = signal.Signals(stopped.signum).name
    print(f"Benchmark stopped ({name}): {finished}. {where}", file=sys.stderr)
    raise SystemExit(128 + stopped.signum)


def _end_unsaved(failed: runner.SaveFailed) -> NoReturn:
    """Print a paid result that could not be saved, and exit 2."""
    print(json.dumps(failed.result, indent=2))
    kept = f", and finished requests are kept in {failed.partial}"
    print(
        f"{common.display_command()}: error: could not save the result: "
        f"{redact_secrets(str(failed))}; it is printed to stdout"
        f"{kept if failed.partial else ''}",
        file=sys.stderr,
    )
    raise SystemExit(2)


def report(
    args: argparse.Namespace,
    outcome: Outcome,
    baseline_result: dict[str, Any] | None,
) -> None:
    """Print a finished run, exit with its verdict and offer model approval."""
    result, path = outcome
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
        except common.ERRORS as exc:
            print(
                f"{common.display_command()}: error: {redact_secrets(str(exc))}; "
                f"the result was saved to {path}",
                file=sys.stderr,
            )
            raise SystemExit(2) from None

from __future__ import annotations

import argparse
import copy
import hashlib
import importlib
import json
import os
import re
import shlex
import subprocess  # nosec B404 - only CalledProcessError is used
import sys
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, NamedTuple

from . import (
    __version__,
    canary,
    constants,
    contract_draft,
    doctor,
    env,
    model_data,
    redaction,
    reporting,
    retirement_pr,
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
from .env import resolve_config_env_file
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
from .git import run_git
from .migrate import build_report as build_migrate_report
from .migrate import exit_code as migrate_exit_code
from .migrate import exit_decision as migrate_exit_decision
from .migrate import format_report as format_migrate_report
from .migrate import models_data_flag
from .pricing import (
    annotate_coverage,
    pricing_check_passes,
    pricing_coverage_report,
    pricing_freshness_report,
    resolve_pricing,
)
from .redaction import (
    mask_base_urls,
    redact_secrets,
)
from .reporting import render_card_svg, render_job_summary, render_report_html
from .retirements import (
    ci_decision,
    cleared_retirement,
    output_fields,
    retirement_verdict,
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

INSTRUCTION_BLOCK_START = "<!-- llm-preflight:agent-instructions:v1:start -->"
INSTRUCTION_BLOCK_END = "<!-- llm-preflight:agent-instructions:v1:end -->"
_INSTRUCTION_BLOCK = """<!-- llm-preflight:agent-instructions:v1:start -->
## LLM preflight operating rules

Before changing a model ID, provider call, prompt, parser, or tool definition:

1. Read the benchmark configuration and preserve the deployed contract unless a
   contract change is explicitly approved.
2. Run `--doctor`, `--pricing-check`, and `--dry-run` before any live benchmark.
   When the config declares response fixtures or tools, also run
   `--contract-check` without provider access.
   Report the dry-run `retirements` decision with the plan.
   Report `models_data` and any `bundled_status` from the `--json` output.
3. Treat a validator failure as evidence, not a reason to weaken the validator.
   Inspect a saved response or make an explicitly approved contract change.
4. Do not infer a provider for an unknown model ID; use `provider:model`.
5. Do not approve a model, raise a spend limit, or start paid work without
   explicit user approval.
6. Surface every `blocking_warnings` entry verbatim, then run
   `llm-preflight CONFIG --doctor --json` before paid work or approval.

This block is managed by `llm-preflight init --agent-instructions PATH`.
<!-- llm-preflight:agent-instructions:v1:end -->"""


def _render_instruction_block(current: str) -> str:
    starts = current.count(INSTRUCTION_BLOCK_START)
    ends = current.count(INSTRUCTION_BLOCK_END)
    if starts == 0 and ends == 0:
        separator = "" if not current or current.endswith("\n") else "\n"
        return f"{current}{separator}{_INSTRUCTION_BLOCK}\n"
    if starts != 1 or ends != 1:
        raise ValueError("instruction file has incomplete or duplicate managed markers")
    start = current.index(INSTRUCTION_BLOCK_START)
    end = current.index(INSTRUCTION_BLOCK_END)
    if end < start:
        raise ValueError("instruction file has managed markers in the wrong order")
    end += len(INSTRUCTION_BLOCK_END)
    return f"{current[:start]}{_INSTRUCTION_BLOCK}{current[end:]}"


def _prepare_instruction_block(path: Path) -> tuple[str, str]:
    if path.exists() and path.is_dir():
        raise ValueError(
            "agent instruction destination must be a file, not a directory"
        )
    if path.is_symlink():
        raise ValueError(
            "agent instruction destination is a symbolic link; refusing to replace it"
        )
    current = path.read_text(encoding="utf-8") if path.exists() else ""
    return current, _render_instruction_block(current)


def _write_instruction_block(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o644
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", dir=path.parent, text=True
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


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


def _starter_config() -> dict[str, Any]:
    return {
        "name": "first-run",
        "prompt": "Reply with ok.",
        "validation": {"exact": "ok"},
        "models": [
            {
                "name": "local-mock",
                "provider": "mock",
                "model": "local",
                "response": "ok",
                "input_cost_per_million": 0,
                "output_cost_per_million": 0,
            }
        ],
        "repetitions": 1,
        "warmups": 0,
        "save_responses": False,
    }


def _starter_request(provider: str) -> dict[str, Any]:
    request = dict(common.SMOKE_REQUEST)
    if provider != "mistral":
        request.pop("provider_options")
    return request


def _provider_starter_config(
    provider: str, model: str, api_key_env: str, env_file: str | None = None
) -> dict[str, Any]:
    if provider == "foundry":
        raise ValueError(
            "no starter for foundry: every resource has its own base_url; "
            "copy examples/foundry-mai-thinking-1.json and set base_url"
        )
    if provider == "bedrock":
        raise ValueError(
            "no starter for bedrock: every Region has its own base_url; "
            "copy examples/bedrock-amazon-ergo-1.0.json and set base_url"
        )
    if provider not in PROVIDER_DEFAULTS or provider in {"mock", "openai_compatible"}:
        raise ValueError(f"unsupported starter provider {provider!r}")
    if not model.strip():
        raise ValueError("--model must not be empty")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", api_key_env):
        raise ValueError("--api-key-env must be a valid environment variable name")
    config: dict[str, Any] = {
        "name": f"{provider}-starter",
        "prompt": "Reply with ok.",
        "validation": {"exact": "ok"},
        "validation_fixtures": [
            {"name": "accepted-label", "response": "ok", "expect": "pass"},
            {"name": "rejected-label", "response": "not ok", "expect": "fail"},
        ],
        "models": [
            {
                "name": f"{provider}-{model}",
                "provider": provider,
                "model": model,
                "api_key_env": api_key_env,
            }
        ],
        "repetitions": 1,
        "warmups": 0,
        "concurrency": 1,
        "max_requests": 3,
        "max_estimated_cost_usd": 0.05,
        "save_responses": "failures",
        "request": _starter_request(provider),
    }
    if env_file is not None:
        config["env_file"] = env_file
    return config


def _write_env_example(path: Path, api_key_env: str) -> None:
    if path.is_symlink():
        raise ValueError(f"{path} is a symbolic link; refusing to write through it")
    try:
        with path.open("x", encoding="utf-8") as handle:
            handle.write(
                "# Set this value locally or as a CI secret. "
                "Never commit real credentials.\n"
                f'{api_key_env}=""\n'
            )
    except FileExistsError as exc:
        raise ValueError(f"{path} already exists; refusing to overwrite it") from exc


def _refresh_hint(instructions: Path) -> str:
    """How to rewrite the managed block without overwriting a benchmark config."""
    unused = Path("unused-benchmark.json")
    number = 1
    while unused.exists() or unused.is_symlink():
        number += 1
        unused = Path(f"unused-benchmark-{number}.json")
    command = (
        f"{common.display_command()} init {unused} "
        f"--agent-instructions {shlex.quote(str(instructions))}"
    )
    return (
        f"To refresh it, run `{redaction.printable(command)}`, then delete {unused}. "
        "Do not use --force on your own config: it overwrites it."
    )


def _warn_retired_model(provider: str, model: str) -> None:
    """Say on stderr that a new starter names a retired or retiring model."""
    today = retirement_data.today_utc()
    verdict = retirement_verdict(provider, model, today)
    if verdict["status"] not in {"retired", "retiring"}:
        name = f"{provider}:{model}"
        entry = {**verdict, **output_fields(provider, model, verdict, today, None)}
        message = cleared_retirement(name, entry)
        overlay = model_data.active()
        if (
            overlay is not None
            and entry.get("bundled_status") in {"retired", "retiring"}
            and entry["status"] == "stale"
        ):
            message = (
                f"{name} is {entry['bundled_status']} in the bundled snapshot; "
                f"the row in {overlay.label} is stale"
            )
        if message:
            print(
                redact_secrets(redaction.printable(f"Overlay: {message}")),
                file=sys.stderr,
            )
        return
    line = f"Warning: {provider}:{model} is {reporting.retirement_phrase(verdict)}"
    if verdict.get("replacement_status") in {"retired", "retiring"}:
        line += f"; {verdict['replacement']} is itself {verdict['replacement_status']}"
    print(redact_secrets(redaction.printable(line)), file=sys.stderr)


def _init_main(argv: list[str]) -> None:
    parser = common.Parser(prog=f"{common.display_command()} init")
    parser.add_argument("path", nargs="?", type=Path, default=Path("benchmark.json"))
    parser.add_argument("--template", choices=("mock", "provider"), default="mock")
    parser.add_argument("--provider")
    parser.add_argument("--model")
    parser.add_argument("--api-key-env")
    parser.add_argument(
        "--env-file",
        type=Path,
        help="reference an existing env file relative to the new benchmark config",
    )
    parser.add_argument(
        "--interactive",
        action="store_true",
        help="prompt for a provider starter configuration and optional env-file reference",
    )
    parser.add_argument("--write-env-example", action="store_true")
    parser.add_argument(
        "--agent-instructions",
        type=Path,
        help="opt in to a managed preflight block in this instruction file",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="check the managed instruction block for drift without writing files",
    )
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    if args.interactive:
        if args.template != "provider":
            parser.error("--interactive requires --template provider")
        entered_path = common.interactive_input(
            f"Benchmark config path [{args.path}]: "
        ).strip()
        if entered_path:
            args.path = Path(entered_path)
        for attribute, label in (
            ("provider", "Provider"),
            ("model", "Model"),
            ("api_key_env", "API key environment variable"),
        ):
            if getattr(args, attribute) is None:
                value = common.interactive_input(f"{label}: ").strip()
                if not value:
                    parser.error(f"{label.lower()} is required")
                setattr(args, attribute, value)
        if args.env_file is None:
            entered_env_file = common.interactive_input(
                "Existing env file relative to the config (blank for default): "
            ).strip()
            if entered_env_file:
                args.env_file = Path(entered_env_file)
    if args.check:
        if args.agent_instructions is None:
            parser.error("--check requires --agent-instructions PATH")
        current, expected = _prepare_instruction_block(args.agent_instructions)
        if current != expected:
            print("Managed agent instruction block has drifted.", file=sys.stderr)
            print(_refresh_hint(args.agent_instructions), file=sys.stderr)
            raise SystemExit(1)
        print("Managed agent instruction block is current.")
        return
    if (
        args.agent_instructions is not None
        and args.agent_instructions.resolve() == args.path.resolve()
    ):
        parser.error("--agent-instructions must differ from the benchmark config path")
    if args.path.exists() and args.path.is_dir():
        parser.error("destination must be a file, not a directory")
    if args.template == "mock":
        if args.write_env_example:
            parser.error("--write-env-example requires --template provider")
        if any((args.provider, args.model, args.api_key_env, args.env_file)):
            parser.error("provider options require --template provider")
        config = _starter_config()
        live = False
    else:
        if not all((args.provider, args.model, args.api_key_env)):
            parser.error(
                "--template provider requires --provider, --model and --api-key-env"
            )
        try:
            if args.env_file is not None:
                resolve_config_env_file(args.path, {"env_file": str(args.env_file)})
            config = _provider_starter_config(
                args.provider,
                args.model,
                args.api_key_env,
                str(args.env_file) if args.env_file is not None else None,
            )
        except ValueError as exc:
            parser.error(str(exc))
        # Read before anything is written: an invalid file stops the command.
        overlay = common.load_models_data(parser, None)
        live = True
    if args.path.exists() and not args.force:
        parser.error(f"{args.path} already exists; refusing to overwrite it")
    if args.force and args.path.is_symlink():
        parser.error(f"{args.path} is a symbolic link; refusing to replace it")
    env_example = args.path.parent / ".env.example"
    if args.write_env_example and env_example.is_symlink():
        parser.error(f"{env_example} is a symbolic link; refusing to write through it")
    if args.write_env_example and env_example.exists():
        parser.error(f"{env_example} already exists; refusing to overwrite it")
    instruction_content: str | None = None
    if args.agent_instructions is not None:
        _, instruction_content = _prepare_instruction_block(args.agent_instructions)
    common.write_json(args.path, config, force=args.force)
    if args.write_env_example:
        _write_env_example(env_example, args.api_key_env)
    if instruction_content is not None:
        _write_instruction_block(args.agent_instructions, instruction_content)
    command = common.display_command()
    print(f"Created {args.path}")
    if live:
        print("Live provider starter: review the plan before paid requests.")
        print(f"Next: {command} {args.path} --contract-check")
        print(f"Then: {command} {args.path} --doctor")
        print(f"Then: {command} {args.path} --smoke --dry-run")
        with model_data.applied(overlay):
            _warn_retired_model(args.provider, args.model)
    else:
        print(f"Run the no-key demo: {command} {args.path} --no-save")
        print(f"Explore interactively: {command} {args.path} --interactive")


def _require_alias_objects(config: dict[str, Any]) -> None:
    used = [model for model in config.get("models", []) if isinstance(model, str)]
    if not used:
        return
    aliases = config.get("aliases")
    if not isinstance(aliases, dict):
        aliases = {}
    for name in dict.fromkeys(used):
        alias = aliases.get(name)
        if not isinstance(alias, dict) or "model" not in alias:
            raise ValueError(f"aliases.{name} must be an object with 'model'")


def _with_priced_rows(
    config: dict[str, Any], priced: list[dict[str, Any]]
) -> dict[str, Any]:
    """Put each priced row back where it came from: alias definition or list slot."""
    updated = copy.deepcopy(config)
    for index, (raw, row) in enumerate(zip(config.get("models", []), priced)):
        if isinstance(raw, str):
            updated["aliases"][raw] = row
        else:
            updated["models"][index] = row
    return updated


def _pricing_refresh_main(argv: list[str]) -> None:
    parser = common.Parser(prog=f"{common.display_command()} pricing-refresh")
    parser.add_argument("config", type=Path)
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--provider", choices=("openrouter",))
    parser.add_argument("--max-age-days", type=int, default=30)
    args = parser.parse_args(argv)
    if args.max_age_days < 0:
        parser.error("--max-age-days must be zero or greater")
    config = load_config(args.config)
    _require_alias_objects(config)
    resolved = apply_model_aliases(config)
    providers = {args.provider} if args.provider else {"openrouter"}
    sources = [
        {**source, "limit": 1000, "api_key_env": None}
        for source in config.get("discovery", [])
        if source.get("provider") in providers
    ]
    if not sources and any(
        model.get("provider") == "openrouter" for model in resolved.get("models", [])
    ):
        sources = [{"provider": "openrouter", "limit": 1000, "api_key_env": None}]
    catalog: list[dict[str, Any]] = []
    if not args.offline:
        for source in sources:
            catalog.extend(model_catalog.discover_models(source))
    resolution = resolve_pricing(
        resolved.get("models", []),
        {
            "catalog": catalog,
            "source_url": "https://openrouter.ai/api/v1/models",
        }
        if catalog
        else None,
    )
    models = resolution["models"]
    payload = {
        "ok": True,
        "changes": resolution["changes"],
        "written": args.write,
        "offline": args.offline,
        "pricing_fingerprint": resolution["fingerprint"],
        "pricing_warnings": pricing_freshness_report(
            models,
            max_age_days=args.max_age_days,
            enforce_override_freshness=bool(config.get("require_current_pricing")),
        )["warnings"],
        "pricing_coverage": pricing_coverage_report(
            models,
            max_age_days=args.max_age_days,
            require_current_pricing=bool(config.get("require_current_pricing")),
        ),
    }
    if args.write:
        common.write_json(args.config, _with_priced_rows(config, models), force=True)
    print(
        json.dumps(payload, indent=2)
        if args.json
        else "\n".join(
            [f"Pricing changes: {len(payload['changes'])}"]
            + [
                f"- {change['provider']}:{change['model']}: "
                f"{change['before']} -> {change['after']}"
                for change in payload["changes"]
            ]
        )
    )


def _live_run_reads_id_as_text(model: dict[str, Any]) -> bool:
    """Whether a live run on this route needs the model ID to be text.

    OpenAI reads it to build the request. Foundry reads it to look up a bundled
    price, which an entry with both of its own prices skips.
    """
    if model.get("provider") == "foundry":
        prices = ("input_cost_per_million", "output_cost_per_million")
        return any(model.get(key) is None for key in prices)
    return model.get("provider") == "openai"


def _migrate_smoke(path: Path, args: argparse.Namespace) -> dict[str, Any]:
    """The one paid run: budget, then env file, then the benchmark."""
    config = planning._migrate_config(path)
    if "prompt" not in config and not selected_profiles(config, None):
        raise ValueError("select a custom prompt before running the benchmark")
    try:
        planning.check_budget(config)
    except (TypeError, AttributeError):
        raise ValueError("candidate config has a value of the wrong type") from None
    if any(model.get("provider") != "mock" for model in config["models"]):
        common.load_config_env_file(path, args, config)
    config["_source_config_path"] = str(path.resolve())
    selection = {
        "prompt": None,
        "tests": None,
        "environment": None,
        "migration_check": False,
        "smoke": False,
    }
    try:
        with benchmark_run_lock(args.output_dir):
            result = runner.redact_result(
                runner.run_benchmark(config, selection=selection)
            )
    except (TypeError, AttributeError):
        raise ValueError(
            "candidate config has a value of the wrong type; a provider request "
            "may already have been sent"
        ) from None
    return {"result": result, "path": str(runner.save_result(result, args.output_dir))}


def _migrate_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if args.replace and not args.output:
        parser.error("--replace requires --output")
    reading = args.run or args.verify_approval_receipt
    if reading and not args.output:
        parser.error("--run and --verify-approval-receipt require --output")
    if reading and args.source:
        parser.error("--source cannot be combined with --run or the receipt check")
    if reading and args.replace:
        parser.error("--replace cannot be combined with --run or the receipt check")
    if args.no_env_file and args.env_file:
        parser.error("--no-env-file cannot be combined with --env-file")
    if (args.env_file or args.no_env_file or args.output_dir) and not args.run:
        parser.error("--env-file, --no-env-file and --output-dir require --run")


def _migrate_main(argv: list[str]) -> None:
    parser = common.Parser(
        prog="llm-preflight migrate",
        description=(
            "Report which provider-named replacement applies to each retired "
            "model in a config; with --output, write a candidate config of the "
            "replacements; with --run and a recorded approval receipt, run the "
            "bounded smoke on it. Calls no provider without --run"
        ),
    )
    parser.add_argument("config", type=Path, help="benchmark config JSON to inspect")
    parser.add_argument(
        "--output",
        type=Path,
        help="write the candidate config here, in the config's directory",
    )
    parser.add_argument(
        "--replace", action="store_true", help="overwrite an existing --output file"
    )
    parser.add_argument(
        "--run",
        action="store_true",
        help="run the smoke on the existing --output once a receipt verifies",
    )
    parser.add_argument(
        "--verify-approval-receipt",
        type=Path,
        help="check this receipt against the existing --output plan",
    )
    parser.add_argument("--output-dir", type=Path, help="result directory for --run")
    parser.add_argument("--env-file", type=Path, help="env file for --run")
    parser.add_argument(
        "--no-env-file", action="store_true", help="load no env file for --run"
    )
    parser.add_argument(
        "--ci", action="store_true", help="exit 1 on fail and 3 on inconclusive"
    )
    parser.add_argument(
        "--source",
        type=Path,
        help=(
            "list the SDK calls under this path that use a replaced model; "
            "defaults to the current directory inside a Git work tree"
        ),
    )
    common.add_require_fresh_argument(parser, "with --ci and without --run")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    common.add_models_data_argument(parser)
    args = parser.parse_args(argv)
    if args.require_fresh_data and (args.run or not args.ci):
        parser.error("--require-fresh-data needs --ci without --run")
    _migrate_args(parser, args)
    args.output_dir = args.output_dir or Path("results")
    with model_data.applied(common.load_models_data(parser, args.models_data)):
        _migrate_report(args)


def _in_work_tree(path: Path) -> bool:
    try:
        answer = run_git(path, "rev-parse", "--is-inside-work-tree").stdout
    except (OSError, ValueError, subprocess.CalledProcessError):
        return False
    return answer.strip() == "true"


def _migrate_report(args: argparse.Namespace) -> None:
    source = args.source
    reading = args.run or args.verify_approval_receipt
    if source is None and not reading and _in_work_tree(Path(".")):
        source = Path(".")
    report = build_migrate_report(
        args.config,
        retirement_data.today_utc(),
        output=args.output,
        replace=args.replace,
        plan_for=planning._migrate_plan,
        run=args.run,
        receipt=args.verify_approval_receipt,
        smoke_for=lambda path: _migrate_smoke(path, args),
        source=source,
        source_hint=True,
    )
    print(
        json.dumps(report, indent=2)
        if args.json
        else format_migrate_report(
            report,
            ci=args.ci,
            run=args.run,
            reading=bool(args.verify_approval_receipt),
            require_fresh=args.require_fresh_data,
        ),
        end="\n" if args.json else "",
    )
    decision = migrate_exit_decision(report, args.run, args.require_fresh_data)
    code = migrate_exit_code(decision, args.ci, args.run)
    if args.ci and args.json and decision != report["decision"]:
        print(f"Warning: {reporting.STALE_WARNING}.", file=sys.stderr)
    if code:
        raise SystemExit(code)


def _draft_contract_main(argv: list[str]) -> None:
    parser = common.Parser(
        prog="llm-preflight draft-contract",
        description=(
            "Read the Python models or a JSON Schema file a project already has "
            "and print a draft output contract with the source line of every "
            "rule. The code is read, never imported or run; no provider is "
            "called; nothing is written without --output"
        ),
    )
    parser.add_argument("path", type=Path, help="project directory or Python file")
    parser.add_argument(
        "--target",
        help=(
            "model to draft, as FILE or FILE:NAME relative to PATH, or a "
            "JSON Schema file relative to PATH"
        ),
    )
    parser.add_argument(
        "--responses",
        type=Path,
        help=(
            "a file or folder of recorded model responses to use as pass "
            "fixtures (.jsonl is one response per line)"
        ),
    )
    parser.add_argument("--output", type=Path, help="write the draft config here")
    parser.add_argument(
        "--replace", action="store_true", help="overwrite an existing --output file"
    )
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(argv)
    if args.replace and not args.output:
        parser.error("--replace requires --output")
    if args.output:
        contract_draft.refuse_output(args.output, args.replace)
    report = contract_draft.build_report(args.path, args.target, args.responses)
    if args.output and report["ok"]:
        contract_draft.write_config(report, args.output, args.replace)
    report["next_commands"] = contract_draft.next_commands(
        report, args.path, args.target, args.responses
    )
    print(
        json.dumps(report, indent=2, ensure_ascii=False)
        if args.json
        else contract_draft.format_report(report),
        end="\n" if args.json else "",
    )
    code = contract_draft.exit_code(report)
    if code:
        raise SystemExit(code)


def _retirement_pr_args(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> None:
    approving = args.approve_comment is not None
    if approving and not (args.approver and args.approval_url):
        parser.error("--approve-comment requires --approver and --approval-url")
    if (args.approver or args.approval_url) and not approving:
        parser.error("--approver and --approval-url require --approve-comment")
    if (args.env_file or args.no_env_file or args.output_dir) and not approving:
        parser.error(
            "--env-file, --no-env-file and --output-dir require --approve-comment"
        )
    if args.no_env_file and args.env_file:
        parser.error("--no-env-file cannot be combined with --env-file")
    if args.allow_dirty and approving:
        parser.error("--allow-dirty cannot be combined with --approve-comment")


def _retirement_pr_main(argv: list[str]) -> None:
    parser = common.Parser(
        prog="llm-preflight retirement-pr",
        description=(
            "Replace retiring literal model IDs in a repository with the "
            "provider-named replacement and write a pull request body with a "
            "pass, fail or inconclusive verdict. Calls no provider unless "
            "--approve-comment holds a valid approval whose bounds cover the plan"
        ),
    )
    parser.add_argument(
        "--config", type=Path, help="benchmark config JSON (the contract)"
    )
    parser.add_argument(
        "--source", type=Path, default=Path("."), help="repository to edit"
    )
    parser.add_argument(
        "--body", type=Path, required=True, help="write the PR body here"
    )
    parser.add_argument(
        "--approve-comment",
        type=Path,
        help="file holding the '/llm-preflight approve ...' comment; runs the one paid check",
    )
    parser.add_argument("--approver", help="login of the commenter")
    parser.add_argument("--approval-url", help="https URL of the comment")
    parser.add_argument(
        "--output-dir", type=Path, help="result directory for the paid check"
    )
    parser.add_argument("--env-file", type=Path, help="env file for the paid check")
    parser.add_argument(
        "--no-env-file", action="store_true", help="load no env file for the paid check"
    )
    parser.add_argument(
        "--allow-dirty",
        action="store_true",
        help="edit a source directory that has uncommitted changes",
    )
    parser.add_argument("--json", action="store_true", help="print the result as JSON")
    args = parser.parse_args(argv)
    _retirement_pr_args(parser, args)
    args.output_dir = args.output_dir or Path("results")
    approval = None
    if args.approve_comment:
        text = args.approve_comment.read_bytes()[: retirement_pr.MAX_COMMENT_BYTES + 1]
        approval = (text.decode("utf-8", "replace"), args.approver, args.approval_url)
    result = retirement_pr.run(
        root=args.source,
        config=args.config,
        today=retirement_data.today_utc(),
        plan_for=planning._migrate_plan,
        smoke_for=lambda path: _migrate_smoke(path, args),
        approval=approval,
        allow_dirty=args.allow_dirty,
    )
    if result["stage"] != "refused" and result["pr"]:
        args.body.write_text(retirement_pr.build_body(result), encoding="utf-8")
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(
            f"Decision: {result['decision']} ({result['reason']}); "
            f"stage {result['stage']}; {len(result['swaps'])} replaced, "
            f"{len(result['skipped'])} skipped, "
            f"{result['paid_requests_made']} provider requests."
        )
    code = retirement_pr.exit_status(result)
    if code:
        raise SystemExit(code)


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


def _report_main(argv: list[str]) -> None:
    parser = common.Parser(
        prog=f"{common.display_command()} report",
        description="Render a safe offline report from saved result JSON",
    )
    parser.add_argument("result", type=Path, help="saved schema-version-1 result JSON")
    parser.add_argument(
        "--format",
        choices=("html", "markdown", "svg"),
        default="html",
        help=(
            "offline HTML report, compact GitHub-flavored Markdown summary, "
            "or self-contained SVG card"
        ),
    )
    parser.add_argument(
        "--record",
        type=Path,
        help="with --format svg: this result's preflight record, for its valid-until date",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="write to this path instead of standard output",
    )
    args = parser.parse_args(argv)
    if args.record and args.format != "svg":
        parser.error("--record needs --format svg")
    if args.output and args.output.exists():
        for source in (args.result, args.record):
            # samefile also catches another spelling, a symlink or a hard link.
            if source and source.exists() and args.output.samefile(source):
                parser.error(
                    f"{args.output} is an input file; refusing to overwrite it"
                )
    payload = load_json(args.result)
    if args.format == "svg":
        today = retirement_data.today_utc()
        record = _card_record(args.result, args.record, today) if args.record else None
        rendered = render_card_svg(payload, today=today, record=record)
    elif args.format == "html":
        rendered = render_report_html(payload)
    else:
        rendered = render_job_summary(payload)
    if args.output:
        if args.output.is_symlink():
            parser.error(
                f"{args.output} is a symbolic link; refusing to write through it"
            )
        args.output.write_text(rendered, encoding="utf-8")
        print(f"Saved {args.format} report to {args.output}")
    else:
        sys.stdout.write(rendered)


def _card_record(result_path: Path, record_path: Path, today: date) -> dict[str, Any]:
    """The verifier's report for an intact record of exactly this result.

    A card never shows a record that fails verification or attests other bytes.
    A record is untrusted input, so a refusal escapes what it quotes from it.
    """
    record = load_record(record_path)
    report = verify_record(record, record_path, today)
    if not report["integrity"]["ok"]:
        raise ValueError(
            redaction.printable(
                f"{record_path} fails its integrity check: "
                f"{report['integrity']['problems'][0]}; run "
                f"{common.display_command()} verify {shlex.quote(str(record_path))}"
            )
        )
    attested = next(
        subject["digest"]["sha256"]
        for subject in record["subject"]
        if subject["annotations"]["role"] == "result"
    )
    if hashlib.sha256(result_path.read_bytes()).hexdigest() != attested:
        raise ValueError(
            redaction.printable(
                f"{record_path} does not attest {result_path}: "
                "its result digest differs"
            )
        )
    return report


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
    ("report",): _ATTEST._replace(target="llm_preflight.cli:_report_main"),
    ("canary",): _ATTEST._replace(
        target="llm_preflight.cli:_canary_main",
        cancelled="Cancelled. Requests already sent may be billed.",
    ),
    ("pricing-refresh",): _Command(
        "llm_preflight.cli:_pricing_refresh_main",
        "Pricing refresh cancelled; no files changed.",
    ),
    ("init",): _Command(
        "llm_preflight.cli:_init_main",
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
    ("migrate",): _Command("llm_preflight.cli:_migrate_main"),
    ("draft-contract",): _Command("llm_preflight.cli:_draft_contract_main"),
    ("retirement-pr",): _Command("llm_preflight.cli:_retirement_pr_main"),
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
            common.write_json(args.init, _starter_config())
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

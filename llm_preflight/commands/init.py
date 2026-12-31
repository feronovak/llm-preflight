"""The `init` command: a starter config and the agent-instruction block."""

from __future__ import annotations

import argparse
import os
import re
import shlex
import sys
import tempfile
from datetime import date
from pathlib import Path
from typing import Any

from .. import clock, constants, model_data, redaction, reporting
from ..env import resolve_config_env_file
from ..providers import PROVIDER_DEFAULTS
from ..redaction import redact_secrets
from ..retirements import cleared_retirement, output_fields, retirement_verdict
from . import common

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
   Report `models_data` and any `bundled_status` or `bundled` from the `--json` output.
   Before moving Anthropic calls in Python to another model, run
   `llm-preflight --audit-source . --to MODEL` and report the calls that still
   break or need review.
3. Treat a validator failure as evidence, not a reason to weaken the validator.
   Inspect a saved response or make an explicitly approved contract change.
4. Do not infer a provider for an unknown model ID; use `provider:model`.
5. Do not approve a model, raise a spend limit, or start paid work without
   explicit user approval.
6. Surface every `blocking_warnings` entry verbatim, then run
   `llm-preflight CONFIG --doctor --json` before paid work or approval.

This block is managed by `llm-preflight init --agent-instructions PATH`.
<!-- llm-preflight:agent-instructions:v1:end -->"""
_JSON_REFUSAL = "--refresh does not write to a .json file"
# OpenAI serves these models only on the Responses API.
_RESPONSES_ONLY_MODELS = frozenset(
    {
        "gpt-5.6-cyber",
        "gpt-6-cyber",
        "gpt-6.2-cyber",
        "gpt-daybreak-blue-latest",
        "gpt-daybreak-red-latest",
    }
)


def _render_instruction_block(current: str) -> str:
    first_ending = re.search(r"\r?\n", current)
    newline = first_ending.group() if first_ending else "\n"
    block = _INSTRUCTION_BLOCK.replace("\n", newline)
    starts = current.count(INSTRUCTION_BLOCK_START)
    ends = current.count(INSTRUCTION_BLOCK_END)
    if starts == 0 and ends == 0:
        separator = "" if not current or current.endswith(("\n", "\r")) else newline
        return f"{current}{separator}{block}{newline}"
    if starts != 1 or ends != 1:
        raise ValueError("instruction file has incomplete or duplicate managed markers")
    start = current.index(INSTRUCTION_BLOCK_START)
    end = current.index(INSTRUCTION_BLOCK_END)
    if end < start:
        raise ValueError("instruction file has managed markers in the wrong order")
    end += len(INSTRUCTION_BLOCK_END)
    if re.sub(r"\r\n?", "\n", current[start:end]) == _INSTRUCTION_BLOCK:
        return current
    return f"{current[:start]}{block}{current[end:]}"


def _prepare_instruction_block(path: Path) -> tuple[str, str]:
    if path.exists() and path.is_dir():
        raise ValueError(
            "agent instruction destination must be a file, not a directory"
        )
    if path.is_symlink():
        raise ValueError(
            "agent instruction destination is a symbolic link; refusing to replace it"
        )
    # Bytes, not text mode: the user's line endings must survive the rewrite.
    current = path.read_bytes().decode("utf-8") if path.exists() else ""
    return current, _render_instruction_block(current)


def _write_instruction_block(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o644
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", dir=path.parent
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write(content.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


def starter_config() -> dict[str, Any]:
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
    provider: str,
    model: str,
    api_key_env: str,
    env_file: str | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    if provider == "foundry":
        raise ValueError(
            "no starter for foundry: every resource has its own base_url; "
            "see https://github.com/feronovak/llm-preflight/blob/main/"
            "docs/guides/native-providers.md#microsoft-foundry"
        )
    if provider == "bedrock":
        raise ValueError(
            "no starter for bedrock: every Region has its own base_url; "
            "see https://github.com/feronovak/llm-preflight/blob/main/"
            "docs/guides/native-providers.md#amazon-bedrock"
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
    if provider == "openai" and model in _RESPONSES_ONLY_MODELS:
        config["models"][0]["adapter"] = "openai_responses"
    if env_file is not None:
        config["env_file"] = env_file
    today = today or clock.today_utc()
    _turn_off_unrated_write(config, today)
    _fit_output_limit(config, today)
    return config


def _unrated_writes(config: dict[str, Any], today: date) -> list[str]:
    """What makes the starter write to the cache at a rate its price lacks."""
    from .. import catalog, client, pricing

    try:
        models = catalog.resolve_models(config, today=today)
        model = pricing.resolve_pricing(models, {"today": today})["models"][0]
        return client.unpriced_cache_write_settings(model, config["request"], today)
    except ValueError:
        return []  # --doctor and --dry-run report why the config is refused


def _turn_off_unrated_write(config: dict[str, Any], today: date) -> None:
    """Ask for no cache write where its cost would be unknown, if the route can."""
    from .. import client

    if not _unrated_writes(config, today):
        return
    model = config["models"][0]
    # The provider's own section, so a model of another provider never gets it.
    section = {model["provider"]: {"prompt_cache_options": {"mode": "explicit"}}}
    request = {**config["request"], "provider_options": section}
    try:
        client.validate_native_request_options(model, request)
    except ValueError:
        return  # the adapter refuses the setting
    if not _unrated_writes({**config, "request": request}, today):
        config["request"] = request


def _fit_output_limit(config: dict[str, Any], today: date) -> None:
    """Lower the output limit of a starter that its own cost cap would refuse."""
    from .. import plan

    request = config["request"]
    default = request["max_output_tokens"]
    # 16 is the smallest limit the OpenAI Responses API accepts.
    for limit in range(default, 15, -1):
        request["max_output_tokens"] = limit
        try:
            cost = plan.estimate_budget(config, today=today)[
                "maximum_estimated_cost_usd"
            ]
        except ValueError:
            break  # --doctor and --dry-run report why the request is refused
        if cost is None or cost <= config["max_estimated_cost_usd"]:
            return
    request["max_output_tokens"] = default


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


def _is_json_file(path: Path) -> bool:
    """Configs are JSON and instruction files are not, so no config is read."""
    return path.suffix.lower() == ".json"


def _refresh_hint(instructions: Path) -> str:
    """How to rewrite the managed block without touching a benchmark config."""
    if _is_json_file(instructions):
        return f"{_JSON_REFUSAL}."
    command = (
        f"{common.display_command()} init "
        f"--agent-instructions {shlex.quote(str(instructions))} --refresh"
    )
    return f"To refresh it, run `{redaction.printable(command)}`."


def _refresh_conflicts(args: argparse.Namespace) -> list[str]:
    """Name the arguments that belong to a check or to creating a config."""
    given = {
        "a config path": args.path,
        "--check": args.check,
        "--force": args.force,
        "--template": args.template,
        "--provider": args.provider,
        "--model": args.model,
        "--api-key-env": args.api_key_env,
        "--env-file": args.env_file,
        "--write-env-example": args.write_env_example,
    }
    return [name for name, value in given.items() if value not in (None, False)]


def _refresh_instruction_block(path: Path) -> None:
    current, expected = _prepare_instruction_block(path)
    if current == expected:
        print("Managed agent instruction block is current.")
        return
    _write_instruction_block(path, expected)
    print("Refreshed the managed agent instruction block.")


def _warn_retired_model(provider: str, model: str, today: date) -> None:
    """Say on stderr that a new starter names a retired or retiring model."""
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
    age = output_fields(provider, model, verdict, today)["data_age_days"]
    phrase = reporting.retirement_phrase({**verdict, "data_age_days": age})
    line = f"Warning: {provider}:{model} is {phrase}"
    if verdict.get("replacement_status") in {"retired", "retiring"}:
        line += f"; {verdict['replacement']} is itself {verdict['replacement_status']}"
    print(redact_secrets(redaction.printable(line)), file=sys.stderr)


def _warn_unrated_write(config: dict[str, Any], today: date) -> None:
    """Say on stderr that the new starter's own cost limit refuses it, and why."""
    from .. import pricing

    if not _unrated_writes(config, today):
        return
    model = config["models"][0]
    # Google reports no written count, so an added write rate would not help.
    advice = (
        " and Google reports no written count. Add input_cost_per_million at the "
        "write rate and output_cost_per_million to the model in this starter, and "
        "no cache_write_input_cost_per_million."
        if pricing.bills_gemini_writes(model, today)
        else ". Add cache_write_input_cost_per_million to its row in "
        f"{constants.DEFAULT_OVERLAY.as_posix()}, then run init again with --force."
    )
    line = (
        "Warning: the cost limit in this starter refuses it: "
        f"{model['provider']}:{model['model']} writes to the cache without being "
        f"asked and its price states no cache-write rate{advice}"
    )
    print(redact_secrets(redaction.printable(line)), file=sys.stderr)


def _warn_uncapped_reasoning(config: dict[str, Any]) -> None:
    """Say on stderr that xAI reasoning makes the starter's cost limit refuse it."""
    from .. import client

    model = config["models"][0]
    settings = client.uncapped_reasoning_settings(model, config["request"])
    if not settings:
        return
    # Only a model that can turn reasoning off names a setting.
    effort = (
        ', or set reasoning_effort "none" in request.provider_options'
        if "request.provider_options" in settings[0]
        else ""
    )
    line = (
        "Warning: the cost limit in this starter refuses it: "
        f"{model['provider']}:{model['model']} bills reasoning beyond any output "
        f"limit. Remove max_estimated_cost_usd from this starter{effort}."
    )
    print(redact_secrets(redaction.printable(line)), file=sys.stderr)


def _init_parser() -> argparse.ArgumentParser:
    parser = common.Parser(prog=f"{common.display_command()} init")
    parser.add_argument("path", nargs="?", type=Path, help="default: benchmark.json")
    parser.add_argument(
        "--template", choices=("mock", "provider"), help="default: mock"
    )
    parser.add_argument("--provider")
    parser.add_argument("--model")
    parser.add_argument("--api-key-env")
    parser.add_argument(
        "--env-file",
        type=Path,
        help="reference an existing env file relative to the new benchmark config",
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
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="rewrite the managed instruction block without creating a config",
    )
    parser.add_argument("--force", action="store_true")
    return parser


def _refresh(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if args.agent_instructions is None:
        parser.error("--refresh requires --agent-instructions PATH")
    conflicts = _refresh_conflicts(args)
    if conflicts:
        parser.error(f"--refresh cannot be used with {', '.join(conflicts)}")
    if _is_json_file(args.agent_instructions):
        parser.error(_JSON_REFUSAL)
    _refresh_instruction_block(args.agent_instructions)


def _check(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if args.agent_instructions is None:
        parser.error("--check requires --agent-instructions PATH")
    current, expected = _prepare_instruction_block(args.agent_instructions)
    if current != expected:
        print("Managed agent instruction block has drifted.", file=sys.stderr)
        print(_refresh_hint(args.agent_instructions), file=sys.stderr)
        raise SystemExit(1)
    print("Managed agent instruction block is current.")


def _requested_config(
    parser: argparse.ArgumentParser, args: argparse.Namespace, today: date
) -> tuple[dict[str, Any], model_data.Overlay | None]:
    """The starter the template arguments ask for, and the overlay it read."""
    if args.template == "mock":
        if args.write_env_example:
            parser.error("--write-env-example requires --template provider")
        if any((args.provider, args.model, args.api_key_env, args.env_file)):
            parser.error("provider options require --template provider")
        return starter_config(), None
    if not all((args.provider, args.model, args.api_key_env)):
        parser.error(
            "--template provider requires --provider, --model and --api-key-env"
        )
    # Read before anything is written: an invalid file stops the command.
    overlay = common.load_models_data(parser, None)
    try:
        if args.env_file is not None:
            resolve_config_env_file(args.path, {"env_file": str(args.env_file)})
        with model_data.applied(overlay):
            config = _provider_starter_config(
                args.provider,
                args.model,
                args.api_key_env,
                str(args.env_file) if args.env_file is not None else None,
                today,
            )
    except ValueError as exc:
        parser.error(str(exc))
    return config, overlay


def _refuse_existing(
    parser: argparse.ArgumentParser, args: argparse.Namespace, env_example: Path
) -> None:
    """Refuse, before any write, a destination that must not be replaced."""
    if args.path.exists() and not args.force:
        parser.error(f"{args.path} already exists; refusing to overwrite it")
    if args.force and args.path.is_symlink():
        parser.error(f"{args.path} is a symbolic link; refusing to replace it")
    if args.write_env_example and env_example.is_symlink():
        parser.error(f"{env_example} is a symbolic link; refusing to write through it")
    if args.write_env_example and env_example.exists():
        parser.error(f"{env_example} already exists; refusing to overwrite it")


def _print_next_steps(
    args: argparse.Namespace,
    config: dict[str, Any],
    overlay: model_data.Overlay | None,
    today: date,
) -> None:
    command = common.display_command()
    print(f"Created {args.path}")
    if args.template == "mock":
        print(f"Run the no-key demo: {command} {args.path} --no-save")
        return
    print("Live provider starter: review the plan before paid requests.")
    print(f"Next: {command} {args.path} --contract-check")
    print(f"Then: {command} {args.path} --doctor")
    print(f"Then: {command} {args.path} --smoke --dry-run")
    with model_data.applied(overlay):
        _warn_retired_model(args.provider, args.model, today)
        _warn_unrated_write(config, today)
        _warn_uncapped_reasoning(config)


def _create(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    # The starter's limit and its retirement warning are judged on one date.
    today = clock.today_utc()
    args.path = args.path or Path("benchmark.json")
    args.template = args.template or "mock"
    if (
        args.agent_instructions is not None
        and args.agent_instructions.resolve() == args.path.resolve()
    ):
        parser.error("--agent-instructions must differ from the benchmark config path")
    if args.path.exists() and args.path.is_dir():
        parser.error("destination must be a file, not a directory")
    config, overlay = _requested_config(parser, args, today)
    env_example = args.path.parent / ".env.example"
    _refuse_existing(parser, args, env_example)
    instruction_content: str | None = None
    if args.agent_instructions is not None:
        _, instruction_content = _prepare_instruction_block(args.agent_instructions)
    common.write_json(args.path, config, force=args.force)
    if args.write_env_example:
        _write_env_example(env_example, args.api_key_env)
    if instruction_content is not None:
        _write_instruction_block(args.agent_instructions, instruction_content)
    _print_next_steps(args, config, overlay, today)


def init_main(argv: list[str]) -> None:
    parser = _init_parser()
    args = parser.parse_args(argv)
    if args.refresh:
        _refresh(parser, args)
    elif args.check:
        _check(parser, args)
    else:
        _create(parser, args)

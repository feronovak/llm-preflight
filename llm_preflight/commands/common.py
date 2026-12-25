"""Helpers several commands share. Call them as `common.name`.

Only light modules load with this one; each helper imports the rest it needs.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

from .. import constants, decision
from ..redaction import redact_secrets

if TYPE_CHECKING:
    from .. import model_data, runner


def display_command() -> str:
    if Path(sys.argv[0]).name in {"cli.py", "__main__.py"}:
        return "python3 -m llm_preflight"
    return "llm-preflight"


class Parser(argparse.ArgumentParser):
    """Report a usage error as one line plus a pointer to `--help`."""

    def error(self, message: str) -> NoReturn:
        self.exit(
            2,
            f"{self.prog}: error: {message}\nrun {self.prog} --help for usage\n",
        )


def removal_notice(old: str, use: str) -> None:
    command = display_command()
    print(f"{command}: notice: 3.0.0 removes {old}; use {use}", file=sys.stderr)


NO_ARTIFACTS = "Benchmark cancelled; no artifacts saved."


IN_A_TERMINAL = "run it in a terminal"


# What every command reports as one `error:` line rather than a traceback.
ERRORS = (OSError, ValueError, RecursionError)


# Mistral Large 4 rejects temperature 0 unless top_p is 1; only its section reads this.
SMOKE_REQUEST: dict[str, Any] = {
    "temperature": 0,
    "max_output_tokens": 128,
    "provider_options": {"mistral": {"top_p": 1}},
}


def prompt_unanswered(exc: BaseException, cancelled: str, hint: str) -> NoReturn:
    """End a command whose prompt got no answer.

    Input that ends with no terminal attached is a usage error (exit 2) that
    `hint` resolves; Ctrl-C, or Ctrl-D in a terminal, is a person cancelling.
    """
    terminal = sys.stdin is not None and not sys.stdin.closed and sys.stdin.isatty()
    if isinstance(exc, EOFError) and not terminal:
        print(
            f"{display_command()}: error: input ended and stdin is not a "
            f"terminal; {hint}",
            file=sys.stderr,
        )
        raise SystemExit(2) from None
    print(cancelled, file=sys.stderr)
    raise SystemExit(130) from None


def interactive_input(prompt: str, *, json_output: bool = False) -> str:
    # With stdin closed, input() raises RuntimeError instead of ending input.
    if sys.stdin is None:
        raise EOFError
    if json_output:
        print(redact_secrets(prompt), end="", file=sys.stderr, flush=True)
        return input("")
    return input(prompt)


def max_age_days(value: str) -> int:
    try:
        days = int(value)
    except ValueError:
        days = 0
    if not 1 <= days <= 3650:
        raise argparse.ArgumentTypeError("must be a whole number of days, 1 to 3650")
    return days


def add_require_fresh_argument(parser: argparse.ArgumentParser, when: str) -> None:
    parser.add_argument(
        "--require-fresh-data",
        action="store_true",
        help=f"{when}, fail on stale data instead of warning",
    )


def add_models_data_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--models-data",
        type=Path,
        help=(
            "model rows that replace bundled ones; defaults to "
            f"{constants.DEFAULT_OVERLAY.as_posix()} when present"
        ),
    )


def load_models_data(
    parser: argparse.ArgumentParser, explicit: Path | None
) -> model_data.Overlay | None:
    from .. import model_data

    try:
        return model_data.find_overlay(explicit)
    except (ValueError, RecursionError) as exc:
        parser.error(str(redact_secrets(str(exc))))


def load_config_env_file(
    config_path: Path, args: argparse.Namespace, config: dict[str, Any] | None = None
) -> dict[str, Any]:
    from .. import env
    from ..config import load_config

    config = config if config is not None else load_config(config_path)
    env_file, _source = env.resolve_config_env_file(
        config_path,
        config,
        explicit=args.env_file,
        no_env_file=args.no_env_file,
    )
    if env_file is None:
        return {"source": "disabled", "path": None, "loaded": set(), "before": set()}
    before = set(os.environ)
    loaded = env.load_env_file(env_file) or set()
    return {
        "source": _source,
        "path": str(env_file),
        "status": "present" if env_file.exists() else "missing_file",
        "loaded": loaded,
        "before": before,
    }


def write_json(path: Path, data: dict[str, Any], *, force: bool = False) -> None:
    """Write a JSON file whole; replace an existing one only with `force`."""
    if force and path.is_symlink():
        raise ValueError(f"{path} is a symbolic link; refusing to replace it")
    if path.exists() and not force:
        raise ValueError(f"{path} already exists; refusing to overwrite it")
    mode = path.stat().st_mode & 0o777 if force and path.exists() else None
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            if mode is not None:
                os.fchmod(handle.fileno(), mode)
            json.dump(data, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        if force:
            os.replace(temporary_path, path)
        else:
            try:
                os.link(temporary_path, path)
            except FileExistsError as exc:
                raise ValueError(
                    f"{path} already exists; refusing to overwrite it"
                ) from exc
            temporary_path.unlink()
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


def result_exit_code(result: dict[str, object]) -> int:
    verdict = result.get("decision")
    if isinstance(verdict, dict) and isinstance(verdict.get("state"), str):
        if verdict["state"] == "pass":
            return 0
        return constants.EXIT_CODES.get(verdict["state"], 1)
    return 1 if decision.result_failed(result) else 0


def require_writable_file(path: Path, label: str, *, replaced: bool = False) -> None:
    """Refuse, before any edit or request, a file the command could not write.

    A `replaced` file is written atomically: its folder may be missing, and it
    must not be a symbolic link.
    """
    shown = path
    if not replaced and not path.exists():
        path = Path(os.path.realpath(path))  # a dangling link is written through
    folder = path.parent
    while replaced and not folder.exists():
        folder = folder.parent
    target = path if path.exists() and not replaced else folder
    if (
        path.is_dir()
        or (path.is_symlink() and (replaced or not path.exists()))
        or not folder.is_dir()
        or not os.access(target, os.W_OK)
    ):
        raise ValueError(f"cannot write {label} {shown}")


def end_stopped(stopped: runner.RunStopped) -> NoReturn:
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


def end_unsaved(failed: runner.SaveFailed) -> NoReturn:
    """Print a paid result that could not be saved, and exit 2."""
    print(json.dumps(failed.result, indent=2))
    kept = f", and finished requests are kept in {failed.partial}"
    print(
        f"{display_command()}: error: could not save the result: "
        f"{redact_secrets(str(failed))}; it is printed to stdout"
        f"{kept if failed.partial else ''}",
        file=sys.stderr,
    )
    raise SystemExit(2)


def raise_limit_breach(plan: dict[str, Any]) -> None:
    """Fail a non-interactive dry run the way the live run would."""
    violations = plan["budget_limits"]["violations"]
    if violations:
        raise ValueError(violations[0])


def style(text: str, code: str, color: bool) -> str:
    return f"\x1b[{code}m{text}\x1b[0m" if color else text


def stage_heading(title: str, color_code: str, color: bool) -> str:
    return style(f"=== {title} ===", f"1;{color_code}", color)


def clear_screen() -> None:
    print("\x1b[2J\x1b[H", end="")


def selected_numbers(value: str, count: int) -> list[int]:
    indexes = []
    for item in value.split(","):
        item = item.strip()
        if not item:
            continue
        if not item.isdigit() or not 1 <= int(item) <= count:
            raise ValueError(
                f"invalid selection {item!r}; choose numbers from 1 to {count}"
            )
        indexes.append(int(item) - 1)
    return indexes


def _fixture_outcome(fixture: dict[str, str]) -> str:
    """The result of one fixture, with why it differs from the expectation."""
    outcome = f"expected {fixture['expected']}, got {fixture['actual']}"
    if "reason" in fixture:
        return f"{outcome}: {fixture['reason']}"
    if fixture["actual"] != fixture["expected"]:
        return f"{outcome}: the validator accepted the response"
    return outcome


def format_contract_check(report: dict[str, Any]) -> str:
    lines = ["Contract check: " + ("ok" if report["ok"] else "failed")]
    for fixture in report["fixtures"]:
        status = "ok" if fixture["actual"] == fixture["expected"] else "fail"
        lines.append(
            f"- {status}: fixture {fixture['name']} {_fixture_outcome(fixture)}"
        )
    for entry in report.get("prompt_fixtures", []):
        for fixture in entry["fixtures"]:
            status = "ok" if fixture["actual"] == fixture["expected"] else "fail"
            lines.append(
                f"- {status}: prompt {entry['prompt']} fixture {fixture['name']} "
                f"{_fixture_outcome(fixture)}"
            )
    lines.extend(
        f"- note: prompt {name} declares no fixtures"
        for name in report.get("unproven_prompts", [])
    )
    for tool in report["tools"]:
        lines.append(f"- ok: tool {tool['name']} schema")
    return "\n".join(lines) + "\n"


def confirm_interactive_budget(
    config: dict[str, Any],
    profile_selector: str | None,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
    color: bool = False,
) -> bool:
    """Require explicit consent before exceeding only the retry-safe request cap."""
    from .. import plan as planning

    budget_config = planning.config_with_profiles(config, profile_selector)
    try:
        planning.check_budget(budget_config)
        return True
    except ValueError as exc:
        budget = planning.estimate_budget(budget_config)
        max_requests = budget_config.get("max_requests")
        request_limit_exceeded = max_requests is not None and budget[
            "possible_requests"
        ] > int(max_requests)
        if not request_limit_exceeded:
            output_fn(f"Cannot run this plan: {exc}")
            return False

        without_request_limit = dict(budget_config)
        without_request_limit.pop("max_requests", None)
        try:
            planning.check_budget(without_request_limit)
        except ValueError as remaining_error:
            output_fn(f"Cannot run this plan: {remaining_error}")
            return False

        output_fn(style("=== RETRY RISK ===", "1;33", color))
        output_fn(
            f"This plan has {budget['requests']} normal request"
            f"{'s' if budget['requests'] != 1 else ''} and may make up to "
            f"{budget['possible_requests']} with retries."
        )
        output_fn(style(f"Your max_requests limit is {max_requests}.", "1;31", color))
        required = f"ACCEPT {budget['possible_requests']}"
        while True:
            answer = input_fn(
                "Type "
                + style(required, "1;33", color)
                + " to accept the retry risk, or Enter to cancel: "
            ).strip()
            if answer == required:
                break
            if not answer:
                output_fn("Cancelled.")
                return False
            output_fn(
                f"That does not match {required}. Try again or press Enter to cancel."
            )
        config.pop("max_requests", None)
        return True


def interactive_selection(
    config: dict[str, Any],
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
    color: bool = False,
    clear_fn: Callable[[], None] | None = None,
    prepare_only: bool = False,
    workflow: bool = False,
    owner_models: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], str | None] | None:
    from .. import catalog, reporting
    from .. import plan as planning
    from ..interactive import InteractiveServices, select_interactively

    services = InteractiveServices(
        resolve_models=catalog.resolve_models,
        make_plan=planning.dry_run_plan,
        format_plan=reporting.format_dry_run_plan,
        format_contract=format_contract_check,
        confirm_budget=confirm_interactive_budget,
        selected_numbers=selected_numbers,
        heading=stage_heading,
        style=style,
        write_json=write_json,
        command=display_command(),
    )
    return select_interactively(
        config,
        services,
        input_fn=input_fn,
        output_fn=output_fn,
        color=color,
        clear_fn=clear_fn,
        prepare_only=prepare_only,
        workflow=workflow,
        owner_models=owner_models,
    )

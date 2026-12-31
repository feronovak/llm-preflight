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
    from ..shapes import Plan, Result


def display_command() -> str:
    if Path(sys.argv[0]).name in {"cli.py", "__main__.py"}:
        return "python3 -m llm_preflight"
    return "llm-preflight"


class Parser(argparse.ArgumentParser):
    """Report a usage error as one line plus a pointer to `--help`."""

    def error(self, message: str) -> NoReturn:
        # The message repeats arguments, so a key pasted as one is masked.
        message = str(redact_secrets(message))
        self.exit(
            2,
            f"{self.prog}: error: {message}\nrun {self.prog} --help for usage\n",
        )


NO_ARTIFACTS = "Benchmark cancelled; no artifacts saved."


# What every command reports as one `error:` line rather than a traceback.
ERRORS = (OSError, ValueError, RecursionError)


# Mistral Large 4 rejects temperature 0 unless top_p is 1; only its section reads this.
SMOKE_REQUEST: dict[str, Any] = {
    "temperature": 0,
    "max_output_tokens": 128,
    "provider_options": {"mistral": {"top_p": 1}},
}


# A refused argument combination: whether the arguments break it, and the error.
# Rows are checked in order, so the first broken one is the error a user sees.
Exclusion = tuple[Callable[[argparse.Namespace], object], str]


def _tests_name_nothing(args: argparse.Namespace) -> bool:
    if args.tests is None:
        return False  # without the flag, `profiles` is not loaded
    from ..profiles import names_no_test

    return names_no_test(args.tests)


# An empty value would read as no flag in some places and as given in others,
# and no record accepts an empty name.
EMPTY_SELECTION_EXCLUSIONS: tuple[Exclusion, ...] = (
    (_tests_name_nothing, "--tests needs at least one test name"),
    (lambda args: args.prompt_name == "", "--prompt needs a prompt name"),
    (lambda args: args.environment_name == "", "--env needs an environment name"),
)

# Each record key a selection rule names: its flag and its parsed argument.
_SELECTION_OPTIONS = {
    "migrationCheck": ("--migration-check", "migration_check"),
    "tests": ("--tests", "tests"),
    "prompt": ("--prompt", "prompt_name"),
}


def _selection_exclusion(rule: decision.SelectionRule) -> Exclusion:
    def broken(args: argparse.Namespace) -> bool:
        chosen = {
            key: getattr(args, argument)
            for key, (_, argument) in _SELECTION_OPTIONS.items()
        }
        return decision.selection_conflict(chosen) == rule

    flags = {key: flag for key, (flag, _) in _SELECTION_OPTIONS.items()}
    return broken, decision.exclusion_text(rule, flags)


# The run selection, which `gate` takes too.
SELECTION_EXCLUSIONS: tuple[Exclusion, ...] = tuple(
    map(_selection_exclusion, decision.SELECTION_RULES)
)


def refuse_exclusions(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    exclusions: tuple[Exclusion, ...],
) -> None:
    for broken, text in exclusions:
        if broken(args):
            parser.error(text)


_MAX_AGE_DAYS = 3650


def max_age_days(value: str) -> int:
    try:
        days = int(value)
    except ValueError:
        days = 0
    if not 1 <= days <= _MAX_AGE_DAYS:
        raise argparse.ArgumentTypeError(
            f"must be a whole number of days, 1 to {_MAX_AGE_DAYS}"
        )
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


def _refuse_oversized(path: Path, data: dict[str, Any], max_bytes: int) -> None:
    """Refuse JSON that `write_json` would write as more than `max_bytes`."""
    text = json.dumps(data, indent=2) + "\n"
    # Text mode writes each newline as the platform's line ending.
    size = len(text.replace("\n", os.linesep).encode("utf-8"))
    if size > max_bytes:
        raise ValueError(
            f"{path} would be {size:,} bytes, over the limit of "
            f"{max_bytes:,} bytes; nothing was written"
        )


def write_json(
    path: Path,
    data: dict[str, Any],
    *,
    force: bool = False,
    max_bytes: int | None = None,
) -> None:
    """Write a JSON file whole; replace an existing one only with `force`, and
    write nothing over `max_bytes`."""
    if force and path.is_symlink():
        raise ValueError(f"{path} is a symbolic link; refusing to replace it")
    if path.exists() and not force:
        raise ValueError(f"{path} already exists; refusing to overwrite it")
    if max_bytes is not None:
        _refuse_oversized(path, data, max_bytes)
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


def result_exit_code(result: Result) -> int:
    verdict = result.get("decision")
    if not isinstance(verdict, dict) or not isinstance(verdict.get("state"), str):
        verdict = decision.build_decision(result)
    if verdict["state"] == "pass":
        return 0
    return constants.EXIT_CODES.get(verdict["state"], 1)


def require_writable_file(path: Path, label: str) -> None:
    """Refuse, before any edit or request, a file the command could not write."""
    shown = path
    if not path.exists():
        path = Path(os.path.realpath(path))  # a dangling link is written through
    folder = path.parent
    target = path if path.exists() else folder
    if (
        path.is_dir()
        or (path.is_symlink() and not path.exists())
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


def raise_limit_breach(plan: Plan) -> None:
    """Fail a dry run the way the live run would."""
    violations = plan["budget_limits"]["violations"]
    if violations:
        raise ValueError(violations[0])


def style(text: str, code: str, color: bool) -> str:
    return f"\x1b[{code}m{text}\x1b[0m" if color else text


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
    lines.extend(f"- ok: tool {tool['name']} schema" for tool in report["tools"])
    return "\n".join(lines) + "\n"

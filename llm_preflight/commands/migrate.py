"""The `migrate` command and its paid run, shared with `retirement-pr`."""

from __future__ import annotations

import argparse
import functools
import json
import subprocess  # nosec B404 - only CalledProcessError is used
import sys
from datetime import date
from pathlib import Path
from typing import Any

from .. import clock, model_data, reporting, runner
from .. import plan as planning
from ..config import load_run_config, prepare_config, selected_profiles
from ..git import run_git
from ..migrate import build_report as build_migrate_report
from ..migrate import exit_code as migrate_exit_code
from ..migrate import exit_decision as migrate_exit_decision
from ..migrate import format_report as format_migrate_report
from ..migrate import unsmoked
from ..retirements import held_note
from . import common


def migrate_smoke(
    path: Path, args: argparse.Namespace, today: date | None = None
) -> dict[str, Any]:
    """The one paid run: budget, then env file, then the benchmark, all on `today`."""
    today = today or clock.today_utc()
    config = prepare_config(load_run_config(path))
    if "prompt" not in config and not selected_profiles(config, None):
        raise ValueError("select a custom prompt before running the benchmark")
    planning.check_budget(config, today=today)
    if any(model.get("provider") != "mock" for model in config["models"]):
        common.load_config_env_file(path, args, config)
    selection = {
        "prompt": None,
        "tests": None,
        "environment": None,
        "migration_check": False,
        "smoke": False,
    }
    try:
        result, saved = runner.paid_run(
            config, args.output_dir, selection=selection, today=today
        )
    except runner.RunStopped as stopped:
        common.end_stopped(stopped)
    except runner.SaveFailed as failed:
        common.end_unsaved(failed)
    return {"result": result, "path": str(saved)}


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


def migrate_main(argv: list[str]) -> None:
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
    today = clock.today_utc()
    report = build_migrate_report(
        args.config,
        today,
        output=args.output,
        replace=args.replace,
        plan_for=functools.partial(planning.candidate_plan, today=today),
        run=args.run,
        receipt=args.verify_approval_receipt,
        smoke_for=lambda path: migrate_smoke(path, args, today),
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
            today=today,
        ),
        end="\n" if args.json else "",
    )
    decision = migrate_exit_decision(
        report, args.run, args.require_fresh_data, args.ci, today
    )
    code = migrate_exit_code(decision, args.ci, args.run)
    if args.ci and args.json and (held := held_note(unsmoked(report), today)):
        print(f"Exit {code} (--ci): {held}.", file=sys.stderr)
    if args.ci and args.json and decision == "pass" != report["decision"]:
        print(f"Warning: {reporting.STALE_WARNING}.", file=sys.stderr)
    if code:
        raise SystemExit(code)

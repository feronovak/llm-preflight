"""`gate`: decide offline whether this tree has a fresh passing preflight."""

from __future__ import annotations

import json
import os
from pathlib import Path

from .. import reporting
from .. import retirements as retirement_data
from ..attestation import DEFAULT_MAX_AGE_DAYS, gate
from ..runner import canonical_test_selector
from . import common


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
        type=common.max_age_days,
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

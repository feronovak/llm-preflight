"""`verify`: report a preflight record's integrity and freshness."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .. import reporting
from .. import retirements as retirement_data
from ..attestation import DEFAULT_MAX_AGE_DAYS, load_record, verify_record
from . import common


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
        type=common.max_age_days,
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

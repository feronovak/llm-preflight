"""The `report` command."""

from __future__ import annotations

import hashlib
import shlex
import sys
from datetime import date
from pathlib import Path
from typing import Any

from .. import redaction
from .. import retirements as retirement_data
from ..attestation import load_record, verify_record
from ..features import load_json
from ..reporting import render_card_svg, render_job_summary, render_report_html
from . import common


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

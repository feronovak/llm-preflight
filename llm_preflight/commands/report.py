"""The `report` command."""

from __future__ import annotations

import sys
from pathlib import Path

from ..config import load_json
from ..reporting import render_job_summary, render_report_html
from . import common


def report_main(argv: list[str]) -> None:
    parser = common.Parser(
        prog=f"{common.display_command()} report",
        description="Render a safe offline report from saved result JSON",
    )
    parser.add_argument("result", type=Path, help="saved schema-version-1 result JSON")
    parser.add_argument(
        "--format",
        choices=("html", "markdown"),
        default="html",
        help="offline HTML report or compact GitHub-flavored Markdown summary",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="write to this path instead of standard output",
    )
    args = parser.parse_args(argv)
    # samefile also catches another spelling, a symlink or a hard link.
    paths = (args.output, args.result)
    if all(p and p.exists() for p in paths) and args.output.samefile(args.result):
        parser.error(f"{args.output} is an input file; refusing to overwrite it")
    payload = load_json(args.result)
    render = render_report_html if args.format == "html" else render_job_summary
    rendered = render(payload)
    if args.output:
        if args.output.is_symlink():
            parser.error(
                f"{args.output} is a symbolic link; refusing to write through it"
            )
        args.output.write_text(rendered, encoding="utf-8")
        print(f"Saved {args.format} report to {args.output}")
    else:
        if args.format == "html":
            # Any terminal encoding can print ASCII, and a browser reads the references.
            rendered = rendered.encode("ascii", "xmlcharrefreplace").decode("ascii")
        sys.stdout.write(rendered)

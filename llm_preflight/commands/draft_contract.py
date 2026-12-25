"""The `draft-contract` command."""

from __future__ import annotations

import json
from pathlib import Path

from .. import contract_draft
from . import common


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

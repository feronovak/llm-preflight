"""The `retirement-pr` command."""

from __future__ import annotations

import argparse
import functools
import json
from pathlib import Path

from .. import clock, retirement_pr
from .. import plan as planning
from . import common
from . import migrate as migrate_command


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


def retirement_pr_main(argv: list[str]) -> None:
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
    common.require_writable_file(args.body, "--body")
    args.output_dir = args.output_dir or Path("results")
    approval = None
    if args.approve_comment:
        text = args.approve_comment.read_bytes()[: retirement_pr.MAX_COMMENT_BYTES + 1]
        approval = (text.decode("utf-8", "replace"), args.approver, args.approval_url)
    today = clock.today_utc()
    result = retirement_pr.run(
        root=args.source,
        config=args.config,
        today=today,
        plan_for=functools.partial(planning.candidate_plan, today=today),
        smoke_for=lambda path: migrate_command.migrate_smoke(path, args, today),
        approval=approval,
        allow_dirty=args.allow_dirty,
        body=args.body,
    )
    if approval and result["stage"] != "refused" and result["pr"]:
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

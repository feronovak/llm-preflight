from __future__ import annotations

import argparse
import codecs
import importlib
import sys
from pathlib import Path
from typing import NamedTuple

from . import __version__, constants
from .commands import common
from .redaction import redact_secrets

_SUBCOMMANDS_EPILOG = """subcommands (run `<subcommand> --help` for its options):
  init            write a starter benchmark config
  catalog         watch provider catalogs, prepare and test candidate plans
  models          approve or remove permanent approved models
  migrate         plan a model migration
  report          render a saved result
  attest          write a portable in-toto record of a saved result
  verify          verify a saved result or attestation
  gate            decide whether a change may ship
  canary          approve, run and compare canary checks
  draft-contract  draft a response contract from application code
  retirement-pr   prepare a model-retirement pull request
  pricing-refresh refresh catalog prices
  mcp             run the local MCP server (--workspace DIR)
"""


def _may_exit_before_parsing(arg: str) -> bool:
    """An argument the benchmark parser may read as `--help`, `-h` or `--version`."""
    if arg == "-h":
        return True
    return (
        len(arg) > 2
        and arg.startswith("--")
        and any(flag.startswith(arg) for flag in ("--help", "--version"))
    )


def _starts_mcp_server(argv: list[str]) -> bool:
    """Whether `mcp` is this subcommand and not a config path.

    `--workspace` is rejected by the benchmark parser, so `mcp` starts the
    server only then; a flag that exits 0 before that rejection, abbreviations
    included, keeps winning.
    """
    rest = argv[2:]
    if len(argv) < 2 or argv[1] != "mcp" or any(map(_may_exit_before_parsing, rest)):
        return False
    return any(arg == "--workspace" or arg.startswith("--workspace=") for arg in rest)


# A record or approval is untrusted input, so these commands also turn a wrong
# type into an error; elsewhere a `TypeError` is our bug and keeps its traceback.
_RECORD_ERRORS = (*common.ERRORS, TypeError)


class _Command(NamedTuple):
    """A subcommand: the function it runs and how its failures end."""

    target: str  # "module:function", loaded only when the command runs
    cancelled: str = common.NO_ARTIFACTS
    hint: str | None = None  # how to answer a prompt without a terminal
    errors: tuple[type[Exception], ...] = common.ERRORS
    replacement: str | None = None  # set on an alias that 3.0.0 removes


_ATTEST = _Command(
    "llm_preflight.commands.attest:attest_main", "Cancelled.", errors=_RECORD_ERRORS
)

# Keyed by the words that select the command; its function gets `sys.argv[2:]`.
_COMMANDS: dict[tuple[str, ...], _Command] = {
    ("attest",): _ATTEST,
    ("verify",): _ATTEST._replace(target="llm_preflight.commands.verify:verify_main"),
    ("gate",): _ATTEST._replace(target="llm_preflight.commands.gate:gate_main"),
    ("report",): _ATTEST._replace(target="llm_preflight.commands.report:report_main"),
    ("canary",): _ATTEST._replace(
        target="llm_preflight.commands.canary:canary_main",
        cancelled="Cancelled. Requests already sent may be billed.",
    ),
    ("pricing-refresh",): _Command(
        "llm_preflight.commands.pricing_refresh:pricing_refresh_main",
        "Pricing refresh cancelled; no files changed.",
    ),
    ("init",): _Command(
        "llm_preflight.commands.init:init_main",
        "Setup cancelled; no artifacts saved.",
        "pass --provider, --model and --api-key-env to "
        "init --template provider without --interactive",
    ),
    ("catalog", "init"): _Command(
        "llm_preflight.commands.catalog:catalog_main",
        "Catalog setup cancelled; no files changed.",
        "pass --providers LIST (or all), adding --replace for an existing workspace",
    ),
    ("catalog",): _Command(
        "llm_preflight.commands.catalog:catalog_main", hint=common.IN_A_TERMINAL
    ),
    ("models",): _Command(
        "llm_preflight.commands.catalog:models_main", hint=common.IN_A_TERMINAL
    ),
    ("migrate",): _Command("llm_preflight.commands.migrate:migrate_main"),
    ("draft-contract",): _Command(
        "llm_preflight.commands.draft_contract:draft_contract_main"
    ),
    ("retirement-pr",): _Command(
        "llm_preflight.commands.retirement_pr:retirement_pr_main",
        "Cancelled; files under --source may already be edited.",
    ),
    ("watch-new",): _Command(
        "llm_preflight.commands.catalog:watch_new_alias",
        hint=common.IN_A_TERMINAL,
        replacement="catalog refresh",
    ),
    ("approve-model",): _Command(
        "llm_preflight.commands.catalog:approve_model_main",
        replacement="models approve",
    ),
}


def _run_command(name: str, command: _Command, argv: list[str]) -> None:
    """Run a subcommand; every one reports its errors and interrupts here."""
    if command.replacement:
        common.removal_notice(name, f"{common.display_command()} {command.replacement}")
    try:
        module, _, function = command.target.partition(":")
        getattr(importlib.import_module(module), function)(argv)
    except (KeyboardInterrupt, EOFError) as exc:
        if command.hint is not None:
            common.prompt_unanswered(exc, command.cancelled, command.hint)
        print(command.cancelled, file=sys.stderr)
        raise SystemExit(130) from None
    except command.errors as exc:
        print(
            f"{common.display_command()}: error: {redact_secrets(str(exc))}",
            file=sys.stderr,
        )
        raise SystemExit(2) from None


_JSON_ESCAPE = "llm_preflight.json_escape"


def _json_escape(error: UnicodeError) -> tuple[str, int]:
    """Escape as JSON does, so JSON printed this way still parses to its values."""
    if not isinstance(error, UnicodeEncodeError):
        raise error
    import json

    return json.dumps(error.object[error.start : error.end])[1:-1], error.end


codecs.register_error(_JSON_ESCAPE, _json_escape)


def _escape_unprintable_output() -> None:
    """Escape what the terminal's encoding cannot print, rather than failing."""
    for stream in (sys.stdout, sys.stderr):
        if reconfigure := getattr(stream, "reconfigure", None):
            reconfigure(errors=_JSON_ESCAPE)


def main() -> None:
    if _starts_mcp_server(sys.argv):
        from llm_preflight import mcp

        mcp.main(sys.argv[2:], prog=f"{common.display_command()} mcp")
        return
    if sys.argv[1:2] == ["mcp"] and {"-h", "--help"} & set(sys.argv[2:]):
        from llm_preflight import mcp

        mcp.main(["--help"], prog=f"{common.display_command()} mcp")
    _escape_unprintable_output()
    for words in (tuple(sys.argv[1:3]), tuple(sys.argv[1:2])):
        if command := _COMMANDS.get(words):
            _run_command(words[0], command, sys.argv[2:])
            return
    parser = common.Parser(
        description=(
            "Local, cross-provider preflight for a model change: validate output, "
            "latency, usage, and estimated cost before production."
        ),
        epilog=_SUBCOMMANDS_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    parser.add_argument(
        "config", type=Path, nargs="?", help="benchmark JSON configuration"
    )
    parser.add_argument("--output-dir", type=Path, default=Path("results"))
    parser.add_argument(
        "--no-save",
        action="store_true",
        help="print results without writing result artifacts",
    )
    parser.add_argument("--json", action="store_true", help="print full JSON result")
    parser.add_argument(
        "--env", dest="environment_name", help="apply a named config environment"
    )
    parser.add_argument(
        "--smoke",
        action="store_true",
        help="run a reduced live benchmark: one repetition, no warmups; preview with --dry-run first",
    )
    parser.add_argument(
        "--migration-check",
        action="store_true",
        help="run the fast three-case response-contract preflight",
    )
    parser.add_argument(
        "--doctor",
        action="store_true",
        help="validate config, keys, and model resolution",
    )
    parser.add_argument(
        "--pricing-check",
        action="store_true",
        help="check pricing freshness and unknown prices without benchmarking",
    )
    parser.add_argument(
        "--baseline",
        type=Path,
        help="compare this run with a previous result; --json embeds baseline_diff",
    )
    parser.add_argument(
        "--ci",
        action="store_true",
        help=(
            "non-zero exit for baseline regressions and, with --audit-source, "
            "--doctor or --dry-run, for retirement verdicts (1 retired, 3 retiring)"
        ),
    )
    common.add_require_fresh_argument(
        parser, "with --pricing-check, or --ci on an audit, doctor or dry run"
    )
    parser.add_argument(
        "--matrix", action="store_true", help="print model-by-profile quality matrix"
    )
    parser.add_argument("--quick", help="run an ad hoc prompt without a config file")
    parser.add_argument(
        "--init",
        nargs="?",
        const=Path("benchmark.json"),
        type=Path,
        help="create a no-key mock benchmark configuration",
    )
    parser.add_argument(
        "--models",
        help="comma-separated provider:model list for --quick; unprefixed IDs are OpenAI only",
    )
    parser.add_argument("--diff", nargs=2, type=Path, metavar=("BASELINE", "CURRENT"))
    parser.add_argument(
        "--replay",
        type=Path,
        help="re-run the saved source config and load its adjacent environment file",
    )
    parser.add_argument(
        "--trust-result-routes",
        action="store_true",
        help="with --replay, send keys to any route the result names; "
        "treat the file as trusted input, like a config",
    )
    parser.add_argument(
        "--changed-since",
        type=Path,
        help="run only models not present in a catalog JSON",
    )
    parser.add_argument(
        "--catalog",
        action="store_true",
        help="discover and print selected models without benchmarking them",
    )
    parser.add_argument(
        "--audit-source",
        type=Path,
        help="statically audit literal model IDs in a repository without provider requests",
    )
    parser.add_argument(
        "--to",
        metavar="MODEL",
        help="with --audit-source, judge every call of MODEL's provider against MODEL",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="with --audit-source, print every model and location instead of the first ones",
    )
    parser.add_argument(
        "--fail-on-call-sites",
        action="store_true",
        help="with --audit-source --ci, exit 1 when a call still breaks after the swap",
    )
    parser.add_argument(
        "--change-plan",
        nargs="?",
        const="HEAD",
        metavar="REF",
        help="inspect local Git changes since REF (default HEAD) and recommend no-spend checks",
    )
    parser.add_argument(
        "--contract-check",
        action="store_true",
        help="run response fixtures and canonical tool-schema checks without provider requests",
    )
    parser.add_argument(
        "--tests",
        dest="tests",
        help="comma-separated built-in/custom tests; agent-smoke is the recommended suite",
    )
    parser.add_argument(
        "--profiles",
        help="compatibility alias for --tests",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="safe preview: print resolved models, tests, request count, and cost without generation",
    )
    parser.add_argument(
        "--approval-receipt",
        type=Path,
        help="write an expiring, non-authorizing local receipt for this dry-run plan",
    )
    parser.add_argument(
        "--approval-note",
        help="human review note required when writing an approval receipt",
    )
    parser.add_argument(
        "--approval-expires-at",
        help="timezone-qualified ISO-8601 expiry required when writing an approval receipt",
    )
    parser.add_argument(
        "--replace-approval-receipt",
        action="store_true",
        help="replace an existing receipt only with --approval-receipt",
    )
    parser.add_argument(
        "--verify-approval-receipt",
        type=Path,
        help="verify one local receipt against this dry-run plan; never authorizes a run",
    )
    parser.add_argument(
        "--no-env-file",
        action="store_true",
        help="do not load .env.production next to the config",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        help="load environment variables from this file instead of .env.production",
    )
    parser.add_argument(
        "--stop-on",
        choices=constants.STOP_ON_MODES,
        help="stop after the first model with this failure type",
    )
    parser.add_argument(
        "--fail-fast",
        action="store_true",
        help="compatibility alias for --stop-on any-fail",
    )
    parser.add_argument(
        "--prompt",
        dest="prompt_name",
        help="run one named custom prompt from the config",
    )
    parser.add_argument(
        "--interactive",
        action="store_true",
        help="guided paid-run selector with a separate cost confirmation",
    )
    parser.add_argument(
        "--approve-to",
        type=Path,
        help="after an interactive saved run, offer passing models for approval here",
    )
    common.add_models_data_argument(parser)
    args = parser.parse_args()
    for old, given, use in (
        ("--init", args.init is not None, f"{common.display_command()} init"),
        ("--fail-fast", args.fail_fast, "--stop-on any-fail"),
        ("--profiles", args.profiles is not None, "--tests"),
    ):
        if given:
            common.removal_notice(old, use)
    # --init and --diff read no model facts, so a broken overlay cannot stop them.
    reads_models = args.init is None and not args.diff
    from . import model_data

    overlay = (
        common.load_models_data(parser, args.models_data) if reads_models else None
    )
    with model_data.applied(overlay):
        _run_main(parser, args)


def _require_fresh_has_effect(args: argparse.Namespace) -> bool:
    """Whether the mode that will run reads `--require-fresh-data`.

    The order follows `_run_main`, then `run.execute`: the first mode that
    matches is the one.
    """
    if args.init is not None or args.diff:
        return False
    if args.audit_source:
        return bool(args.ci)
    if args.contract_check or args.change_plan:
        return False
    if args.doctor:
        return bool(args.ci)
    if args.pricing_check:
        return True
    return bool(args.ci and args.dry_run and not args.catalog)


def _check_arguments(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Refuse argument combinations before anything is read."""
    if args.require_fresh_data and not _require_fresh_has_effect(args):
        parser.error(
            "--require-fresh-data needs --pricing-check, or --ci with "
            "--audit-source, --doctor or --dry-run"
        )
    if args.to is not None and not args.audit_source:
        parser.error("--to requires --audit-source")
    if args.all and not args.audit_source:
        parser.error("--all requires --audit-source")
    if args.fail_on_call_sites and not (args.audit_source and args.ci):
        parser.error("--fail-on-call-sites requires --audit-source and --ci")
    if args.trust_result_routes and not args.replay:
        parser.error("--trust-result-routes requires --replay")
    if args.init is not None:
        if args.audit_source:
            parser.error("--init cannot be combined with --audit-source")
        if args.config is not None:
            parser.error("--init cannot be combined with a benchmark configuration")
        return
    if args.no_env_file and args.env_file:
        parser.error("--no-env-file cannot be combined with --env-file")
    if args.change_plan and (args.quick or args.replay):
        parser.error(
            "--change-plan requires a benchmark configuration, not --quick or --replay"
        )
    if args.approval_receipt and args.verify_approval_receipt:
        parser.error(
            "--approval-receipt cannot be combined with --verify-approval-receipt"
        )
    if args.approval_receipt and not args.dry_run:
        parser.error("--approval-receipt requires --dry-run")
    if args.verify_approval_receipt and not args.dry_run:
        parser.error("--verify-approval-receipt requires --dry-run")
    if args.approval_receipt and (
        not args.approval_note or not args.approval_expires_at
    ):
        parser.error(
            "--approval-receipt requires --approval-note and --approval-expires-at"
        )
    if (args.approval_note or args.approval_expires_at) and not args.approval_receipt:
        parser.error(
            "--approval-note and --approval-expires-at require --approval-receipt"
        )
    if args.replace_approval_receipt and not args.approval_receipt:
        parser.error("--replace-approval-receipt requires --approval-receipt")


def _run_main(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    try:
        _check_arguments(parser, args)
        baseline_result = None
        if args.baseline and args.init is None:
            from . import compare as comparison

            baseline_result = comparison.load_saved_result(args.baseline, "--baseline")
        if args.audit_source and not args.diff:
            from .commands import audit

            audit.run(args)
            return
        from .commands import run

        outcome = run.execute(parser, args)
    except (KeyboardInterrupt, EOFError) as exc:
        if args.interactive:
            common.prompt_unanswered(
                exc,
                "Benchmark cancelled; saved exports were kept.",
                f"{common.IN_A_TERMINAL} (saved exports were kept)",
            )
        print(common.NO_ARTIFACTS, file=sys.stderr)
        raise SystemExit(130) from None
    except common.ERRORS as exc:
        parser.error(str(redact_secrets(str(exc))))
    if outcome is not None:
        run.report(args, outcome, baseline_result)


if __name__ == "__main__":
    main()

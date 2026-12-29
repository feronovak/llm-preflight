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
  migrate         plan a model migration
  report          render a saved result
  attest          write a portable in-toto record of a saved result
  verify          verify a saved result or attestation
  gate            decide whether a change may ship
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
    errors: tuple[type[Exception], ...] = common.ERRORS


_ATTEST = _Command(
    "llm_preflight.commands.attest:attest_main", "Cancelled.", errors=_RECORD_ERRORS
)

# Each function gets `sys.argv[2:]`.
_COMMANDS: dict[str, _Command] = {
    "attest": _ATTEST,
    "verify": _ATTEST._replace(target="llm_preflight.commands.verify:verify_main"),
    "gate": _ATTEST._replace(target="llm_preflight.commands.gate:gate_main"),
    "report": _ATTEST._replace(target="llm_preflight.commands.report:report_main"),
    "pricing-refresh": _Command(
        "llm_preflight.commands.pricing_refresh:pricing_refresh_main",
        "Pricing refresh cancelled; no files changed.",
    ),
    "init": _Command(
        "llm_preflight.commands.init:init_main",
        "Setup cancelled; no artifacts saved.",
    ),
    "migrate": _Command("llm_preflight.commands.migrate:migrate_main"),
    "draft-contract": _Command(
        "llm_preflight.commands.draft_contract:draft_contract_main"
    ),
    "retirement-pr": _Command(
        "llm_preflight.commands.retirement_pr:retirement_pr_main",
        "Cancelled; files under --source may already be edited.",
    ),
}


# Without this a removed name reads as a missing config file.
_REMOVED_COMMANDS = ("canary", "catalog", "models", "watch-new", "approve-model")
_MIGRATION_NOTES = (
    "https://github.com/feronovak/llm-preflight/blob/main/"
    "docs/reference/cli.md#removed-in-300"
)


def _refuse_removed_command(name: str) -> None:
    print(
        f"{common.display_command()}: error: '{name}' was removed in 3.0.0; 2.x "
        f"keeps it. See {_MIGRATION_NOTES}",
        file=sys.stderr,
    )
    raise SystemExit(2)


# No file a command reads is meant to nest deeper than this.
_MAX_JSON_DEPTH = 64


def _read_json_depth(path: Path) -> tuple[float, object]:
    """How deep a file's JSON nests, endless when Python cannot parse it, and it."""
    import json

    try:
        if not path.is_file():
            return 0, None
        value = json.loads(path.read_bytes())
    except RecursionError:
        return float("inf"), None
    except (OSError, ValueError):
        return 0, None
    depth, level = 0, [value]
    while level := [item for item in level if isinstance(item, (dict, list))]:
        depth += 1
        level = [
            child
            for item in level
            for child in (item.values() if isinstance(item, dict) else item)
        ]
    return depth, value


def _trusts_result_routes(argv: list[str]) -> bool:
    """Whether the arguments give --trust-result-routes, abbreviated or not."""
    options = argv[: argv.index("--")] if "--" in argv else argv
    # From `--tr`: a shorter prefix can name another option.
    return any(
        a.startswith("--tr") and "--trust-result-routes".startswith(a) for a in options
    )


def _too_deep_file(argv: list[str]) -> str | None:
    """The deepest JSON file named by the arguments or recorded in one of them."""
    from .compare import is_network_path

    deepest, found = float(_MAX_JSON_DEPTH), None
    trusted = _trusts_result_routes(argv)  # the load then reads a relative path
    names = [a.split("=", 1)[1] if a[:2] == "--" and "=" in a else a for a in argv]
    for name in names:  # grows by the source config a saved result records
        depth, value = _read_json_depth(Path(name))
        if depth > deepest:
            deepest, found = depth, name
        source = value.get("source_config_path") if isinstance(value, dict) else None
        if (
            isinstance(source, str)
            and (trusted or Path(source).is_absolute())
            and not is_network_path(source)
            and source not in names
        ):
            names.append(source)
    return found


def _error_text(exc: Exception, argv: list[str]) -> str:
    """The `error:` text, naming the file when its JSON is nested too deeply."""
    text = str(exc)
    recursed = isinstance(exc, RecursionError)
    deep = recursed or text.startswith("the record is nested more than")
    if deep and (path := _too_deep_file(argv)):
        text = f"{path} is nested too deeply" if recursed else f"{path}: {text}"
    return str(redact_secrets(text))


def _run_command(command: _Command, argv: list[str]) -> None:
    """Run a subcommand; every one reports its errors and interrupts here."""
    try:
        module, _, function = command.target.partition(":")
        getattr(importlib.import_module(module), function)(argv)
    except (KeyboardInterrupt, EOFError):
        print(command.cancelled, file=sys.stderr)
        raise SystemExit(130) from None
    except command.errors as exc:
        print(
            f"{common.display_command()}: error: {_error_text(exc, argv)}",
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
    if sys.argv[1:] and sys.argv[1] in _REMOVED_COMMANDS:
        _refuse_removed_command(sys.argv[1])
    if command := _COMMANDS.get(sys.argv[1]) if len(sys.argv) > 1 else None:
        _run_command(command, sys.argv[2:])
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
    parser.add_argument("--quick", help="run an ad hoc prompt without a config file")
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
        help="with --replay, send the keys from the variables the result names to "
        "any route it names; treat the file as trusted input, like a config",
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
        "--prompt",
        dest="prompt_name",
        help="run one named custom prompt from the config",
    )
    common.add_models_data_argument(parser)
    args = parser.parse_args()
    from . import model_data

    # --diff reads no model facts, so a broken overlay cannot stop it.
    overlay = None if args.diff else common.load_models_data(parser, args.models_data)
    with model_data.applied(overlay):
        _run_main(parser, args)


def _require_fresh_has_effect(args: argparse.Namespace) -> bool:
    """Whether the mode that will run reads `--require-fresh-data`.

    The order follows `_run_main`, then `run.execute`: the first mode that
    matches is the one.
    """
    if args.diff:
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


def _names_no_test(selector: str | None) -> bool:
    """Whether `--tests` was given but holds no name."""
    if selector is None:
        return False
    from .profiles import normalize_profile_selector

    return not normalize_profile_selector(selector)


# Argument combinations refused before anything is read.
_ARGUMENT_EXCLUSIONS: tuple[common.Exclusion, ...] = (
    (
        lambda args: args.require_fresh_data and not _require_fresh_has_effect(args),
        (
            "--require-fresh-data needs --pricing-check, or --ci with "
            "--audit-source, --doctor or --dry-run"
        ),
    ),
    (
        lambda args: args.to is not None and not args.audit_source,
        "--to requires --audit-source",
    ),
    (
        lambda args: args.all and not args.audit_source,
        "--all requires --audit-source",
    ),
    (
        lambda args: args.fail_on_call_sites and not (args.audit_source and args.ci),
        "--fail-on-call-sites requires --audit-source and --ci",
    ),
    (
        lambda args: args.trust_result_routes and not args.replay,
        "--trust-result-routes requires --replay",
    ),
    (
        lambda args: args.no_env_file and args.env_file,
        "--no-env-file cannot be combined with --env-file",
    ),
    # An empty value would read as no flag in some places and as given in others.
    (lambda args: _names_no_test(args.tests), "--tests needs at least one test name"),
    (
        lambda args: args.change_plan and (args.quick or args.replay),
        "--change-plan requires a benchmark configuration, not --quick or --replay",
    ),
    (
        lambda args: args.approval_receipt and args.verify_approval_receipt,
        "--approval-receipt cannot be combined with --verify-approval-receipt",
    ),
    (
        lambda args: args.approval_receipt and not args.dry_run,
        "--approval-receipt requires --dry-run",
    ),
    (
        lambda args: args.verify_approval_receipt and not args.dry_run,
        "--verify-approval-receipt requires --dry-run",
    ),
    (
        lambda args: (
            args.approval_receipt
            and (not args.approval_note or not args.approval_expires_at)
        ),
        "--approval-receipt requires --approval-note and --approval-expires-at",
    ),
    (
        lambda args: (
            (args.approval_note or args.approval_expires_at)
            and not args.approval_receipt
        ),
        "--approval-note and --approval-expires-at require --approval-receipt",
    ),
    (
        lambda args: args.replace_approval_receipt and not args.approval_receipt,
        "--replace-approval-receipt requires --approval-receipt",
    ),
)


def _run_main(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    try:
        common.refuse_exclusions(parser, args, _ARGUMENT_EXCLUSIONS)
        baseline_result = None
        if args.baseline:
            from . import compare as comparison

            baseline_result = comparison.load_saved_result(args.baseline, "--baseline")
        if args.audit_source and not args.diff:
            from .commands import audit

            audit.run(args)
            return
        from .commands import run

        outcome = run.execute(parser, args)
    except (KeyboardInterrupt, EOFError):
        print(common.NO_ARTIFACTS, file=sys.stderr)
        raise SystemExit(130) from None
    except common.ERRORS as exc:
        parser.error(_error_text(exc, sys.argv[1:]))
    if outcome is not None:
        run.report(args, outcome, baseline_result)


if __name__ == "__main__":
    main()

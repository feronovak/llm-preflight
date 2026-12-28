"""`--audit-source`: report the model IDs in a repository. No network code."""

from __future__ import annotations

import argparse
import json
import sys
from typing import TYPE_CHECKING, Final, cast

from .. import clock, reporting
from ..redaction import redact_except_locales
from ..scan.audit import scan_source

if TYPE_CHECKING:
    from ..shapes import AuditReport


def run(args: argparse.Namespace) -> None:
    today = clock.today_utc()
    audit, calls = scan_source(args.audit_source, today=today, to=args.to)
    # Judged from the unmasked audit, and printed from the masked one.
    judged = reporting.audit_exit(
        audit,
        ci=args.ci,
        require_fresh=args.require_fresh_data,
        fail_on_call_sites=args.fail_on_call_sites,
        today=today,
    )
    shown = _with_paths_masked(audit)
    print(
        json.dumps(shown, indent=2)
        if args.json
        else reporting.format_audit_source(
            shown,
            show_all=args.all,
            judged=judged,
            calls=calls,
            today=today,
        ),
        end="\n" if args.json else "",
    )
    if args.ci and args.json:
        for line in reporting.audit_stderr_lines(judged):
            print(line, file=sys.stderr)
    if args.ci and judged.code:
        raise SystemExit(judged.code)


def _with_paths_masked(audit: AuditReport) -> AuditReport:
    """The audit as printed."""
    lists: Final = ("references", "findings", "unresolved", "call_sites")
    # A file has many references: masking is slow, so each path is masked once.
    paths = {
        path: redact_except_locales(path)
        for path in {item["path"] for name in lists for item in audit[name]}
    }
    masked = {
        **audit,
        "root": redact_except_locales(audit["root"]),
        **{
            name: [{**item, "path": paths[item["path"]]} for item in audit[name]]
            for name in lists
        },
    }
    return cast("AuditReport", masked)

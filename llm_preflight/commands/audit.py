"""`--audit-source`: report the model IDs in a repository. No network code."""

from __future__ import annotations

import argparse
import json
import sys

from .. import reporting
from .. import retirements as retirement_data
from ..scan.audit import scan_source


def run(args: argparse.Namespace) -> None:
    audit, calls = scan_source(
        args.audit_source, today=retirement_data.today_utc(), to=args.to
    )
    print(
        json.dumps(audit, indent=2)
        if args.json
        else reporting.format_audit_source(
            audit,
            show_all=args.all,
            ci=args.ci,
            require_fresh=args.require_fresh_data,
            fail_on_call_sites=args.fail_on_call_sites,
            calls=calls,
        ),
        end="\n" if args.json else "",
    )
    exits_on = reporting.audit_exits_on(audit, args.require_fresh_data)
    if args.ci and args.json and (held := reporting.audit_held_note(audit)):
        code = reporting.audit_exit_code(audit, False, args.require_fresh_data)
        print(f"Exit {code} (--ci): {held}.", file=sys.stderr)
    if args.ci and args.json and exits_on == "pass" != audit["decision"]:
        breaks = audit["call_summary"]["still_breaks"]
        outranked = args.fail_on_call_sites and breaks
        warning = reporting.STALE_NOTE if outranked else reporting.STALE_WARNING
        print(f"Warning: {warning}.", file=sys.stderr)
    code = reporting.audit_exit_code(
        audit, args.fail_on_call_sites, args.require_fresh_data
    )
    if args.ci and code:
        raise SystemExit(code)

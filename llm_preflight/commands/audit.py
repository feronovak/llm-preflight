"""`--audit-source`: report the model IDs in a repository. No network code."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from .. import clock, reporting
from ..redaction import redact_except_locales
from ..scan.audit import scan_source


def run(args: argparse.Namespace) -> None:
    today = clock.today_utc()
    audit, calls = scan_source(args.audit_source, today=today, to=args.to)
    shown = _with_paths_masked(audit)
    print(
        json.dumps(shown, indent=2)
        if args.json
        else reporting.format_audit_source(
            shown,
            show_all=args.all,
            ci=args.ci,
            require_fresh=args.require_fresh_data,
            fail_on_call_sites=args.fail_on_call_sites,
            calls=calls,
            today=today,
        ),
        end="\n" if args.json else "",
    )
    exits_on = reporting.audit_exits_on(audit, args.require_fresh_data, today)
    calls_held = reporting.held_calls(audit) if args.fail_on_call_sites else []
    code = reporting.audit_exit_code(
        audit, args.fail_on_call_sites, args.require_fresh_data, today
    )
    calls_note = reporting.held_text(calls_held) if calls_held else None
    notes = (reporting.audit_held_note(audit, today), calls_note)
    if args.ci and args.json and (held := "; ".join(filter(None, notes))):
        print(f"Exit {code} (--ci): {held}.", file=sys.stderr)
    if args.ci and args.json and exits_on == "pass" != audit["decision"]:
        breaks = audit["call_summary"]["still_breaks"] or calls_held
        outranked = args.fail_on_call_sites and breaks
        warning = reporting.STALE_NOTE if outranked else reporting.STALE_WARNING
        print(f"Warning: {warning}.", file=sys.stderr)
    if args.ci and code:
        raise SystemExit(code)


def _with_paths_masked(audit: dict[str, Any]) -> dict[str, Any]:
    """The audit as printed; the exit code is judged from the unmasked one."""
    lists = ("references", "findings", "unresolved", "call_sites")
    return {
        **audit,
        "root": redact_except_locales(audit["root"]),
        **{
            name: [
                {**item, "path": redact_except_locales(item["path"])}
                for item in audit[name]
            ]
            for name in lists
        },
    }

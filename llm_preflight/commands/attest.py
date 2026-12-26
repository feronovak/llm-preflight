"""`attest`: write a preflight record of a saved result."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
from pathlib import Path
from typing import Any

from .. import retirements as retirement_data
from ..attestation import attest_result, default_record_path
from ..compare import is_network_path
from . import common


def attest_main(argv: list[str]) -> None:
    parser = common.Parser(
        prog=f"{common.display_command()} attest",
        description=(
            "Write a portable in-toto record of a saved result; it proves the "
            "check ran and never upgrades its decision"
        ),
    )
    parser.add_argument("result", type=Path, help="saved schema-version-1 result JSON")
    parser.add_argument(
        "--config",
        type=Path,
        help="benchmark config the result ran (default: its recorded source_config_path)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="record path (default: RESULT with the .preflight.json suffix)",
    )
    parser.add_argument(
        "--force", action="store_true", help="replace an existing record"
    )
    parser.add_argument("--json", action="store_true", help="print path and record")
    args = parser.parse_args(argv)
    output = args.output or default_record_path(args.result)
    _refuse_replacing(output, args.result, "the result itself")
    if output.exists() and not args.force:
        raise ValueError(f"{output} already exists; refusing to overwrite it")
    record, local_reason = attest_result(
        args.result,
        config_path=args.config,
        environ=os.environ,
        today=retirement_data.today_utc(),
    )
    if output.exists():
        _refuse_replacing_config(output, args.config, args.result, record)
    common.write_json(output, record, force=args.force)
    if args.json:
        print(
            json.dumps(
                {"path": str(output), "record": record, "origin_reason": local_reason},
                indent=2,
            )
        )
        return
    origin = (
        f"local — {local_reason}; the gate does not accept it"
        if local_reason
        else f"GitHub Actions {record['predicate']['url']}"
    )
    print(f"Saved preflight record to {output}")
    print(f"Result: {record['predicate']['result']} · origin: {origin}")


def _refuse_replacing(output: Path, source: Path | None, role: str) -> None:
    if source and output.exists() and source.exists() and output.samefile(source):
        raise ValueError(f"{output} is {role}; refusing to replace it")


def _refuse_replacing_config(
    output: Path, given: Path | None, result: Path, record: dict[str, Any]
) -> None:
    role = "the benchmark config"
    _refuse_replacing(output, given, role)
    if not result.is_file():
        # A pipe cannot be read again for the recorded path; the record has the
        # digest of the config it was built from.
        digest = record["subject"][0]["digest"]["sha256"]
        if (
            output.is_file()
            and hashlib.sha256(output.read_bytes()).hexdigest() == digest
        ):
            raise ValueError(f"{output} is {role}; refusing to replace it")
        return
    recorded = json.loads(result.read_text(encoding="utf-8")).get("source_config_path")
    if not isinstance(recorded, str) or not recorded:
        return
    # With --config, the recorded path is not otherwise opened: do not reach
    # another host for it, nor fail on one this user cannot check.
    if given and is_network_path(recorded) and not is_network_path(str(output)):
        return
    with contextlib.suppress(OSError):
        _refuse_replacing(output, Path(recorded), role)

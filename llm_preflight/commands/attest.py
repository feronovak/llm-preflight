"""`attest`: write a preflight record of a saved result."""

from __future__ import annotations

import contextlib
import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .. import clock
from ..attestation import (
    MAX_RECORD_BYTES,
    PREDICATE_TYPE,
    STATEMENT_TYPE,
    attest_result,
    configuration_descriptors,
    default_record_path,
    load_record,
)
from ..compare import is_network_path
from ..config import named_files
from ..env import DEFAULT_ENV_FILE
from . import common

NAMED_ROLE = "a file the benchmark config names"
DEFAULT_ENV_ROLE = "the env file a run of the benchmark config reads by default"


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
    record, local_reason, recorded = attest_result(
        args.result,
        config_path=args.config,
        environ=os.environ,
        today=clock.today_utc(),
    )
    if target := _writes_over(output):
        _refuse_replacing_config(output, args.config, recorded)
        # write_json refuses a link with its own message.
        if args.force and not output.is_symlink():
            _refuse_replacing_non_record(output, target)
    common.write_json(output, record, force=args.force, max_bytes=MAX_RECORD_BYTES)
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
    if not source:
        return
    target = _writes_over(output)
    if target and source.exists() and target.samefile(source):
        raise ValueError(f"{output} is {role}; refusing to replace it")


def _writes_over(output: Path) -> Path | None:
    """The existing file that writing `output` reaches, if any. The write creates
    missing folders, so a `..` after one still reaches a file."""
    target = Path(os.path.realpath(output))
    return target if target.exists() else None


def _refuse_replacing_config(
    output: Path, given: Path | None, recorded: str | None
) -> None:
    """Refuse an output that is a config, given or recorded, or a file it reads."""
    role = "the benchmark config"
    _refuse_replacing(output, given, role)
    if given:
        _refuse_replacing_read(output, given)
    if not recorded:
        return
    # With --config, the recorded path is not otherwise opened: do not reach
    # another host for it, nor fail on one this user cannot check.
    if given and is_network_path(recorded) and not is_network_path(str(output)):
        return
    with contextlib.suppress(OSError):
        _refuse_replacing(output, Path(recorded), role)
    _refuse_replacing_read(output, Path(recorded))


def _refuse_replacing_read(output: Path, config: Path) -> None:
    network_output = is_network_path(str(output))
    for path, role in _files_read_by(config):
        if is_network_path(str(path)) and not network_output:
            continue
        with contextlib.suppress(OSError):
            _refuse_replacing(output, _resolved(path), role)


def _refuse_replacing_non_record(output: Path, target: Path) -> None:
    """Refuse an existing file that is not a preflight record."""
    record: Any = None
    # Opening a pipe would block.
    if target.is_file():
        with contextlib.suppress(OSError, ValueError):
            record = load_record(target)
    if not _is_preflight_record(record):
        raise ValueError(f"{output} is not a preflight record; refusing to replace it")


def _is_preflight_record(record: Any) -> bool:
    """The in-toto types are any tool's; the evidence entry is preflight's own."""
    if not (
        isinstance(record, dict)
        and record.get("_type") == STATEMENT_TYPE
        and record.get("predicateType") == PREDICATE_TYPE
    ):
        return False
    predicate = record.get("predicate")
    return isinstance(predicate, dict) and "evidence" in configuration_descriptors(
        predicate.get("configuration")
    )


def _resolved(path: Path) -> Path | None:
    """The file a run opens for `path`, which it resolves first; None if it cannot
    be resolved."""
    try:
        return path.resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def _files_read_by(config: Path) -> list[tuple[Path, str]]:
    """Each prompt, image and env file `config` names, in every environment, and
    the env file it reads by default, each with its role; none for a config that
    cannot be read.

    A run reads named files beside the path it was given, and `attest` records
    the resolved one, so a linked config is looked at beside both. It reads the
    default beside the resolved one only.
    """
    try:
        if not config.is_file():
            return []
        written = json.loads(config.read_text(encoding="utf-8"))
        names = [*named_files(written), *_env_file_names(written)]
        resolved_folder = config.resolve().parent
        folders = {config.parent.resolve(), resolved_folder}
    except (OSError, RuntimeError, ValueError):
        return []
    files = [(folder / name, NAMED_ROLE) for folder in folders for name in names]
    # An environment can replace `env_file` but not unset it.
    if isinstance(written, dict) and written.get("env_file") is None:
        files.append((resolved_folder / DEFAULT_ENV_FILE, DEFAULT_ENV_ROLE))
    return files


def _env_file_names(written: Any) -> Iterator[str]:
    if not isinstance(written, dict):
        return
    environments = written.get("environments")
    overlays = environments.values() if isinstance(environments, dict) else ()
    for scope in (written, *overlays):
        name = scope.get("env_file") if isinstance(scope, dict) else None
        if isinstance(name, str):
            # As a run reads it.
            yield name.replace("\\", "/")

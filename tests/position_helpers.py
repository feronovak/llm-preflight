"""Shared assertions for source scanning and retirement edits."""

from datetime import date

from llm_preflight import retirement_pr
from llm_preflight.scan.audit import audit_source
from llm_preflight.scan.formats import scan_positions

TODAY = date(2026, 12, 23)


def _found(tmp_path, name, text):
    (tmp_path / name).write_text(text, encoding="utf-8")
    return audit_source(tmp_path, today=TODAY)


def _models(report):
    return [(item["line"], item["model"]) for item in report["references"]]


def _read(tmp_path, name, text):
    """What the reader takes from the file, before the audit withholds names.

    The audit must report the same lines.
    """
    report = _found(tmp_path, name, text)
    read = dict.fromkeys(
        (position.line, position.value)
        for position in scan_positions(text, f".{name.rpartition('.')[2]}")
        if position.kind == "reference"
    )
    assert [item["line"] for item in report["references"]] == [n for n, _ in read]
    return list(read)


def _ids(tmp_path, name, text):
    return [value for _, value in _read(tmp_path, name, text)]


def _apply(tmp_path, name, data):
    (tmp_path / name).write_bytes(data)
    swaps, _ = retirement_pr.collect_swaps(tmp_path.resolve(), TODAY, set())
    done, failed = retirement_pr.apply_swaps(tmp_path.resolve(), swaps)
    return done, failed, (tmp_path / name).read_bytes()

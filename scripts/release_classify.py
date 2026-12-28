"""Decide whether a release changes only model data.

Usage: ``release_classify.py --base <tag> --head <sha>``.

Prints one JSON object ``{qualifies, base, head, version, reasons}`` and exits
0 when the range qualifies as an automatic maintenance release, 1 when it does
not, 2 on an error (unreadable range, unparsable source, bad arguments).

The check is mechanical and conservative: every changed path must fall into a
known class, and the model data file must be strict JSON that holds only known
row keys and types. A wrong "no" costs one manual tag; a wrong "yes" would
publish unreviewed logic. Run this script from the base tag, never from the
head, so a range cannot approve itself.
"""

from __future__ import annotations

import argparse
import ast
import io
import json
import re
import subprocess  # nosec B404
import sys
import tokenize
from datetime import date
from typing import Any

DATA_FILE = "llm_preflight/data/models.json"

PYPROJECT = "pyproject.toml"
INIT = "llm_preflight/__init__.py"
JSON_VERSION_FILES = (
    "server.json",
    "plugins/llm-preflight/.codex-plugin/plugin.json",
    "plugins/llm-preflight/.claude-plugin/plugin.json",
)
VERSION_FILES = (PYPROJECT, INIT, *JSON_VERSION_FILES)
CHANGELOG = "CHANGELOG.md"

# Any change qualifies.
DATA_DOC_PATTERNS = (
    r"docs/data/.*",
    r"docs/images/measured-models-[^/]*\.svg",
    r"docs/guides/observed-model-comparison\.md",
    r"docs/guides/current-snapshots\.md",
    r"docs/development/visual-assets\.md",
    r"docs/DOCMAP\.md",
    r"docs/index\.md",
    r"README\.md",
    r"tests/test_pricing\.py",
    r"tests/test_retirements\.py",
    r"tests/test_model_updates\.py",
    r"tests/test_documentation\.py",
    r"tests/test_package\.py",
)
# Only a substitution of the previous release's version qualifies, plus the
# wheel hash that moves with the pinned version in the Action.
PIN_PATTERNS = (
    r"action\.yml",
    r"examples/.*",
    r"docs/.*\.md",
    r"tests/test_distribution\.py",
)

_VERSION = re.compile(r"\d+\.\d+\.\d+")
_SHA = re.compile(r"\b[0-9a-f]{40}\b")
_ACTION = "feronovak/llm-preflight@"
_ACTION_PIN = re.compile(rf"{re.escape(_ACTION)}[0-9a-f]{{40}}\b")
_TAG = re.compile(r"v(\d+)\.(\d+)\.(\d+)")
_ACTION_FILE = "action.yml"
_PINNED_VERSION = re.compile(r"\s*PINNED_VERSION: ")
_PINNED_HASH = re.compile(r'(\s*PINNED_SHA256: ")[0-9a-f]{64}(".*)')
_PYPROJECT_VERSION = re.compile(r'^version = "(\d+\.\d+\.\d+)"$', re.MULTILINE)

# The shape of the data file: a dict names its known keys, a list holds its item
# shape, a tuple the allowed value types, and ``{"*": shape}`` any key.
_TEXT = (str,)
_NUMBER = (int, float)
_OPTIONAL_NUMBER = (int, float, type(None))
_RATES: dict[str, Any] = {
    "input_cost_per_million": _NUMBER,
    "output_cost_per_million": _NUMBER,
    "cached_input_cost_per_million": _OPTIONAL_NUMBER,
    "cache_write_input_cost_per_million": _OPTIONAL_NUMBER,
}
_PROVENANCE = {"as_of": _TEXT, "source_url": _TEXT, "note": _TEXT}
_RETIREMENT_ROW: dict[str, Any] = {
    **_PROVENANCE,
    "status": _TEXT,
    "retirement_date": _TEXT,
    "replacement": _TEXT,
    "redirected": (bool,),
    "routes_to": _TEXT,
    "regions": [{"regions": [_TEXT], "status": _TEXT, "retirement_date": _TEXT}],
}
_PRICE_ROW: dict[str, Any] = {
    **_PROVENANCE,
    **_RATES,
    "pricing_tiers": [{**_RATES, "up_to_input_tokens": (int,)}],
    "change": {**_RATES, "from": _TEXT},
}
_CALL_RULE: dict[str, Any] = {
    "match": _TEXT,
    "arguments": [_TEXT],
    "message": _TEXT,
    "fix": _TEXT,
    "effect": _TEXT,
    "accepted_effect": _TEXT,
    "roles": [_TEXT],
    "off_values": [_TEXT],
    "off_only_without": {"*": _TEXT},
    "forced_by": _TEXT,
    "forced_values": [_TEXT],
    "forced_with": [_TEXT],
    "on_values": [_TEXT],
    "turned_on": {
        "field": _TEXT,
        "message": _TEXT,
        "fix": _TEXT,
        "source_url": _TEXT,
        "as_of": _TEXT,
    },
}
# `accepts` is true, false or the accepted values of each argument.
_BEHAVIOUR_ROW: dict[str, Any] = {
    "as_of": _TEXT,
    "*": {
        "accepts": (bool, dict),
        "source_url": _TEXT,
        "note": _TEXT,
        "refused_with": {
            "accepted": [_TEXT],
            "argument": _TEXT,
            "values": [_TEXT],
            "sdk_argument": _TEXT,
            "source_url": _TEXT,
        },
        "limits": {
            "accepted": [_TEXT],
            "argument": _TEXT,
            "minimum": (int,),
            "below": _TEXT,
            "below_certain": (bool,),
            "source_url": _TEXT,
        },
    },
}
_DOCUMENT: dict[str, Any] = {
    "schema_version": (int,),
    "retirements": {"*": {"*": _RETIREMENT_ROW}},
    "prices": {"*": {"*": _PRICE_ROW}},
    "call_rules": {"*": {"*": {"*": _CALL_RULE}}},
    "behaviours": {"*": {"*": _BEHAVIOUR_ROW}},
    "model_families": {
        "*": {
            "routes": [_TEXT],
            "names": {"*": _TEXT},
            "page_ids": _TEXT,
            "models_path": (bool,),
        }
    },
    "request_lists": {
        "gemini_4_cache_writes": {
            "billed_from": _TEXT,
            "prefix": _TEXT,
            "models": [_TEXT],
        },
        "gemini_thinking_levels": {"*": [_TEXT]},
        "*": [_TEXT],
    },
}


class ClassifierError(Exception):
    """The range cannot be read or parsed; the CLI exits 2."""


def _git(*args: str) -> bytes:
    try:
        done = subprocess.run(  # nosec B603 B607
            ["git", *args], capture_output=True, check=True, timeout=60
        )
    except (OSError, subprocess.SubprocessError) as error:
        detail = getattr(error, "stderr", b"") or b""
        raise ClassifierError(
            f"git {args[0]} failed: {detail.decode(errors='replace').strip()}"
        ) from error
    return done.stdout


def _show(rev: str, path: str) -> str:
    try:
        return _git("show", f"{rev}:{path}").decode("utf-8")
    except UnicodeDecodeError as error:
        raise ClassifierError(f"{path} at {rev} is not UTF-8") from error


def _parse(rev: str, path: str) -> ast.Module:
    """Parse the bytes Python would execute, rejecting a non-UTF-8 encoding.

    A ``# coding:`` line or a BOM changes how Python reads the file, so a diff
    that hides code behind one must not qualify. Parsing the raw bytes applies
    the declaration the way an import does.
    """
    label = f"{path} at {rev}"
    data = _git("show", f"{rev}:{path}")
    try:
        encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
        if encoding != "utf-8":
            raise ClassifierError(f"{label} declares encoding {encoding}")
        return ast.parse(data)
    except (SyntaxError, ValueError) as error:
        raise ClassifierError(f"{label} does not parse: {error}") from error


def _changes(base: str, head: str) -> list[tuple[str, list[str]]]:
    try:
        raw = _git("diff", "--name-status", "-M", "-z", base, head).decode("utf-8")
    except UnicodeDecodeError as error:
        raise ClassifierError("a changed path is not UTF-8") from error
    parts = raw.split("\0")
    changes: list[tuple[str, list[str]]] = []
    index = 0
    while index < len(parts) and parts[index]:
        status = parts[index]
        count = 2 if status[0] in "RC" else 1
        changes.append((status, parts[index + 1 : index + 1 + count]))
        index += 1 + count
    return changes


# --- Model data file -----------------------------------------------------------


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def _reject_constant(value: str) -> None:
    raise ValueError(f"{value} is not JSON")


def _strict_json(rev: str, path: str) -> Any:
    try:
        return json.loads(
            _show(rev, path),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
    except (ValueError, RecursionError) as error:
        raise ClassifierError(f"{path} at {rev} is not strict JSON: {error}") from error


def _shape_reasons(value: Any, shape: Any, where: str) -> list[str]:
    if isinstance(shape, tuple):
        return [] if type(value) in shape else [f"{where} has an unexpected type"]
    if isinstance(shape, list):
        if not isinstance(value, list):
            return [f"{where} is not a list"]
        return [r for item in value for r in _shape_reasons(item, shape[0], where)]
    if not isinstance(value, dict):
        return [f"{where} is not an object"]
    reasons: list[str] = []
    for key, item in value.items():
        inner = shape.get(key, shape.get("*"))
        if inner is None:
            reasons.append(f"{where} has an unknown key {key!r}")
        else:
            reasons += _shape_reasons(item, inner, f"{where}.{key}")
    return reasons


def _data_file_reasons(base: str, head: str) -> list[str]:
    before = _strict_json(base, DATA_FILE)
    after = _strict_json(head, DATA_FILE)
    reasons = _shape_reasons(after, _DOCUMENT, DATA_FILE)
    if not reasons and before.get("schema_version") != after.get("schema_version"):
        reasons = [f"{DATA_FILE}: schema_version changed"]
    return reasons


# --- Version files -------------------------------------------------------------


def _strip_json_versions(document: Any) -> tuple[Any, list[str]]:
    """Drop the top-level and per-package ``version`` keys; return them."""
    if not isinstance(document, dict):
        return document, []
    stripped = dict(document)
    versions = [str(stripped.pop("version", ""))]
    packages = stripped.get("packages")
    if isinstance(packages, list):
        stripped["packages"] = []
        for package in packages:
            if isinstance(package, dict):
                package = dict(package)
                versions.append(str(package.pop("version", "")))
            stripped["packages"].append(package)
    return stripped, versions


def _json_versions(path: str, base: str, head: str) -> tuple[list[str], list[str]]:
    try:
        before = json.loads(_show(base, path))
        after = json.loads(_show(head, path))
    except json.JSONDecodeError as error:
        raise ClassifierError(f"{path} is not valid JSON: {error}") from error
    stripped_before, _ = _strip_json_versions(before)
    stripped_after, versions = _strip_json_versions(after)
    reasons = (
        []
        if stripped_before == stripped_after
        else [f"{path}: non-version key changed"]
    )
    return reasons, versions


def _init_version(rev: str) -> tuple[str, str]:
    tree = _parse(rev, INIT)
    version = ""
    body: list[ast.stmt] = []
    for stmt in tree.body:
        is_version = (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
            and stmt.targets[0].id == "__version__"
        )
        if is_version:
            assert isinstance(stmt, ast.Assign)
            value = stmt.value
            version = value.value if isinstance(value, ast.Constant) else ""
            stmt = ast.Assign(stmt.targets, ast.Constant(None))
        body.append(stmt)
    return str(version), ast.dump(ast.Module(body, []))


def _pyproject_reasons(base: str, head: str) -> tuple[list[str], list[str]]:
    before, after = _show(base, PYPROJECT), _show(head, PYPROJECT)
    found = _PYPROJECT_VERSION.findall(after)
    if len(_PYPROJECT_VERSION.findall(before)) != 1 or len(found) != 1:
        return [f"{PYPROJECT}: version line not found once"], []
    blank = _PYPROJECT_VERSION.sub('version = ""', before)
    if blank != _PYPROJECT_VERSION.sub('version = ""', after):
        return [f"{PYPROJECT}: a line other than version changed"], found
    return [], found


def _version_reasons(
    base: str, head: str, base_version: str
) -> tuple[list[str], str | None]:
    reasons, found = _pyproject_reasons(base, head)
    _, skeleton_before = _init_version(base)
    init_after, skeleton_after = _init_version(head)
    if skeleton_before != skeleton_after:
        reasons.append(f"{INIT}: code other than __version__ changed")
    found.append(init_after)
    for path in JSON_VERSION_FILES:
        problems, versions = _json_versions(path, base, head)
        reasons += problems
        found += versions
    distinct = set(found)
    if len(distinct) != 1:
        return [*reasons, f"version files disagree: {sorted(distinct)}"], None
    (version,) = distinct
    if _VERSION.fullmatch(version) is None:
        return [*reasons, f"version {version!r} is not X.Y.Z"], None
    major, minor, patch = (int(part) for part in base_version.split("."))
    if version != f"{major}.{minor}.{patch + 1}":
        reasons.append(f"version {version} is not a patch bump of {base_version}")
    if _git("for-each-ref", f"refs/tags/v{version}"):
        reasons.append(f"tag v{version} already exists")
    return reasons, version


_NEXT_SECTION = re.compile(r"^## ", re.MULTILINE)


def _changelog_reasons(head: str, version: str) -> list[str]:
    heading = re.compile(
        rf"^## {re.escape(version)} - (\d{{4}}-\d{{2}}-\d{{2}})$", re.MULTILINE
    )
    text = _show(head, CHANGELOG)
    match = heading.search(text)
    if match is None:
        return [f"{CHANGELOG}: no '## {version} - <date>' heading"]
    try:
        date.fromisoformat(match.group(1))
    except ValueError:
        return [f"{CHANGELOG}: invalid date {match.group(1)}"]
    section = _NEXT_SECTION.split(text[match.end() :], maxsplit=1)[0]
    if "Breaking:" in section:
        return [f"{CHANGELOG}: section {version} has a 'Breaking:' entry"]
    return []


# --- Previous-release pin ------------------------------------------------------


def _changed_line(
    old: str, new: str, base_version: str
) -> tuple[str, list[tuple[str, str]]]:
    """Why a changed pin line is refused ("" if it is not), and its moved SHAs."""
    if _mask(old) != _mask(new):
        return "change is not a version substitution", []
    versions = list(zip(_VERSION.findall(old), _VERSION.findall(new), strict=False))
    if any(b not in (a, base_version) for a, b in versions):
        return f"pin is not the previous release {base_version}", []
    moved = any(a != b for a, b in versions)
    pairs = zip(_SHA.findall(old), _SHA.findall(new), strict=False)
    shas = [(a, b) for a, b in pairs if a != b]
    if shas and _ACTION not in new:
        return "a commit SHA changed outside the Action pin", []
    if _ACTION_PIN.search(new) and moved != bool(shas):
        return "pin SHA and tag comment moved apart", []
    return "", shas


def _pin_reasons(path: str, base: str, head: str, base_version: str) -> list[str]:
    try:
        # Line feeds only: other separators `splitlines` knows can hide a change.
        before = _show(base, path).split("\n")
        after = _show(head, path).split("\n")
    except ClassifierError:
        return [f"{path}: cannot be compared as text"]
    if len(before) != len(after):
        return [f"{path}: lines added or removed"]
    base_commit = ""
    repinned = path == _ACTION_FILE and any(
        old != new and _PINNED_VERSION.match(new)
        for old, new in zip(before, after, strict=False)
    )
    for old, new in zip(before, after, strict=False):
        if old == new or (repinned and _only_hash_differs(old, new)):
            continue
        reason, shas = _changed_line(old, new, base_version)
        if reason:
            return [f"{path}: {reason}"]
        if shas and not base_commit:
            base_commit = _git("rev-parse", f"{base}^{{commit}}").decode().strip()
        if any(b != base_commit for _, b in shas):
            return [f"{path}: pin is not the commit of {base}"]
    return []


def _only_hash_differs(old: str, new: str) -> bool:
    """True for two ``PINNED_SHA256`` lines that differ only in the 64-hex value."""
    first, second = _PINNED_HASH.fullmatch(old), _PINNED_HASH.fullmatch(new)
    return bool(first and second) and first.groups() == second.groups()


def _mask(line: str) -> str:
    return _VERSION.sub("<v>", _SHA.sub("<sha>", line))


# --- Classification ------------------------------------------------------------


def _matches(path: str, patterns: tuple[str, ...]) -> bool:
    return any(re.fullmatch(pattern, path) for pattern in patterns)


def _path_reasons(
    status: str, paths: list[str], base: str, head: str, base_version: str
) -> list[str]:
    reasons: list[str] = []
    for path in paths:
        guarded = path == DATA_FILE or path in VERSION_FILES or _is_pin(path)
        if guarded and status != "M":
            reasons.append(f"{path}: status {status[0]} is not a modification")
        elif path == DATA_FILE:
            reasons += _data_file_reasons(base, head)
        elif path in VERSION_FILES or path == CHANGELOG:
            continue  # checked once, together, in classify()
        elif _matches(path, DATA_DOC_PATTERNS):
            continue
        elif _is_pin(path):
            reasons += _pin_reasons(path, base, head, base_version)
        else:
            reasons.append(f"{path}: not an allowed path")
    return reasons


def _is_pin(path: str) -> bool:
    return _matches(path, PIN_PATTERNS) and not _matches(path, DATA_DOC_PATTERNS)


def classify(base: str, head: str) -> dict[str, Any]:
    """Return the verdict for the range ``base..head``."""
    match = _TAG.fullmatch(base)
    if match is None:
        raise ClassifierError(f"base {base!r} is not a vX.Y.Z tag")
    base_version = ".".join(match.groups())
    head_sha = _git("rev-parse", "--verify", f"{head}^{{commit}}").decode().strip()
    changes = _changes(base, head_sha)
    reasons: list[str] = []
    if not changes:
        reasons.append("no changes since the base tag")
    for status, paths in changes:
        reasons += _path_reasons(status, paths, base, head_sha, base_version)
    try:
        version_reasons, version = _version_reasons(base, head_sha, base_version)
    except ClassifierError:
        if not reasons:
            raise
        version_reasons, version = [], None
    reasons += version_reasons
    if version:
        reasons += _changelog_reasons(head_sha, version)
    return {
        "qualifies": not reasons,
        "base": base,
        "head": head_sha,
        "version": version,
        "reasons": reasons,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", required=True, help="previous release tag, vX.Y.Z")
    parser.add_argument("--head", required=True, help="release-prep commit")
    args = parser.parse_args(argv)
    try:
        verdict = classify(args.base, args.head)
    except ClassifierError as error:
        print(json.dumps({"error": str(error)}))
        return 2
    print(json.dumps(verdict, indent=2))
    return 0 if verdict["qualifies"] else 1


if __name__ == "__main__":
    sys.exit(main())

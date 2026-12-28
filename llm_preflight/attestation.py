"""Proof-of-preflight records: attest a saved result, verify a record, gate a tree.

A record is an in-toto Statement v1 carrying the test-result v0.1 predicate;
its subjects and configuration entries are ResourceDescriptors:
https://github.com/in-toto/attestation/blob/main/spec/v1/statement.md
https://github.com/in-toto/attestation/blob/main/spec/predicates/test-result.md
https://github.com/in-toto/attestation/blob/main/spec/v1/resource_descriptor.md

A record proves that a named check ran on a contract and its routes; it never
certifies production behaviour. Nothing here signs a record or checks a
signature: signing stays outside the package (actions/attest, verified with
gh attestation verify).
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shlex
import stat

# Only CalledProcessError is used; run_git starts Git.
import subprocess  # nosec B404
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from itertools import combinations
from pathlib import Path
from typing import Any, TypeGuard

from . import __version__, reporting
from . import decision as decisions
from .approval import parse_timestamp
from .catalog import resolve_models
from .client import observed_model, reported_model
from .config import (
    apply_environment,
    apply_migration_check,
    apply_smoke_mode,
    canonical_test_selector,
    load_config,
    load_prepared_config,
    run_repetitions,
    select_custom_prompt,
    selected_profiles,
    source_digest,
)
from .contracts import provenance, selection_fingerprint, value_fingerprint
from .decision import selection_flags
from .git import run_git
from .github_actions import ci_identity, valid_ci_field, valid_ci_identity
from .pricing import PRICE_LAYERS, price_layer, resolve_pricing
from .private_files import file_sha256
from .profiles import select_profiles
from .redaction import REDACTED, redact_secrets
from .retirements import retirement_verdict, snapshot_summary
from .scan.files import display_path

STATEMENT_TYPE = "https://in-toto.io/Statement/v1"
PREDICATE_TYPE = "https://in-toto.io/attestation/test-result/v0.1"
RECORD_SUFFIX = ".preflight.json"
_UNFOLLOWED_LINK = "it is a link the gate does not follow"
_UNENTERED_FOLDER = "it can be listed but not entered"
_UNLISTED_FOLDER = "it cannot be listed"
DEFAULT_MAX_AGE_DAYS = 30
# A record is untrusted input: one larger or deeper than any attest writes is
# refused before it can exhaust memory or the stack.
MAX_RECORD_BYTES = 1 << 20
_MAX_RECORD_DEPTH = 64
DEFAULT_SERVER_URL = "https://github.com"
SIGNATURE_NOTE = "not checked here — use gh attestation verify"
CLAIMS_NOT_MADE = (
    "production behaviour",
    "accuracy beyond the declared validators",
    "safety",
    "other accounts or regions",
)
# The decision is copied, never recomputed: inconclusive stays WARNED. Bandit
# B105 misreads the "pass" key as a hard-coded password; without the
# suppression, `make audit` fails.
_RESULTS = {"pass": "PASSED", "inconclusive": "WARNED", "fail": "FAILED"}  # nosec B105
_FINGERPRINTS = ("contract", "routes", "pricing", "evidence")
_TEST_FIELDS = ("passedTests", "warnedTests", "failedTests")
_SHA256 = re.compile(r"[0-9a-f]{64}")
# The run flags that shape what a run sends; names only, so a record never
# carries a credential or an env-file path. A recorded selection adds
# `repetitions`, how many times the run sent each prompt.
DEFAULT_SELECTION: dict[str, Any] = {
    "prompt": None,
    "tests": None,
    "environment": None,
    "migrationCheck": False,
    "smoke": False,
}
_SELECTION_KEYS = {*DEFAULT_SELECTION, "repetitions"}
_MAX_SELECTION_LENGTH = 200
_MAX_REPETITIONS = 1_000_000
_MAX_ROUTE_NAME_LENGTH = 256
# Selections tried to read redacted names back from a config.
_MAX_SELECTIONS_TRIED = 10_000
# A gate decides on the newest of these; every other verdict cannot count.
_CANDIDATE_VERDICTS = {
    "pass",
    "failed_record",
    "inconclusive_record",
    "superseded",
    "stale",
}
# With no candidate, the first verdict present here explains the block.
_BLOCKING_PRIORITY = (
    "committed_record",
    "local_record",
    "foreign_record",
    "inconsistent_record",
    "selection_changed",
    "contract_changed",
    "routes_changed",
    "prompt_changed",
)
# The run identity attest requires the result and its own job to share.
_SAME_RUN = ("repository", "serverUrl", "runId", "commit")
_ATTEST_NEXT = "llm-preflight attest results/<new>.json   (CI does this for you)"
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def default_record_path(result_path: Path) -> Path:
    """`results/run.json` is attested to `results/run.preflight.json`."""
    return result_path.with_suffix(RECORD_SUFFIX)


def expected_repository(
    flag: str | None, environ: Mapping[str, str]
) -> dict[str, str] | None:
    """The repository a gate accepts records from, or None when it is unknown.

    It is `--repository OWNER/NAME`, else GITHUB_REPOSITORY; the server is
    GITHUB_SERVER_URL, else github.com. A malformed value is refused; a flag
    that contradicts GITHUB_REPOSITORY is reported by `repository_conflict`.
    """
    repository = flag or environ.get("GITHUB_REPOSITORY") or None
    if repository is None:
        return None
    server = environ.get("GITHUB_SERVER_URL") or DEFAULT_SERVER_URL
    if not valid_ci_field("repository", repository):
        raise ValueError(
            f"the expected repository {repository!r} is not OWNER/NAME, such as acme/app"
        )
    if not valid_ci_field("serverUrl", server):
        raise ValueError(f"GITHUB_SERVER_URL {server!r} is not an https:// server URL")
    return {"repository": repository, "serverUrl": server}


def repository_conflict(flag: str | None, environ: Mapping[str, str]) -> str | None:
    """GITHUB_REPOSITORY when `--repository` names another repository, else None.

    Names are compared without regard to case, as GitHub compares them.
    """
    environment = environ.get("GITHUB_REPOSITORY") or None
    if flag is None or environment is None:
        return None
    return None if flag.casefold() == environment.casefold() else environment


def run_url(ci: Mapping[str, str]) -> str:
    return (
        f"{ci['serverUrl']}/{ci['repository']}/actions/runs/"
        f"{ci['runId']}/attempts/{ci['runAttempt']}"
    )


def attest_result(
    result_path: Path,
    *,
    config_path: Path | None,
    environ: Mapping[str, str],
    today: date,
) -> tuple[dict[str, Any], str | None, str | None]:
    """Read a saved result and its config; return their record, why a local
    record carries no GitHub Actions run identity, and the config path the
    result recorded. The result is read once: it can be a pipe."""
    result_bytes = result_path.read_bytes()
    result = json.loads(result_bytes.decode("utf-8"))
    if not isinstance(result, dict):
        raise ValueError("result must be a JSON object")  # noqa: TRY004 - callers catch ValueError
    named = config_path is not None
    source = result.get("source_config_path")
    if not isinstance(source, str) or not source:
        source = None
    if config_path is None:
        if source is None:
            raise ValueError(
                "the result names no config file, as after --replay or --quick, so "
                "it cannot be attested; run the config itself and attest that "
                "result"
            )
        config_path = Path(source)
    ci, local_reason = _run_origin(result, environ)
    record = build_record(
        result,
        result_name=_subject_name(result_path),
        result_digest=hashlib.sha256(result_bytes).hexdigest(),
        config_name=_subject_name(config_path),
        config_digest=file_sha256(config_path),
        ci=ci,
        today=today,
    )
    # After build_record, which refuses a malformed result.
    # The recorded file is compared only once it has changed, since another
    # version may fingerprint an unchanged one differently.
    ran = result.get("source_config_sha256")
    if named or (ran is not None and ran != source_digest(config_path)):
        # A run of a config file by an earlier version records its path but no
        # digest; a quick or replay run records neither.
        older = ran is None and bool(result.get("source_config_path"))
        _require_config_that_ran(config_path, record, may_be_older=older)
    return record, local_reason, source


def _require_config_that_ran(
    config_path: Path, record: Mapping[str, Any], *, may_be_older: bool
) -> None:
    """Refuse a config whose contract, prompts or routes, under the
    result's own selection, are not the ones the result fingerprinted."""
    descriptors = configuration_descriptors(record["predicate"]["configuration"])
    evidence = descriptors["evidence"]["annotations"]
    ran = evidence["provenance"]
    recorded = _routes_annotation(descriptors["routes"]) or []
    try:
        selection = _selection_as_run(
            config_path, evidence["selection"], evidence["selectionSha256"]
        )
        current = current_fingerprints(config_path, selection, discovered=recorded)
    except (AttributeError, KeyError, TypeError) as exc:
        raise ValueError(
            f"{config_path} is not a benchmark configuration; cannot attest it"
        ) from exc
    change = _prompt_change(ran["prompts"], current["prompts"])
    # Unrecorded request options leave the prompts unknown, not different.
    unrecorded = change is not None and change[0] == "unrecorded"
    differing = [
        name
        for name, differs in (
            ("contract", current["contract_sha256"] != ran["contract_sha256"]),
            ("prompts", change is not None and not unrecorded),
            ("routes", _routes_differ(current, ran["routes_sha256"], recorded)),
        )
        if differs
    ]
    if differing:
        # Without the digest, an unchanged file cannot be told from an edited one.
        hint = (
            "; if the file has not changed, an earlier llm-preflight may have made "
            "the result and read this config differently: run the check again"
            if may_be_older
            else ""
        )
        *others, last = differing
        parts = f"{', '.join(others)} and {last}" if others else last
        verb = "differs" if differing == ["contract"] else "differ"
        raise ValueError(
            f"the result did not run {config_path}: its {parts} "
            f"{verb}; pass the config that the result ran, as it was then{hint}"
        )
    if unrecorded:
        raise ValueError(
            f"the result is too old to compare with {config_path}: it does not "
            "record the request options of its prompts; run the check again"
        )


def _routes_differ(
    current: Mapping[str, Any], ran: str, recorded: Sequence[Mapping[str, Any]]
) -> bool:
    """A config with discovery has no routes fingerprint offline; each model it
    lists must still be among the recorded routes."""
    if current["routes_sha256"] is not None:
        return bool(current["routes_sha256"] != ran)

    def names(routes: Sequence[Mapping[str, Any]]) -> set[tuple[str, str]]:
        return {
            (redact_secrets(route["provider"]), redact_secrets(route["model"]))
            for route in routes
        }

    return not names(current["routes"]) <= names(recorded)


def _selection_as_run(
    config_path: Path, stored: Mapping[str, Any] | None, digest: str | None
) -> Mapping[str, Any] | None:
    """A result's selection with each redacted name read back from the config.

    A result stores a name that reads as a key as [REDACTED], and hashes the
    selection before that. The config's names with the same redacted form are
    tried until one matches the hash.
    """
    keys = ("environment", "prompt", "tests")
    if stored is None or not any(REDACTED in (stored[key] or "") for key in keys):
        return stored
    candidates = _selections_stored_as(load_config(config_path), stored)
    for tried, selection in enumerate(candidates):
        if tried == _MAX_SELECTIONS_TRIED:
            raise ValueError(
                f"cannot tell what the result ran of {config_path}: too many of "
                f"its names read as {REDACTED}; rename them so they do not read "
                "as keys, and run the check again"
            )
        if selection_fingerprint(selection) == digest:
            return selection
    raise ValueError(
        f"the result did not run {config_path}: no environment, prompt or test "
        "in it matches the recorded selection"
    )


def _selections_stored_as(
    config: dict[str, Any], stored: Mapping[str, Any]
) -> Iterator[dict[str, Any]]:
    """Each selection of the config's names that a result would store as `stored`."""
    builtins = [profile["name"] for profile in select_profiles("all")]
    for environment in _names_stored_as(
        stored["environment"], config.get("environments", {})
    ):
        overlaid = apply_environment(config, environment)
        prompts = [prompt["name"] for prompt in overlaid.get("prompts", [])]
        for prompt in _names_stored_as(stored["prompt"], prompts):
            for tests in _selectors_stored_as(stored["tests"], [*builtins, *prompts]):
                yield {
                    **stored,
                    "environment": environment,
                    "prompt": prompt,
                    "tests": tests,
                }


def _selectors_stored_as(
    stored: str | None, names: Sequence[str]
) -> Iterator[str | None]:
    """Each test selector a result would store as `stored`, built one at a time.

    A selector holds distinct names, so parts that read alike stand for that
    many different names.
    """
    if stored is None or REDACTED not in stored:
        yield stored
        return
    groups = [
        (list(dict.fromkeys(_names_stored_as(part, names))), count)
        for part, count in Counter(stored.split(",")).items()
    ]
    # A part with too few names would make the search try the others for nothing.
    if any(len(candidates) < count for candidates, count in groups):
        return

    def choose(index: int, chosen: tuple[str, ...]) -> Iterator[str]:
        if index == len(groups):
            yield canonical_test_selector(",".join(chosen))
            return
        candidates, count = groups[index]
        for picked in combinations(candidates, count):
            yield from choose(index + 1, (*chosen, *picked))

    yield from choose(0, ())


def _names_stored_as(stored: str | None, names: Iterable[str]) -> list[Any]:
    """The `names` a result would store as `stored`; itself when not redacted."""
    if stored is None or REDACTED not in stored:
        return [stored]
    return [name for name in names if redact_secrets(name) == stored]


def _run_origin(
    result: Mapping[str, Any], environ: Mapping[str, str]
) -> tuple[dict[str, str] | None, str | None]:
    """The run identity a record carries, or None and why the record is local.

    A record names a GitHub Actions run only when the result recorded that run
    as it ran and attest runs in the same run, so the identity of the job that
    attests can never stand in for the run that checked.
    """
    attesting = ci_identity(environ)
    recorded = result.get("ci")
    if attesting is None and recorded is None:
        return None, "no CI run identity"
    if attesting is None:
        return None, (
            "it was attested outside the GitHub Actions run that made the result"
        )
    if recorded is None:
        return None, (
            "the result records no GitHub Actions run identity: it ran outside "
            "GitHub Actions or with llm-preflight before 2.22.0"
        )
    if not valid_ci_identity(recorded):
        return None, "the result's GitHub Actions run identity is malformed"
    if any(recorded[key] != attesting[key] for key in _SAME_RUN):
        return None, "the result was made in another GitHub Actions run"
    return dict(recorded), None


def build_record(
    result: dict[str, Any],
    *,
    result_name: str,
    result_digest: str,
    config_name: str,
    config_digest: str,
    ci: Mapping[str, str] | None,
    today: date,
) -> dict[str, Any]:
    """Map a saved result onto the test-result predicate without changing its decision."""
    evidence, decision = _attestable(result)
    try:
        _refuse_unjudgeable(result)
        passed, warned, failed = _test_outcomes(result, decision["state"])
        routes = _routes(result)
        requests = _request_count(result)
    except (AttributeError, KeyError, TypeError) as exc:
        raise ValueError("result models are malformed; cannot attest it") from exc
    # The result's provenance seals what the run sent. Copy the selection hash
    # and the verdict into that seal here, so an annotation edit cannot make
    # a different selection or a rewritten pass verify.
    sealed = _seal_verdict(evidence, result, decision)
    predicate: dict[str, Any] = {
        "result": _RESULTS[decision["state"]],
        "configuration": [
            _descriptor(
                "contract",
                evidence["contract_sha256"],
                {"validatorVersion": evidence.get("validator_version")},
            ),
            _descriptor("routes", evidence["routes_sha256"], {"routes": routes}),
            _descriptor("pricing", evidence["pricing_sha256"]),
            _descriptor(
                "evidence",
                sealed["evidence_sha256"],
                _evidence_annotations(result, decision, sealed, requests, ci),
            ),
        ],
    }
    if ci:
        predicate["url"] = run_url(ci)
    predicate.update(passedTests=passed, warnedTests=warned, failedTests=failed)
    record = {
        "_type": STATEMENT_TYPE,
        "subject": [
            _subject(config_name, config_digest, "config"),
            _subject(result_name, result_digest, "result"),
        ],
        "predicateType": PREDICATE_TYPE,
        "predicate": predicate,
    }
    problems = integrity_problems(record, today)
    if problems:
        # Refuse rather than write a record that verify and gate would reject.
        raise ValueError(f"result cannot be attested: {'; '.join(problems)}")
    return record


def _attestable(result: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The result's provenance and decision, refusing a result without them."""
    evidence = result.get("provenance")
    if (
        result.get("schema_version") != 1
        or not isinstance(evidence, dict)
        or evidence.get("schema_version") != 1
    ):
        raise ValueError(
            "result has no schema-version-1 provenance; "
            "run the check with a current llm-preflight and attest that result"
        )
    problems = _provenance_problems(evidence)
    if problems:
        raise ValueError(f"result cannot be attested: {'; '.join(problems)}")
    decision = result.get("decision")
    if not isinstance(decision, dict) or not _is_state(decision.get("state")):
        raise ValueError(
            "result has no pass, inconclusive or fail decision; "
            "run the check with a current llm-preflight and attest that result"
        )
    return evidence, decision


def _evidence_annotations(
    result: Mapping[str, Any],
    decision: Mapping[str, Any],
    sealed: dict[str, Any],
    requests: int,
    ci: Mapping[str, str] | None,
) -> dict[str, Any]:
    return {
        "checkedAt": result.get("timestamp"),
        "runId": result.get("run_id"),
        # The safe next command names the local config path.
        "decision": {
            key: copy.deepcopy(value)
            for key, value in decision.items()
            if key != "safe_next_command"
        },
        "provenance": sealed,
        "requests": requests,
        "selection": _result_selection(result),
        "selectionSha256": result.get("selection_sha256"),
        "costUsd": result.get("total_estimated_cost_usd"),
        "costConfidence": result.get("cost_confidence"),
        "retirementSnapshot": snapshot_summary()["newest_as_of"],
        "claimsNotMade": list(CLAIMS_NOT_MADE),
        "origin": "github-actions" if ci else "local",
        "ci": dict(ci) if ci else None,
        "attestedBy": f"llm-preflight {__version__}",
    }


def _subject(name: str, digest: str, role: str) -> dict[str, Any]:
    return {
        "name": name,
        "digest": {"sha256": digest},
        "annotations": {"role": role},
    }


def load_record(path: Path) -> Any:
    """Parse a record file as untrusted JSON, refusing one larger than
    MAX_RECORD_BYTES or nested deeper than any record attest writes."""
    with path.open("rb") as handle:
        data = handle.read(MAX_RECORD_BYTES + 1)
    if len(data) > MAX_RECORD_BYTES:
        raise ValueError(f"the record is larger than {MAX_RECORD_BYTES:,} bytes")
    too_deep = f"the record is nested more than {_MAX_RECORD_DEPTH} levels deep"
    try:
        record = json.loads(data.decode("utf-8"))
    except RecursionError:
        raise ValueError(too_deep) from None
    if _too_deep(record):
        raise ValueError(too_deep)
    return record


def _too_deep(value: Any) -> bool:
    """Whether objects and arrays nest deeper than _MAX_RECORD_DEPTH, found
    without recursion."""
    stack = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, dict | list):
            if depth > _MAX_RECORD_DEPTH:
                return True
            children = item.values() if isinstance(item, dict) else item
            stack.extend((child, depth + 1) for child in children)
    return False


def integrity_problems(record: Any, today: date) -> list[str]:
    """Shape, predicate type and internal consistency; files are checked separately."""
    if not isinstance(record, dict):
        return ["the record is not a JSON object"]
    problems = []
    if record.get("_type") != STATEMENT_TYPE:
        problems.append("_type is not an in-toto Statement v1")
    if record.get("predicateType") != PREDICATE_TYPE:
        problems.append("predicateType is not the in-toto test-result v0.1 predicate")
    problems.extend(_subject_problems(record.get("subject")))
    predicate = record.get("predicate")
    if not isinstance(predicate, dict):
        return [*problems, "predicate is not an object"]
    return [*problems, *_predicate_problems(predicate, today)]


def _predicate_problems(predicate: Mapping[str, Any], today: date) -> list[str]:
    problems = []
    result = predicate.get("result")
    if result not in _RESULTS.values():
        problems.append("predicate.result is not PASSED, WARNED or FAILED")
    tests = {field: predicate.get(field, []) for field in _TEST_FIELDS}
    for field, names in tests.items():
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            problems.append(f"predicate.{field} is not a list of test names")
            tests[field] = []
    descriptors = configuration_descriptors(predicate.get("configuration"))
    missing = [name for name in _FINGERPRINTS if name not in descriptors]
    if missing:
        names = ", ".join(f"llm-preflight/{name}" for name in missing)
        return [*problems, f"predicate.configuration lacks {names}"]
    problems.extend(
        f"llm-preflight/{name} has no SHA-256 digest"
        for name in _FINGERPRINTS
        if not _is_sha256(_digest(descriptors[name]))
    )
    evidence = descriptors["evidence"].get("annotations")
    if not isinstance(evidence, dict):
        return [*problems, "llm-preflight/evidence has no annotations"]
    problems.extend(_route_problems(descriptors["routes"]))
    fingerprints = evidence.get("provenance")
    problems.extend(_fingerprint_problems(fingerprints, descriptors))
    if not _valid_selection(evidence.get("selection")):
        problems.append("llm-preflight/evidence carries a malformed selection")
    problems.extend(_checked_at_problems(evidence.get("checkedAt"), today))
    problems.extend(_verdict_problems(evidence, result))
    if result == "PASSED":
        problems.extend(_passed_problems(evidence, tests))
    problems.extend(_origin_problems(evidence, predicate))
    return problems


def _route_problems(descriptor: Any) -> list[str]:
    routes = _routes_annotation(descriptor)
    if routes is None:
        return ["llm-preflight/routes does not list provider and model"]
    problems = []
    if not all(
        _valid_route_name(route["provider"]) and _valid_route_name(route["model"])
        for route in routes
    ):
        problems.append("llm-preflight/routes carries a malformed provider or model")
    if not all(_valid_observed(route.get("observedModel")) for route in routes):
        problems.append("llm-preflight/routes carries a malformed observedModel")
    return problems


def _fingerprint_problems(
    fingerprints: Any, descriptors: Mapping[str, Mapping[str, Any]]
) -> list[str]:
    """The sealed provenance, and the descriptors that must repeat its digests."""
    if not isinstance(fingerprints, dict) or fingerprints.get("schema_version") != 1:
        return ["the evidence carries no schema-version-1 provenance"]
    return [
        *_provenance_problems(fingerprints),
        *(
            f"llm-preflight/{name} digest does not match provenance.{name}_sha256"
            for name in _FINGERPRINTS
            if _digest(descriptors[name]) != fingerprints.get(f"{name}_sha256")
        ),
    ]


def _checked_at_problems(value: Any, today: date) -> list[str]:
    checked = _timestamp(value)
    if checked is None:
        return ["checkedAt is not a timezone-qualified ISO-8601 timestamp"]
    if checked.date() > today:
        return [f"checkedAt is after today's date ({today.isoformat()})"]
    return []


def _verdict_problems(evidence: Mapping[str, Any], result: Any) -> list[str]:
    """The copied decision against the predicate result and the sealed verdict."""
    problems = []
    decision = evidence.get("decision")
    state = decision.get("state") if isinstance(decision, dict) else None
    if not _is_state(state):
        problems.append("the evidence carries no pass, inconclusive or fail decision")
    elif result in _RESULTS.values() and _RESULTS[state] != result:
        problems.append(f"{result} does not match the {state} decision")
    warnings = decision.get("blocking_warnings") if isinstance(decision, dict) else None
    # The gate counts them.
    if warnings is not None and not isinstance(warnings, list):
        problems.append("the decision's blocking_warnings is not a list")
    # Records attested before the verdict was sealed have no decision_state.
    # A checksum is not a signature: a writer who reseals the digest and the
    # descriptor can still substitute a verdict. This catches an edit that
    # leaves the seal behind.
    fingerprints = evidence.get("provenance")
    if isinstance(fingerprints, dict) and "decision_state" in fingerprints:
        problems.extend(
            _sealed_annotation_problems(evidence, fingerprints, decision, state)
        )
    return problems


def _passed_problems(
    evidence: Mapping[str, Any], tests: Mapping[str, list[str]]
) -> list[str]:
    """What a PASSED record must also show."""
    problems = []
    decision = evidence.get("decision")
    if evidence.get("costConfidence") != "complete":
        problems.append("a PASSED record needs complete cost confidence")
    if isinstance(decision, dict) and decision.get("blocking_warnings") != []:
        problems.append("a PASSED record cannot carry blocking warnings")
    if tests["failedTests"] or tests["warnedTests"]:
        problems.append("a PASSED record cannot list failed or warned tests")
    if not tests["passedTests"]:
        problems.append("a PASSED record must list the tests that passed")
    return problems


def verify_record(
    record: Any,
    record_path: Path,
    today: date,
    max_age_days: int = DEFAULT_MAX_AGE_DAYS,
    routes: Sequence[Mapping[str, Any]] | None = None,
    root: Path | None = None,
    check_subjects: bool = True,
) -> dict[str, Any]:
    """Report integrity and freshness separately; they are never merged.

    `routes` overrides the record's own route list for the retirement check;
    the gate passes the routes it resolved from the current config. `root`
    (default: the working directory) is where subject names are looked up;
    when given, a subject file that resolves outside it is not read. Without
    `check_subjects`, as in the gate, no file but the record is read: files in
    a pull request's tree must not decide which record counts.
    """
    problems = integrity_problems(record, today)
    subjects = _subject_checks(record, record_path, root) if check_subjects else []
    problems.extend(
        f"the result file {subject['name']} does not match its subject digest"
        for subject in subjects
        if subject["role"] == "result" and subject["state"] == "differs"
    )
    predicate = record.get("predicate") if isinstance(record, dict) else None
    predicate = predicate if isinstance(predicate, dict) else {}
    descriptors = configuration_descriptors(predicate.get("configuration"))
    evidence = _annotations(descriptors.get("evidence"))
    recorded = _routes_annotation(descriptors.get("routes")) or []
    if routes is None:
        routes = recorded
    origin = evidence.get("origin")
    ci = evidence.get("ci")
    url = predicate.get("url")
    report: dict[str, Any] = escaped(
        {
            "record": display_path(record_path),
            "result": predicate.get("result")
            if predicate.get("result") in _RESULTS.values()
            else None,
            "integrity": {
                "ok": not problems,
                "problems": problems,
                "subjects": subjects,
            },
            "routes": _checked_routes(recorded),
            "freshness": _freshness(
                _timestamp(evidence.get("checkedAt")), routes, today, max_age_days
            ),
            "retirement_snapshot": snapshot_summary()["newest_as_of"],
            "origin": origin if origin in ("github-actions", "local") else None,
            "repository": ci.get("repository") if isinstance(ci, dict) else None,
            "server_url": ci.get("serverUrl") if isinstance(ci, dict) else None,
            "url": url if isinstance(url, str) else None,
            "signature": SIGNATURE_NOTE,
        }
    )
    return report


def escaped(value: Any) -> Any:
    """`value` with every string valid Unicode text, for a report built from an
    untrusted record. A lone surrogate, from a JSON escape such as \\udcff or a
    file name that is not UTF-8, becomes its backslash escape, so every
    report encodes as strict UTF-8 JSON."""
    if isinstance(value, str):
        return value.encode("utf-8", "backslashreplace").decode("utf-8")
    if isinstance(value, dict):
        return {escaped(key): escaped(item) for key, item in value.items()}
    if isinstance(value, list):
        return [escaped(item) for item in value]
    return value


def current_fingerprints(
    config_path: Path,
    selection: Mapping[str, Any] | None = None,
    *,
    discovered: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """The fingerprints a run of this config records: its contract, routes and
    prompts, each with the request sent with it, and how many times it sends
    each prompt.

    It resolves the config and its test profiles exactly as a run under
    `selection` (`--env`, `--smoke`, `--migration-check`, `--prompt`,
    `--tests`; default: none) does before `provenance`, without loading
    credentials or contacting a provider.

    A config with catalogue discovery is refused, unless `discovered` gives
    the routes a run of it recorded. Its routes cannot be checked offline, so
    `routes_sha256` is then None.
    """
    selection = {**DEFAULT_SELECTION, **(selection or {})}
    config = load_prepared_config(config_path, selection["environment"])
    config["_source_config_path"] = str(config_path.resolve())
    unlisted = bool(config.get("discovery"))
    if unlisted and discovered is None:
        raise ValueError(
            "its routes come from provider catalogue discovery, which needs the "
            "network; list them under models so the offline gate can fingerprint them"
        )
    if selection["smoke"]:
        config = apply_smoke_mode(config)
    if selection["migrationCheck"]:
        config = apply_migration_check(config)
    if selection["prompt"]:
        config = select_custom_prompt(config, selection["prompt"])
    profiles = selected_profiles(
        config,
        "quick-migration-check" if selection["migrationCheck"] else selection["tests"],
    )
    listed = {**config, "discovery": []}
    models = resolve_pricing(resolve_models(listed))["models"]
    # The recorded routes decide only how a profile's request is built.
    sent_to = [*models, *discovered] if unlisted and discovered else models
    fingerprints = provenance(config, sent_to, "", profiles)
    return {
        "contract_sha256": fingerprints["contract_sha256"],
        "routes_sha256": None if unlisted else fingerprints["routes_sha256"],
        "prompts": fingerprints["prompts"],
        "repetitions": run_repetitions(config, profiles),
        "routes": [
            {
                "provider": model.get("provider", "openai_compatible"),
                "model": model["model"],
            }
            for model in models
        ],
    }


def gate(
    config_path: Path,
    record_paths: Sequence[Path],
    today: date,
    max_age_days: int = DEFAULT_MAX_AGE_DAYS,
    selection: Mapping[str, Any] | None = None,
    root: Path | None = None,
    repository: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Decide offline whether the current tree has a fresh passing record.

    Pass only on the newest CI record that ran the gate's `selection`
    (default: a default run), as many times per prompt as the config now asks,
    matches the current contract, routes and prompts under it, and is PASSED,
    consistent, fresh and not superseded. A record that ran another selection
    or fewer repetitions never counts. Only a record from the expected
    repository (`repository`, else GITHUB_REPOSITORY in `environ`; see
    `expected_repository`) counts; without one, or when the two disagree, the
    gate cannot decide, since another repository's record can carry the same
    fingerprints. A record is judged by its own consistency, never by files in
    the tree. One that cannot be read, or fails its integrity check, makes the
    gate unable to decide when it might be the newest. With `root`, as for the
    MCP workspace, a record that resolves outside it is never read.
    """
    environ = environ if environ is not None else {}
    expected = expected_repository(repository, environ)
    conflict = repository_conflict(repository, environ)
    if conflict:
        expected = None
    selection = {**DEFAULT_SELECTION, **(selection or {})}
    report = _empty_gate_report(config_path, selection, expected, max_age_days)
    current, unreadable_config = _gate_fingerprints(config_path, selection)
    if current is None:
        decision = _undecided_config(report, report["config"], unreadable_config)
    else:
        # A record must have sent each prompt as many times as the config asks now.
        required = {**selection, "repetitions": current["repetitions"]}
        report["selection"] = required
        report["contract_sha256"] = current["contract_sha256"]
        report["routes_sha256"] = current["routes_sha256"]
        if conflict:
            decision = _conflicting_repository(report, repository, conflict)
        elif expected is None:
            decision = _unnamed_repository(report, record_paths)
        else:
            asked = _Asked(
                report["config"],
                current,
                required,
                expected,
                record_paths,
                today,
                max_age_days,
            )
            decision = _judge(report, asked, root)
    safe: dict[str, Any] = escaped(decision)
    return safe


def _empty_gate_report(
    config_path: Path,
    selection: Mapping[str, Any],
    repository: Mapping[str, str] | None,
    max_age_days: int,
) -> dict[str, Any]:
    """The report's fields in their order, before anything is judged."""
    return {
        "config": display_path(config_path),
        "selection": {**selection, "repetitions": None},
        "repository": repository["repository"] if repository else None,
        "server_url": repository["serverUrl"] if repository else None,
        "contract_sha256": None,
        "routes_sha256": None,
        "max_age_days": max_age_days,
        "retirement_snapshot": snapshot_summary()["newest_as_of"],
        "signature": SIGNATURE_NOTE,
        "network_accessed": False,
        "records": [],
    }


@dataclass(frozen=True)
class _Asked:
    """What a gate asks of a record, once it can decide."""

    config: str
    current: Mapping[str, Any]
    required: Mapping[str, Any]
    repository: Mapping[str, str]
    record_paths: Sequence[Path]
    today: date
    max_age_days: int


def _gate_fingerprints(
    config_path: Path, selection: Mapping[str, Any]
) -> tuple[dict[str, Any] | None, object]:
    """The config's fingerprints, or None and why it cannot be fingerprinted."""
    try:
        return current_fingerprints(config_path, selection), None
    except (OSError, ValueError) as exc:
        return None, exc.strerror if isinstance(exc, OSError) and exc.strerror else exc
    except RecursionError:
        return None, "it is nested too deeply"
    except (AttributeError, KeyError, TypeError):
        return None, "it is not a benchmark configuration"


def _conflicting_repository(
    report: Mapping[str, Any], flag: str | None, environment: str
) -> dict[str, Any]:
    return {
        "decision": "undecided",
        "reason_code": "repository_unknown",
        "why": (
            "The gate cannot tell which repository this tree belongs to: "
            f"--repository names {flag}, but GITHUB_REPOSITORY is "
            f"{environment}."
        ),
        "next": [
            (
                "drop --repository in GitHub Actions, or give the repository "
                "GITHUB_REPOSITORY names"
            )
        ],
        **report,
    }


def _unnamed_repository(
    report: Mapping[str, Any], record_paths: Sequence[Path]
) -> dict[str, Any]:
    run = _run_arguments(report["config"], report["selection"])
    searched = " ".join(_quote(display_path(path)) for path in record_paths)
    return {
        "decision": "undecided",
        "reason_code": "repository_unknown",
        "why": (
            "The gate cannot tell which repository this tree belongs to: no "
            "--repository OWNER/NAME was given and GITHUB_REPOSITORY is not "
            "set. A record from another repository can carry the same "
            "fingerprints, so the gate never decides without it."
        ),
        "next": [
            (
                f"llm-preflight gate {run} --repository OWNER/NAME --records "
                f"{searched}   (the repository this tree belongs to)"
            )
        ],
        **report,
    }


def _judge(report: dict[str, Any], asked: _Asked, root: Path | None) -> dict[str, Any]:
    """Decide on the records, adding each one's verdict to the report."""
    entries = [
        _evaluate(path, asked) if error is None else _entry(path, "record_error", error)
        for path, error in _record_files(asked.record_paths, root)
    ]
    report["records"] = [
        {key: value for key, value in entry.items() if not key.startswith("_")}
        for entry in entries
    ]
    unreadable = next((e for e in entries if e["verdict"] == "record_error"), None)
    if unreadable is not None:
        return _unreadable_record(report, unreadable)
    candidates = [e for e in entries if e["verdict"] in _CANDIDATE_VERDICTS]
    if candidates:
        # On a tie the non-passing record wins: equal age cannot hide a failure.
        newest = max(candidates, key=lambda e: (e["_checked"], e["verdict"] != "pass"))
        # A broken record's date is unproven; without one it might be newest.
        broken = next(
            (
                e
                for e in entries
                if e["verdict"] == "inconsistent_record"
                and (e["_checked"] is None or e["_checked"] >= newest["_checked"])
            ),
            None,
        )
        if broken is not None:
            return _broken_record(report, broken, newest)
        code = "fresh_pass" if newest["verdict"] == "pass" else newest["verdict"]
    else:
        code, newest = "no_record", None
        for verdict in _BLOCKING_PRIORITY:
            matching = [e for e in entries if e["verdict"] == verdict]
            if matching:
                code = verdict
                newest = max(matching, key=lambda e: e["_checked"] or _EPOCH)
                break
    why, steps = _explain(code, newest, asked)
    return {
        "decision": "pass" if code == "fresh_pass" else "blocked",
        "reason_code": code,
        "why": why,
        "next": steps,
        **report,
    }


def _unreadable_record(
    report: Mapping[str, Any], unreadable: Mapping[str, Any]
) -> dict[str, Any]:
    step = (
        f"if {unreadable['path']} leads to a folder of records, give that "
        "folder to --records too; otherwise remove the link"
        if unreadable["reason"] == _UNFOLLOWED_LINK
        else f"allow the gate to enter {unreadable['path']}, or move it out of "
        "the folders given to --records"
        if unreadable["reason"] == _UNENTERED_FOLDER
        else f"check that {unreadable['path']} is a record written by "
        "llm-preflight attest, or leave it out of --records"
    )
    return {
        "decision": "undecided",
        "reason_code": "record_error",
        "why": (
            f"{unreadable['path']} cannot be checked: {unreadable['reason']}. "
            "The gate cannot decide without every record it was given."
        ),
        "next": [step],
        **report,
    }


def _broken_record(
    report: Mapping[str, Any],
    broken: Mapping[str, Any],
    newest: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "decision": "undecided",
        "reason_code": "record_error",
        "why": (
            f"{broken['path']} fails its integrity check "
            f"({broken['reason']}) and might be newer than "
            f"{_described(newest)}. The gate cannot decide while a "
            "record it cannot judge might be the newest."
        ),
        "next": [
            (
                f"llm-preflight verify {_quote(broken['path'])}   "
                "(free: every integrity problem)"
            ),
            (
                "discard the broken record or download it again intact, "
                "then rerun the gate"
            ),
        ],
        **report,
    }


def _undecided_config(
    report: dict[str, Any], config: str, reason: object
) -> dict[str, Any]:
    return {
        "decision": "undecided",
        "reason_code": "config_error",
        "why": redact_secrets(f"The gate cannot fingerprint {config}: {reason}."),
        "next": [
            f"llm-preflight {_quote(config)} --doctor   (free: config and model resolution)",
            "fix the config or the gate's selection, then rerun the gate",
        ],
        **report,
    }


def _evaluate(path: Path, asked: _Asked) -> dict[str, Any]:
    try:
        tracked = _tracked_by_git(path)
    except (OSError, ValueError) as exc:
        return _entry(
            path, "record_error", f"Git cannot tell whether it is tracked ({exc})"
        )
    if tracked:
        return _entry(path, "committed_record", "tracked by Git")
    try:
        record = load_record(path)
    except (OSError, ValueError) as exc:
        return _entry(path, "record_error", _read_error(exc))
    report = verify_record(
        record,
        path,
        asked.today,
        asked.max_age_days,
        asked.current["routes"],
        check_subjects=False,
    )
    if not report["integrity"]["ok"]:
        entry = _entry(path, "inconsistent_record", report["integrity"]["problems"][0])
        # Unproven, but the only hint of whether it might be the newest.
        entry["_checked"] = _timestamp(report["freshness"]["checked_at"])
        return entry
    entry = _read_entry(path, record, report, asked.current)
    blocker = _first_blocker(entry, report, asked)
    if blocker is not None:
        entry["verdict"], entry["reason"] = blocker
    return entry


def _read_entry(
    path: Path,
    record: Mapping[str, Any],
    report: Mapping[str, Any],
    current: Mapping[str, Any],
) -> dict[str, Any]:
    """What a consistent record says, as a passing entry until a rule blocks it."""
    descriptors = configuration_descriptors(record["predicate"]["configuration"])
    evidence = descriptors["evidence"]["annotations"]
    freshness = report["freshness"]
    entry = _entry(path, "pass", "fresh, passing CI record for this contract")
    entry.update(
        result=report["result"],
        origin=report["origin"],
        run_id=(evidence.get("ci") or {}).get("runId"),
        repository=(evidence.get("ci") or {}).get("repository"),
        server_url=(evidence.get("ci") or {}).get("serverUrl"),
        checked_at=freshness["checked_at"],
        age_days=freshness["age_days"],
        valid_until=freshness["valid_until"],
        tests={
            field.removesuffix("Tests"): len(record["predicate"].get(field, []))
            for field in _TEST_FIELDS
        },
        blocking_warnings=len(evidence["decision"].get("blocking_warnings") or []),
        retired_routes=freshness["retired_routes"],
        routes=report["routes"],
        selection=evidence.get("selection"),
        selection_sha256=evidence.get("selectionSha256"),
        contract_sha256=_digest(descriptors["contract"]),
        routes_sha256=_digest(descriptors["routes"]),
        _checked=_timestamp(evidence["checkedAt"]),
        _prompt_change=_prompt_change(
            evidence["provenance"]["prompts"], current["prompts"]
        ),
    )
    return entry


def _first_blocker(
    entry: Mapping[str, Any], report: Mapping[str, Any], asked: _Asked
) -> tuple[str, str] | None:
    """The verdict and reason of the first rule that keeps a record from passing."""
    for verdict, reason, applies in (
        (
            "foreign_record",
            f"from {entry['repository']} on {entry['server_url']}",
            report["origin"] == "github-actions"
            and not _same_repository(entry, asked.repository),
        ),
        (
            "selection_changed",
            "does not record its selection"
            if entry["selection"] is None
            else "does not record its raw selection"
            if not _is_sha256(entry.get("selection_sha256"))
            else "ran a different selection",
            # Compare a digest of the selection as chosen. The stored names are
            # redacted, so two prompts called sk-alpha and sk-beta would match
            # as text.
            entry["selection"] is None
            or not _is_sha256(entry.get("selection_sha256"))
            or entry["selection_sha256"] != selection_fingerprint(asked.required),
        ),
        (
            "contract_changed",
            "checked a different contract",
            entry["contract_sha256"] != asked.current["contract_sha256"],
        ),
        (
            "routes_changed",
            "checked different routes",
            entry["routes_sha256"] != asked.current["routes_sha256"],
        ),
        (
            "prompt_changed",
            _prompt_reason(entry["_prompt_change"]),
            entry["_prompt_change"] is not None,
        ),
        ("local_record", "no CI run identity", report["origin"] != "github-actions"),
        ("failed_record", "the run failed", report["result"] == "FAILED"),
        (
            "inconclusive_record",
            "the run was inconclusive",
            report["result"] == "WARNED",
        ),
        (
            "superseded",
            "a checked route has since retired",
            report["freshness"]["state"] == "superseded",
        ),
        (
            "stale",
            f"older than {asked.max_age_days} days",
            report["freshness"]["state"] == "stale",
        ),
    ):
        if applies:
            return verdict, reason
    return None


def _entry(path: Path, verdict: str, reason: str) -> dict[str, Any]:
    """One record's verdict; fields the gate could not read stay null."""
    return {
        "path": display_path(path),
        "verdict": verdict,
        "reason": redact_secrets(reason),
        "result": None,
        "origin": None,
        "run_id": None,
        "repository": None,
        "server_url": None,
        "checked_at": None,
        "age_days": None,
        "valid_until": None,
        "tests": None,
        "blocking_warnings": None,
        "retired_routes": [],
        "routes": [],
        "selection": None,
        "selection_sha256": None,
        "contract_sha256": None,
        "routes_sha256": None,
        "_checked": None,
        "_prompt_change": None,
    }


def _prompt_change(
    recorded: Sequence[Mapping[str, Any]], current: Sequence[Mapping[str, Any]]
) -> tuple[str, str | None] | None:
    """How the prompts sent now differ from those a record checked, or None.

    The kind is `unrecorded`, `text`, `request`, `both`, `added` or `removed`,
    with the prompt it names. Order is not compared: a test selector is
    canonical in a record, so custom tests may run in another order.
    """
    if not all("request_sha256" in entry for entry in recorded):
        return ("unrecorded", None)

    def key(entry: Mapping[str, Any]) -> tuple[str, str, str]:
        return (entry["name"], entry["sha256"], entry["request_sha256"])

    unchecked = Counter(map(key, current)) - Counter(map(key, recorded))
    gone = Counter(map(key, recorded)) - Counter(map(key, current))
    for name, text, request in (key(entry) for entry in current):
        if (name, text, request) not in unchecked:
            continue
        before = next((item for item in gone if item[0] == name), None)
        if before is None:
            return ("added", name)
        if before[1] != text and before[2] != request:
            return ("both", name)
        return ("text" if before[1] != text else "request", name)
    return ("removed", next(iter(gone))[0]) if gone else None


def _prompt_reason(change: tuple[str, str | None] | None) -> str:
    kind, name = change or ("", None)
    return {
        "unrecorded": "does not record the request options of its prompts",
        "text": f"the text of prompt {name} changed",
        "request": f"the request options of prompt {name} changed",
        "both": f"the text and the request options of prompt {name} changed",
        "added": f"did not check prompt {name}",
        "removed": f"checked prompt {name}, which is no longer sent",
    }.get(kind, "")


def _explain(
    code: str, newest: dict[str, Any] | None, asked: _Asked
) -> tuple[str, list[str]]:
    """The why and the numbered next steps for a gate decision."""
    if code == "no_record" or newest is None:
        searched = ", ".join(display_path(path) for path in asked.record_paths)
        return f"No preflight record was found in {searched}.", _fresh_check(asked)
    return _EXPLAINERS.get(code, _explain_local_record)(newest, asked)


def _run_arguments(config: str, required: Mapping[str, Any]) -> str:
    return " ".join([_quote(config), *selection_flags(required)])


def _fresh_check(asked: _Asked) -> list[str]:
    run = _run_arguments(asked.config, asked.required)
    return [
        f"llm-preflight {run} --dry-run   (free: plan and cost)",
        "approve the plan, then run the bounded check",
        _ATTEST_NEXT,
    ]


def _latest(newest: Mapping[str, Any]) -> str:
    return f"The latest record for this contract ({_described(newest)})"


def _rerun_gate(asked: _Asked) -> str:
    run = _run_arguments(asked.config, asked.required)
    return f"llm-preflight gate {run} --records DIR"


def _explain_fresh_pass(newest: dict[str, Any], asked: _Asked) -> tuple[str, list[str]]:
    return (
        (
            f"Run {newest['run_id']} on {newest['repository']} passed this "
            f"contract, its prompts and its routes on {newest['checked_at'][:10]} "
            f"({_age(newest['age_days'])}); it stays fresh until "
            f"{newest['valid_until']}. "
            + "".join(
                f"{reporting.describe_route(route)}. " for route in newest["routes"]
            )
            + f"The signature is {SIGNATURE_NOTE}."
        ),
        [],
    )


def _explain_foreign_record(
    newest: dict[str, Any], asked: _Asked
) -> tuple[str, list[str]]:
    return (
        (
            f"The latest record ({_described(newest)}) comes from "
            f"{newest['repository']} on {newest['server_url']}, not "
            f"{asked.repository['repository']} on {asked.repository['serverUrl']}. "
            "A record from another repository proves nothing about this one."
        ),
        [
            "run the bounded check in this repository's CI",
            _ATTEST_NEXT,
            f"download that run's record, then rerun: {_rerun_gate(asked)}",
        ],
    )


def _explain_selection_changed(
    newest: dict[str, Any], asked: _Asked
) -> tuple[str, list[str]]:
    requires = describe_selection(asked.required)
    fresh_check = _fresh_check(asked)
    if newest["selection"] is None:
        return (
            (
                f"{_latest(newest)} does not record which selection it ran (it was "
                "attested from a result written before 2.22.0), so it cannot "
                f"show that it ran what this gate requires: {requires}."
            ),
            fresh_check,
        )
    ran = describe_selection(newest["selection"])
    if not _is_sha256(newest.get("selection_sha256")):
        # The gate compares the hash of the raw selection, not the redacted names.
        return (
            (
                f"{_latest(newest)} recorded {ran}, but does not carry the hash of its "
                "raw selection, so it cannot show that it ran what this gate "
                f"requires: {requires}. Re-run and attest with llm-preflight "
                "2.22.0 or later."
            ),
            fresh_check,
        )
    if ran != requires:
        return (
            (
                f"The latest record ({_described(newest)}) ran "
                f"{_with_depth(newest['selection'])}; "
                f"this gate requires {_with_depth(asked.required)}."
            ),
            [
                *fresh_check,
                f"if CI runs {ran} on purpose, give the gate the same selection",
            ],
        )
    if newest["selection"].get("repetitions") != asked.required.get("repetitions"):
        # Same flags, so the config now sends each prompt more or fewer times.
        return (
            (
                f"The latest record ({_described(newest)}) ran {ran} with "
                f"{_counted(newest['selection']['repetitions'], 'repetition')} "
                f"per prompt; {asked.config} now asks for "
                f"{asked.required['repetitions']} under the same selection."
            ),
            fresh_check,
        )
    return (
        (
            f"The latest record ({_described(newest)}) recorded {ran}, but that "
            "is not the selection this gate requires."
        ),
        fresh_check,
    )


def _explain_contract_changed(
    newest: dict[str, Any], asked: _Asked
) -> tuple[str, list[str]]:
    return (
        (
            f"{asked.config} changed (contract {_short(newest['contract_sha256'])} → "
            f"{_short(asked.current['contract_sha256'])}). The latest record "
            f"({_described(newest)}) checked a different contract."
        ),
        _fresh_check(asked),
    )


def _explain_routes_changed(
    newest: dict[str, Any], asked: _Asked
) -> tuple[str, list[str]]:
    return (
        (
            f"The routes in {asked.config} changed (routes "
            f"{_short(newest['routes_sha256'])} → "
            f"{_short(asked.current['routes_sha256'])}). The latest record "
            f"({_described(newest)}) checked different routes."
        ),
        _fresh_check(asked),
    )


def _explain_prompt_changed(
    newest: dict[str, Any], asked: _Asked
) -> tuple[str, list[str]]:
    kind, name = newest["_prompt_change"]
    prompt = f"prompt {name}"
    described = _described(newest)
    whys = {
        "unrecorded": (
            f"{_latest(newest)} does not record the request options its prompts were "
            "sent with (it was attested from a result written before "
            "2.22.0), so it cannot show that it checked the current prompts."
        ),
        "text": f"The text of {prompt} changed since the latest record "
        f"({described}) checked it.",
        "request": (
            f"The request options of {prompt} changed since the latest record "
            f"({described}) checked it: its system prompt, temperature, token "
            "limit, presets, provider options or images."
        ),
        "both": f"The text and the request options of {prompt} changed since "
        f"the latest record ({described}) checked it.",
        "added": f"{asked.config} now sends {prompt}, which the latest record "
        f"({described}) did not check.",
        "removed": f"The latest record ({described}) checked {prompt}, which "
        "is no longer sent.",
    }
    return whys[kind], _fresh_check(asked)


def _explain_stale(newest: dict[str, Any], asked: _Asked) -> tuple[str, list[str]]:
    return (
        (
            f"{_latest(newest)} is older than the {asked.max_age_days} days allowed; "
            f"it was fresh until {newest['valid_until']}."
        ),
        _fresh_check(asked),
    )


def _explain_superseded(newest: dict[str, Any], asked: _Asked) -> tuple[str, list[str]]:
    retired = ", ".join(
        f"{route['provider']}:{route['model']} "
        + (
            f"(retired on {route['retirement_date']})"
            if route["retirement_date"]
            else "(listed as retired)"
        )
        for route in newest["retired_routes"]
    )
    run = _run_arguments(asked.config, asked.required)
    return (
        (
            f"{_latest(newest)} checked {retired}, per this verifier's retirement "
            f"snapshot of {snapshot_summary()['newest_as_of']}."
        ),
        [
            (
                f"llm-preflight {run} --dry-run   "
                "(free: retirement verdict, replacement and cost)"
            ),
            (
                "move each retired route to a current model, approve the "
                "plan, then run the bounded check"
            ),
            _ATTEST_NEXT,
        ],
    )


def _explain_failed_record(
    newest: dict[str, Any], asked: _Asked
) -> tuple[str, list[str]]:
    tests = newest["tests"]
    return (
        (
            f"{_latest(newest)} is FAILED: {tests['failed']} of {sum(tests.values())} "
            "tests failed."
        ),
        [
            f"llm-preflight verify {_quote(newest['path'])}   (free: the failed tests)",
            (
                "fix the contract or the route, approve a fresh plan, then run "
                "the bounded check"
            ),
            _ATTEST_NEXT,
        ],
    )


def _explain_inconclusive_record(
    newest: dict[str, Any], asked: _Asked
) -> tuple[str, list[str]]:
    warnings = _counted(newest["blocking_warnings"], "blocking warning")
    return (
        (
            f"{_latest(newest)} is WARNED: the run was inconclusive with {warnings}, "
            "and an inconclusive run never passes the gate."
        ),
        [
            (
                f"llm-preflight verify {_quote(newest['path'])}   "
                "(free: the blocking warnings)"
            ),
            (
                "resolve each blocking warning, approve a fresh plan, then run "
                "the bounded check"
            ),
            _ATTEST_NEXT,
        ],
    )


def _explain_inconsistent_record(
    newest: dict[str, Any], asked: _Asked
) -> tuple[str, list[str]]:
    record = newest["path"]
    return (
        f"{record} fails its integrity check: {newest['reason']}.",
        [
            (
                f"llm-preflight verify {_quote(record)}   "
                "(free: every integrity problem)"
            ),
            (
                "discard the record; attest the saved result again or run a "
                "fresh bounded check"
            ),
            _ATTEST_NEXT,
        ],
    )


def _explain_committed_record(
    newest: dict[str, Any], asked: _Asked
) -> tuple[str, list[str]]:
    record = newest["path"]
    return (
        (
            f"{record} is tracked by Git. A committed record can be "
            "hand-typed, so the gate never accepts one."
        ),
        [
            f"git rm --cached {_quote(record)}",
            f"keep records out of Git: add *{RECORD_SUFFIX} to .gitignore",
            "let CI attest each run and upload the record as an artifact",
        ],
    )


def _explain_local_record(
    newest: dict[str, Any], asked: _Asked
) -> tuple[str, list[str]]:
    return (
        f"{_latest(newest)} has no CI run identity. A local record never passes the gate.",
        [
            "run the bounded check in CI",
            _ATTEST_NEXT,
            f"download the record, then rerun: {_rerun_gate(asked)}",
        ],
    )


_EXPLAINERS = {
    "fresh_pass": _explain_fresh_pass,
    "foreign_record": _explain_foreign_record,
    "selection_changed": _explain_selection_changed,
    "contract_changed": _explain_contract_changed,
    "routes_changed": _explain_routes_changed,
    "prompt_changed": _explain_prompt_changed,
    "stale": _explain_stale,
    "superseded": _explain_superseded,
    "failed_record": _explain_failed_record,
    "inconclusive_record": _explain_inconclusive_record,
    "inconsistent_record": _explain_inconsistent_record,
    "committed_record": _explain_committed_record,
}


def describe_selection(selection: Mapping[str, Any]) -> str:
    return " ".join(selection_flags(selection)) or "a default run"


def _with_depth(selection: Mapping[str, Any]) -> str:
    """The selection and how many times it sends each prompt."""
    repetitions = _counted(selection["repetitions"], "repetition")
    return f"{describe_selection(selection)} ({repetitions} per prompt)"


def _described(entry: Mapping[str, Any]) -> str:
    run = f"run {entry['run_id']}" if entry.get("run_id") else "a local run"
    if entry.get("age_days") is None:
        return run
    return f"{run}, {_age(entry['age_days'])}"


def _age(days: int) -> str:
    if days == 0:
        return "checked today"
    return f"{_counted(days, 'day')} old"


def _counted(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def _short(digest: str | None) -> str:
    return f"{(digest or '?')[:8]}…"


def _quote(text: str) -> str:
    return shlex.quote(text)


def _record_files(
    paths: Sequence[Path], root: Path | None = None
) -> list[tuple[Path, str | None]]:
    """Each record file once; a directory contributes its *.preflight.json files.

    With `root`, a file that resolves outside it, through a symbolic link, is
    reported instead of read. A linked folder is never followed: it is reported
    too, unless it leads into a folder that is searched anyway.
    """
    searched = [Path(os.path.realpath(path)) for path in paths if os.path.isdir(path)]
    found: list[tuple[Path, str | None]] = []
    seen: set[Path] = set()
    for path in paths:
        # os.path tests, unlike Path's, never raise for a path that is off limits.
        if os.path.isdir(path):
            unlisted: list[OSError] = []
            files = []
            for folder, folders, names in os.walk(path, onerror=unlisted.append):
                files += [Path(folder, n) for n in names if n.endswith(RECORD_SUFFIX)]
                others = [
                    *folders,
                    *(n for n in names if not n.endswith(RECORD_SUFFIX)),
                ]
                links, refused = _links_among(folder, others)
                found += [
                    (link, _UNFOLLOWED_LINK)
                    for link in sorted(Path(folder, n) for n in links)
                    if _leads_elsewhere(link, searched)
                ]
                if refused:
                    found.append((Path(folder), _UNENTERED_FOLDER))
            files.sort()
            found += [
                (Path(exc.filename), f"{_UNLISTED_FOLDER} ({exc.strerror})")
                for exc in unlisted
            ]
        elif os.path.isfile(path):
            files = [path]
        else:
            found.append((path, "it does not exist or is not a file"))
            continue
        for item in files:
            if not os.path.isfile(item):
                found.append((item, "it is a broken link or cannot be read"))
                continue
            resolved = item.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            if root is not None and not _within(resolved, root):
                found.append((item, "it resolves outside the MCP workspace"))
            else:
                found.append((item, None))
    return _named_once(found)


def _named_once(
    found: Sequence[tuple[Path, str | None]],
) -> list[tuple[Path, str | None]]:
    """Each problem once: folders given to --records can overlap."""
    named: dict[tuple[str, str | None], tuple[Path, str | None]] = {}
    for path, error in found:
        # A folder is the same however it is spelled; a link is named where it is.
        if error and error.startswith((_UNENTERED_FOLDER, _UNLISTED_FOLDER)):
            place = os.path.realpath(path)
        else:
            place = os.path.join(os.path.realpath(path.parent), path.name)
        named.setdefault((place, error), (path, error))
    return list(named.values())


def _links_among(folder: str, names: Sequence[str]) -> tuple[list[str], bool]:
    """The listed names that are links, and whether the system refused to describe one.

    Asked once per name, on plain strings: a records folder can hold many files.
    """
    links: list[str] = []
    refused = False
    prefix = os.path.join(folder, "")
    for name in names:
        mode = _entry_mode(prefix + name)
        if mode is None:
            refused = True
        elif stat.S_ISLNK(mode):
            links.append(name)
    return links, refused


def _entry_mode(path: str) -> int | None:
    """The entry's own mode; None when refused, 0 when it cannot be told."""
    try:
        return os.lstat(path).st_mode
    except PermissionError:
        return None
    except OSError:
        return 0


def _leads_elsewhere(path: Path, searched: Sequence[Path]) -> bool:
    """Whether path is a link, not to a file, that ends outside every searched folder."""
    if not os.path.islink(path) or os.path.isfile(path):
        return False
    target = Path(os.path.realpath(path))
    return not any(_within(target, top) for top in searched)


def _within(path: Path, root: Path) -> bool:
    root = root.resolve()
    return path == root or root in path.parents


def _tracked_by_git(path: Path) -> bool:
    """Whether Git tracks the record, following a symbolic link to its target.

    A path outside every work tree is untracked. Inside one, a Git failure is
    raised: the gate cannot tell a committed record from a fresh artifact.
    """
    resolved = path.resolve()
    if not any((parent / ".git").exists() for parent in resolved.parents):
        return False
    try:
        listed = run_git(
            resolved.parent, "ls-files", "-z", "--", f":(literal){resolved.name}"
        )
    except FileNotFoundError as exc:
        raise OSError("git is not installed") from exc
    except subprocess.CalledProcessError as exc:
        raise OSError(f"git exited with status {exc.returncode}") from exc
    return bool(listed.stdout.strip("\0"))


def _freshness(
    checked: datetime | None,
    routes: Sequence[Mapping[str, Any]],
    today: date,
    max_age_days: int,
) -> dict[str, Any]:
    retired = []
    for route in routes:
        verdict = retirement_verdict(route.get("provider"), str(route["model"]), today)
        if verdict["status"] == "retired":
            retired.append(
                {
                    "provider": route.get("provider"),
                    "model": route["model"],
                    "retirement_date": verdict.get("retirement_date"),
                }
            )
    if checked is None or checked.date() > today:
        return {
            "state": "unknown",
            "checked_at": None,
            "age_days": None,
            "max_age_days": max_age_days,
            "valid_until": None,
            "retired_routes": retired,
        }
    age_days = (today - checked.date()).days
    state = "superseded" if retired else "stale" if age_days > max_age_days else "fresh"
    return {
        "state": state,
        "checked_at": checked.isoformat(),
        "age_days": age_days,
        "max_age_days": max_age_days,
        "valid_until": (checked.date() + timedelta(days=max_age_days)).isoformat(),
        "retired_routes": retired,
    }


def _subject_checks(
    record: Any, record_path: Path, root: Path | None = None
) -> list[dict[str, Any]]:
    """Compare each subject digest with its file, under root or beside the record.

    Without `root`, names are relative to the working directory. With it, a
    file that resolves outside `root` counts as absent and is never read.
    """
    subjects = record.get("subject") if isinstance(record, dict) else None
    if not isinstance(subjects, list) or _subject_problems(subjects):
        return []
    checks = []
    for subject in subjects:
        name = subject["name"]
        candidates = [
            (root or Path()) / name,
            record_path.parent / Path(name).name,
        ]
        found = next(
            (
                path
                for path in candidates
                if path.is_file() and (root is None or _within(path.resolve(), root))
            ),
            None,
        )
        if found is None:
            state = "absent"
        else:
            matches = file_sha256(found) == subject["digest"]["sha256"]
            state = "matches" if matches else "differs"
        checks.append(
            {"name": name, "role": subject["annotations"]["role"], "state": state}
        )
    return checks


def _subject_problems(subjects: Any) -> list[str]:
    if not isinstance(subjects, list) or not subjects:
        return ["subject is not a non-empty list"]
    roles = []
    for subject in subjects:
        if (
            not isinstance(subject, dict)
            or not isinstance(subject.get("name"), str)
            or not _is_sha256(_digest(subject))
            or not isinstance(subject.get("annotations"), dict)
        ):
            return ["each subject needs a name, a SHA-256 digest and a role"]
        name = Path(subject["name"])
        if (
            not subject["name"]
            or not subject["name"].isprintable()
            or name.is_absolute()
            or ".." in name.parts
        ):
            return ["a subject name must be a relative path inside the project"]
        roles.append(subject["annotations"].get("role"))
    # Only text sorts: a record may hold any JSON value as a role.
    if not all(isinstance(role, str) for role in roles) or sorted(roles) != [
        "config",
        "result",
    ]:
        return ["subject must name exactly one config and one result"]
    return []


def _origin_problems(
    evidence: Mapping[str, Any], predicate: Mapping[str, Any]
) -> list[str]:
    origin = evidence.get("origin")
    ci = evidence.get("ci")
    if origin == "local":
        if ci is not None or "url" in predicate:
            return ["a local record cannot carry a CI identity or run URL"]
        return []
    if origin != "github-actions":
        return ["origin is neither github-actions nor local"]
    if not valid_ci_identity(ci):
        return ["the GitHub Actions identity is incomplete or malformed"]
    if predicate.get("url") != run_url(ci):
        return ["predicate.url does not match the GitHub Actions identity"]
    return []


def _result_selection(result: Mapping[str, Any]) -> Any:
    """The result's run selection in record form; None when it records none.

    A malformed value is copied as found, so the integrity check refuses it.
    """
    selection = result.get("selection")
    if not isinstance(selection, dict):
        return selection
    return {
        "prompt": selection.get("prompt"),
        "tests": selection.get("tests"),
        "environment": selection.get("environment"),
        "migrationCheck": selection.get("migration_check"),
        "smoke": selection.get("smoke"),
        "repetitions": selection.get("repetitions"),
    }


def _valid_selection(value: Any) -> bool:
    """None, or the selection flags a run can combine and how many times it
    sent each prompt.

    As on the command line, `--migration-check` excludes `--prompt` and
    `--tests`, and `--prompt` excludes `--tests`; `--smoke` sends each prompt
    once.
    """
    if value is None:
        return True
    if not isinstance(value, dict) or set(value) != _SELECTION_KEYS:
        return False
    repetitions = value["repetitions"]
    if not (
        isinstance(value["migrationCheck"], bool)
        and isinstance(value["smoke"], bool)
        and isinstance(repetitions, int)
        and not isinstance(repetitions, bool)
        and 1 <= repetitions <= _MAX_REPETITIONS
        and (repetitions == 1 or not value["smoke"])
    ):
        return False
    if not all(
        name is None
        or (
            isinstance(name, str)
            and 0 < len(name) <= _MAX_SELECTION_LENGTH
            and name.isprintable()
        )
        for name in (value["prompt"], value["tests"], value["environment"])
    ):
        return False
    exclusive = (value["migrationCheck"], value["prompt"], value["tests"])
    return sum(bool(item) for item in exclusive) <= 1


def _is_state(value: Any) -> TypeGuard[str]:
    """A decision state; a record or result may hold any JSON value there."""
    return isinstance(value, str) and value in _RESULTS


def _valid_route_name(value: str) -> bool:
    return 0 < len(value) <= _MAX_ROUTE_NAME_LENGTH and value.isprintable()


def _valid_observed(value: Any) -> bool:
    """Absent, one reported model, or two or more distinct ones, as attest writes."""
    if value is None:
        return True
    if isinstance(value, list):
        return (
            len(value) >= 2
            and len(set(map(str, value))) == len(value)
            and all(reported_model(item) is not None for item in value)
        )
    return reported_model(value) is not None


def _same_repository(entry: Mapping[str, Any], expected: Mapping[str, str]) -> bool:
    """GitHub owner and repository names, like host names, ignore case."""
    return (
        str(entry["repository"]).casefold() == expected["repository"].casefold()
        and str(entry["server_url"]).rstrip("/").casefold()
        == expected["serverUrl"].rstrip("/").casefold()
    )


def _seal_verdict(
    evidence: Mapping[str, Any], result: Mapping[str, Any], decision: Mapping[str, Any]
) -> dict[str, Any]:
    """Provenance plus the selection hash and verdict, resealed.

    The result file keeps the run's provenance. The record's copy also binds
    the hash and the verdict the gate reads, so changing either annotation
    without this seal fails integrity.
    """
    sealed = copy.deepcopy(dict(evidence))
    sealed.pop("evidence_sha256", None)
    sealed["selection_sha256"] = result.get("selection_sha256")
    sealed["decision_state"] = decision.get("state")
    sealed["blocking_warnings"] = copy.deepcopy(decision.get("blocking_warnings"))
    sealed["cost_confidence"] = result.get("cost_confidence")
    sealed["evidence_sha256"] = value_fingerprint(sealed)
    return sealed


def _sealed_annotation_problems(
    evidence: Mapping[str, Any],
    fingerprints: Mapping[str, Any],
    decision: Any,
    state: Any,
) -> list[str]:
    """Annotation fields that disagree with the sealed provenance."""
    problems = []
    if evidence.get("selectionSha256") != fingerprints.get("selection_sha256"):
        problems.append("selectionSha256 does not match the sealed selection")
    if state != fingerprints.get("decision_state"):
        problems.append("the decision does not match the sealed decision")
    warnings = decision.get("blocking_warnings") if isinstance(decision, dict) else None
    if warnings != fingerprints.get("blocking_warnings"):
        problems.append("blocking warnings do not match the sealed decision")
    if evidence.get("costConfidence") != fingerprints.get("cost_confidence"):
        problems.append("cost confidence does not match the sealed cost confidence")
    return problems


def _provenance_problems(evidence: Mapping[str, Any]) -> list[str]:
    problems = [
        f"provenance.{name}_sha256 is not a SHA-256 digest"
        for name in _FINGERPRINTS
        if not _is_sha256(evidence.get(f"{name}_sha256"))
    ]
    if problems:
        return problems
    if not _valid_prompts(evidence.get("prompts")):
        return ["provenance.prompts is not a list of prompt fingerprints"]
    # contracts.provenance hashes every other field into evidence_sha256.
    unsealed = {
        key: value for key, value in evidence.items() if key != "evidence_sha256"
    }
    if value_fingerprint(unsealed) != evidence["evidence_sha256"]:
        return ["provenance does not match its evidence_sha256"]
    return []


def _valid_prompts(value: Any) -> bool:
    """Each prompt a run sent: its name, text digest and length, and the digest
    of its request options, which results written before 2.22.0 lack."""
    return isinstance(value, list) and all(
        isinstance(entry, dict)
        and isinstance(entry.get("name"), str)
        and _is_sha256(entry.get("sha256"))
        and ("request_sha256" not in entry or _is_sha256(entry["request_sha256"]))
        for entry in value
    )


def _refuse_unjudgeable(result: Mapping[str, Any]) -> None:
    """Refuse what the failure rule reads past but cannot vouch for in a record."""
    for model in result.get("models", []):
        if decisions.has_null_rate(model):
            raise ValueError("saved result valid_output_rate must be between 0 and 1")
        if model.get("samples", []) is None:
            raise ValueError("result models are malformed; cannot attest it")


def _test_outcomes(
    result: Mapping[str, Any], state: str
) -> tuple[list[str], list[str], list[str]]:
    """One test per model and profile, or per model and prompt without profiles.

    An inconclusive decision degrades every test that did not fail: it passed
    on evidence the decision does not accept.
    """
    passed: list[str] = []
    warned: list[str] = []
    failed: list[str] = []
    prompt = result.get("prompt_name") or "config-prompt"
    for model in result.get("models", []):
        label = f"{model.get('provider', 'openai_compatible')}:{model['model']}"
        profiles = model.get("profiles") or []
        units = (
            [(f"{label}/{p['name']}", {"profiles": [p]}, p) for p in profiles]
            if profiles
            else [(f"{label}/{prompt}", model, model)]
        )
        for name, unit, part in units:
            if result.get("cancelled") and not part.get("summary", {}).get("requests"):
                warned.append(name)  # never sent, so it did not fail
            elif decisions.model_failed(unit):
                failed.append(name)
            elif state == "inconclusive":
                warned.append(name)
            else:
                passed.append(name)
    return passed, warned, failed


def _routes(result: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Every resolved route, from the pricing ledger the run used.

    Each carries the model its provider reported answering; a result written
    before `observed_model` existed records none. The review date of its price
    is kept only when written YYYY-MM-DD: a config may hold any text there.
    """
    models = result.get("models", [])
    ledger = result.get("pricing_ledger") or [
        {
            "provider": model.get("provider", "openai_compatible"),
            "model": model["model"],
        }
        for model in result.get("models", [])
    ]
    # The ledger keeps model order, so the n-th row of a provider and model
    # pairs with the n-th result model of it, as `replay_config` does.
    by_route: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for model in models:
        key = (model.get("provider", "openai_compatible"), model["model"])
        by_route.setdefault(key, []).append(model)
    taken: dict[tuple[str, str], int] = {}
    routes = []
    for entry in ledger:
        key = (entry["provider"], entry["model"])
        position = taken.get(key, 0)
        taken[key] = position + 1
        own = by_route.get(key, [])
        routes.append(
            {
                "provider": entry["provider"],
                "model": entry["model"],
                "pricingAsOf": _calendar_date(entry.get("as_of")),
                "priceSource": price_layer(entry),
                "observedModel": observed_model(
                    [own[position].get("observed_model")] if position < len(own) else []
                ),
            }
        )
    return routes


def _request_count(result: Mapping[str, Any]) -> int:
    return sum(
        int((model.get(summary) or {}).get("requests", 0))
        for model in result.get("models", [])
        for summary in ("summary", "warmup_summary")
    )


def _checked_routes(routes: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The recorded routes as reported.

    A malformed observed model or an unknown price source shows as none.
    """
    return [
        {
            "provider": route["provider"],
            "model": route["model"],
            "observed_model": route.get("observedModel")
            if _valid_observed(route.get("observedModel"))
            else None,
            "price_source": route.get("priceSource")
            if route.get("priceSource") in PRICE_LAYERS
            else None,
        }
        for route in routes
    ]


def _routes_annotation(descriptor: Any) -> list[dict[str, Any]] | None:
    routes = _annotations(descriptor).get("routes")
    if not isinstance(routes, list) or not all(
        isinstance(route, dict)
        and isinstance(route.get("provider"), str)
        and isinstance(route.get("model"), str)
        for route in routes
    ):
        return None
    return routes


def _descriptor(
    name: str, digest: str, annotations: dict[str, Any] | None = None
) -> dict[str, Any]:
    descriptor: dict[str, Any] = {
        "name": f"llm-preflight/{name}",
        "digest": {"sha256": digest},
    }
    if annotations is not None:
        descriptor["annotations"] = annotations
    return descriptor


def configuration_descriptors(configuration: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(configuration, list):
        return {}
    return {
        item["name"].removeprefix("llm-preflight/"): item
        for item in configuration
        if isinstance(item, dict)
        and isinstance(item.get("name"), str)
        and item["name"].startswith("llm-preflight/")
    }


def _annotations(descriptor: Any) -> dict[str, Any]:
    annotations = (
        descriptor.get("annotations") if isinstance(descriptor, dict) else None
    )
    return annotations if isinstance(annotations, dict) else {}


def _digest(descriptor: Mapping[str, Any]) -> Any:
    digest = descriptor.get("digest")
    return digest.get("sha256") if isinstance(digest, dict) else None


def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and _SHA256.fullmatch(value) is not None


def _timestamp(value: Any) -> datetime | None:
    try:
        return parse_timestamp(value, "timestamp")
    except ValueError:
        return None


def _calendar_date(value: Any) -> str | None:
    """`value` when it is a date written YYYY-MM-DD, else None."""
    if not isinstance(value, str):
        return None
    try:
        return value if date.fromisoformat(value).isoformat() == value else None
    except ValueError:
        return None


def _subject_name(path: Path) -> str:
    """A project-relative name; a file outside the working directory keeps its name only."""
    resolved = path.resolve()
    try:
        return resolved.relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        return resolved.name


def _read_error(exc: Exception) -> str:
    if isinstance(exc, OSError):
        return exc.strerror or "it cannot be read"
    if isinstance(exc, UnicodeDecodeError):
        return "it is not UTF-8 text"
    if isinstance(exc, json.JSONDecodeError):
        return "it is not valid JSON"
    return str(exc)

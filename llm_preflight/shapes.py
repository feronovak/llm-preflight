"""The keys of the results, plans and reports that are passed around as dictionaries.

For the type checker only: import it under `TYPE_CHECKING`, so start-up does not
load it. A key that is not always written is in a `total=False` class, as
`NotRequired` needs Python 3.11.
"""

from __future__ import annotations

from typing import Any, TypedDict


class Decision(TypedDict):
    """`decision.build_decision`."""

    schema_version: int
    state: str
    reason_code: str
    reason: str
    safe_next_command: str
    blocking_warnings: list[str]


class OutputChecks(TypedDict):
    valid_output_rate: float
    contract_only_failures: int
    consumer_rejections: int
    golden_accuracy: float | None
    golden_confusion: list[dict[str, Any]]


class Timings(TypedDict):
    latency_seconds: dict[str, float | None]
    ttft_seconds: dict[str, float | None]
    output_tokens_per_second: dict[str, float | None]


class TokenTotals(TypedDict):
    input_tokens: int
    cached_input_tokens: int
    cache_write_input_tokens: int
    output_tokens: int
    usage_coverage: dict[str, int]


class Costs(TypedDict):
    estimated_cost_usd: float | None
    priced_cost_usd: float | None
    cost_coverage: dict[str, int]


class SummaryFacts(OutputChecks, Timings, TokenTotals, Costs):
    """`metrics.summarize`."""

    requests: int
    successful: int
    failed: int
    success_rate: float
    failure_reasons: dict[str, int]
    failure_categories: dict[str, int]
    retry_count: int
    retry_reasons: dict[str, int]
    failure_hints: list[str]


class ModelSummary(SummaryFacts, total=False):
    """A model's or profile's summary; only a profile's has `quality_score`."""

    quality_score: float


class PricingEvidence(TypedDict):
    """The prices a run used, what they cover and what its fingerprints name."""

    pricing_ledger: Any
    pricing_fingerprint: str
    provenance: dict[str, Any]
    pricing_warnings: list[dict[str, Any]]
    pricing_coverage: dict[str, Any]


class Totals(TypedDict):
    """The token, cost and coverage totals of a run, warmups included."""

    total_input_tokens: int
    total_output_tokens: int
    total_estimated_cost_usd: float | None
    priced_cost_usd: float | None
    cost_confidence: str
    cost_coverage: dict[str, int]
    usage_coverage: dict[str, int]
    unpriced_models: list[dict[str, Any]]


class _ResultExtras(TypedDict, total=False):
    cancelled: dict[str, Any]
    source_config_path: str
    source_config_sha256: str
    baseline_diff: dict[str, Any]


class RunFacts(PricingEvidence, Totals):
    """A run's result before it is judged.

    A file read back from disk may be older and lack keys: read it with `get`.
    """

    schema_version: int
    run_id: str
    timestamp: str
    benchmark: str
    prompt_name: str | None
    prompt_sha256: str
    prompt_chars: int
    settings: dict[str, Any]
    selection: dict[str, Any]
    ci: dict[str, str] | None
    environment: dict[str, str]
    models: list[dict[str, Any]]
    configuration_warnings: list[dict[str, str]]
    source_config: dict[str, Any]


class Result(RunFacts, _ResultExtras):
    """A run's result, as `runner` builds it and saves it.

    A file read back from disk may be older and lack keys: read it with `get`.
    """

    decision: Decision
    selection_sha256: str


class _PlanExtras(TypedDict, total=False):
    pricing_ledger: Any
    pricing_fingerprint: str
    models_data: str | None
    unknown_cost_reason: str


class Plan(_PlanExtras):
    """`plan.dry_run_plan`; `models_data` is on the printed copy only."""

    benchmark: str | None
    models: list[dict[str, Any]]
    tests: list[str]
    test_breakdown: list[dict[str, Any]]
    requests: int
    possible_requests: int
    retry_max_attempts: int
    estimated_cost_usd: float | None
    maximum_estimated_cost_usd: float | None
    budget_limits: dict[str, Any]
    pricing_warnings: list[dict[str, Any]]
    pricing_coverage: dict[str, Any]
    retirements: dict[str, Any]
    configuration_warnings: list[dict[str, str]]
    presets: list[str]
    request: dict[str, Any]
    save_responses: bool
    stop_on: str


class AuditReference(TypedDict):
    """One place where a file names a model."""

    path: str
    line: int
    provider: str | None
    model: str | None
    status: str
    confidence: str
    retirement: dict[str, Any]


class AuditSummary(TypedDict):
    """The verdict on an audit's references and what explains it."""

    findings: list[AuditReference]
    ok: bool
    decision: str
    next_commands: list[str]
    retirement_snapshot: dict[str, Any]
    confidence: str
    notes: list[str]
    models_data: str | None


class CallAudit(TypedDict):
    """`call_sites.judge`."""

    call_sites: list[dict[str, Any]]
    call_summary: dict[str, int]


class _ProjectAudit(TypedDict, total=False):
    """What only an audit of files on disk has, not one of supplied text."""

    file_selection: str
    file_selection_reason: str | None
    files_unreadable: int
    call_sites: list[dict[str, Any]]
    call_summary: dict[str, int]


class AuditFacts(AuditSummary):
    """What every audit has."""

    root: str
    network_accessed: bool
    files_scanned: int
    references: list[AuditReference]
    coverage: dict[str, int]
    unresolved: list[dict[str, Any]]


class AuditReport(AuditFacts, _ProjectAudit):
    """`scan.audit.audit_source` and `audit_source_text`."""


class GateFacts(TypedDict):
    """What a gate report holds before anything is judged."""

    config: str
    selection: dict[str, Any]
    repository: str | None
    server_url: str | None
    contract_sha256: str | None
    routes_sha256: str | None
    max_age_days: int
    retirement_snapshot: str
    signature: str
    network_accessed: bool
    records: list[dict[str, Any]]


class GateReport(GateFacts):
    """`attestation.gate`."""

    decision: str
    reason_code: str
    why: str
    next: list[str]

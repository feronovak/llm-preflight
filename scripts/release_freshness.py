"""Real-clock release gate: the bundled examples are priced and retirement-current.

The unit suite pins its clock, so it cannot catch snapshot expiry. `make
release-freshness` runs this on the real date before a release build; `--today`
replays the gate for another day. Every failing example is printed with its
reasons, and any failure exits 1.
"""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from llm_preflight.catalog import resolve_models
from llm_preflight.features import (
    apply_model_aliases,
    apply_provider_presets,
)
from llm_preflight.model_data import BUNDLED_BEHAVIOURS
from llm_preflight.pricing import pricing_check_passes, pricing_coverage_report
from llm_preflight.retirements import DEFAULT_MAX_AGE_DAYS, today_utc
from llm_preflight.runner import load_config, validate_config_validations
from llm_preflight.source_audit import audit_source

EXAMPLES = (
    "current-model-comparison",
    "gpt-6.1-terra",
    "glm-5.3-flash",
    "glm-5.3-flashx",
    "kimi-k3.1-pro",
    "kimi-k3.1-pro-highspeed",
    "minimax-m3.1-flash",
    "minimax-m3",
    "minimax-m4",
    "mistral-large-4",
    "cohere-command-a-plus",
    "mythos-5.1-restricted",
    "bedrock-amazon-ergo-1.0",
    "native-chinese-smoke",
    "approved-smoke",
    "gemini-4-carbon",
    "cross-provider-run",
    "frontier-candidates",
    "flagship-comparison",
    "gpt-6.1-sol-comparison",
    "anthropic-5.5-comparison",
    "anthropic-5.5-checks",
    "glm-5.3-comparison",
    "glm-5.3-openrouter-comparison",
)
_FLAGGED = {"retired", "retiring", "stale"}
# Examples whose model has no bundled price on purpose: they pass only while
# the sole pricing reason is that the price is unknown.
EXPECTED_UNPRICED = {"cohere-command-a-plus"}
_UNKNOWN_PRICE = ": pricing is unknown"


def pricing_reasons(path: Path, today: date) -> list[str]:
    """The `--pricing-check --require-fresh-data` verdict: empty when it passes."""
    config = apply_provider_presets(apply_model_aliases(load_config(path)))
    validate_config_validations(config)
    report = pricing_coverage_report(
        resolve_models(config),
        today=today,
        require_current_pricing=bool(config.get("require_current_pricing")),
    )
    if pricing_check_passes(report, strict=True):
        return []
    return [
        f"{warning['provider']}/{warning['model']}: {warning['message']}"
        for warning in report["warnings"]
    ] or ["pricing coverage is incomplete"]


def release_blockers(example: str, reasons: list[str]) -> list[str]:
    """The reasons that fail the gate; an expected-unpriced example may only be unpriced."""
    if example not in EXPECTED_UNPRICED:
        return reasons
    if not reasons:
        return [f"{example} is expected to be unpriced but has a bundled price"]
    if all(reason.endswith(_UNKNOWN_PRICE) for reason in reasons):
        return []
    return reasons


def retirement_reasons(path: Path, today: date) -> tuple[str, list[str]]:
    """The `--audit-source --ci` decision and each flagged model reference."""
    audit = audit_source(path, today=today)
    return audit["decision"], [
        f"{item['path']}:{item['line']}: {item['model']} — "
        f"{item['retirement']['status']}: {item['retirement']['reason']}"
        for item in audit["references"]
        if item["retirement"]["status"] in _FLAGGED
    ]


def behaviour_reasons(today: date) -> list[str]:
    """Bundled behaviour rows too old for the call-site check to clear a call."""
    return [
        f"{provider}/{model}: reviewed {row['as_of']}"
        for (provider, model), row in BUNDLED_BEHAVIOURS.items()
        if (today - date.fromisoformat(row["as_of"])).days > DEFAULT_MAX_AGE_DAYS
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--today",
        type=date.fromisoformat,
        help="check as of this YYYY-MM-DD instead of today's UTC date",
    )
    args = parser.parse_args(argv)
    today = args.today or today_utc()
    failed = False
    for example in EXAMPLES:
        label = f"examples/{example}.json"
        reasons = release_blockers(example, pricing_reasons(ROOT / label, today))
        print(f"{'FAIL' if reasons else 'ok'} pricing-check {label}")
        print("".join(f"  {reason}\n" for reason in reasons), end="")
        failed = failed or bool(reasons)
    decision, reasons = retirement_reasons(ROOT / "examples", today)
    blocked = decision in {"fail", "inconclusive"}
    print(f"{'FAIL' if blocked else 'ok'} audit-source examples: {decision}")
    print("".join(f"  {reason}\n" for reason in reasons), end="")
    failed = failed or blocked
    reasons = behaviour_reasons(today)
    print(f"{'FAIL' if reasons else 'ok'} behaviour data")
    print("".join(f"  {reason}\n" for reason in reasons), end="")
    failed = failed or bool(reasons)
    print(f"Release freshness on {today.isoformat()}: {'fail' if failed else 'pass'}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
